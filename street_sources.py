import json
import logging
import math
import re
import subprocess
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html import unescape
from http.client import HTTPException
from pathlib import Path
from shutil import which
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from uuid import UUID
from xml.etree import ElementTree


LOG = logging.getLogger(__name__)
USER_AGENT = "RandomStreetView/1.0 (+https://github.com/precox/random-street-view)"
LICENSES = {
    f"CC-{name}-{version}": (f"CC {name} {version}", f"https://creativecommons.org/licenses/{name.lower()}/{version}/")
    for name in ("BY", "BY-SA") for version in ("2.0", "2.5", "3.0", "4.0")
}
LICENSES["CC0-1.0"] = ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/")
ETALAB_LICENSE = "etalab-2.0"
LOC_RIGHTS = "loc-margolies"
LICENSES[ETALAB_LICENSE] = ("Open Licence 2.0", "https://www.data.gouv.fr/pages/legal/licences/etalab-2-0")
LICENSES[LOC_RIGHTS] = ("No known restrictions", "https://www.loc.gov/rr/print/res/723_marg.html")
COMMONS = "https://commons.wikimedia.org"
MAPILLARY_API = "https://graph.mapillary.com"
AMSTERDAM_API = "https://api.data.amsterdam.nl/panorama"
AMSTERDAM_PANORAMA_HOSTS = {f"t{number}.data.amsterdam.nl" for number in range(1, 5)}
COMMONS_IMAGE_HOSTS = {"upload.wikimedia.org", "thumb.wikimedia.org"}
PANORAMAX_FEDERATION = "https://api.panoramax.xyz"
PANORAMAX_IGN = "https://panoramax.ign.fr"
GEOGRAPH_API = "https://api.geograph.org.uk"
GEOGRAPH = "https://www.geograph.org.uk"
GEOGRAPH_CREDIT = "Geograph Britain and Ireland"
GEOGRAPH_MIRROR_TITLE = re.compile(r"(.+) - geograph\.org\.uk - ([0-9]{1,12})")
LOC_ARCHIVE = "library-of-congress"
# Item IDs, years and localities are from the LC Labs Free to Use and Reuse export.
# All entries are by John Margolies and have the Roadside America rights notice.
LOC_STREET_PHOTOS = (
    ("2017703180", "1976", "Solvang, California"),
    ("2017707191", "2003", "Tacoma, Washington"),
    ("2017702799", "2003", "Stillwater, Minnesota"),
    ("2017712189", "1978", "Wildwood, New Jersey"),
    ("2017702797", "1991", "Raton, New Mexico"),
    ("2017702877", "2003", "Winslow, Arizona"),
    ("2017703104", "1986", "Galveston, Texas"),
    ("2017703761", "1976", "Walton, New York"),
    ("2017708008", "1987", "Great Falls, Montana"),
    ("2017702576", "1979", "Shreveport, Louisiana"),
    ("2017703991", "1977", "Kenosha, Wisconsin"),
    ("2017702210", "1980", "Aspen Park, Colorado"),
    ("2017703606", "1995", "Watertown, New York"),
    ("2017703410", "2004", "Post Falls, Idaho"),
    ("2017702306", "2004", "Cottonwood, Idaho"),
    ("2017710605", "1979", "Oklahoma City, Oklahoma"),
    ("2017709668", "1980", "Billings, Montana"),
    ("2017709344", "1986", "Detroit, Michigan"),
    ("2017703865", "1987", "Chinook, Montana"),
    ("2017703861", "1984", "Minneapolis, Minnesota"),
)
STREET_TITLE = re.compile(
    r"\b(streets?|roads?|lanes?|avenues?|high\s*street|street\s+view|boulevard|"
    r"calle|avenida|rua|rue|strasse|straße|streetview)\b", re.IGNORECASE,
)
NON_STREET_TITLE = re.compile(
    r"\b(aerial|satellite|portrait|maps?|plans?|diagram|signs?|interior|protest|"
    r"accident|selfie|logo|license plate|tombstone)\b", re.IGNORECASE,
)
IMAGE_LIMIT = 9_500_000
PANORAMA_MAX_WIDTH = 8_192
PANORAMA_YAWS = (-65, 0, 65)
QUALITY_WIDTH = 160
QUALITY_HEIGHT = 100
PANORAMA_SCORE_MARGIN = 0.08
FOREGROUND_SCORE_PENALTY = 0.25
GOOGLE_MAPS_PANO = "https://www.google.com/maps/@?"
GOOGLE_METADATA = "https://maps.googleapis.com/maps/api/streetview/metadata?"
PHOTON_REVERSE = "https://photon.komoot.io/reverse"
OSM_CREDIT = "https://www.openstreetmap.org/copyright"


class SourceError(Exception):
    pass


