import argparse
import fcntl
import json
import logging
import os
import random
import re
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from html import escape
from http.client import HTTPException
from math import ceil
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4
from zoneinfo import ZoneInfo

from kartaview import choose_kartaview, choose_kartaview_in_area
from street_sources import (
    LICENSES, LOC_ARCHIVE, OSM_CREDIT, PHOTON_REVERSE, Place, SourceError, SourceRateLimited,
    choose_amsterdam, choose_commons, choose_geograph, choose_loc_archive, choose_mapillary, choose_panoramax,
    commons_geograph_ids, google_street_view, load_regions, reverse_place,
)


LOG = logging.getLogger(__name__)
PHOTO_SOURCES = ("kartaview", "panoramax", "mapillary", "commons", "amsterdam", "geograph", LOC_ARCHIVE)
MOSCOW = ZoneInfo("Europe/Moscow")
ROOT = Path(__file__).resolve().parent
PUBLICATION_WINDOWS = (
    (12 * 60, 12 * 60 + 45),
    (13 * 60 + 15, 14 * 60),
    (18 * 60, 19 * 60 + 15),
    (19 * 60 + 45, 21 * 60),
)
LAUNCH_REQUEST = Path("/run/random-street-view.launch")
SCHEMA = """
CREATE TABLE IF NOT EXISTS slots (
    channel TEXT NOT NULL,
    day TEXT NOT NULL,
    due_at INTEGER NOT NULL,
    retry_at INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'planned',
    frame_id TEXT,
    sequence TEXT,
    region TEXT,
    message_id INTEGER,
    PRIMARY KEY (channel, day)
);
CREATE INDEX IF NOT EXISTS slots_frame ON slots (channel, frame_id);
CREATE TABLE IF NOT EXISTS publication_slots (
    channel TEXT NOT NULL,
    day TEXT NOT NULL,
    slot INTEGER NOT NULL,
    due_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    retry_at INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'planned',
    frame_id TEXT,
    sequence TEXT,
    region TEXT,
    message_id INTEGER,
    PRIMARY KEY (channel, day, slot)
);
CREATE UNIQUE INDEX IF NOT EXISTS publication_launch ON publication_slots (channel) WHERE slot = 0;
CREATE INDEX IF NOT EXISTS publication_frames ON publication_slots (channel, frame_id);
CREATE TABLE IF NOT EXISTS telegram_cooldowns (
    channel TEXT PRIMARY KEY,
    retry_at INTEGER NOT NULL
);
CREATE VIEW IF NOT EXISTS publication_history AS
    SELECT channel, day, due_at, status, frame_id, sequence, region FROM slots
    UNION ALL
    SELECT channel, day, due_at, status, frame_id, sequence, region FROM publication_slots;
CREATE TABLE IF NOT EXISTS commons_photo_aliases (
    frame_id TEXT PRIMARY KEY,
    geograph_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS place_cache (
    endpoint TEXT NOT NULL,
    coordinates TEXT NOT NULL,
    title TEXT NOT NULL,
    context TEXT NOT NULL,
    PRIMARY KEY (endpoint, coordinates)
);
CREATE TABLE IF NOT EXISTS place_lookup_slots (
    day TEXT NOT NULL,
    slot INTEGER NOT NULL,
    PRIMARY KEY (day, slot)
);
"""


class TelegramError(Exception):
    def __init__(self, status=None, retry_after=0):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"Telegram HTTP {status}" if status else "Telegram delivery result unknown")


def telegram(token, method, fields, photo=None):
    url = f"https://api.telegram.org/bot{token}/{method}"
    if photo is None:
        body = json.dumps(fields).encode()
        content_type = "application/json"
    else:
        boundary = uuid4().hex
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
            for key, value in fields.items()
        ]
        parts.extend([
            f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="street.jpg"\r\n'
            "Content-Type: image/jpeg\r\n\r\n".encode(),
            photo,
            f"\r\n--{boundary}--\r\n".encode(),
        ])
        body = b"".join(parts)
        content_type = f"multipart/form-data; boundary={boundary}"
    request = Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
    try:
        response = urlopen(request, timeout=25)
    except HTTPError as exc:
        response = exc
    except (OSError, HTTPException):
        raise TelegramError() from None
    with response:
        status = response.code
        try:
            payload = json.loads(response.read(256_000))
        except (OSError, HTTPException, ValueError):
            raise TelegramError(status if 400 <= status < 500 else None) from None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        retry_after = 0
        if status == 429 and isinstance(payload, dict) and isinstance(payload.get("parameters"), dict):
            retry_after = payload["parameters"].get("retry_after", 0)
        raise TelegramError(status if 400 <= status < 500 else None, retry_after)
    return payload.get("result")


