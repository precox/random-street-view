import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID


LOG = logging.getLogger(__name__)
USER_AGENT = "RandomStreetView/1.0 (+https://github.com/precox/random-street-view)"
LICENSES = {
    "CC-BY-SA-4.0": ("CC BY-SA 4.0", "https://creativecommons.org/licenses/by-sa/4.0/"),
}
GOOGLE_MAPS_PANO = "https://www.google.com/maps/@?"
GOOGLE_METADATA = "https://maps.googleapis.com/maps/api/streetview/metadata?"
IMAGE_LIMIT = 9_500_000
PHOTON_REVERSE = "https://photon.komoot.io/reverse"
OSM_CREDIT = "https://www.openstreetmap.org/copyright"


class SourceError(Exception):
    pass


class SourceRateLimited(SourceError):
    pass


@dataclass(frozen=True)
class Region:
    key: str
    title: str
    origin: str
    bbox: tuple[float, float, float, float]


@dataclass(frozen=True)
class Frame:
    id: str
    sequence: str
    region_key: str
    title: str
    author: str
    license_id: str
    date: str
    longitude: float
    latitude: float
    viewer: str
    image_url: str
    source_credit: str = "Panoramax"
    heading: float | None = None

    @property
    def coordinates(self):
        return f"{self.latitude:.7f},{self.longitude:.7f}"

    @property
    def map_url(self):
        return (
            f"https://www.openstreetmap.org/?mlat={self.latitude:.7f}&mlon={self.longitude:.7f}"
            f"#map=17/{self.latitude:.7f}/{self.longitude:.7f}"
        )


@dataclass(frozen=True)
class Place:
    title: str
    context: str = ""


def fetch(url, *, limit):
    try:
        with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=8) as response:
            data = response.read(limit + 1)
            content_type = response.headers.get_content_type()
    except HTTPError as exc:
        status = exc.code
        exc.close()
        if status == 429:
            raise SourceRateLimited("HTTP 429: source rate limit") from None
        raise SourceError(f"HTTP {status}") from None
    except (OSError, HTTPException) as exc:
        # A Google request URL can contain a key. Keep it out of logs.
        raise SourceError(f"HTTP request failed ({type(exc).__name__})") from None
    if len(data) > limit:
        raise SourceError("HTTP response exceeded size limit")
    return data, content_type


def fetch_json(url):
    data, _ = fetch(url, limit=8_000_000)
    try:
        parsed = json.loads(data)
    except (UnicodeError, ValueError):
        raise SourceError("Invalid JSON response") from None
    if not isinstance(parsed, dict):
        raise SourceError("Expected a JSON object")
    return parsed


def load_regions(path: Path):
    regions = []
    for row in json.loads(path.read_text(encoding="utf-8")):
        west, south, east, north = map(float, row["bbox"])
        if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
            raise ValueError(f"Invalid bounding box for {row['key']}")
        regions.append(Region(row["key"], row["title"], row["origin"], (west, south, east, north)))
    if not regions or len({region.key for region in regions}) != len(regions):
        raise ValueError("Provide at least one region and use unique region keys")
    return regions


def point(geometry):
    if geometry["type"] != "Point":
        raise ValueError("Expected point geometry")
    longitude, latitude = map(float, geometry["coordinates"][:2])
    if not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
        raise ValueError("Invalid coordinates")
    return longitude, latitude


