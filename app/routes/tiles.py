"""The map from this server (app/routing/tiles.py), for the people who pick
"This server" over the public map servers (static/js/basemap.js):

- GET /tiles/tiles.json -- what is built: version, bounds, deepest zoom; 404
  while nothing is, which the page reads as "not offered here".
- GET /tiles/{z}/{x}/{y}.mvt -- one vector tile, as stored (gzipped); 204
  where no archive has one (sea, or outside every downloaded area).
- GET /tiles/fonts/{stack}/{range}.pbf and /tiles/sprites/v4/{file} -- the
  fonts and icons the style names.

Public, like the page's own files: a shared route's page shows the map too,
and none of it is personal. Not part of the API (no /api/ prefix, no docs):
MapLibre fetches these itself. Paths have an extension, so the rate limit
leaves them alone as it does static files (middleware.static_asset).
"""
from __future__ import annotations

import re

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from app.routing import tiles

# Tiles change only when an area is cut again, and their URLs carry the
# tile set's version (?v=), so a day is safe; the page's tiles.json is
# asked again on every load.
PREFIX = "/tiles/"
TILE_CACHE = "public, max-age=86400"
ASSET_CACHE = "public, max-age=604800"
_FONT_STACK = re.compile(r"^[A-Za-z0-9 ,_-]{1,200}$")
_RANGE = re.compile(r"^\d{1,5}-\d{1,5}\.pbf$")
_SPRITE = re.compile(r"^[a-z]{1,20}(@2x)?\.(json|png)$")


def _set(request: Request) -> tiles.TileSet:
    return request.app.state.tiles


def _empty(status: int) -> Response:
    return Response(status_code=status, headers={"cache-control": "no-store"})


async def tilejson(request: Request) -> Response:
    tile_set = _set(request)
    if not tile_set.available():
        return JSONResponse({"error": "no map tiles are built on this server"}, status_code=404, headers={"cache-control": "no-store"})
    summary = tile_set.summary()
    summary["attribution"] = "© OpenStreetMap contributors, Protomaps"
    return JSONResponse(summary, headers={"cache-control": "no-cache"})


async def tile(request: Request) -> Response:
    try:
        z = int(request.path_params["z"])
        x = int(request.path_params["x"])
        y = int(request.path_params["y"])
    except (KeyError, ValueError):
        return _empty(404)
    if not (0 <= z <= 22 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        return _empty(404)
    found = _set(request).tile(z, x, y)
    if found is None:
        return Response(status_code=204, headers={"cache-control": TILE_CACHE})
    data, gzipped = found
    headers = {"cache-control": TILE_CACHE}
    if gzipped:
        headers["content-encoding"] = "gzip"
    return Response(data, media_type="application/vnd.mapbox-vector-tile", headers=headers)


def _asset(request: Request, *parts: str, media_type: str | None = None) -> Response:
    root = tiles.assets_dir(_set(request).folder).resolve()
    path = root.joinpath(*parts).resolve()
    if root not in path.parents or not path.is_file():
        return _empty(404)
    return FileResponse(path, media_type=media_type, headers={"cache-control": ASSET_CACHE})


async def font(request: Request) -> Response:
    stack = request.path_params["stack"]
    glyphs = request.path_params["range"]
    if not _FONT_STACK.match(stack) or not _RANGE.match(glyphs):
        return _empty(404)
    # A stack of several fonts: the first that is here.
    for name in (part.strip() for part in stack.split(",")):
        if name and not name.startswith("."):
            response = _asset(request, "fonts", name, glyphs, media_type="application/x-protobuf")
            if response.status_code == 200:
                return response
    return _empty(404)


async def sprite(request: Request) -> Response:
    name = request.path_params["name"]
    if not _SPRITE.match(name):
        return _empty(404)
    return _asset(request, "sprites", "v4", name)


def routes() -> list[Route]:
    return [
        Route("/tiles/tiles.json", tilejson, methods=["GET", "HEAD"]),
        Route("/tiles/{z:int}/{x:int}/{y:int}.mvt", tile, methods=["GET", "HEAD"]),
        Route("/tiles/fonts/{stack}/{range}", font, methods=["GET", "HEAD"]),
        Route("/tiles/sprites/v4/{name}", sprite, methods=["GET", "HEAD"]),
    ]

