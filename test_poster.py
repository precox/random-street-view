import io
import json
import sqlite3
import unittest
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from random import Random
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import kartaview
import poster
import street_sources
from street_sources import Frame, Region, SourceError, SourceRateLimited


REGION = Region("sample", "Тест <город>", "https://panoramax.example", (4, 45, 5, 46))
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

    def tick(self):
        poster.publish_due(self.db, CHANNEL, "fixture", [REGION], "", clock=lambda: self.now)

    def slot(self):
        return self.db.execute("SELECT due_at, status, message_id FROM slots WHERE day = ?", (self.day,)).fetchone()

    def due(self):
        self.db.execute("INSERT INTO slots (channel, day, due_at) VALUES (?, ?, ?)",
                        (CHANNEL, self.day, int(self.now.timestamp())))
        self.db.commit()

    def test_schedule_is_preserved_and_delivered_once(self):
        with patch("poster.random.randrange", return_value=750) as draw:
            self.tick()
            self.tick()
            draw.assert_called_once_with(720, 1440)
        due_at, status, _ = self.slot()
        self.assertEqual(status, "planned")
        self.send.assert_not_called()
        self.now = datetime.fromtimestamp(due_at, poster.MOSCOW)
        self.tick()
        self.tick()
        self.assertEqual(self.slot(), (due_at, "sent", 42))
        self.send.assert_called_once()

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
            self.db.execute("UPDATE slots SET status = 'sending'")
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

        def verify_history(regions, blocked, recent_regions):
            self.assertTrue(blocked(FRAME))
            self.assertEqual(recent_regions, {REGION.key})
            raise SourceError("fixture exhausted")

        self.select.side_effect = verify_history
        with self.assertLogs("poster", "WARNING"):
            self.tick()
        self.send.assert_not_called()


class IntegrationTests(unittest.TestCase):
    def test_only_licensed_flat_frames_with_neighbor_are_eligible(self):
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
        self.assertIsNone(street_sources.read_frame({**item, "links": []}, REGION))
        self.assertIsNone(street_sources.read_frame({**item, "assets_templates": {"tiles": {}}}, REGION))
        item["properties"]["license"] = "proprietary"
        self.assertIsNone(street_sources.read_frame(item, REGION))

    def test_google_metadata_adds_panorama_without_exposing_key(self):
        with patch("street_sources.fetch_json", return_value={"status": "OK", "pano_id": "known-pano"}) as metadata:
            url = street_sources.google_street_view(FRAME, "fixture-key")
        self.assertIn("maps.googleapis.com/maps/api/streetview/metadata?", metadata.call_args.args[0])
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["pano"], ["known-pano"])
        self.assertNotIn("key", params)
        with patch("street_sources.fetch_json", return_value={"status": "ZERO_RESULTS"}):
            self.assertIsNone(street_sources.google_street_view(FRAME, "fixture-key"))

    def test_sendphoto_encodes_photo_and_clickable_source(self):
        class Response(io.BytesIO):
            code = 200

        with patch("poster.urlopen", return_value=Response(b'{"ok":true,"result":{"message_id":9}}')) as send:
            fields = poster.post_fields(FRAME, "")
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
        self.assertIn("A &amp; B", parts["caption"].decode())
        self.assertEqual(json.loads(parts["reply_markup"])["inline_keyboard"][0][0]["url"], FRAME.viewer)

    def test_panoramax_is_used_when_kartaview_is_unavailable(self):
        with (
            patch("poster.choose_kartaview", side_effect=SourceError("network down")) as global_source,
            patch("poster.choose_panoramax", return_value=(FRAME, PHOTO)) as local_source,
            self.assertLogs("poster", "WARNING"),
        ):
            result = poster.choose_frame([REGION], lambda frame: False, set(), Random(1))
        global_source.assert_called_once()
        local_source.assert_called_once()
        self.assertEqual(result, (FRAME, PHOTO))


class KartaViewTests(unittest.TestCase):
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
            "sequence": {"countActivePhotos": "9"}, "user": {"username": "contributor"},
            "imageProcUrl": "https://cdn.kartaview.org/pr:sharp/example",
        }
        frame = kartaview.read_frame(item, point, sector)
        self.assertEqual(frame.id, "kartaview:1234")
        self.assertEqual(frame.sequence, "kartaview:456")
        self.assertEqual(frame.viewer, "https://kartaview.org/details/456/2")
        self.assertIn("© Grab and KartaView Contributors", poster.post_fields(frame, "")["caption"])
        for change in (
            {"projection": "SPHERE"}, {"visibility": "private"},
            {"autoImgProcessingResult": "FAILED"},
            {"imageProcUrl": "https://example.com/pr:sharp/wrong-host"},
            {"lat": "-5.0"},
        ):
            with self.subTest(change=change):
                self.assertIsNone(kartaview.read_frame({**item, **change}, point, sector))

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