def check_telegram(token, channel):
    chat = telegram(token, "getChat", {"chat_id": channel})
    if chat["type"] != "channel":
        raise ValueError("STREET_VIEW_CHAT_ID must refer to a Telegram channel")
    bot = telegram(token, "getMe", {})
    member = telegram(token, "getChatMember", {"chat_id": chat["id"], "user_id": bot["id"]})
    if member.get("status") != "administrator" or member.get("can_post_messages") is not True:
        raise ValueError("Add the bot as a channel administrator with permission to post")
    return {"chat_id": chat["id"], "title": chat["title"], "bot": bot["username"]}


def choose_frame(regions, blocked, recent_regions, rng=None, *, source=None, mapillary_token="", geograph_key="", area=None):
    rng = rng or random.SystemRandom()
    if source == LOC_ARCHIVE:
        if area is not None:
            raise SourceError("The Library of Congress archive does not support a region filter")
        return choose_loc_archive(blocked, rng)
    if source == "kartaview" and area is None:
        return choose_kartaview(blocked, recent_regions, rng)
    if source == "mapillary" and not mapillary_token:
        raise SourceError("Set MAPILLARY_ACCESS_TOKEN to use Mapillary")
    if source == "geograph" and not geograph_key:
        raise SourceError("Set GEOGRAPH_API_KEY to use the Geograph API")
    providers = {
        "kartaview": lambda region: choose_kartaview_in_area(region, blocked, rng),
        "panoramax": lambda region: choose_panoramax([region], blocked, recent_regions, rng),
        "mapillary": lambda region: choose_mapillary(region, blocked, rng, mapillary_token),
        "amsterdam": lambda region: choose_amsterdam(region, blocked, rng),
        "geograph": lambda region: choose_geograph(region, blocked, rng, geograph_key),
        "commons": lambda region: choose_commons(region, blocked, rng),
    }
    areas = [
        region for region in regions
        if (area is None or region.key == area)
        and (source != "amsterdam" or region.key == "amsterdam")
        and (source != "geograph" or region.geograph)
    ]
    rng.shuffle(areas)
    areas.sort(key=lambda region: region.key in recent_regions)
    rate_limited = set()
    for region in areas if source == "panoramax" else areas[:2]:
        routes = ["kartaview", "panoramax"]
        if mapillary_token:
            routes.append("mapillary")
        if region.key == "amsterdam":
            routes.append("amsterdam")
        rng.shuffle(routes)
        if source:
            choices = [source]
        else:
            choices = routes
            if geograph_key and region.geograph:
                choices.append("geograph")
            choices.append("commons")
        for name in choices:
            if name in rate_limited:
                continue
            try:
                frame, image = providers[name](region)
                return replace(frame, region_key=region.key, yandex_panorama=region.yandex_panorama), image
            except SourceRateLimited as exc:
                rate_limited.add(name)
                LOG.warning("%s in %s: %s", name, region.key, exc)
            except SourceError as exc:
                LOG.warning("%s in %s: %s", name, region.key, exc)
    if not source and area is None:
        fallbacks = []
        if "kartaview" not in rate_limited:
            fallbacks.append(("kartaview", lambda: choose_kartaview(blocked, recent_regions, rng)))
        if LOC_ARCHIVE not in recent_regions:
            fallbacks.append((LOC_ARCHIVE, lambda: choose_loc_archive(blocked, rng)))
        rng.shuffle(fallbacks)
        for name, choose in fallbacks:
            try:
                return choose()
            except SourceError as exc:
                LOG.warning("%s fallback: %s", name, exc)
    raise SourceError("No unused, openly licensed street frame found")


def place_for_publication(db, frame, endpoint, day, slot):
    if not endpoint or frame.coordinates is None:
        return None
    key = (endpoint, frame.coordinates)
    cached = db.execute(
        "SELECT title, context FROM place_cache WHERE endpoint = ? AND coordinates = ?", key,
    ).fetchone()
    if cached is not None:
        return Place(*cached)
    # Commit the slot's request allowance first, so a retry cannot repeat it.
    with db:
        claimed = db.execute(
            "INSERT OR IGNORE INTO place_lookup_slots (day, slot) VALUES (?, ?)", (day, slot),
        ).rowcount
    if not claimed:
        return None
    place = reverse_place(frame, endpoint)
    if place is not None:
        with db:
            db.execute("INSERT OR REPLACE INTO place_cache VALUES (?, ?, ?, ?)", (*key, place.title, place.context))
    return place