class SourceRateLimited(SourceError):
    pass


class FrameQualityError(SourceError):
    pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


NO_REDIRECT_OPENER = build_opener(NoRedirects)


@dataclass(frozen=True)
class Region:
    key: str
    title: str
    origin: str | None
    bbox: tuple[float, float, float, float]
    yandex_panorama: bool = False
    geograph: bool = False


@dataclass(frozen=True)
class Frame:
    id: str
    sequence: str
    region_key: str
    title: str
    author: str
    license_id: str
    date: str
    longitude: float | None
    latitude: float | None
    viewer: str
    image_url: str
    source_credit: str = "Panoramax"
    heading: float | None = None
    work_title: str = ""
    attribution_text: str = ""
    presentation_note: str = ""
    yandex_panorama: bool = False
    legacy_commons_id: str = ""
    panorama: bool = False
    panorama_hd_url: str = ""

    @property
    def coordinates(self):
        if self.latitude is None or self.longitude is None:
            return None
        return f"{self.latitude:.7f},{self.longitude:.7f}"

    @property
    def map_url(self):
        if self.latitude is None or self.longitude is None:
            return None
        return (
            f"https://www.openstreetmap.org/?mlat={self.latitude:.7f}&mlon={self.longitude:.7f}"
            f"#map=17/{self.latitude:.7f}/{self.longitude:.7f}"
        )


@dataclass(frozen=True)
class Place:
    title: str
    context: str = ""


@dataclass(frozen=True)
class FrameQuality:
    score: float = 0.0
    issue: str = ""
    dark_foreground: bool = False


def fetch(url, *, limit, authorization=None, accept=None, allow_redirects=True):
    try:
        request = Request(url, headers={"User-Agent": USER_AGENT})
        if accept:
            request.add_header("Accept", accept)
        if authorization:
            request.add_unredirected_header("Authorization", authorization)
        opener = urlopen if allow_redirects else NO_REDIRECT_OPENER.open
        with opener(request, timeout=8) as response:
            data = response.read(limit + 1)
            content_type = response.headers.get_content_type()
    except HTTPError as exc:
        status = exc.code
        exc.close()
        if status == 429:
            raise SourceRateLimited("HTTP 429: source rate limit") from None
        raise SourceError(f"HTTP {status}") from None
    except (OSError, HTTPException) as exc:
        # Keep request URLs out of logs.
        raise SourceError(f"HTTP request failed ({type(exc).__name__})") from None
    if len(data) > limit:
        raise SourceError("HTTP response exceeded size limit")
    return data, content_type


def fetch_json(url, *, authorization=None, accept=None, allow_redirects=True):
    data, _ = fetch(url, limit=8_000_000, authorization=authorization, accept=accept, allow_redirects=allow_redirects)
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
        regions.append(Region(
            row["key"], row["title"], row.get("origin"), (west, south, east, north),
            yandex_panorama=row.get("yandex_panorama") is True,
            geograph=row.get("geograph") is True,
        ))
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


def inside_region(region, longitude, latitude):
    west, south, east, north = region.bbox
    return west <= longitude <= east and south <= latitude <= north


def https_host(url):
    if not isinstance(url, str):
        return ""
    parsed = urlsplit(url)
    if parsed.scheme == "https" and parsed.netloc == parsed.hostname:
        return parsed.hostname or ""
    return ""


def plain_metadata(value):
    if not isinstance(value, str):
        return ""
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", value)).split())


def first_usable_frame(items, read, blocked, rng, *, prepare=None, prefer_panorama=False):
    if not isinstance(items, list):
        raise SourceError("Photo search did not return a list")
    rng.shuffle(items)
    frames = (frame for item in items if (frame := read(item)) is not None)
    if prefer_panorama:
        can_render = can_render_panorama()
        frames = sorted((frame for frame in frames if can_render or not frame.panorama),
                        key=lambda frame: not frame.panorama)
    return download_candidate_frames(frames, blocked, rng, prepare=prepare)


def download_candidate_frames(frames, blocked, rng, *, prepare=None, flat_limit=2):
    remaining = {False: flat_limit, True: 2}
    fallback = None
    for frame in frames:
        if not remaining[frame.panorama] or blocked(frame):
            continue
        remaining[frame.panorama] -= 1
        try:
            if prepare:
                frame = prepare(frame)
            if frame.panorama:
                return frame, download_panorama(frame, rng)
            image = download_frame(frame)
            quality = photo_quality(image)
            if quality is not None and quality.issue:
                raise FrameQualityError(quality.issue)
        except SourceRateLimited:
            if fallback is None:
                raise
            break
        except SourceError as exc:
            LOG.warning("Frame %s skipped (%s)", frame.id, exc)
        else:
            if quality is None:
                if fallback is None:
                    return frame, image
            elif not quality.dark_foreground:
                return frame, image
            elif fallback is None or quality.score > fallback[2]:
                fallback = (frame, image, quality.score)
        if not remaining[False]:
            break
    if fallback is not None:
        frame, image, _ = fallback
        return frame, image
    raise SourceError("No unused, eligible photo in this area")


