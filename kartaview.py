import logging
import math
import re
from datetime import datetime
from urllib.parse import urlencode, urlsplit

from street_sources import (
    Frame, SourceError, SourceRateLimited, camera_heading, distance_meters, download_frame, fetch_json,
    first_usable_frame, inside_region,
)


LOG = logging.getLogger(__name__)
API = "https://api.kartaview.org/2.0"
SOURCE_CREDIT = "© Grab and KartaView Contributors"
SECTOR_ZOOM = 4
DETAIL_ZOOM = 11
MAX_MERCATOR_LAT = 85.05112878


def tile_at(longitude, latitude, zoom):
    size = 2 ** zoom
    x = int((longitude + 180) / 360 * size)
    y = int((1 - math.asinh(math.tan(math.radians(latitude))) / math.pi) / 2 * size)
    return max(0, min(x, size - 1)), max(0, min(y, size - 1))


def coverage_lines(x, y, zoom):
    payload = fetch_json(f"{API}/sequence/tiles/{x}/{y}/{zoom}.geojson")
    lines = payload.get("coordinates")
    if payload.get("type") != "MultiLineString" or not isinstance(lines, list):
        raise SourceError("KartaView did not return coverage lines")
    return lines


def route_point(value):
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        return None
    try:
        longitude, latitude = map(float, value[:2])
    except (TypeError, ValueError):
        return None
    if -180 <= longitude <= 180 and -MAX_MERCATOR_LAT <= latitude <= MAX_MERCATOR_LAT:
        return longitude, latitude
    return None


def coverage_sectors(lines):
    sectors = {}
    for line in lines:
        if not isinstance(line, list) or not line:
            continue
        point = route_point(line[0])
        if point is None:
            continue
        x, y = tile_at(*point, SECTOR_ZOOM)
        sector = f"kartaview:{x}:{y}"
        sectors.setdefault(sector, set()).add(tile_at(*point, DETAIL_ZOOM))
    return sectors


def nearby_photos(longitude, latitude):
    query = urlencode({
        "lat": f"{latitude:.7f}", "lng": f"{longitude:.7f}", "zoomLevel": 15,
        "join": "sequence,user", "itemsPerPage": 15,
    })
    payload = fetch_json(f"{API}/photo/?{query}")
    status = payload.get("status")
    result = payload.get("result")
    if isinstance(status, dict) and (status.get("httpCode") == 429 or status.get("apiCode") == 429):
        raise SourceRateLimited("KartaView photo search rate limit")
    if not isinstance(status, dict) or status.get("apiCode") != 600 or not isinstance(result, dict):
        raise SourceError("KartaView rejected the photo search")
    items = result.get("data")
    if not isinstance(items, list):
        raise SourceError("KartaView did not return a photo list")
    return items


def read_frame(item, point, sector):
    try:
        if (
            item["status"] != "active"
            or item["visibility"] != "public"
            or item["projection"] != "PLANE"
            or item["autoImgProcessingStatus"] != "FINISHED"
            or item["autoImgProcessingResult"] != "BLURRED"
            or int(item["sequence"]["countActivePhotos"]) < 2
        ):
            return None
        photo_id = str(item["id"])
        sequence = str(item["sequenceId"])
        index = str(item["sequenceIndex"])
        if any(not re.fullmatch(r"[0-9]{1,20}", value) for value in (photo_id, sequence, index)):
            return None
        author = item["user"]["username"]
        if not isinstance(author, str) or not 1 <= len(author.strip()) <= 160:
            return None
        coordinates = route_point([item["lng"], item["lat"]])
        if coordinates is None or distance_meters(point, coordinates) > 250:
            return None
        longitude, latitude = coordinates
        x, y = tile_at(longitude, latitude, SECTOR_ZOOM)
        if sector != f"kartaview:{x}:{y}":
            return None
        image_url = item["imageProcUrl"]
        parsed = urlsplit(image_url)
        if parsed.scheme != "https" or parsed.netloc != "cdn.kartaview.org" or not parsed.path.startswith("/pr:"):
            return None
        date = datetime.fromisoformat(item["shotDate"]).date().isoformat()
        return Frame(
            id=f"kartaview:{photo_id}", sequence=f"kartaview:{sequence}",
            region_key=sector, title=f"{latitude:.5f}°, {longitude:.5f}°",
            author=" ".join(author.split()), license_id="CC-BY-SA-4.0", date=date,
            longitude=longitude, latitude=latitude,
            viewer=f"https://kartaview.org/details/{sequence}/{index}",
            image_url=image_url, source_credit=SOURCE_CREDIT,
            heading=camera_heading(item.get("heading")),
        )
    except (KeyError, TypeError, ValueError):
        return None


def choose_kartaview(blocked, recent_regions, rng):
    sectors = coverage_sectors(coverage_lines(0, 0, 0))
    order = list(sectors)
    rng.shuffle(order)
    order.sort(key=lambda sector: sector in recent_regions)
    for sector in order[:4]:
        x, y = rng.choice(sorted(sectors[sector]))
        try:
            lines = coverage_lines(x, y, DETAIL_ZOOM)
        except SourceRateLimited:
            raise
        except SourceError as exc:
            LOG.warning("KartaView tile %s/%s unavailable (%s)", x, y, exc)
            continue
        if not lines:
            continue
        for line in rng.sample(lines, min(2, len(lines))):
            if not isinstance(line, list) or not line:
                continue
            point = route_point(rng.choice(line))
            if point is None:
                continue
            try:
                items = nearby_photos(*point)
            except SourceRateLimited:
                raise
            except SourceError as exc:
                LOG.warning("KartaView search unavailable (%s)", exc)
                break
            rng.shuffle(items)
            for item in items:
                frame = read_frame(item, point, sector)
                if frame is None or blocked(frame):
                    continue
                try:
                    return frame, download_frame(frame)
                except SourceRateLimited:
                    raise
                except SourceError as exc:
                    LOG.warning("%s: frame %s skipped (%s)", sector, frame.id, exc)
                    break
    raise SourceError("No unused, openly licensed KartaView frame found")


def choose_kartaview_in_area(region, blocked, rng):
    west, south, east, north = region.bbox
    point = ((west + east) / 2, (south + north) / 2)
    x, y = tile_at(*point, SECTOR_ZOOM)
    sector = f"kartaview:{x}:{y}"

    def in_area(item):
        frame = read_frame(item, point, sector)
        if frame and inside_region(region, frame.longitude, frame.latitude):
            return frame
        return None

    return first_usable_frame(nearby_photos(*point), in_area, blocked, rng)
