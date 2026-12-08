"""Map links: a Google Maps or Apple Maps link (or the text a phone's Share
button makes around one, "Place Name\\nhttps://maps.app.goo.gl/abc") -> a point to
navigate to, for the Live screen.

parse() reads a full link without the network: Google's place pin
(!3d<lat>!4d<lon>) first, then coordinates in the query (q, ll, daddr ...), then
the map's viewport (@lat,lon,zoom) as a last resort; a place name or search
text with no coordinates comes back as a Query for place search to answer.

Short links (maps.app.goo.gl, maps.apple/p/...) hide the full link behind a
redirect, so resolve() follows them from this server, never from the browser
(the page's Content-Security-Policy stays `connect-src 'self'`). A link is
untrusted input that makes this server fetch a URL, so redirects are followed
by hand: https only, a fixed list of map hosts checked on every hop, at most
MAX_HOPS hops, and no response body is ever read.
"""
from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from app.routing.files import USER_AGENT

MAX_HOPS = 5
TIMEOUT = 8

# Every hop must be one of these hosts, over https.
ALLOWED_HOSTS = frozenset({
    "google.com", "www.google.com", "maps.google.com", "maps.app.goo.gl", "goo.gl",
    "maps.apple.com", "maps.apple", "consent.google.com",
})


class MapLinkError(Exception):
    pass


@dataclass(frozen=True)
class Point:
    lat: float
    lon: float
    label: str = ""


@dataclass(frozen=True)
class Query:
    text: str


_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_NUMBER = r"-?\d{1,3}(?:\.\d+)?"
_COORDS = re.compile(rf"^\s*(?:loc:)?\s*({_NUMBER})\s*,\s*({_NUMBER})\s*$")
_PIN = re.compile(r"!3d(-?\d{1,3}(?:\.\d+)?)!4d(-?\d{1,3}(?:\.\d+)?)")
_VIEWPORT = re.compile(rf"^@({_NUMBER}),({_NUMBER})(?:,|$)")

GOOGLE_COORD_PARAMS = ("q", "query", "destination", "daddr", "ll", "center")
GOOGLE_TEXT_PARAMS = ("q", "query", "destination", "daddr")
APPLE_COORD_PARAMS = ("coordinate", "ll", "daddr", "sll")
APPLE_TEXT_PARAMS = ("q", "daddr", "address", "name")


def first_url(text: str) -> str | None:
    """The first http(s) URL in shared text, without the punctuation after it."""
    found = _URL.search(text or "")
    return found.group(0).rstrip(".,;:!?)]}>") if found else None


def _point(lat: float, lon: float, label: str = "") -> Point | None:
    return Point(lat, lon, label) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def _coords(text: str, label: str = "") -> Point | None:
    found = _COORDS.match(text or "")
    return _point(float(found.group(1)), float(found.group(2)), label) if found else None


def _query(text: str) -> Query | None:
    """Place text for search; coordinates that failed the range check are not text."""
    return Query(text) if text and not _COORDS.match(text) else None


def _text(raw: str) -> str:
    return " ".join(urllib.parse.unquote_plus(raw).split())


def _params(query: str) -> dict[str, str]:
    """The first value of each query parameter (blank ones left out)."""
    values: dict[str, str] = {}
    for name, value in urllib.parse.parse_qsl(query, keep_blank_values=False):
        values.setdefault(name.lower(), value.strip())
    return values


def _is_google(host: str, path: str) -> bool:
    if re.fullmatch(r"maps\.google\.(?:com?\.)?[a-z]{2,3}", host):
        return True
    on_google = re.fullmatch(r"(?:www\.)?google\.(?:com?\.)?[a-z]{2,3}", host) is not None
    return on_google and (path == "/maps" or path.startswith("/maps/"))


def _is_apple(host: str) -> bool:
    return host in ("maps.apple.com", "maps.apple")


def parse(url: str) -> Point | Query | None:
    """What a full map link points at, or None for anything else (no network)."""
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if _is_apple(host):
        return _parse_apple(parts)
    if _is_google(host, parts.path):
        return _parse_google(parts)
    return None