def post_fields(frame, place=None, *, google_key=""):
    license_name, license_url = LICENSES[frame.license_id]
    title = frame.title
    if place:
        # Photon labels in the cache can include an intermediate state.
        names = place.title.split(", ")
        title = ", ".join((names[0], names[-1])) if len(names) == 3 else place.title
    escaped_title = escape(title)
    map_url = frame.map_url
    if map_url:
        escaped_title = f'<a href="{escape(map_url, quote=True)}">{escaped_title}</a>'
    location = f"<b>{escaped_title}</b>"
    if frame.date:
        location += f" · {escape(frame.date[:4])}"

    source_text = frame.source_credit
    if frame.work_title and frame.work_title.casefold() not in frame.attribution_text.casefold():
        source_text = f"{frame.work_title} (via {source_text})"
    credits = [
        escape(frame.attribution_text or frame.author),
        f'<a href="{escape(frame.viewer, quote=True)}">{escape(source_text)}</a>',
        f'<a href="{license_url}">{license_name}</a>',
    ]
    if frame.presentation_note:
        credits.append(escape(frame.presentation_note))
    if place:
        credits.append(f'© <a href="{OSM_CREDIT}">OpenStreetMap</a>')
    fields = {"caption": location + "\n" + " · ".join(credits), "parse_mode": "HTML"}
    buttons = []
    google_url = google_street_view(frame, google_key)
    if google_url:
        buttons.append([{"text": "Nearby on Google Street View", "url": google_url}])
    if frame.yandex_panorama and map_url:
        query = urlencode({"ll": f"{frame.longitude:.7f},{frame.latitude:.7f}", "z": 17, "l": "stv"})
        buttons.append([{"text": "Panorama map on Yandex", "url": f"https://yandex.com/maps/?{query}"}])
    if buttons:
        fields["reply_markup"] = json.dumps({"inline_keyboard": buttons})
    return fields


def next_slot(db, channel, now, launch):
    day = now.date().isoformat()
    midnight = int(datetime.combine(now.date(), time.min, tzinfo=MOSCOW).timestamp())
    now_at = int(now.timestamp())
    current_minute = now.hour * 60 + now.minute
    with db:
        interrupted = db.execute(
            "UPDATE publication_slots SET status = 'uncertain' WHERE channel = ? AND status = 'sending'", (channel,),
        ).rowcount
        interrupted += db.execute(
            "UPDATE slots SET status = 'uncertain' WHERE channel = ? AND status = 'sending'", (channel,),
        ).rowcount
        db.execute(
            "UPDATE publication_slots SET status = 'expired' "
            "WHERE channel = ? AND status = 'planned' AND expires_at <= ?", (channel, now_at),
        )
        if not db.execute(
            "SELECT 1 FROM publication_slots WHERE channel = ? AND day = ? AND slot > 0", (channel, day),
        ).fetchone():
            for number, (start, end) in enumerate(PUBLICATION_WINDOWS, start=1):
                expired = current_minute >= end
                minute = start if expired else random.randrange(max(current_minute, start), end)
                due_at = midnight + minute * 60
                db.execute(
                    "INSERT INTO publication_slots (channel, day, slot, due_at, expires_at, status) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (channel, day, number, due_at, midnight + end * 60, "expired" if expired else "planned"),
                )
                if not expired:
                    LOG.info("Scheduled %s slot %s at %s", day, number, datetime.fromtimestamp(due_at, MOSCOW).isoformat())
        if launch and not db.execute(
            "SELECT 1 FROM publication_slots WHERE channel = ? AND slot = 0", (channel,),
        ).fetchone():
            db.execute(
                "INSERT INTO publication_slots (channel, day, slot, due_at, expires_at) VALUES (?, ?, 0, ?, ?)",
                (channel, day, now_at, midnight + 24 * 60 * 60),
            )
            # The launch replaces a regular slot that is currently open.
            for number, (start, end) in enumerate(PUBLICATION_WINDOWS, start=1):
                if start <= current_minute < end:
                    db.execute(
                        "UPDATE publication_slots SET status = 'expired' "
                        "WHERE channel = ? AND day = ? AND slot = ? AND status = 'planned'",
                        (channel, day, number),
                    )
                    break
    if interrupted:
        LOG.error("%s interrupted slot(s) marked uncertain. Check the channel before sending manually.", interrupted)
    return db.execute(
        "SELECT day, slot, expires_at FROM publication_slots "
        "WHERE channel = ? AND day = ? AND status = 'planned' AND due_at <= ? AND retry_at <= ? "
        "AND NOT EXISTS (SELECT 1 FROM telegram_cooldowns "
        "WHERE channel = publication_slots.channel AND retry_at > ?) "
        "ORDER BY slot LIMIT 1", (channel, day, now_at, now_at, now_at),
    ).fetchone()