def choose_loc_archive(blocked, rng):
    frames = [
        Frame(
            id=f"loc:{item_id}", sequence=f"loc:{item_id}", region_key=LOC_ARCHIVE,
            title=f"{locality}, USA", author="John Margolies", license_id=LOC_RIGHTS, date=year,
            longitude=None, latitude=None, viewer=f"https://www.loc.gov/item/{item_id}/",
            image_url=f"https://data.labs.loc.gov/free-to-use/data/{item_id}_1.jpg",
            source_credit="Library of Congress",
        )
        for item_id, year, locality in LOC_STREET_PHOTOS
    ]
    return first_usable_frame(frames, lambda frame: frame, blocked, rng)


def read_mapillary(item, region, *, panorama=False):
    try:
        photo_id = item["id"]
        sequence = item["sequence"]
        author = plain_metadata(item["creator"]["username"])
        if not (isinstance(photo_id, str) and photo_id.isascii() and photo_id.isdecimal()
                and isinstance(sequence, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sequence)
                and 0 < len(author) <= 160 and item["is_pano"] is panorama):
            return None
        longitude, latitude = point(item["geometry"])
        if not inside_region(region, longitude, latitude):
            return None
        fields = ("thumb_original_url", "thumb_2048_url", "thumb_1024_url") if panorama else ("thumb_1024_url",)
        urls = []
        for field in fields:
            url = item.get(field)
            host = https_host(url)
            if (host.endswith(".fbcdn.net") or host == "images.mapillary.com") and url not in urls:
                urls.append(url)
        if not urls:
            return None
        captured_at = item["captured_at"]
        if type(captured_at) is not int or captured_at <= 0:
            return None
        capture_date = datetime.fromtimestamp(captured_at / 1000, tz=timezone.utc).date().isoformat()
    except (AttributeError, KeyError, OSError, TypeError, ValueError, OverflowError):
        return None
    image_url, panorama_hd_url = (urls[1], urls[0]) if len(urls) > 1 else (urls[0], "")
    return Frame(
        id=f"mapillary:{photo_id}", sequence=f"mapillary:{sequence}", region_key=region.key, title=region.title,
        author=author, license_id="CC-BY-SA-4.0", date=capture_date, longitude=longitude, latitude=latitude,
        viewer=f"https://www.mapillary.com/app/?pKey={photo_id}&focus=photo",
        image_url=image_url, source_credit="Mapillary", heading=camera_heading(item.get("compass_angle")),
        presentation_note="Panorama crop" if panorama else "", panorama=panorama, panorama_hd_url=panorama_hd_url,
    )


def choose_mapillary(region, blocked, rng, token):
    west, south, east, north = region.bbox
    half_width = min((east - west) / 2, 0.04)
    half_height = min((north - south) / 2, 0.04)
    longitude = rng.uniform(west + half_width, east - half_width)
    latitude = rng.uniform(south + half_height, north - half_height)
    bbox = (longitude - half_width, latitude - half_height, longitude + half_width, latitude + half_height)
    fields = "id,sequence,creator.username,is_pano,geometry,thumb_1024_url,captured_at,compass_angle"
    formats = (True, False) if can_render_panorama() else (False,)
    for panorama in formats:
        query = urlencode({
            "bbox": ",".join(f"{coordinate:.6f}" for coordinate in bbox), "limit": 35,
            "fields": fields + ",thumb_2048_url,thumb_original_url" if panorama else fields,
            "is_pano": "true" if panorama else "false",
        })
        try:
            payload = fetch_json(f"{MAPILLARY_API}/images?{query}", authorization=f"OAuth {token}")
            return first_usable_frame(
                payload.get("data"), lambda item: read_mapillary(item, region, panorama=panorama), blocked, rng,
            )
        except SourceRateLimited:
            raise
        except SourceError as exc:
            if not panorama:
                raise
            LOG.debug("Mapillary 360 in %s: %s", region.key, exc)


def commons_license(value):
    parsed = urlsplit(value)
    if parsed.scheme not in {"https", "http"} or parsed.netloc != "creativecommons.org":
        return None
    path = re.sub(r"/(?:deed|legalcode)(?:\.[\w-]+)?/?\Z", "", parsed.path).rstrip("/")
    return next(
        (key for key, (_, url) in LICENSES.items() if url.rstrip("/") == f"https://creativecommons.org{path}"), None,
    )


