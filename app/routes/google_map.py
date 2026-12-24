"""Google's map for the planner (app/routing/google_tiles.py), for whoever has
a Google key of their own or may use the owner's shared one:

- GET /api/map/google -- whether it can be drawn for you;
- GET /api/map/google/tiles/{z}/{x}/{y} -- one tile;
- GET /api/map/google/credit -- whose data the part in view is.

Browser sessions only: a tile is a picture for the page, not data to collect.
None of them is in the activity log (request_log.py), as they would say where
someone is looking, and tiles have a rate limit of their own (middleware.py)."""
from __future__ import annotations

from typing import Annotated

from msgspec import Meta
from starlette.requests import Request
from starlette.responses import Response

from app.apidocs import PATH, QUERY, SESSION_ONLY, NoInput, Reply, route
from app.apidocs import Request as RequestType
from app.routes.helpers import Refused
from app.routes.planner import google_key
from app.routing import google_tiles


class GoogleMapReply(Reply):
    available: Annotated[bool, Meta(description="Whether Google's map can be drawn for you: there is a key for it, and Google lets that key have the Map Tiles API.")]


@route(
    "GET /api/map/google", summary="Whether Google's map is available",
    tag="Planner", access=SESSION_ONLY,
    description="The planner draws Google's map when it can and you have not picked another (map_source), and the open map otherwise.",
)
def get_google_map(request: Request, body: NoInput) -> GoogleMapReply:
    return GoogleMapReply(available=google_tiles.session(google_key(request)) != "")


class GoogleTile(RequestType):
    z: Annotated[int, PATH, Meta(ge=0, le=google_tiles.ZOOM_MAX)]
    x: Annotated[int, PATH, Meta(ge=0)]
    y: Annotated[int, PATH, Meta(ge=0)]


@route(
    "GET /api/map/google/tiles/{z}/{x}/{y}", summary="One tile of Google's map",
    tag="Planner", access=SESSION_ONLY, errors=(404, 409), reply_type="image/png",
    description="Fetched from Google by the server with your key or the shared one, and never stored there.",
    reply_description="The tile",
)
def get_google_tile(request: Request, body: GoogleTile) -> Response:
    if max(body.x, body.y) >= 2 ** body.z:
        raise Refused(404, "no such tile")
    try:
        tile = google_tiles.tile(google_key(request), body.z, body.x, body.y)
    except google_tiles.TileError as error:
        if error.status == 404:
            raise Refused(404, "no such tile") from None
        raise Refused(409, "Google's map did not answer") from None
    return Response(tile.body, media_type=tile.media_type, headers={"cache-control": tile.cache_control})


Latitude = Annotated[float, QUERY, Meta(ge=-90, le=90)]
Longitude = Annotated[float, QUERY, Meta(ge=-180, le=180)]


class GoogleView(RequestType):
    zoom: Annotated[int, QUERY, Meta(ge=0, le=google_tiles.ZOOM_MAX)] = 0
    south: Latitude = -90.0
    west: Longitude = -180.0
    north: Latitude = 90.0
    east: Longitude = 180.0


class GoogleCreditReply(Reply):
    credit: Annotated[str, Meta(description="Empty when Google did not say.")]


@route(
    "GET /api/map/google/credit", summary="Whose data Google's map shows",
    tag="Planner", access=SESSION_ONLY,
    description="The copyright line for the part of Google's map in view, which has to be shown with it.",
)
def get_google_credit(request: Request, body: GoogleView) -> GoogleCreditReply:
    try:
        return GoogleCreditReply(credit=google_tiles.credit(google_key(request), body.zoom, body.south, body.west, body.north, body.east))
    except google_tiles.TileError as error:
        print(f"[map] {error}", flush=True)
        return GoogleCreditReply(credit="")