def geograph_history(db, channel):
    history = (
        "FROM publication_history AS history LEFT JOIN commons_photo_aliases AS aliases USING (frame_id) "
        "WHERE history.channel = ? AND history.status IN ('sent', 'uncertain') "
    )
    pending = [row[0] for row in db.execute(
        "SELECT DISTINCT history.frame_id " + history
        + "AND history.frame_id LIKE 'commons:%' AND aliases.frame_id IS NULL ORDER BY history.frame_id LIMIT 51",
        (channel,),
    )]
    if pending:
        aliases = commons_geograph_ids(pending[:50])
        with db:
            db.executemany("INSERT OR REPLACE INTO commons_photo_aliases VALUES (?, ?)", aliases.items())
        if len(pending) > 50:
            raise SourceError("Checking earlier Commons posts before using the Geograph API")
    return {row[0] for row in db.execute(
        "SELECT DISTINCT aliases.geograph_id " + history + "AND aliases.geograph_id <> ''",
        (channel,),
    )}


def publish_due(
    db, channel, token, regions, clock=None, *,
    photon_url="", launch=False, mapillary_token="", google_key="", geograph_key="",
):
    clock = clock or (lambda: datetime.now(MOSCOW))
    slot = next_slot(db, channel, clock().astimezone(MOSCOW), launch)
    if slot is None:
        return
    day, number, window_end = slot
    slot_key = (channel, day, number)
    active = "status IN ('sent', 'uncertain')"
    recent_regions = {
        row[0] for row in db.execute(
            f"SELECT region FROM publication_history WHERE channel = ? AND {active} ORDER BY due_at DESC LIMIT 2",
            (channel,),
        )
    }
    recent_sequences = {
        row[0] for row in db.execute(
            f"SELECT sequence FROM publication_history WHERE channel = ? AND {active} AND day >= ?",
            (channel, (date.fromisoformat(day) - timedelta(days=7)).isoformat()),
        )
    }

    legacy_geograph_ids = None

    def blocked(frame):
        nonlocal legacy_geograph_ids
        if frame.sequence in recent_sequences:
            return True
        if db.execute(
            f"SELECT 1 FROM publication_history WHERE channel = ? AND frame_id IN (?, ?) AND {active}",
            (channel, frame.id, frame.legacy_commons_id),
        ).fetchone():
            return True
        if not frame.id.startswith("geograph:") or frame.legacy_commons_id:
            return False
        if legacy_geograph_ids is None:
            legacy_geograph_ids = geograph_history(db, channel)
        return frame.id in legacy_geograph_ids

    def postpone(seconds, *, telegram_cooldown=False):
        retry_at = ceil(clock().timestamp()) + seconds
        status = "planned" if retry_at < window_end else "expired"
        with db:
            db.execute(
                "UPDATE publication_slots SET status = ?, retry_at = ? WHERE channel = ? AND day = ? AND slot = ?",
                (status, retry_at, *slot_key),
            )
            if telegram_cooldown:
                db.execute(
                    "INSERT INTO telegram_cooldowns (channel, retry_at) VALUES (?, ?) "
                    "ON CONFLICT(channel) DO UPDATE SET retry_at = MAX(retry_at, excluded.retry_at)",
                    (channel, retry_at),
                )
        return "Retry scheduled." if status == "planned" else "Retry falls outside the publication window."

    try:
        frame, image = choose_frame(
            regions, blocked, recent_regions, mapillary_token=mapillary_token, geograph_key=geograph_key,
        )
    except SourceError as exc:
        LOG.warning("%s: %s. %s", day, exc, postpone(600))
        return
    place = place_for_publication(db, frame, photon_url, day, number)
    fields = post_fields(frame, place, google_key=google_key)
    if clock().timestamp() >= window_end:
        with db:
            db.execute(
                "UPDATE publication_slots SET status = 'expired' WHERE channel = ? AND day = ? AND slot = ?", slot_key,
            )
        LOG.info("Publication window closed during image preparation for %s", day)
        return

    # Persist the send attempt before crossing the Telegram boundary.
    with db:
        db.execute(
            "UPDATE publication_slots SET status = 'sending', frame_id = ?, sequence = ?, region = ? "
            "WHERE channel = ? AND day = ? AND slot = ?",
            (frame.id, frame.sequence, frame.region_key, *slot_key),
        )
    try:
        result = telegram(token, "sendPhoto", {"chat_id": channel, **fields}, photo=image)
        if not isinstance(result, dict) or not isinstance(result.get("message_id"), int):
            raise TelegramError()
    except TelegramError as exc:
        if exc.status == 429:
            delay = exc.retry_after if type(exc.retry_after) is int else 0
            LOG.warning("%s: Telegram rate limit. %s", day, postpone(max(60, delay), telegram_cooldown=True))
            return
        status = "failed" if exc.status else "uncertain"
        with db:
            db.execute(
                "UPDATE publication_slots SET status = ? WHERE channel = ? AND day = ? AND slot = ?",
                (status, *slot_key),
            )
        LOG.error("%s: %s (%s). Check the channel and service logs.", day, status, exc)
        return
    with db:
        db.execute(
            "UPDATE publication_slots SET status = 'sent', message_id = ? WHERE channel = ? AND day = ? AND slot = ?",
            (result["message_id"], *slot_key),
        )
    LOG.info("Published %s (slot %s) as Telegram message %s", frame.id, number, result["message_id"])