def full_commons_panorama(info, metadata):
    width, height = info["width"], info["height"]
    return (
        metadata["ProjectionType"] == "equirectangular"
        and width == 2 * height and width >= 1024
        and metadata.get("CroppedAreaLeftPixels", "0") == metadata.get("CroppedAreaTopPixels", "0") == "0"
        and metadata.get("CroppedAreaImageWidthPixels") == metadata.get("FullPanoWidthPixels") == str(width)
        and metadata.get("CroppedAreaImageHeightPixels") == metadata.get("FullPanoHeightPixels") == str(height)
    )


def read_commons(page, region):
    try:
        title = page["title"].removeprefix("File:").rsplit(".", 1)[0].replace("_", " ")
        geograph = GEOGRAPH_MIRROR_TITLE.fullmatch(title)
        if geograph:
            title = geograph[1]
        categories = (category["title"].removeprefix("Category:") for category in page.get("categories", []))
        if NON_STREET_TITLE.search(title) or not (
            STREET_TITLE.search(title)
            or any(re.match(r"^(street views?|streets|roads|lanes) (in|of)\b", name, re.I) for name in categories)
        ):
            return None
        info = page["imageinfo"][0]
        metadata = info["extmetadata"]

        def value(key):
            return plain_metadata(metadata.get(key, {}).get("value", ""))

        license_id = commons_license(value("LicenseUrl"))
        attribution = value("Attribution")
        author = value("Artist") or attribution
        if (info["mime"] != "image/jpeg" or not license_id or value("Restrictions")
                or not 0 < len(author.encode("utf-8")) <= 160 or not 0 < len(title.encode("utf-8")) <= 120
                or len(attribution.encode("utf-8")) > 240):
            return None
        coord = next((entry for entry in page["coordinates"] if entry.get("primary") is True
                      and entry.get("globe") == "earth"), {})
        longitude, latitude = float(coord["lon"]), float(coord["lat"])
        if not inside_region(region, longitude, latitude):
            return None
        asset = info.get("thumburl") or info["url"]
        if https_host(asset) not in COMMONS_IMAGE_HOSTS:
            return None
        geometry = {entry["name"]: entry["value"] for entry in info.get("metadata", [])}
        panorama = "ProjectionType" in geometry
        panorama_hd_url = ""
        if panorama:
            if not full_commons_panorama(info, geometry):
                return None
            original = info["url"]
            if (info["width"] <= PANORAMA_MAX_WIDTH and 0 < info["size"] <= IMAGE_LIMIT
                    and https_host(original) in COMMONS_IMAGE_HOSTS):
                panorama_hd_url = original
            elif asset == original:
                return None
        page_id = page["pageid"]
        if type(page_id) is not int or page_id <= 0:
            return None
        captured = re.fullmatch(r"(\d{4}(?:-\d{2}-\d{2})?)(?:[ T][\d:.+Z-]+)?", value("DateTimeOriginal"))
        capture_date = captured[1] if captured else ""
        if len(capture_date) == 10:
            datetime.fromisoformat(capture_date)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None
    frame_id = f"commons:{page_id}"
    viewer, source = f"{COMMONS}/?curid={page_id}", "Wikimedia Commons"
    legacy_commons_id = ""
    artist_markup = metadata.get("Artist", {}).get("value", "")
    if (geograph and license_id == "CC-BY-SA-2.0" and isinstance(artist_markup, str)
            and "https://www.geograph.org.uk/profile/" in artist_markup):
        viewer, source = f"{GEOGRAPH}/photo/{geograph[2]}", GEOGRAPH_CREDIT
        legacy_commons_id, frame_id = frame_id, f"geograph:{geograph[2]}"
    return Frame(
        id=frame_id, sequence=frame_id, region_key=region.key, title=region.title, author=author,
        license_id=license_id, date=capture_date, longitude=longitude, latitude=latitude,
        viewer=viewer, image_url=asset, source_credit=source, work_title=title,
        attribution_text=attribution if attribution != author else "",
        legacy_commons_id=legacy_commons_id, panorama=panorama, panorama_hd_url=panorama_hd_url,
        presentation_note="Panorama crop" if panorama else "",
    )


def prepare_commons(frame):
    if not frame.panorama or frame.panorama_hd_url:
        return frame
    params = urlencode({
        "action": "query", "format": "json", "formatversion": 2, "maxlag": 5,
        "pageids": (frame.legacy_commons_id or frame.id).removeprefix("commons:"),
        "prop": "imageinfo", "iiprop": "url", "iiurlwidth": 3840,
    })
    try:
        payload = fetch_json(f"{COMMONS}/w/api.php?{params}")
        preview = payload["query"]["pages"][0]["imageinfo"][0]["thumburl"]
        if https_host(preview) in COMMONS_IMAGE_HOSTS and preview != frame.image_url:
            return replace(frame, panorama_hd_url=preview)
    except SourceRateLimited:
        raise
    except (SourceError, IndexError, KeyError, TypeError, ValueError):
        LOG.debug("Commons preview unavailable for %s", frame.id)
    return frame


