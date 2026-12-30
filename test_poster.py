import io
import json
import sqlite3
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from html import escape
from random import Random
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import kartaview
import poster
import street_sources
from street_sources import Frame, Place, Region, SourceError, SourceRateLimited


REGION = Region("sample", "São Tomé <city>", "https://panoramax.example", (4, 45, 5, 46))
FRAME = Frame(
    id="44c46669-693c-4c03-9cae-8793bf7c74d5", sequence="bf1387f0-04e1-4f48-9846-4c49c2b872ca",
    region_key=REGION.key, title=REGION.title, author="A & B", license_id="CC-BY-SA-4.0",
    date="2026-04-04", longitude=4.1, latitude=45.1,
    viewer=f"{REGION.origin}/?pic=44c46669-693c-4c03-9cae-8793bf7c74d5&seq=bf1387f0-04e1-4f48-9846-4c49c2b872ca&focus=pic",
    image_url=f"{REGION.origin}/api/pictures/44c46669-693c-4c03-9cae-8793bf7c74d5/sd.jpg",
)
PHOTO = b"\xff\xd8example jpeg\xff\xd9"
CHANNEL = "-10012345"


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(poster.SCHEMA)
        self.now = datetime(2026, 12, 13, 12, 0, tzinfo=poster.MOSCOW)
        self.day = self.now.date().isoformat()
        self.select = self.enterContext(patch("poster.choose_frame", return_value=(FRAME, PHOTO)))
        self.send = self.enterContext(patch("poster.telegram", return_value={"message_id": 42}))

    def tick(self, *, launch=False):
        poster.publish_due(self.db, CHANNEL, "fixture", [REGION], clock=lambda: self.now, launch=launch)

    def slot(self, number=1):
        return self.db.execute(
            "SELECT due_at, status, message_id FROM publication_slots WHERE day = ? AND slot = ?",
            (self.day, number),
        ).fetchone()

    def due(self):
        end = self.now.replace(hour=12, minute=45)
        self.db.execute(
            "INSERT INTO publication_slots (channel, day, slot, due_at, expires_at) VALUES (?, ?, 1, ?, ?)",
            (CHANNEL, self.day, int(self.now.timestamp()), int(end.timestamp())),
        )
        self.db.commit()

    def test_schedule_is_preserved_and_delivered_once(self):
        with patch("poster.random.randrange", side_effect=[750, 800, 1100, 1200]) as draw:
            self.tick()
            self.tick()
            self.assertEqual([call.args for call in draw.call_args_list], [
                (720, 765), (795, 840), (1080, 1155), (1185, 1260),
            ])
        due_at, status, _ = self.slot()
        self.assertEqual(status, "planned")
        self.send.assert_not_called()
        self.now = datetime.fromtimestamp(due_at, poster.MOSCOW)
        self.tick()
        self.tick()
        self.assertEqual(self.slot(), (due_at, "sent", 42))
        self.send.assert_called_once()

    def test_four_slots_send_once_each(self):
        self.now = self.now.replace(hour=9)
        self.tick()
        for number in range(1, 5):
            self.now = datetime.fromtimestamp(self.slot(number)[0], poster.MOSCOW)
            self.select.return_value = (replace(FRAME, id=str(number), sequence=str(number)), PHOTO)
            self.tick()
            self.tick()
        self.assertEqual(self.send.call_count, 4)
        self.assertTrue(all(self.slot(number)[1] == "sent" for number in range(1, 5)))

    def test_expired_slot_does_not_send_outside_its_window(self):
        self.due()
        self.now = self.now.replace(hour=12, minute=45)
        self.tick()
        self.select.assert_not_called()
        self.assertEqual(self.slot()[1], "expired")

    def test_late_retry_cannot_spill_into_next_slot(self):
        self.now = self.now.replace(hour=12, minute=40)
        self.due()
        self.select.side_effect = SourceError("fixture")
        with self.assertLogs("poster", "WARNING"):
            self.tick()
        self.assertEqual(self.slot()[1], "expired")
        self.send.assert_not_called()

    def test_telegram_rate_limit_delays_following_slots_after_restart(self):
        self.now = self.now.replace(hour=12, minute=40)
        self.send.side_effect = poster.TelegramError(429, 3600)
        with patch("poster.random.randrange", side_effect=[760, 795, 1080, 1185]):
            with self.assertLogs("poster", "WARNING"):
                self.tick()
        self.assertEqual(self.slot(1)[1], "expired")

        restarted_db = sqlite3.connect(":memory:")
        self.addCleanup(restarted_db.close)
        self.db.backup(restarted_db)
        self.db = restarted_db
        self.send.reset_mock(side_effect=True)
        self.select.reset_mock()
        for minute in (15, 39):
            self.now = self.now.replace(hour=13, minute=minute)
            self.tick()
        self.select.assert_not_called()
        self.send.assert_not_called()
        self.assertEqual(self.slot(2)[1], "planned")

        self.now = self.now.replace(minute=40)
        self.tick()
        self.send.assert_called_once()
        self.assertEqual(self.slot(2)[1:], ("sent", 42))

    def test_launch_can_send_after_hours_and_is_idempotent(self):
        self.now = self.now.replace(hour=22)
        self.tick(launch=True)
        self.tick(launch=True)
        self.now += timedelta(days=1)
        self.tick(launch=True)
        self.send.assert_called_once()
        self.assertEqual(self.slot(0)[1:], ("sent", 42))
        self.assertTrue(all(self.slot(number)[1] == "expired" for number in range(1, 5)))

    def test_launch_replaces_the_open_slot(self):
        self.tick(launch=True)
        self.assertEqual(self.slot(0)[1:], ("sent", 42))
        self.assertEqual(self.slot(1)[1], "expired")
        self.assertEqual(self.slot(2)[1], "planned")

    def test_source_error_and_rate_limit_can_retry(self):
        self.due()
        self.select.side_effect = SourceError("fixture failure")
        with self.assertLogs("poster", "WARNING"):
            self.tick()
        self.select.side_effect = None
        self.send.side_effect = poster.TelegramError(429, 120)
        self.now += timedelta(minutes=9)
        self.tick()
        self.send.assert_not_called()
        self.now += timedelta(minutes=1)
        with self.assertLogs("poster", "WARNING"):
            self.tick()
        self.send.reset_mock(side_effect=True)
        self.now += timedelta(seconds=119)
        self.tick()
        self.send.assert_not_called()
        self.now += timedelta(seconds=1)
        self.tick()
        self.assertEqual(self.slot()[1:], ("sent", 42))

    def test_lost_telegram_response_does_not_send_twice(self):
        self.due()
        self.send.side_effect = poster.TelegramError()
        with self.assertLogs("poster", "ERROR"):
            self.tick()
        self.tick()
        self.assertEqual(self.slot()[1], "uncertain")
        self.send.assert_called_once()

    def test_restart_after_interrupted_send_does_not_retry(self):
        self.due()
        with self.db:
            self.db.execute("UPDATE publication_slots SET status = 'sending'")
        with self.assertLogs("poster", "ERROR"):
            self.tick()
        self.assertEqual(self.slot()[1], "uncertain")
        self.send.assert_not_called()

    def test_history_blocks_already_posted_frame(self):
        self.due()
        old_day = (self.now.date() - timedelta(days=30)).isoformat()
        with self.db:
            self.db.execute(
                "INSERT INTO slots (channel, day, due_at, status, frame_id, sequence, region) "
                "VALUES (?, ?, 0, 'sent', ?, ?, ?)",
                (CHANNEL, old_day, FRAME.id, FRAME.sequence, REGION.key),
            )

        def verify_history(regions, blocked, recent_regions, *, mapillary_token, geograph_key):
            self.assertTrue(blocked(FRAME))
            self.assertEqual(recent_regions, {REGION.key})
            raise SourceError("fixture exhausted")

        self.select.side_effect = verify_history
        with self.assertLogs("poster", "WARNING"):
            self.tick()
        self.send.assert_not_called()

    def test_caption_lookup_failure_does_not_block_a_post(self):
        self.due()
        with patch("poster.reverse_place", return_value=None) as lookup:
            poster.publish_due(
                self.db, CHANNEL, "fixture", [REGION], clock=lambda: self.now,
                photon_url=street_sources.PHOTON_REVERSE,
            )
        lookup.assert_called_once_with(FRAME, street_sources.PHOTON_REVERSE)
        self.assertEqual(self.slot()[1:], ("sent", 42))
        self.assertIn("\nA &amp; B · ", self.send.call_args.args[2]["caption"])

    def test_geograph_blocks_an_old_commons_copy(self):
        self.due()
        with self.db:
            self.db.execute(
                "INSERT INTO slots (channel, day, due_at, status, frame_id) VALUES (?, ?, 0, 'sent', ?)",
                (CHANNEL, "2026-10-01", "commons:1234"),
            )
        direct = replace(FRAME, id="geograph:5678", sequence="geograph:5678")

        def choose(regions, blocked, recent_regions, *, mapillary_token, geograph_key):
            self.assertTrue(blocked(direct))
            self.assertTrue(blocked(direct))
            raise SourceError("fixture")

        self.select.side_effect = choose
        with (
            patch("poster.commons_geograph_ids", return_value={"commons:1234": "geograph:5678"}) as aliases,
            self.assertLogs("poster", "WARNING"),
        ):
            poster.publish_due(
                self.db, CHANNEL, "fixture", [REGION], clock=lambda: self.now, geograph_key="fixture-key",
            )
        aliases.assert_called_once_with(["commons:1234"])
        self.send.assert_not_called()

    def test_place_cache_reuses_results_and_limits_requests_per_slot(self):
        place = Place("Ballari, Karnataka, India", "Taken near Ballary Ring Road.")
        different_point = replace(FRAME, latitude=45.2)
        endpoint = street_sources.PHOTON_REVERSE
        with patch("poster.reverse_place", return_value=place) as lookup:
            self.assertEqual(poster.place_for_publication(self.db, FRAME, endpoint, self.day, 1), place)
            self.assertIsNone(poster.place_for_publication(self.db, different_point, endpoint, self.day, 1))
            self.assertEqual(poster.place_for_publication(self.db, different_point, endpoint, self.day, 2), place)
            self.assertEqual(poster.place_for_publication(self.db, FRAME, endpoint, "2026-12-14", 1), place)
        self.assertEqual(lookup.call_count, 2)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        # Source fixtures use placeholder JPEG bytes and exercise selection independently of FFmpeg.
        self.enterContext(patch("street_sources.quality_sample", return_value=None))

    def test_panoramax_requires_an_open_license_and_a_nearby_frame(self):
        item = {
            "id": FRAME.id,
            "collection": FRAME.sequence,
            "geometry": {"type": "Point", "coordinates": [4.1, 45.1]},
            "links": [{"rel": "next", "geometry": {"type": "Point", "coordinates": [4.1, 45.1001]}}],
            "assets": {"sd": {"type": "image/jpeg"}},
            "properties": {
                "license": FRAME.license_id,
                "geovisio:producer": FRAME.author,
                "datetime": "2026-04-04T13:00:00+00:00",
            },
        }
        self.assertEqual(street_sources.read_frame(item, REGION), FRAME)
        item["properties"]["view:azimuth"] = 350
        self.assertEqual(street_sources.read_frame(item, REGION).heading, 350)
        self.assertIsNone(street_sources.read_frame({**item, "links": []}, REGION))
        self.assertIsNone(street_sources.read_frame({**item, "assets_templates": {"tiles": {}}}, REGION))
        item["properties"]["pers:interior_orientation"] = {"field_of_view": 360}
        item["assets"]["hd"] = {"type": "image/jpeg"}
        panorama = street_sources.read_frame(item, REGION)
        self.assertTrue(panorama.panorama)
        self.assertEqual(panorama.panorama_hd_url, f"{REGION.origin}/api/pictures/{FRAME.id}/hd.jpg")
        self.assertIn("Panorama crop", poster.post_fields(panorama)["caption"])
        item["properties"]["license"] = "proprietary"
        self.assertIsNone(street_sources.read_frame(item, REGION))

    def test_panoramax_federation_uses_the_original_instance_after_local_failure(self):
        item = {
            "id": FRAME.id,
            "collection": FRAME.sequence,
            "geometry": {"type": "Point", "coordinates": [4.1, 45.1]},
            "links": [
                {"rel": "via", "href": street_sources.PANORAMAX_IGN},
                {"rel": "next", "geometry": {"type": "Point", "coordinates": [4.1, 45.1001]}},
            ],
            "assets": {"sd": {"type": "image/jpeg", "href": f"{street_sources.PANORAMAX_IGN}/derivates/sd.jpg"}},
            "properties": {
                "license": "etalab-2.0",
                "geovisio:producer": FRAME.author,
                "datetime": "2026-04-04T13:00:00+00:00",
                "updated": "2026-04-05T13:00:00+00:00",
            },
        }
        with (
            patch("street_sources.which", return_value="/usr/bin/ffmpeg"),
            patch(
                "street_sources.fetch_json",
                side_effect=[SourceError("local offline"), {"features": [item]}, {"features": []}],
            ) as request,
            patch("street_sources.download_frame", return_value=PHOTO) as download,
            self.assertLogs("street_sources", "WARNING"),
        ):
            frame, image = poster.choose_frame([REGION], lambda _: False, set(), Random(0), source="panoramax")
        self.assertTrue(request.call_args_list[0].args[0].startswith(f"{REGION.origin}/api/search?"))
        self.assertTrue(request.call_args_list[1].args[0].startswith(f"{street_sources.PANORAMAX_FEDERATION}/api/search?"))
        self.assertEqual(frame.image_url, f"{street_sources.PANORAMAX_IGN}/derivates/sd.jpg")
        self.assertTrue(frame.viewer.startswith(f"{street_sources.PANORAMAX_IGN}/?pic="))
        download.assert_called_once_with(frame)
        self.assertEqual(image, PHOTO)
        self.assertIn("Panoramax IGN</a>", poster.post_fields(frame)["caption"])
        self.assertIn("Open Licence 2.0</a> · Updated 2026-04-05", poster.post_fields(frame)["caption"])

    def test_panoramax_prefers_a_federated_panorama_and_tries_the_sd_asset(self):
        panorama = replace(FRAME, id="panorama", panorama=True, panorama_hd_url=f"{REGION.origin}/hd.jpg")
        with (
            patch("street_sources.which", return_value="/usr/bin/ffmpeg"),
            patch("street_sources.find_frames", side_effect=[[FRAME], [panorama]]),
            patch("street_sources.download_frame", side_effect=[SourceError("HD unavailable"), PHOTO]) as download,
            patch("street_sources.render_panorama", return_value=b"cropped JPEG") as render,
        ):
            result = street_sources.choose_panoramax([REGION], lambda _: False, set(), Random(0))
        self.assertEqual(result, (panorama, b"cropped JPEG"))
        self.assertEqual(download.call_args_list[0].args[0].image_url, panorama.panorama_hd_url)
        download.assert_called_with(panorama)
        self.assertEqual(render.call_args.args[0], PHOTO)
        self.assertIn(render.call_args.args[1], street_sources.PANORAMA_YAWS)

    def test_panoramax_uses_a_flat_frame_when_rendering_fails(self):
        panorama = replace(FRAME, id="panorama", panorama=True)
        with (
            patch("street_sources.which", return_value="/usr/bin/ffmpeg"),
            patch("street_sources.find_frames", side_effect=[[FRAME], [panorama]]),
            patch("street_sources.download_frame", return_value=PHOTO) as download,
            patch("street_sources.render_panorama", side_effect=SourceError("invalid projection")),
            self.assertLogs("street_sources", "WARNING"),
        ):
            result = street_sources.choose_panoramax([REGION], lambda _: False, set(), Random(0))
        self.assertEqual(result, (FRAME, PHOTO))
        self.assertEqual([call.args[0] for call in download.call_args_list], [panorama, FRAME])

    def test_library_archive_is_a_global_fallback_with_no_implied_capture_point(self):
        with (
            patch("poster.choose_kartaview_in_area", side_effect=SourceError("empty")),
            patch("poster.choose_panoramax", side_effect=SourceError("empty")),
            patch("poster.choose_commons", side_effect=SourceError("empty")),
            patch("poster.choose_kartaview", side_effect=SourceError("empty")),
            patch("street_sources.fetch", return_value=(PHOTO, "binary/octet-stream")) as image_request,
            patch("street_sources.fetch_json") as metadata,
            self.assertLogs("poster", "WARNING"),
        ):
            frame, image = poster.choose_frame(
                [REGION], lambda frame: frame.id != "loc:2017703180", set(), Random(0),
            )
            fields = poster.post_fields(frame, google_key="fixture-key")
            self.assertIsNone(street_sources.reverse_place(frame, street_sources.PHOTON_REVERSE))
        self.assertEqual((frame.id, frame.region_key, image), ("loc:2017703180", street_sources.LOC_ARCHIVE, PHOTO))
        self.assertEqual(frame.image_url, "https://data.labs.loc.gov/free-to-use/data/2017703180_1.jpg")
        image_request.assert_called_once_with(frame.image_url, limit=street_sources.IMAGE_LIMIT)
        self.assertTrue(fields["caption"].startswith("<b>Solvang, California, USA</b> · 1976\nJohn Margolies · "))
        self.assertIn('<a href="https://www.loc.gov/item/2017703180/">Library of Congress</a>', fields["caption"])
        self.assertIn("No known restrictions</a>", fields["caption"])
        self.assertNotIn("reply_markup", fields)
        metadata.assert_not_called()

    def test_sendphoto_encodes_photo_source_and_panorama_buttons(self):
        class Response(io.BytesIO):
            code = 200

        with patch("poster.urlopen", return_value=Response(b'{"ok":true,"result":{"message_id":9}}')) as send:
            fields = poster.post_fields(replace(FRAME, yandex_panorama=True))
            self.assertEqual(poster.telegram("fixture", "sendPhoto", {"chat_id": CHANNEL, **fields}, PHOTO),
                             {"message_id": 9})
        request = send.call_args.args[0]
        content_type = request.get_header("Content-type")
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + request.data
        )
        parts = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                 for part in message.iter_parts()}
        self.assertEqual(parts["photo"], PHOTO)
        self.assertEqual(parts["chat_id"].decode(), CHANNEL)
        self.assertIn(f'A &amp; B · <a href="{escape(FRAME.viewer)}">Panoramax</a>', parts["caption"].decode())
        self.assertEqual(parts["parse_mode"], b"HTML")
        self.assertEqual(json.loads(parts["reply_markup"]), {"inline_keyboard": [
            [{
                "text": "Nearby on Google Street View",
                "url": "https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=45.1000000%2C4.1000000",
            }],
            [{
                "text": "Panorama map on Yandex",
                "url": "https://yandex.com/maps/?ll=4.1000000%2C45.1000000&z=17&l=stv",
            }],
        ]})

    def test_google_metadata_confirms_the_panorama_without_exposing_the_key(self):
        with patch("street_sources.fetch_json", return_value={"status": "OK", "pano_id": "known-pano"}) as request:
            fields = poster.post_fields(FRAME, google_key="fixture-key")
        self.assertIn("maps.googleapis.com/maps/api/streetview/metadata?", request.call_args.args[0])
        (row,) = json.loads(fields["reply_markup"])["inline_keyboard"]
        (button,) = row
        self.assertEqual(button["text"], "Nearby on Google Street View")
        self.assertEqual(parse_qs(urlsplit(button["url"]).query)["pano"], ["known-pano"])
        self.assertNotIn("fixture-key", fields["reply_markup"])
        with patch("street_sources.fetch_json", return_value={"status": "ZERO_RESULTS"}):
            self.assertNotIn("reply_markup", poster.post_fields(FRAME, google_key="fixture-key"))
            fields = poster.post_fields(replace(FRAME, yandex_panorama=True), google_key="fixture-key")
        self.assertEqual(json.loads(fields["reply_markup"])["inline_keyboard"][0][0]["text"],
                         "Panorama map on Yandex")

    def test_metadata_caption_has_linked_place_year_and_credits(self):
        frame = replace(FRAME, heading=127.6, date="2020-10-25")
        place = Place("Ballari, Karnataka, India", "Taken near A & B Road.")
        fields = poster.post_fields(frame, place)
        self.assertEqual(fields["caption"], (
            f'<b><a href="{escape(frame.map_url)}">Ballari, India</a></b> · 2020\n'
            f'A &amp; B · <a href="{escape(frame.viewer)}">Panoramax</a>'
            ' · <a href="https://creativecommons.org/licenses/by-sa/4.0/">CC BY-SA 4.0</a>'
            ' · © <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
        ))
        fallback = poster.post_fields(replace(frame, date=""))["caption"]
        self.assertTrue(fallback.startswith(f'<b><a href="{escape(frame.map_url)}">São Tomé &lt;city&gt;</a></b>\n'))
        self.assertNotIn("OpenStreetMap</a>", fallback)

    def test_reverse_place_adds_only_a_nearby_street(self):
        feature = {
            "properties": {
                "type": "street", "osm_key": "highway", "name": "Ballary Ring Road",
                "city": "Ballari", "state": "Karnataka", "country": "India",
            },
            "geometry": {"type": "Point", "coordinates": [4.1, 45.1001]},
        }
        with patch("street_sources.fetch_json", return_value={"features": [feature]}) as request:
            place = street_sources.reverse_place(FRAME, street_sources.PHOTON_REVERSE)
            self.assertEqual(place, Place("Ballari, Karnataka, India", "Taken near Ballary Ring Road."))
            params = parse_qs(urlsplit(request.call_args.args[0]).query)
            self.assertEqual(params["lang"], ["en"])
            feature["geometry"]["coordinates"] = [4.1, 45.105]
            self.assertEqual(
                street_sources.reverse_place(FRAME, street_sources.PHOTON_REVERSE),
                Place("Ballari, Karnataka, India"),
            )

    def test_reverse_place_handles_missing_or_unavailable_data(self):
        with patch("street_sources.fetch_json", return_value={"features": [None]}):
            self.assertIsNone(street_sources.reverse_place(FRAME, street_sources.PHOTON_REVERSE))
        with patch("street_sources.fetch_json", side_effect=SourceRateLimited("fixture")):
            with self.assertLogs("street_sources", "WARNING"):
                self.assertIsNone(street_sources.reverse_place(FRAME, street_sources.PHOTON_REVERSE))

    def test_panoramax_is_used_when_kartaview_is_unavailable(self):
        with (
            patch("poster.choose_kartaview_in_area", side_effect=SourceError("network down")) as local_kartaview,
            patch("poster.choose_panoramax", return_value=(FRAME, PHOTO)) as local_source,
            patch("poster.choose_kartaview") as global_source,
            self.assertLogs("poster", "WARNING"),
        ):
            result = poster.choose_frame([REGION], lambda frame: False, set(), Random(0))
        global_source.assert_not_called()
        local_kartaview.assert_called_once()
        local_source.assert_called_once()
        self.assertEqual(result, (FRAME, PHOTO))

    def test_area_first_falls_back_to_commons_in_the_same_area(self):
        recent = replace(REGION, key="recent")
        region = replace(REGION, yandex_panorama=True)
        with (
            patch("poster.choose_kartaview_in_area", side_effect=SourceRateLimited("fixture")) as kartaview_route,
            patch("poster.choose_panoramax", side_effect=SourceError("fixture")) as panoramax_route,
            patch("poster.choose_mapillary", side_effect=SourceError("fixture")) as mapillary_route,
            patch("poster.choose_commons", return_value=(FRAME, PHOTO)) as commons,
            self.assertLogs("poster", "WARNING"),
        ):
            result = poster.choose_frame([recent, region], lambda frame: False, {"recent"}, Random(0),
                                         mapillary_token="fixture-token")
        self.assertEqual(result, (replace(FRAME, yandex_panorama=True), PHOTO))
        for request in (kartaview_route, mapillary_route, commons):
            self.assertEqual(request.call_args.args[0], region)
        self.assertEqual(panoramax_route.call_args.args[0], [region])

    def test_commons_metadata_gates_license_subject_and_location(self):
        page = {
            "title": "File:Streets in zone 4.jpg", "pageid": 1234,
            "coordinates": [{"lat": 45.1, "lon": 4.1, "primary": True, "globe": "earth"}],
            "imageinfo": [{
                "mime": "image/jpeg", "thumburl": "https://thumb.wikimedia.org/example.jpg",
                "extmetadata": {key: {"value": value} for key, value in {
                    "Attribution": "Example &amp; Author", "LicenseUrl": "https://creativecommons.org/licenses/by-sa/2.0/",
                    "DateTimeOriginal": "1937",
                }.items()},
            }],
        }
        frame = street_sources.read_commons(page, REGION)
        self.assertEqual((frame.id, frame.license_id, frame.date), ("commons:1234", "CC-BY-SA-2.0", "1937"))
        caption = poster.post_fields(frame)["caption"]
        self.assertIn(" · 1937\nExample &amp; Author", caption)
        self.assertIn("Streets in zone 4 (via Wikimedia Commons)", caption)
        metadata = page["imageinfo"][0]["extmetadata"]
        metadata["Artist"] = {"value": '<a href="https://www.geograph.org.uk/profile/10">Example Author</a>'}
        metadata["Attribution"] = {"value": "<i>Old Road</i> by Example Author"}
        mirror = street_sources.read_commons({**page, "title": "File:Old Road - geograph.org.uk - 1234.jpg"}, REGION)
        self.assertEqual(mirror.viewer, "https://www.geograph.org.uk/photo/1234")
        self.assertEqual((mirror.id, mirror.legacy_commons_id), ("geograph:1234", "commons:1234"))
        self.assertIn("Old Road by Example Author ·", poster.post_fields(mirror)["caption"])
        self.assertIsNone(street_sources.read_commons({**page, "title": "File:Street map.jpg"}, REGION))
        self.assertIsNone(street_sources.read_commons({**page, "coordinates": []}, REGION))
        page["imageinfo"][0]["extmetadata"]["LicenseUrl"]["value"] = "https://creativecommons.org/licenses/by-nc/4.0/"
        self.assertIsNone(street_sources.read_commons(page, REGION))

    def test_commons_renders_complete_photo_spheres_and_preserves_flat_photos(self):
        thumbnail = "https://upload.wikimedia.org/street-small.jpg"
        preview = "https://upload.wikimedia.org/street-3840.jpg"
        geometry = {
            "ProjectionType": "equirectangular", "CroppedAreaImageWidthPixels": "12000",
            "CroppedAreaImageHeightPixels": "6000", "FullPanoWidthPixels": "12000", "FullPanoHeightPixels": "6000",
        }
        info = {
            "mime": "image/jpeg", "thumburl": thumbnail, "url": "https://upload.wikimedia.org/street.jpg",
            "width": 12000, "height": 6000, "size": street_sources.IMAGE_LIMIT + 1,
            "metadata": [{"name": name, "value": value} for name, value in geometry.items()],
            "extmetadata": {"Artist": {"value": "Example"},
                            "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0/"}},
        }
        sphere = {
            "title": "File:High Street.jpg", "pageid": 1234,
            "coordinates": [{"lon": 4.1, "lat": 45.1, "primary": True, "globe": "earth"}],
            "imageinfo": [info],
        }
        flat = {**sphere, "pageid": 1235, "imageinfo": [{**info, "metadata": []}]}
        partial = {**sphere, "imageinfo": [{**info, "metadata": [
            *info["metadata"], {"name": "CroppedAreaTopPixels", "value": "20"},
        ]}]}
        self.assertIsNone(street_sources.read_commons(partial, REGION))
        self.assertFalse(street_sources.read_commons(flat, REGION).panorama)
        search = {"query": {"pages": [flat, sphere]}}
        asset = {"query": {"pages": [{"imageinfo": [{"thumburl": preview}]}]}}
        with (
            patch("street_sources.can_render_panorama", return_value=True),
            patch("street_sources.fetch_json", side_effect=[search, asset]) as request,
            patch("street_sources.download_frame", return_value=PHOTO) as download,
            patch("street_sources.render_panorama", return_value=b"perspective JPEG"),
        ):
            frame, image = street_sources.choose_commons(REGION, lambda _: False, Random(0))
        self.assertEqual((frame.id, frame.panorama, image), ("commons:1234", True, b"perspective JPEG"))
        self.assertEqual(download.call_args.args[0].image_url, preview)
        search_query = parse_qs(urlsplit(request.call_args_list[0].args[0]).query)
        self.assertEqual(search_query["colimit"], search_query["ggslimit"])
        query = parse_qs(urlsplit(request.call_args.args[0]).query)
        self.assertEqual((query["pageids"], query["iiurlwidth"]), (["1234"], ["3840"]))
        with (
            patch("street_sources.can_render_panorama", return_value=False),
            patch("street_sources.fetch_json", return_value=search),
            patch("street_sources.download_frame", return_value=PHOTO),
        ):
            frame, image = street_sources.choose_commons(REGION, lambda _: False, Random(0))
        self.assertEqual((frame.id, frame.panorama, image), ("commons:1235", False, PHOTO))

    def test_direct_geograph_uses_an_attributed_photo_from_the_requested_area(self):
        item = {
            "guid": "1894941", "title": "SE4339 : Road to Aberford", "author": "Mark Anderson",
            "lat": "45.1", "long": "4.1", "imageTaken": "2010-06-04", "category": "Roads",
        }
        details = (
            b'<geograph><status state="ok" />'
            b'<img src="https://s0.geograph.org.uk/photos/1894941.jpg" width="640" height="480" /></geograph>'
        )
        with (
            patch("street_sources.fetch_json", return_value={"items": [item]}) as search,
            patch("street_sources.fetch", return_value=(details, "application/xml")) as detail,
            patch("street_sources.download_frame", return_value=PHOTO),
        ):
            frame, image = street_sources.choose_geograph(REGION, lambda _: False, Random(0), "fixture-key")
        self.assertEqual((frame.id, frame.sequence, image), ("geograph:1894941", "geograph:1894941", PHOTO))
        self.assertEqual(frame.image_url, "https://s0.geograph.org.uk/photos/1894941.jpg")
        self.assertFalse(search.call_args.kwargs["allow_redirects"])
        self.assertFalse(detail.call_args.kwargs["allow_redirects"])
        self.assertEqual(parse_qs(urlsplit(search.call_args.args[0]).query)["location"], ["45.500000,4.500000"])
        caption = poster.post_fields(frame)["caption"]
        self.assertIn(" · 2010\nMark Anderson · ", caption)
        self.assertIn("CC BY-SA 2.0", caption)
        self.assertNotIn("fixture-key", caption)
        self.assertIsNone(street_sources.read_geograph({**item, "lat": 43}, REGION))
        self.assertIsNone(street_sources.read_geograph({**item, "title": "SE4339 : Road map"}, REGION))

    def test_geograph_is_tried_before_commons_only_in_eligible_areas(self):
        region = replace(REGION, origin=None, geograph=True)
        with (
            patch("poster.choose_kartaview_in_area", side_effect=SourceError("fixture")),
            patch("poster.choose_panoramax", side_effect=SourceError("fixture")),
            patch("poster.choose_geograph", return_value=(FRAME, PHOTO)) as geograph,
            patch("poster.choose_commons", return_value=(FRAME, PHOTO)) as commons,
            self.assertLogs("poster", "WARNING"),
        ):
            poster.choose_frame([region], lambda _: False, set(), Random(0), geograph_key="fixture-key")
            geograph.assert_called_once()
            commons.assert_not_called()
            geograph.reset_mock()
            poster.choose_frame([replace(region, geograph=False)], lambda _: False, set(), Random(0),
                                geograph_key="fixture-key")
            geograph.assert_not_called()
            commons.assert_called_once()

    def test_mapillary_uses_bounded_bbox_and_private_authorization(self):
        item = {
            "id": "1234", "sequence": "sequence-id", "creator": {"username": "contributor", "id": "5678"},
            "captured_at": 1603584000000, "is_pano": False, "compass_angle": 45,
            "geometry": {"type": "Point", "coordinates": [4.1, 45.1]},
            "thumb_1024_url": "https://scontent.example.fbcdn.net/example.jpg",
        }
        with (
            patch("street_sources.can_render_panorama", return_value=False),
            patch("street_sources.fetch_json", return_value={"data": [item]}) as request,
            patch("street_sources.download_frame", return_value=PHOTO),
        ):
            frame, image = street_sources.choose_mapillary(REGION, lambda _: False, Random(0), "fixture-token")
        self.assertEqual((frame.id, frame.sequence, image), ("mapillary:1234", "mapillary:sequence-id", PHOTO))
        self.assertEqual(frame.author, "contributor")
        self.assertEqual(request.call_args.kwargs["authorization"], "OAuth fixture-token")
        self.assertNotIn("fixture-token", request.call_args.args[0])
        params = parse_qs(urlsplit(request.call_args.args[0]).query)
        self.assertIn("creator.username", params["fields"][0].split(","))
        self.assertEqual(params["is_pano"], ["false"])
        west, south, east, north = map(float, params["bbox"][0].split(","))
        self.assertLess((east - west) * (north - south), 0.01)
        self.assertIsNone(street_sources.read_mapillary({**item, "is_pano": True}, REGION))
        self.assertIsNone(street_sources.read_mapillary({**item, "creator": {"id": "5678"}}, REGION))

    def test_mapillary_360_uses_the_original_and_labels_the_rendered_crop(self):
        item = {
            "id": "1234", "sequence": "sequence-id", "creator": {"username": "contributor"},
            "captured_at": 1603584000000, "is_pano": True,
            "geometry": {"type": "Point", "coordinates": [4.1, 45.1]},
            "thumb_2048_url": "https://scontent.example.fbcdn.net/panorama.jpg",
            "thumb_original_url": "https://scontent.example.fbcdn.net/original.jpg",
        }
        with (
            patch("street_sources.can_render_panorama", return_value=True),
            patch("street_sources.fetch_json", return_value={"data": [item]}) as request,
            patch("street_sources.download_frame", return_value=PHOTO) as download,
            patch("street_sources.render_panorama", return_value=b"perspective JPEG") as render,
        ):
            frame, image = street_sources.choose_mapillary(REGION, lambda _: False, Random(0), "fixture-token")
        self.assertEqual(image, b"perspective JPEG")
        query = parse_qs(urlsplit(request.call_args.args[0]).query)
        self.assertEqual(query["is_pano"], ["true"])
        self.assertIn("thumb_2048_url", query["fields"][0].split(","))
        self.assertEqual(download.call_args.args[0].image_url, item["thumb_original_url"])
        self.assertEqual(frame.image_url, item["thumb_2048_url"])
        self.assertTrue(frame.panorama)
        self.assertEqual(render.call_args.args[0], PHOTO)
        self.assertIn("CC BY-SA 4.0</a> · Panorama crop", poster.post_fields(frame)["caption"])

    def test_mapillary_falls_back_to_flat_after_an_unrenderable_panorama(self):
        item = {
            "id": "1234", "sequence": "sequence-id", "creator": {"username": "contributor"},
            "captured_at": 1603584000000, "geometry": {"type": "Point", "coordinates": [4.1, 45.1]},
            "thumb_1024_url": "https://scontent.example.fbcdn.net/example.jpg",
        }
        responses = [{"data": [{**item, "is_pano": True}]}, {"data": [{**item, "is_pano": False}]}]
        with (
            patch("street_sources.can_render_panorama", return_value=True),
            patch("street_sources.fetch_json", side_effect=responses) as request,
            patch("street_sources.download_frame", return_value=PHOTO),
            patch("street_sources.render_panorama", side_effect=SourceError("invalid projection")),
            self.assertLogs("street_sources", "WARNING"),
        ):
            frame, image = street_sources.choose_mapillary(REGION, lambda _: False, Random(0), "fixture-token")
        self.assertEqual(image, PHOTO)
        self.assertFalse(frame.panorama)
        self.assertNotIn("Panorama crop", poster.post_fields(frame)["caption"])
        self.assertEqual(
            [parse_qs(urlsplit(call.args[0]).query)["is_pano"] for call in request.call_args_list],
            [["true"], ["false"]],
        )

    def test_amsterdam_attribution_links_to_the_original_panorama(self):
        item = {
            "pano_id": "recording_example",
            "surface_type": "L",
            "geometry": {"type": "Point", "coordinates": [4.1, 45.1]},
            "timestamp": "2025-07-03T03:55:14Z",
            "_links": {
                "equirectangular_small": {"href": "https://t1.data.amsterdam.nl/example.jpg"},
                "equirectangular_medium": {"href": "https://t1.data.amsterdam.nl/example-medium.jpg"},
            },
        }
        frame = street_sources.read_amsterdam(item, REGION)
        caption = poster.post_fields(frame)["caption"]
        self.assertIn(
            'City of Amsterdam · <a href="https://t1.data.amsterdam.nl/example.jpg">Amsterdam Open Panorama</a>',
            caption,
        )
        self.assertIn('CC BY 4.0</a> · Panorama crop', caption)
        results = {"_embedded": {"panoramas": [item]}}
        with (
            patch("street_sources.can_render_panorama", return_value=True),
            patch("street_sources.fetch_json", return_value=results),
            patch("street_sources.fetch", return_value=(PHOTO, "application/octet-stream")) as download,
            patch("street_sources.render_panorama", return_value=b"perspective JPEG") as render,
        ):
            panorama, image = street_sources.choose_amsterdam(REGION, lambda _: False, Random(0))
        self.assertEqual((panorama.id, panorama.panorama, image), (frame.id, True, b"perspective JPEG"))
        self.assertEqual(download.call_args.args[0], item["_links"]["equirectangular_medium"]["href"])
        self.assertIn(render.call_args.args[1], street_sources.PANORAMA_YAWS)
        with (
            patch("street_sources.can_render_panorama", return_value=True),
            patch("street_sources.fetch_json", return_value=results),
            patch("street_sources.download_frame", return_value=PHOTO) as download,
            patch("street_sources.render_panorama", side_effect=SourceError("invalid projection")),
            self.assertLogs("street_sources", "WARNING"),
        ):
            self.assertEqual(street_sources.choose_amsterdam(REGION, lambda _: False, Random(0)), (frame, PHOTO))
        self.assertEqual([call.args[0].image_url for call in download.call_args_list],
                         [panorama.panorama_hd_url, frame.viewer, frame.image_url])


