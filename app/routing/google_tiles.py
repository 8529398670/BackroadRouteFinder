"""Google's map as the planner's picture, from the Map Tiles API
(https://developers.google.com/maps/documentation/tile). This server fetches
the tiles, so the key never reaches a browser.

Tiles are asked for within a session, which Google keeps for about two weeks.
Sessions are held in memory, and so is a refusal, for REFUSED_SECONDS: a key
without the Map Tiles API falls back to the other maps without asking Google
each time, and is noticed soon after the API is switched on for it. Nothing
is stored here: Google's terms leave keeping a tile to the browser, for as
long as Google's own header says.
"""
from __future__ import annotations

import http.client
import json
import re
import ssl
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from app.routing.files import USER_AGENT
from app.routing.providers.base import ProviderError, request_json

HOST = "tile.googleapis.com"
ZOOM_MAX = 22
TIMEOUT = 10
BYTES_MAX = 3 * 1024 * 1024
REFUSED_SECONDS = 300.0
# A session is replaced this long before it ends.
SPARE_SECONDS = 3600.0
PICTURES = ("image/png", "image/jpeg", "image/webp")


class TileError(Exception):
    """No usable answer. The message is for the log and never holds the key."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class _Session:
    token: str      # empty when Google refused, until ends
    ends: float


@dataclass(frozen=True)
class Tile:
    body: bytes
    media_type: str
    cache_control: str


_sessions: dict[str, _Session] = {}
_lock = threading.Lock()


def session(key: str) -> str:
    """The map session for a key, "" when there is no key or it gets none."""
    if not key:
        return ""
    # One at a time: a map asks for many tiles at once.
    with _lock:
        held = _sessions.get(key)
        if held and time.time() < held.ends:
            return held.token
        body = {"mapType": "roadmap", "language": "en-US", "region": "US", "scale": "scaleFactor2x", "highDpi": True}
        try:
            answer = request_json(f"https://{HOST}/v1/createSession", body=body, headers={"X-Goog-Api-Key": key}, timeout=TIMEOUT)
            made = _Session(str(answer["session"]), float(answer["expiry"]) - SPARE_SECONDS)
        except (ProviderError, KeyError, TypeError, ValueError) as error:
            print(f"[map] Google gave no map: {str(error)[:200]}", flush=True)
            made = _Session("", time.time() + REFUSED_SECONDS)
        _sessions[key] = made
        return made.token


def tile(key: str, z: int, x: int, y: int) -> Tile:
    token = session(key)
    if not token:
        raise TileError("Google's map is not available")
    try:
        body, headers = _fetch(f"/v1/2dtiles/{z}/{x}/{y}?{_query(key, token)}")
    except TileError as error:
        if error.status in (400, 401, 403):
            # The session may have ended early: the next tile makes another.
            _forget(key, token)
        raise
    media_type = headers.get("content-type", "").split(";")[0].strip()
    if media_type not in PICTURES:
        raise TileError(f"{HOST} sent something other than a picture")
    return Tile(body, media_type, _cache_control(headers.get("cache-control", "")))


def credit(key: str, zoom: int, south: float, west: float, north: float, east: float) -> str:
    """Whose data the map shows there, which Google requires beside it."""
    token = session(key)
    if not token:
        return ""
    view = urlencode({"zoom": zoom, "north": north, "south": south, "east": east, "west": west})
    body, _ = _fetch(f"/tile/v1/viewport?{_query(key, token)}&{view}")
    try:
        return str(json.loads(body).get("copyright") or "")[:300]
    except (ValueError, AttributeError):
        return ""


def _cache_control(sent: str) -> str:
    """Only in this person's browser, for as long as Google says."""
    age = re.search(r"max-age=(\d+)", sent)
    if not age or "no-store" in sent:
        return "private, no-store"
    return f"private, max-age={age.group(1)}, must-revalidate"


def _query(key: str, token: str) -> str:
    return f"session={quote(token, safe='')}&key={quote(key, safe='')}"


def _forget(key: str, token: str) -> None:
    with _lock:
        held = _sessions.get(key)
        if held and held.token == token:
            del _sessions[key]


def _fetch(target: str) -> tuple[bytes, dict[str, str]]:
    """The body at https://HOST/target, and its headers by lowercase name. No
    redirect is followed, and errors name the host only: the target has the key."""
    connection = http.client.HTTPSConnection(HOST, timeout=TIMEOUT, context=ssl.create_default_context())
    try:
        connection.request("GET", target, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        response = connection.getresponse()
        if response.status != 200:
            raise TileError(f"{HOST} answered {response.status}", response.status)
        body = response.read(BYTES_MAX + 1)
        headers = {name.lower(): value for name, value in response.getheaders()}
    except (OSError, http.client.HTTPException) as error:
        raise TileError(f"{HOST}: {type(error).__name__}") from None
    finally:
        connection.close()
    if len(body) > BYTES_MAX:
        raise TileError(f"{HOST} sent too much")
    return body, headers