def choose_commons(region, blocked, rng):
    west, south, east, north = region.bbox
    params = urlencode({
        "action": "query", "format": "json", "formatversion": 2, "maxlag": 5,
        "generator": "geosearch", "ggsbbox": f"{north}|{west}|{south}|{east}",
        "ggsnamespace": 6, "ggslimit": 50, "ggsprimary": "primary",
        "prop": "coordinates|imageinfo|categories", "colimit": 50, "cllimit": 500, "iiurlwidth": 1200,
        "iiprop": "url|mime|size|metadata|extmetadata", "iiextmetadatalanguage": "en",
        "iiextmetadatafilter": "Artist|Attribution|LicenseUrl|DateTimeOriginal|Restrictions",
    })
    query = fetch_json(f"{COMMONS}/w/api.php?{params}").get("query")
    pages = query.get("pages", []) if isinstance(query, dict) else []
    return first_usable_frame(pages, lambda page: read_commons(page, region), blocked, rng,
                              prepare=prepare_commons, prefer_panorama=True)


def commons_geograph_ids(frame_ids):
    page_ids = [frame_id.removeprefix("commons:") for frame_id in frame_ids]
    query = urlencode({
        "action": "query", "format": "json", "formatversion": 2, "maxlag": 5,
        "prop": "info", "pageids": "|".join(page_ids),
    })
    result = fetch_json(f"{COMMONS}/w/api.php?{query}").get("query")
    pages = result.get("pages") if isinstance(result, dict) else None
    if not isinstance(pages, list):
        raise SourceError("Could not check earlier Commons photo credits")
    aliases = {}
    for page in pages:
        if not isinstance(page, dict) or type(page.get("pageid")) is not int:
            continue
        title = page.get("title", "").removeprefix("File:").rsplit(".", 1)[0].replace("_", " ")
        match = GEOGRAPH_MIRROR_TITLE.fullmatch(title)
        aliases[f"commons:{page['pageid']}"] = f"geograph:{match[2]}" if match else ""
    if aliases.keys() != set(frame_ids):
        raise SourceError("Commons did not identify every requested photo")
    return aliases


def read_geograph(item, region):
    try:
        photo_id = item["guid"]
        if not re.fullmatch(r"[0-9]{1,12}", photo_id):
            return None
        title = plain_metadata(item["title"]).partition(" : ")[2]
        author = plain_metadata(item["author"])
        subject = f"{title} {plain_metadata(item.get('category'))}"
        if (not STREET_TITLE.search(subject) or NON_STREET_TITLE.search(title)
                or not 0 < len(title.encode("utf-8")) <= 120 or not 0 < len(author.encode("utf-8")) <= 160):
            return None
        longitude, latitude = float(item["long"]), float(item["lat"])
        if not inside_region(region, longitude, latitude):
            return None
        captured = item.get("imageTaken")
        capture_date = datetime.fromisoformat(captured).date().isoformat() if captured else ""
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
    frame_id = f"geograph:{photo_id}"
    return Frame(
        id=frame_id, sequence=frame_id, region_key=region.key, title=region.title,
        author=author, license_id="CC-BY-SA-2.0", date=capture_date,
        longitude=longitude, latitude=latitude, viewer=f"{GEOGRAPH}/photo/{photo_id}",
        image_url="", source_credit=GEOGRAPH_CREDIT, work_title=title,
    )


def prepare_geograph(frame, key):
    photo_id = frame.id.removeprefix("geograph:")
    url = f"{GEOGRAPH_API}/api/photo/{photo_id}/{quote(key, safe='')}"
    response, _ = fetch(url, limit=100_000, allow_redirects=False)
    try:
        detail = ElementTree.fromstring(response)
        status = detail.find("status")
        asset = detail.find("img")
        if status is None or status.get("state") != "ok" or asset is None:
            raise ValueError
        if max(int(asset.get(dimension, "0")) for dimension in ("width", "height")) < 480:
            raise ValueError
        parsed = urlsplit(asset.get("src", ""))
        asset_url = parsed._replace(scheme="https").geturl()
        host = https_host(asset_url)
        if parsed.scheme not in {"http", "https"} or not host.endswith(".geograph.org.uk"):
            raise ValueError
    except (ElementTree.ParseError, ValueError):
        raise SourceError("Geograph did not provide a usable image") from None
    return replace(frame, image_url=asset_url)