def main():
    parser = argparse.ArgumentParser(description="Random Street View")
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("preview", help="Download one sample without sending it")
    preview.add_argument("--region")
    preview.add_argument("--source", choices=PHOTO_SOURCES)
    preview.add_argument("--output", type=Path, default=Path("preview.jpg"))
    commands.add_parser("check-telegram", help="Check the channel and bot permissions without posting")
    commands.add_parser("tick", help="Publish the current daily slot if due")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    token = os.environ.get("STREET_VIEW_BOT_TOKEN", "").strip()
    channel = os.environ.get("STREET_VIEW_CHAT_ID", "").strip()
    google_key = os.environ.get("GOOGLE_STREET_VIEW_API_KEY", "").strip()
    mapillary_token = os.environ.get("MAPILLARY_ACCESS_TOKEN", "").strip()
    geograph_key = os.environ.get("GEOGRAPH_API_KEY", "").strip()
    photon_url = os.environ.get("STREET_VIEW_PHOTON_URL", PHOTON_REVERSE).strip()
    try:
        if args.command == "preview":
            regions = load_regions(ROOT / "regions.json")
            if args.region and not any(region.key == args.region for region in regions):
                parser.error(f"unknown region: {args.region}")
            frame, image = choose_frame(
                regions, lambda frame: False, set(), source=args.source, area=args.region,
                mapillary_token=mapillary_token, geograph_key=geograph_key,
            )
            with args.output.open("xb") as output:
                output.write(image)
            place = reverse_place(frame, photon_url) if photon_url else None
            print(json.dumps(post_fields(frame, place, google_key=google_key), indent=2, ensure_ascii=False))
            return
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not channel:
            parser.error("Set STREET_VIEW_BOT_TOKEN and STREET_VIEW_CHAT_ID")
        if args.command == "check-telegram":
            print(json.dumps(check_telegram(token, channel), ensure_ascii=False))
            return
        if not re.fullmatch(r"-100[0-9]+", channel):
            parser.error("Use the numeric channel ID from check-telegram for tick")
        regions = load_regions(ROOT / "regions.json")
        state = Path(os.environ.get("STREET_VIEW_STATE_DIR", ROOT / "state"))
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (state / "poster.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            with closing(sqlite3.connect(state / "poster.sqlite3")) as db:
                db.executescript(SCHEMA)
                publish_due(
                    db, channel, token, regions, photon_url=photon_url,
                    launch=LAUNCH_REQUEST.exists(), mapillary_token=mapillary_token, google_key=google_key,
                    geograph_key=geograph_key,
                )
    except (OSError, ValueError, SourceError, TelegramError, sqlite3.Error) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