def _parse_google(parts: urllib.parse.SplitResult) -> Point | Query | None:
    params = _params(parts.query)
    segments = [s for s in parts.path.split("/") if s]
    if segments and segments[0] == "maps":
        segments = segments[1:]
    name = ""          # a place, a search or a destination written as text
    viewport: Point | None = None
    directions = bool(segments) and segments[0] == "dir"
    if segments and segments[0] in ("place", "search", "dir"):
        kind, rest = segments[0], segments[1:]
        viewport = next((_point(float(m.group(1)), float(m.group(2))) for s in rest if (m := _VIEWPORT.match(s))), None)
        named = [s for s in rest if not s.startswith("@") and not s.startswith("data=")]
        if named:
            # A route's last stop is where it ends; the first of a place or search is its name.
            name = _text(named[-1] if kind == "dir" else named[0])
    else:
        viewport = next((_point(float(m.group(1)), float(m.group(2))) for s in segments if (m := _VIEWPORT.match(s))), None)
    # The place pin: the last one, which is a route's destination.
    pins = _PIN.findall(urllib.parse.unquote(parts.path + "?" + parts.query))
    for lat, lon in reversed(pins):
        found = _point(float(lat), float(lon), name)
        if found:
            return found
    for key in GOOGLE_COORD_PARAMS:
        found = _coords(params.get(key, ""), name or "")
        if found:
            return found
    if name:
        found = _coords(name)
        if found:
            return found
        if viewport and not directions:
            return Point(viewport.lat, viewport.lon, name)
    for key in GOOGLE_TEXT_PARAMS:
        if params.get(key):
            return _query(_text(params[key]))
    if name:
        return _query(name)
    return viewport


def _parse_apple(parts: urllib.parse.SplitResult) -> Point | Query | None:
    params = _params(parts.query)
    label = ""
    for key in ("name", "q", "address"):
        if params.get(key) and not _coords(params[key]):
            label = " ".join(params[key].split())
            break
    for key in APPLE_COORD_PARAMS:
        found = _coords(params.get(key, ""), label)
        if found:
            return found
    for key in APPLE_TEXT_PARAMS:
        value = " ".join(params.get(key, "").split())
        if not value:
            continue
        return _coords(value) or _query(value)
    return None


def _is_short(host: str, path: str) -> bool:
    if host == "maps.app.goo.gl" or host == "maps.apple":
        return True
    if host == "goo.gl":
        return path == "/maps" or path.startswith("/maps/")
    if host == "maps.apple.com":
        return path.startswith("/p/")
    return False


def _checked(url: str) -> urllib.parse.SplitResult:
    """url's parts, or MapLinkError unless it is https on an allowed host."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        raise MapLinkError("that is not a map link") from None
    if parts.scheme.lower() != "https":
        raise MapLinkError("the link goes to a page that is not https")
    if host not in ALLOWED_HOSTS or port not in (None, 443):
        raise MapLinkError(f"the link goes to {host or 'an unknown host'}, which is not a map site")
    return parts


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hands the 3xx back as an HTTPError so the hop can be checked first."""

    def redirect_request(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return None


def _next_hop(opener: urllib.request.OpenerDirector, url: str, timeout: float) -> str | None:
    """Where url redirects to (absolute), or None when it does not. HEAD first,
    GET when HEAD is refused; the body is never read."""
    for method in ("HEAD", "GET"):
        request = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            location = error.headers.get("Location") if error.headers else None
            error.close()
            if 300 <= error.code < 400:
                if not location:
                    raise MapLinkError("the link redirects nowhere") from None
                return urllib.parse.urljoin(url, location.strip())
            if method == "HEAD" and error.code in (400, 403, 405, 501):
                continue
            raise MapLinkError(f"the link did not open (HTTP {error.code})") from None
        except (OSError, ValueError) as error:  # URLError, timeouts, resets
            raise MapLinkError(f"the link could not be opened: {error}") from None
        response.close()
        return None
    return None


def resolve(text: str, timeout: float = TIMEOUT) -> Point | Query | None:
    """The point (or place text) a pasted or shared map link means. Short links
    are followed by hand; see the module docstring for the limits. None when the
    text holds no map link; MapLinkError when the link cannot be followed."""
    url = first_url(text) or ((text or "").strip() if re.match(r"https?://", (text or "").strip(), re.IGNORECASE) else None)
    if not url:
        return None
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in ALLOWED_HOSTS and not _is_google(host, parts.path):
        return None       # not a map link at all: nothing here is fetched
    found = parse(url)
    if found is not None and not _is_short(host, parts.path):
        return found
    if host not in ALLOWED_HOSTS:
        return found      # a regional google domain: read, never fetched
    if parts.scheme.lower() == "http":
        url = urllib.parse.urlunsplit(parts._replace(scheme="https"))   # the first link only; hops must be https
    opener = urllib.request.build_opener(_NoRedirect)
    hops = 0
    while True:
        parts = _checked(url)
        host = (parts.hostname or "").lower()
        if host == "consent.google.com":
            target = _params(parts.query).get("continue", "")
            if not target:
                raise MapLinkError("Google asked for consent and the link could not be read")
            url = target
        else:
            found = parse(url)
            if found is not None and not _is_short(host, parts.path):
                return found
            nxt = _next_hop(opener, url, timeout)
            if nxt is None:
                return found
            url = nxt
        hops += 1
        if hops > MAX_HOPS:
            raise MapLinkError("the link redirects too many times")