def choose_geograph(region, blocked, rng, key):
    west, south, east, north = region.bbox
    latitude = (south + north) / 2
    longitude = (west + east) / 2
    query = urlencode({
        "key": key, "format": "JSON", "location": f"{latitude:.6f},{longitude:.6f}",
        "text": rng.choice(("road", "street")), "distance": 4, "perpage": 20,
    })
    payload = fetch_json(f"{GEOGRAPH_API}/syndicator.php?{query}", allow_redirects=False)
    return first_usable_frame(
        payload.get("items"), lambda item: read_geograph(item, region), blocked, rng,
        prepare=lambda frame: prepare_geograph(frame, key),
    )


def read_amsterdam(item, region, *, panorama=False):
    try:
        pano_id = item["pano_id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", pano_id) or item["surface_type"] != "L":
            return None
        longitude, latitude = point(item["geometry"])
        if not inside_region(region, longitude, latitude):
            return None
        capture_date = datetime.fromisoformat(item["timestamp"]).date().isoformat()
        links = item["_links"]
        panorama_url = links["equirectangular_small"]["href"]
        if https_host(panorama_url) not in AMSTERDAM_PANORAMA_HOSTS:
            return None
        medium = links.get("equirectangular_medium")
        medium_url = medium.get("href") if panorama and isinstance(medium, dict) else ""
        panorama_hd_url = medium_url if https_host(medium_url) in AMSTERDAM_PANORAMA_HOSTS else ""
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    frame_id = f"amsterdam:{pano_id}"
    return Frame(
        id=frame_id, sequence=frame_id, region_key=region.key, title=region.title, author="City of Amsterdam",
        license_id="CC-BY-4.0", date=capture_date, longitude=longitude, latitude=latitude,
        viewer=panorama_url, image_url=panorama_url if panorama else f"{AMSTERDAM_API}/thumbnail/{pano_id}/",
        source_credit="Amsterdam Open Panorama", presentation_note="Panorama crop",
        panorama=panorama, panorama_hd_url=panorama_hd_url,
    )


def choose_amsterdam(region, blocked, rng):
    west, south, east, north = region.bbox
    longitude = rng.uniform(west, east)
    latitude = rng.uniform(south, north)
    params = urlencode({"near": f"{longitude:.6f},{latitude:.6f}", "radius": 120})
    payload = fetch_json(f"{AMSTERDAM_API}/panoramas/?{params}", accept="application/hal+json")
    embedded = payload.get("_embedded")
    items = embedded.get("panoramas", []) if isinstance(embedded, dict) else []
    if can_render_panorama():
        try:
            return first_usable_frame(items, lambda item: read_amsterdam(item, region, panorama=True), blocked, rng)
        except SourceRateLimited:
            raise
        except SourceError as exc:
            LOG.debug("Amsterdam panorama unavailable (%s)", exc)
    return first_usable_frame(items, lambda item: read_amsterdam(item, region), blocked, rng)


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
    if frame.coordinates is None:
        return None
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
        source_credit = "Panoramax"
        presentation_note = ""
        if license_id == ETALAB_LICENSE and region.origin == PANORAMAX_IGN:
            updated = datetime.fromisoformat(properties["updated"]).date().isoformat()
            source_credit = "Panoramax IGN"
            presentation_note = f"Updated {updated}"
        elif license_id != "CC-BY-SA-4.0":
            return None
        picture_id = str(UUID(item["id"]))
        sequence = str(UUID(item["collection"]))
        asset = item["assets"]["sd"]
        if asset["type"] != "image/jpeg":
            return None
        orientation = properties.get("pers:interior_orientation") or {}
        field_of_view = float(orientation.get("field_of_view") or 0)
        panorama = field_of_view == 360
        if not panorama and (field_of_view >= 180 or item.get("assets_templates")):
            return None
        panorama_hd_url = ""
        if panorama:
            hd = item["assets"].get("hd") or {}
            if hd.get("type") == "image/jpeg":
                panorama_hd_url = f"{region.origin}/api/pictures/{picture_id}/hd.jpg"
            presentation_note = " · ".join(filter(None, (presentation_note, "Panorama crop")))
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
            source_credit=source_credit, heading=camera_heading(properties.get("view:azimuth")),
            presentation_note=presentation_note, panorama=panorama, panorama_hd_url=panorama_hd_url,
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def federated_origin(item):
    # The catalog assigns the via link to the instance from which it harvested the item.
    for link in item.get("links", []):
        if link.get("rel") == "via":
            href = link.get("href")
            host = https_host(href)
            if host and href.rstrip("/") == f"https://{host}":
                return f"https://{host}"
    return None