class FrameQualityTests(unittest.TestCase):
    def test_quality_checks_reject_blur_and_penalize_dark_foregrounds(self):
        width, height = street_sources.QUALITY_WIDTH, street_sources.QUALITY_HEIGHT
        scene = bytes(90 if (x + y) // 5 % 2 else 180 for y in range(height) for x in range(width))
        blurred = bytes(55 + (x + y) // 2 for y in range(height) for x in range(width))
        blocked = scene[:76 * width] + bytes([35]) * ((height - 76) * width)
        night = bytes(32 if (x + y) // 5 % 2 else 80 for y in range(height) for x in range(width))
        for pixels in (scene, night):
            self.assertFalse(street_sources.assess_frame_quality(pixels).issue)
        self.assertIn("sharp detail", street_sources.assess_frame_quality(blurred).issue)
        dark = street_sources.assess_frame_quality(blocked)
        self.assertFalse(dark.issue)
        self.assertTrue(dark.dark_foreground)
        self.assertLess(dark.score, street_sources.assess_frame_quality(scene).score)

    def test_flat_selection_tries_the_next_photo_after_a_quality_rejection(self):
        second = replace(FRAME, id="another-frame")
        blank = bytes(street_sources.QUALITY_WIDTH * street_sources.QUALITY_HEIGHT)
        with (
            patch("street_sources.download_frame", side_effect=[b"blank", PHOTO]),
            patch("street_sources.quality_sample", side_effect=[blank, None]),
            self.assertLogs("street_sources", "WARNING"),
        ):
            picked = street_sources.first_usable_frame([FRAME, second], lambda frame: frame, lambda _: False, Random(0))
        self.assertEqual(picked, (second, PHOTO))

    def test_flat_selection_prefers_a_clear_foreground_and_keeps_a_usable_backup(self):
        second = replace(FRAME, id="another-frame")
        first_quality = street_sources.FrameQuality(0.65, dark_foreground=True)
        cases = (
            (street_sources.FrameQuality(0.8), (second, PHOTO)),
            (street_sources.FrameQuality(0.6, dark_foreground=True), (FRAME, b"dark foreground")),
            (street_sources.FrameQuality(0.7, dark_foreground=True), (second, PHOTO)),
            (None, (FRAME, b"dark foreground")),
        )
        for quality, expected in cases:
            with (
                self.subTest(quality=quality),
                patch("street_sources.download_frame", side_effect=[b"dark foreground", PHOTO]),
                patch("street_sources.photo_quality", side_effect=[first_quality, quality]),
            ):
                picked = street_sources.first_usable_frame([FRAME, second], lambda frame: frame,
                                                           lambda _: False, Random(0))
                self.assertEqual(picked, expected)

    def test_flat_selection_uses_its_backup_without_retrying_a_rate_limited_source(self):
        second = replace(FRAME, id="another-frame")
        quality = street_sources.FrameQuality(0.65, dark_foreground=True)
        with (
            patch("street_sources.download_frame", side_effect=[PHOTO, SourceRateLimited("rate limit")]) as download,
            patch("street_sources.photo_quality", return_value=quality),
        ):
            self.assertEqual(street_sources.first_usable_frame([FRAME, second], lambda frame: frame,
                                                               lambda _: False, Random(0)), (FRAME, PHOTO))
        self.assertEqual(download.call_count, 2)

    def test_panorama_uses_a_random_near_best_angle_and_discards_poor_angles(self):
        qualities = {
            b"0": street_sources.FrameQuality(0.35),
            b"65": street_sources.FrameQuality(0.89),
            b"-65": street_sources.FrameQuality(0.95),
        }
        with (
            patch("street_sources.render_panorama", side_effect=lambda image, yaw: str(yaw).encode()) as render,
            patch("street_sources.quality_sample", side_effect=lambda crop: crop),
            patch("street_sources.assess_frame_quality", side_effect=qualities.__getitem__),
        ):
            self.assertEqual(street_sources.choose_panorama_view(PHOTO, Random(0)), b"65")
        self.assertEqual({call.args[1] for call in render.call_args_list}, set(street_sources.PANORAMA_YAWS))

    def test_panorama_preserves_checked_angles_when_another_angle_fails(self):
        cases = (
            ([b"checked", b"unchecked", b"blurred"], [street_sources.FrameQuality(0.8), None,
                                                       street_sources.FrameQuality(issue="Blur")]),
            ([b"unchecked", b"checked", b"blurred"], [None, street_sources.FrameQuality(0.8),
                                                     street_sources.FrameQuality(issue="Blur")]),
            ([b"checked", SourceError("rendering failed"), b"blurred"],
             [street_sources.FrameQuality(0.8), street_sources.FrameQuality(issue="Blur")]),
            ([b"checked", b"decode error", b"blurred"],
             [street_sources.FrameQuality(0.8), SourceError("decoder failed"), street_sources.FrameQuality(issue="Blur")]),
        )
        for renders, qualities in cases:
            with (
                self.subTest(renders=renders),
                patch("street_sources.render_panorama", side_effect=renders) as render,
                patch("street_sources.photo_quality", side_effect=qualities),
            ):
                self.assertEqual(street_sources.choose_panorama_view(PHOTO, Random(0)), b"checked")
                self.assertEqual(render.call_count, 3)

    def test_a_blurry_panorama_does_not_download_the_same_frame_again(self):
        frame = replace(FRAME, panorama=True, panorama_hd_url="https://example.com/large-panorama.jpg")
        with (
            patch("street_sources.download_frame", return_value=PHOTO) as download,
            patch("street_sources.render_panorama", return_value=b"crop"),
            patch("street_sources.quality_sample", return_value=b"sample"),
            patch("street_sources.assess_frame_quality", return_value=street_sources.FrameQuality(issue="Blur")),
            self.assertRaisesRegex(street_sources.FrameQualityError, "No panorama angle passed"),
        ):
            street_sources.download_panorama(frame, Random(0))
        download.assert_called_once_with(replace(frame, image_url=frame.panorama_hd_url))


class KartaViewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("street_sources.quality_sample", return_value=None))

    def test_coverage_sectors_span_distinct_areas(self):
        lines = [
            [[-74, 40], [-74, 40]], [[-74, 40], [-74, 40]],
            [[107, -6.2], [107, -6.2]], [[999, 999]], [None],
        ]
        sectors = kartaview.coverage_sectors(lines)
        self.assertEqual(len(sectors), 2)
        self.assertTrue(all(len(tiles) == 1 for tiles in sectors.values()))

    def test_public_processed_frame_contains_attribution_and_source(self):
        point = (106.85, -6.19)
        x, y = kartaview.tile_at(*point, kartaview.SECTOR_ZOOM)
        sector = f"kartaview:{x}:{y}"
        item = {
            "id": "1234", "sequenceId": "456", "sequenceIndex": "2",
            "status": "active", "visibility": "public", "projection": "PLANE",
            "autoImgProcessingStatus": "FINISHED", "autoImgProcessingResult": "BLURRED",
            "lat": "-6.19", "lng": "106.85", "shotDate": "2021-10-12 02:40:00",
            "heading": "127.6",
            "sequence": {"countActivePhotos": "9"}, "user": {"username": "contributor"},
            "imageProcUrl": "https://cdn.kartaview.org/pr:sharp/example",
        }
        frame = kartaview.read_frame(item, point, sector)
        self.assertEqual(frame.id, "kartaview:1234")
        self.assertEqual(frame.sequence, "kartaview:456")
        self.assertEqual(frame.heading, 127.6)
        self.assertEqual(frame.viewer, "https://kartaview.org/details/456/2")
        self.assertIn("© Grab and KartaView Contributors", poster.post_fields(frame)["caption"])
        self.assertIsNone(kartaview.read_frame({**item, "heading": 999}, point, sector).heading)
        for change in (
            {"projection": "SPHERE"}, {"visibility": "private"},
            {"projection": "SPHERE", "fieldOfView": "180"},
            {"autoImgProcessingResult": "FAILED"},
            {"imageProcUrl": "https://example.com/pr:sharp/wrong-host"},
            {"lat": "-5.0"},
        ):
            with self.subTest(change=change):
                self.assertIsNone(kartaview.read_frame({**item, **change}, point, sector))
        sphere = {**item, "id": "1235", "projection": "SPHERE", "fieldOfView": "360"}
        sphere_payload = {"status": {"apiCode": 600}, "result": {"data": [sphere]}}
        flat_payload = {"status": {"apiCode": 600}, "result": {"data": [item]}}
        region = replace(REGION, bbox=(106.84, -6.20, 106.86, -6.18))
        with (
            patch("kartaview.can_render_panorama", return_value=True),
            patch("kartaview.fetch_json", return_value=sphere_payload) as search,
            patch("street_sources.download_frame", return_value=PHOTO) as download,
            patch("street_sources.render_panorama", return_value=b"perspective JPEG"),
        ):
            panorama, image = kartaview.choose_kartaview_in_area(region, lambda _: False, Random(0))
        self.assertEqual((panorama.id, panorama.panorama, image), ("kartaview:1235", True, b"perspective JPEG"))
        self.assertEqual(parse_qs(urlsplit(search.call_args.args[0]).query)["projection"], ["SPHERE"])
        self.assertEqual(download.call_args.args[0].image_url,
                         "https://cdn.kartaview.org/pr:sharp/rs:fit:4096:2048/example")
        with (
            patch("kartaview.can_render_panorama", return_value=True),
            patch("kartaview.fetch_json", side_effect=[sphere_payload, flat_payload]) as search,
            patch("street_sources.download_frame", return_value=PHOTO),
            patch("street_sources.render_panorama", side_effect=SourceError("invalid projection")),
            self.assertLogs("street_sources", "WARNING"),
        ):
            self.assertEqual(kartaview.choose_kartaview_in_area(region, lambda _: False, Random(0)), (frame, PHOTO))
        self.assertEqual(parse_qs(urlsplit(search.call_args.args[0]).query)["projection"], ["PLANE"])

    def test_recent_sector_is_tried_after_other_covered_areas(self):
        regions = {f"kartaview:{index}:1": {(index, 1)} for index in range(6)}
        with (
            patch("kartaview.coverage_sectors", return_value=regions),
            patch("kartaview.coverage_lines", return_value=[]) as coverage,
            self.assertRaises(SourceError),
        ):
            kartaview.choose_kartaview(lambda frame: False, {"kartaview:0:1"}, Random(1))
        self.assertEqual(coverage.call_count, 5)
        self.assertTrue(all(call.args[0] != 0 for call in coverage.call_args_list[1:]))

    def test_api_rate_limit_stops_global_search(self):
        tile_point = [-74, 40]
        lines = [[tile_point, tile_point]]
        with (
            patch("kartaview.coverage_lines", return_value=lines) as coverage,
            patch("kartaview.fetch_json", return_value={"status": {"httpCode": 429}}) as search,
            self.assertRaises(SourceRateLimited),
        ):
            kartaview.choose_kartaview(lambda frame: False, set(), Random(1))
        self.assertEqual(coverage.call_count, 2)
        search.assert_called_once()


if __name__ == "__main__":
    unittest.main()
