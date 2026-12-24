"""Place search: a typed address or place name -> points, by asking Google
(search_google, for whoever has a key for it) or a Nominatim server (search,
routing.geocoder_url) from this server, never from the browser, so the page's
Content-Security-Policy stays `connect-src 'self'` and the key stays here.

Google's answers are not kept: its terms forbid storing names and addresses.

The public Nominatim's usage policy asks for at most one request a second, an
identifying User-Agent and caching, so all three are here: one lock spaces
every call a second apart whoever makes it, and answers are kept in memory for
a day. Searches are limited to the map's own area.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass

from app.routing.files import USER_AGENT
from app.routing.providers.base import ProviderError, request_json

MIN_INTERVAL = 1.05
CACHE_SIZE = 500
CACHE_SECONDS = 24 * 3600
TIMEOUT = 10

GOOGLE_URL = "https://places.googleapis.com/v1/places:searchText"
GOOGLE_FIELDS = "places.displayName,places.formattedAddress,places.location"


class GeocodeError(Exception):
    pass


@dataclass(frozen=True)
class Place:
    name: str
    lat: float
    lon: float


_lock = threading.Lock()
_last_call = 0.0
_cache: OrderedDict[tuple, tuple[float, list[Place]]] = OrderedDict()


def search(base_url: str, query: str, bbox: list[float], limit: int = 6, lang: str = "") -> list[Place]:
    """bbox is [south, west, north, east]: places there first (empty: none).
    lang (e.g. "en"): names in that language where Nominatim knows them."""
    global _last_call
    key = (base_url, query.strip().lower(), tuple(round(v, 3) for v in bbox), limit, lang)
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            _cache.move_to_end(key)
            return hit[1]
        wait = _last_call + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()
        fields: dict[str, object] = {"q": query.strip(), "format": "jsonv2", "limit": limit, "addressdetails": 0}
        if lang:
            fields["accept-language"] = lang
        if len(bbox) == 4:
            # Places in view come first; the rest of the world still answers.
            south, west, north, east = bbox
            fields["viewbox"] = f"{west},{north},{east},{south}"
        params = urllib.parse.urlencode(fields)
        request = urllib.request.Request(f"{base_url.rstrip('/')}/search?{params}", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310 -- https only (validated)
                rows = json.loads(response.read())
        except (OSError, ValueError) as error:
            raise GeocodeError(f"place search failed: {error}") from None
        places = [Place(name=row.get("display_name", ""), lat=float(row["lat"]), lon=float(row["lon"]))
                  for row in rows if "lat" in row and "lon" in row]
        _cache[key] = (time.time(), places)
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
        return places


def search_google(key: str, query: str, bbox: list[float], limit: int = 6, lang: str = "") -> list[Place]:
    """Google's Places API (New), Text Search. bbox as for search()."""
    body: dict[str, object] = {"textQuery": query.strip(), "pageSize": limit}
    if lang:
        body["languageCode"] = lang
    if len(bbox) == 4:
        # Only a preference: places outside the box are found too. A map
        # zoomed far out can show more than one world.
        south, north = (max(-90.0, min(90.0, v)) for v in (bbox[0], bbox[2]))
        west, east = (max(-180.0, min(180.0, v)) for v in (bbox[1], bbox[3]))
        if south < north and west < east:
            body["locationBias"] = {"rectangle": {"low": {"latitude": south, "longitude": west},
                                                  "high": {"latitude": north, "longitude": east}}}
    try:
        answer = request_json(GOOGLE_URL, body=body, headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": GOOGLE_FIELDS}, timeout=TIMEOUT)
    except ProviderError as error:
        raise GeocodeError(f"Google place search failed: {error}") from None
    places = []
    for row in (answer.get("places") if isinstance(answer, dict) else None) or []:
        try:
            name = str((row.get("displayName") or {}).get("text") or "")
            address = str(row.get("formattedAddress") or "")
            # A street address is named by its own beginning.
            label = address if address.casefold().startswith(name.casefold()) else ", ".join(part for part in (name, address) if part)
            if label:
                places.append(Place(name=label, lat=float(row["location"]["latitude"]), lon=float(row["location"]["longitude"])))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return places