def find_frames(region, origin, rng):
    west, south, east, north = region.bbox
    mid_lon = (west + east) / 2
    mid_lat = (south + north) / 2
    left, right = rng.choice([(west, mid_lon), (mid_lon, east)])
    bottom, top = rng.choice([(south, mid_lat), (mid_lat, north)])
    seen = set()
    for bbox in ((left, bottom, right, top), region.bbox):
        query = urlencode({"bbox": ",".join(map(str, bbox)), "limit": 35})
        items = fetch_json(f"{origin}/api/search?{query}").get("features")
        if not isinstance(items, list):
            raise SourceError("Panoramax did not return a feature collection")
        rng.shuffle(items)
        for item in items:
            try:
                host_origin = federated_origin(item) if origin == PANORAMAX_FEDERATION else origin
                if not host_origin:
                    continue
                frame = read_frame(item, replace(region, origin=host_origin))
                if frame and origin == PANORAMAX_FEDERATION:
                    asset_url = item["assets"]["sd"].get("href")
                    if https_host(asset_url) == https_host(host_origin):
                        frame = replace(frame, image_url=asset_url)
            except (AttributeError, TypeError, ValueError):
                continue
            if frame and frame.id not in seen:
                seen.add(frame.id)
                yield frame


def download_frame(frame):
    image, content_type = fetch(frame.image_url, limit=IMAGE_LIMIT)
    accepted_types = {"image/jpeg"}
    if frame.region_key == LOC_ARCHIVE or (frame.panorama and https_host(frame.image_url) in AMSTERDAM_PANORAMA_HOSTS):
        # LC Labs and the Amsterdam tile hosts can serve JPEGs as generic binaries.
        accepted_types.update(("binary/octet-stream", "application/octet-stream"))
    if content_type not in accepted_types or not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
        raise SourceError("Asset is not a complete JPEG")
    return image


def can_render_panorama():
    return bool(which("ffmpeg") and which("ffprobe"))


def quality_sample(image):
    ffmpeg = which("ffmpeg")
    if not ffmpeg:
        return None
    try:
        pixels = subprocess.run(
            [ffmpeg, "-v", "error", "-xerror", "-nostdin", "-f", "mjpeg", "-protocol_whitelist", "pipe",
             "-max_pixels", "35000000", "-threads", "1", "-i", "pipe:0", "-filter_threads", "1",
             "-vf", f"scale={QUALITY_WIDTH}:{QUALITY_HEIGHT}:flags=area,format=gray", "-frames:v", "1",
             "-threads", "1", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"],
            input=image, capture_output=True, check=True, timeout=5,
        ).stdout
    except subprocess.CalledProcessError:
        raise SourceError("Could not decode the JPEG for quality checks") from None
    except (OSError, subprocess.TimeoutExpired):
        LOG.debug("Local frame quality check unavailable")
        return None
    if len(pixels) != QUALITY_WIDTH * QUALITY_HEIGHT:
        raise SourceError("JPEG decoder did not produce the expected quality sample")
    return pixels


def assess_frame_quality(pixels):
    width = QUALITY_WIDTH
    # Measure the scene around the middle, excluding most of the sky and foreground.
    scene = [y * width + x for y in range(18, 78) for x in range(18, width - 18)]
    luma = sorted(pixels[i] for i in scene)
    tenth = len(luma) // 10
    low, high = luma[tenth], luma[-tenth - 1]
    if high - low < 26 or high < 20 or low > 235:
        return FrameQuality(issue="Too little visible contrast in the scene")

    # Blur weakens short edges compared with the same transitions over a wider span.
    fine, wide, edges, gradient = 0, 0, 0, 0
    for i in scene:
        span = abs(pixels[i + 3] - pixels[i - 2]) + abs(pixels[i + 3 * width] - pixels[i - 2 * width])
        gradient += abs(pixels[i + 1] - pixels[i]) + abs(pixels[i + width] - pixels[i])
        if span >= 25:
            wide += span
            edges += 1
            fine += (abs(pixels[i - 1] + pixels[i + 1] - 2 * pixels[i])
                     + abs(pixels[i - width] + pixels[i + width] - 2 * pixels[i]))
    detail = fine / max(1, wide)
    strength = gradient / len(scene)
    if detail < 0.36 and strength < 15:
        return FrameQuality(issue="Too little sharp detail in the scene")

    # A broad, dark, smooth area at the bottom can indicate a dashboard or obstruction.
    foreground = [y * width + x for y in range(79, 98) for x in range(8, width - 8)]
    dark_foreground = sum(pixels[i] < 65 for i in foreground) / len(foreground)
    dark_scene = sum(value < 65 for value in luma) / len(luma)
    dark_excess = max(0.0, dark_foreground - dark_scene)
    foreground_texture = sum(abs(pixels[i + 1] - pixels[i]) + abs(pixels[i + width] - pixels[i])
                             for i in foreground) / len(foreground)
    dark_obstruction = dark_foreground >= 0.78 and dark_excess >= 0.25 and foreground_texture < min(8, strength / 2)
    score = 0.55 * min(detail / 0.65, 1) + 0.30 * min(edges / (len(scene) * 0.55), 1) + 0.15 * (1 - dark_excess)
    if dark_obstruction:
        score = max(0.0, score - FOREGROUND_SCORE_PENALTY)
    return FrameQuality(score, dark_foreground=dark_obstruction)


def photo_quality(image):
    sample = quality_sample(image)
    return assess_frame_quality(sample) if sample is not None else None


def render_panorama(image, yaw):
    try:
        dimensions = subprocess.run(
            ["ffprobe", "-v", "error", "-f", "mjpeg", "-protocol_whitelist", "pipe",
             "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", "pipe:0"],
            input=image, capture_output=True, check=True, timeout=5,
        ).stdout
        width, height = map(int, dimensions.strip().split(b"x"))
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SourceError("Cannot read the panorama JPEG dimensions") from None
    if not (width == 2 * height and 1_024 <= width <= PANORAMA_MAX_WIDTH):
        raise SourceError("The image is outside the supported 2:1 panorama dimensions")

    projection = f"v360=equirect:flat:yaw={yaw}:pitch=4:h_fov=78:w=1024:h=640"
    try:
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-f", "mjpeg", "-protocol_whitelist", "pipe",
             "-threads", "1", "-i", "pipe:0", "-filter_threads", "1", "-vf", projection, "-frames:v", "1",
             "-map_metadata", "-1", "-threads", "1", "-q:v", "3", "-f", "mjpeg", "pipe:1"],
            input=image, capture_output=True, check=True, timeout=12,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise SourceError("Could not render the panorama") from None
    if not (result.startswith(b"\xff\xd8") and result.endswith(b"\xff\xd9")):
        raise SourceError("Panorama renderer did not produce a JPEG")
    return result