def distance_meters(left, right):
    lon1, lat1 = map(math.radians, left)
    lon2, lat2 = map(math.radians, right)
    a = math.sin((lat2 - lat1) / 2) ** 2 + (
        math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 12_742_000 * math.asin(min(1, math.sqrt(a)))


def camera_heading(value):
    if isinstance(value, bool):
        return None
    try:
        degrees = float(value)
    except (TypeError, ValueError):
        return None
    if 0 <= degrees <= 360:
        return degrees % 360
    return None


def place_name(value):
    if isinstance(value, str):
        name = " ".join(value.split())
        if 0 < len(name) <= 64 and name.isprintable():
            return name
    return ""


def named_street(feature, properties, frame):
    if properties.get("type") != "street" or properties.get("osm_key") != "highway":
        return ""
    try:
        street_point = point(feature["geometry"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return ""
    if distance_meters((frame.longitude, frame.latitude), street_point) <= 100:
        return place_name(properties.get("name"))
    return ""


def reverse_place(frame, endpoint):
    params = urlencode({
        "lat": f"{frame.latitude:.7f}", "lon": f"{frame.longitude:.7f}",
        "lang": "en", "limit": 1, "radius": 1,
        "layer": ["street", "locality", "district", "city", "county", "state", "country"],
    }, doseq=True)
    try:
        features = fetch_json(f"{endpoint}?{params}").get("features")
    except (SourceError, ValueError):
        LOG.warning("Reverse geocoding unavailable")
        return None
    if not isinstance(features, list) or not features or not isinstance(features[0], dict):
        return None
    feature = features[0]
    properties = feature.get("properties")
    if not isinstance(properties, dict):
        return None
    place_type = properties.get("type")
    name = place_name(properties.get("name"))
    city = place_name(properties.get("city"))
    district = place_name(properties.get("district"))
    if place_type in ("locality", "district", "city"):
        city = city or name
    state = place_name(properties.get("state")) or (name if place_type == "state" else "")
    country = place_name(properties.get("country")) or (name if place_type == "country" else "")
    parts = {}
    for part in (city or district, state, country):
        if part:
            parts.setdefault(part.casefold(), part)
    if not parts:
        return None
    street = named_street(feature, properties, frame)
    if street:
        context = f"Taken near {street}."
    elif district and district.casefold() not in parts:
        context = f"Taken in {district}."
    else:
        context = ""
    return Place(", ".join(parts.values()), context)


def read_frame(item, region):
    try:
        properties = item["properties"]
        license_id = properties["license"]
        if license_id not in LICENSES:
            return None
        picture_id = str(UUID(item["id"]))
        sequence = str(UUID(item["collection"]))
        asset = item["assets"]["sd"]
        if asset["type"] != "image/jpeg":
            return None
        orientation = properties.get("pers:interior_orientation") or {}
        if float(orientation.get("field_of_view") or 0) >= 180 or item.get("assets_templates"):
            return None
        longitude, latitude = point(item["geometry"])
        west, south, east, north = region.bbox
        if not (west <= longitude <= east and south <= latitude <= north):
            return None
        neighbors = (
            point(link["geometry"])
            for link in item["links"]
            if link["rel"] in {"prev", "next"} and link.get("geometry")
        )
        if not any(3 <= distance_meters((longitude, latitude), neighbor) <= 150 for neighbor in neighbors):
            return None
        author = properties["geovisio:producer"]
        if author == "mapcomplete":
            author = (properties.get("exif") or {}).get("Exif.Image.Artist")
        if not isinstance(author, str) or not 1 <= len(author.strip()) <= 160:
            return None
        recorded = datetime.fromisoformat(properties.get("datetimetz") or properties["datetime"])
        query = urlencode({"pic": picture_id, "seq": sequence, "focus": "pic"})
        return Frame(
            id=picture_id, sequence=sequence, region_key=region.key, title=region.title,
            author=" ".join(author.split()), license_id=license_id, date=recorded.date().isoformat(),
            longitude=longitude, latitude=latitude, viewer=f"{region.origin}/?{query}",
            image_url=f"{region.origin}/api/pictures/{picture_id}/sd.jpg",
            heading=camera_heading(properties.get("view:azimuth")),
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def find_frames(region, rng):
    west, south, east, north = region.bbox
    mid_lon = (west + east) / 2
    mid_lat = (south + north) / 2
    left, right = rng.choice([(west, mid_lon), (mid_lon, east)])
    bottom, top = rng.choice([(south, mid_lat), (mid_lat, north)])
    seen = set()
    for bbox in ((left, bottom, right, top), region.bbox):
        query = urlencode({"bbox": ",".join(map(str, bbox)), "limit": 35})
        items = fetch_json(f"{region.origin}/api/search?{query}").get("features")
        if not isinstance(items, list):
            raise SourceError("Panoramax did not return a feature collection")
        rng.shuffle(items)
        for item in items:
            frame = read_frame(item, region)
            if frame and frame.id not in seen:
                seen.add(frame.id)
                yield frame


def download_frame(frame):
    image, content_type = fetch(frame.image_url, limit=IMAGE_LIMIT)
    if content_type != "image/jpeg" or not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
        raise SourceError("Asset is not a complete JPEG")
    return image


def choose_panoramax(regions, blocked, recent_regions, rng):
    order = list(regions)
    rng.shuffle(order)
    order.sort(key=lambda region: region.key in recent_regions)
    for region in order:
        downloads = 0
        try:
            for frame in find_frames(region, rng):
                if blocked(frame):
                    continue
                downloads += 1
                try:
                    image = download_frame(frame)
                except SourceError as exc:
                    LOG.warning("%s: frame %s skipped (%s)", region.key, frame.id, exc)
                    if downloads >= 3:
                        break
                    continue
                return frame, image
        except SourceError as exc:
            LOG.warning("%s: search unavailable (%s)", region.key, exc)
    raise SourceError("No unused, openly licensed street frame found")


def google_street_view(frame, api_key):
    params = {"api": 1, "map_action": "pano", "viewpoint": frame.coordinates}
    if api_key:
        try:
            metadata = fetch_json(GOOGLE_METADATA + urlencode({"location": frame.coordinates, "key": api_key}))
        except SourceError:
            LOG.warning("Google Street View metadata is unavailable")
            return None
        pano = metadata.get("pano_id")
        status = metadata.get("status")
        if status != "OK" or not isinstance(pano, str) or not pano:
            if status not in {"ZERO_RESULTS", "NOT_FOUND"}:
                LOG.warning("Google Street View metadata did not confirm a panorama")
            return None
        params["pano"] = pano
    return GOOGLE_MAPS_PANO + urlencode(params)