def download_panorama(frame, rng):
    if frame.panorama_hd_url:
        try:
            return choose_panorama_view(download_frame(replace(frame, image_url=frame.panorama_hd_url)), rng)
        except (SourceRateLimited, FrameQualityError):
            raise
        except SourceError as exc:
            LOG.debug("Panorama %s: trying the smaller asset (%s)", frame.id, exc)
    return choose_panorama_view(download_frame(frame), rng)


def choose_panorama_view(image, rng):
    candidates = []
    unchecked = None
    last_error = None
    for yaw in rng.sample(PANORAMA_YAWS, len(PANORAMA_YAWS)):
        try:
            crop = render_panorama(image, yaw)
            quality = photo_quality(crop)
        except SourceError as exc:
            last_error = exc
            LOG.debug("Panorama angle %s unavailable (%s)", yaw, exc)
            continue
        if quality is None:
            if unchecked is None:
                unchecked = crop
        elif quality.issue:
            LOG.debug("Panorama angle %s skipped (%s)", yaw, quality.issue)
        else:
            candidates.append((quality.score, crop))
    if candidates:
        best_score = max(score for score, _ in candidates)
        return next(crop for score, crop in candidates if score >= best_score - PANORAMA_SCORE_MARGIN)
    if unchecked is not None:
        return unchecked
    if last_error is not None:
        raise last_error
    raise FrameQualityError("No panorama angle passed the local quality checks")


def panoramax_candidates(region, rng, can_render):
    deferred = []
    seen = set()
    origins = (region.origin, PANORAMAX_FEDERATION) if region.origin else (PANORAMAX_FEDERATION,)
    for origin in origins:
        try:
            for frame in find_frames(region, origin, rng):
                if frame.id in seen:
                    continue
                seen.add(frame.id)
                if frame.panorama:
                    if can_render:
                        yield frame
                elif can_render:
                    deferred.append(frame)
                else:
                    yield frame
        except SourceRateLimited:
            raise
        except SourceError as exc:
            LOG.warning("%s: search unavailable (%s)", region.key, exc)
    yield from deferred


def choose_panoramax(regions, blocked, recent_regions, rng):
    can_render = can_render_panorama()
    order = list(regions)
    rng.shuffle(order)
    order.sort(key=lambda region: region.key in recent_regions)
    for region in order:
        try:
            return download_candidate_frames(panoramax_candidates(region, rng, can_render), blocked, rng,
                                             flat_limit=3)
        except SourceRateLimited:
            raise
        except SourceError as exc:
            LOG.debug("Panoramax area %s unavailable (%s)", region.key, exc)
    raise SourceError("No unused, openly licensed street frame found")


def google_street_view(frame, api_key):
    coordinates = frame.coordinates
    if coordinates is None:
        return None
    params = {"api": 1, "map_action": "pano", "viewpoint": coordinates}
    if api_key:
        try:
            metadata = fetch_json(GOOGLE_METADATA + urlencode({"location": coordinates, "key": api_key}))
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
