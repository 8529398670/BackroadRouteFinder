"""Saved routes: each person's own list, and sharing them. See app/models/saved_routes.py.

A public link names its instance: /v/<iid>.<token>, the way a login link
names its scope, because whoever opens it has no session to say which
instance it is in. A link from before instances (/v/<token>) still opens in
the instance the old database became."""
from __future__ import annotations

from typing import Annotated, Any, Callable, ClassVar

import msgspec
from msgspec import Meta
from starlette.requests import Request

from app.apidocs import PATH, PUBLIC, Reply, route
from app.apidocs import Request as RequestType
from app.core import instances, security
from app.core.db import Store
from app.core.security import actor_from
from app.models import saved_routes, users
from app.routes.helpers import DateTime, Page, Paged, Refused, cut_page, get_store
from app.routes.planner import PlanRoute, PlanRouteReply, access_of, plan as plan_trip
from app.routes.planner import MAX_POINTS, MAX_SHAPE, MAX_WAYPOINTS, OURS, Alternatives, Keep, Point, ShapePoint, Combine, Follow, LegacySecondary, LegacyUnpaved, LoopSpec, Penalty, RoadFactors, RoadRules, Run, Source, Step
from app.routing import costs

RouteName = Annotated[str, Meta(min_length=1, max_length=saved_routes.NAME_MAX, extra={"error": f"name must be 1-{saved_routes.NAME_MAX} characters"})]
RouteID = Annotated[int, PATH, Meta(description="The saved route's id, from GET /api/saved-routes.")]


class Waypoint(Reply):
    api_name: ClassVar[str] = "Waypoint"
    lat: Annotated[float, Meta(ge=-90, le=90)]
    lon: Annotated[float, Meta(ge=-180, le=180)]
    label: Annotated[str, Meta(max_length=200)] = ""


class RoutePick(Reply):
    api_name: ClassVar[str] = "RoutePick"
    source: Source
    rank: Annotated[int, Meta(ge=0, le=20)] = 0


class SavedLock(Reply):
    api_name: ClassVar[str] = "SavedLock"
    api_doc: ClassVar[str] = "A locked route: the kept line (as POST /api/route takes it) and its open middle's points."
    keep: Keep
    middle: Annotated[list[Point], Meta(min_length=2, max_length=MAX_POINTS)]


class RouteOptions(Reply):
    api_name: ClassVar[str] = "RouteOptions"
    backroads: bool = True
    penalty: Penalty = 8.0
    road_rules: RoadRules = msgspec.field(default_factory=dict)
    road_factors: Annotated[RoadFactors | None, Meta(description="Its avoid strengths; null for a route saved before they could be set (the server's).")] = None
    sources: list[Source] = msgspec.field(default_factory=lambda: [OURS])
    combine: Combine = "best"
    alternatives: Alternatives | None = None
    pick: Annotated[RoutePick | None, Meta(description="Which of the routes offered was chosen, so opening it again shows the same one.")] = None
    loop: Annotated[LoopSpec | None, Meta(description="A loop round a center, planned in place of the waypoints.")] = None
    shape: Annotated[list[ShapePoint], Meta(max_length=MAX_SHAPE, description="Its nudges (POST /api/route shape).")] = msgspec.field(default_factory=list)
    lock: Annotated[SavedLock | None, Meta(description="Its locked ends, if it was locked.")] = None
    follow: Annotated[Follow | None, Meta(description="Its line, when it was made by switching onto other routes at forks.")] = None
    secondary_is_main: LegacySecondary = None
    allow_unpaved: LegacyUnpaved = None


class RouteSummary(Reply):
    api_name: ClassVar[str] = "RouteSummary"
    seconds: float = 0
    meters: float = 0
    main_seconds: float = 0
    main_meters: float = 0


class ShareSettings(Reply):
    api_name: ClassVar[str] = "ShareSettings"
    api_doc: ClassVar[str] = "Who may view a route besides its owner."
    users: Annotated[list[int], Meta(description="The people (user ids, from GET /api/team) it is shared with by name.")] = msgspec.field(default_factory=list)
    public: Annotated[bool, Meta(description="Anyone at all, signed in or not, may view it at /v/<public_token>.")] = False
    public_token: Annotated[str, Meta(description="Its public link is /v/<public_token>; empty while that is off.")] = ""


class SavedRoute(Reply):
    api_name: ClassVar[str] = "SavedRoute"
    id: int
    name: str
    waypoints: list[Waypoint]
    options: RouteOptions
    summary: RouteSummary
    created_at: DateTime
    updated_at: DateTime
    token: Annotated[str, Meta(description="Its link is /r/<token>.")] = ""
    share: Annotated[ShareSettings | None, Meta(description="Who else may view it; only its owner is told.")] = None


def public_link_token(scope: str, token: str) -> str:
    """What /v/ is followed by: the stored token, with the instance in front."""
    return f"{scope}.{token}" if token and instances.valid_iid(scope) else token


def _reply(route: saved_routes.SavedRoute, scope: str, owner: bool = True) -> SavedRoute:
    return SavedRoute(
        id=route.id,
        name=route.name,
        waypoints=[Waypoint(**point) for point in route.waypoints],
        options=_options(route.options),
        summary=RouteSummary(**route.summary),
        created_at=route.created_at,
        updated_at=route.updated_at,
        token=route.token,
        share=ShareSettings(users=route.share_users, public=bool(route.public_token),
                            public_token=public_link_token(scope, route.public_token)) if owner else None,
    )


def _options(stored: dict) -> RouteOptions:
    """A route's options as saved, with a route saved before road rules given
    the rules its two toggles meant."""
    known = {name: value for name, value in stored.items() if name in RouteOptions.__struct_fields__}
    known["road_rules"] = costs.rules_from_legacy(stored)
    known.pop("secondary_is_main", None)
    known.pop("allow_unpaved", None)
    return msgspec.convert(known, RouteOptions)


def _owner(request: Request) -> int:
    return actor_from(request).user.id


class SavedRoutesReply(Paged):
    routes: list[SavedRoute]


@route(
    "GET /api/saved-routes", summary="Your saved routes",
    tag="Saved routes",
    description="The routes you saved, most recently changed first, a page at a time.",
)
def list_saved_routes(request: Request, body: Page) -> SavedRoutesReply:
    store = get_store(request)
    rows = [_reply(route, store.scope) for route in saved_routes.list_routes(store, _owner(request))]
    page = cut_page(rows, body)
    return SavedRoutesReply(routes=page.pop("rows"), **page)


class SaveRoute(RequestType):
    name: RouteName
    waypoints: Annotated[list[Waypoint], Meta(max_length=MAX_WAYPOINTS, description="2 or more; with a loop, none or its start.",
                                              extra={"error": f"give 2-{MAX_WAYPOINTS} points"})]
    options: RouteOptions
    summary: RouteSummary


@route(
    "POST /api/saved-routes", summary="Save a route",
    tag="Saved routes", status=201, errors=(409,),
    description="Keep a route's points and options under a name, with its summary for the list.",
)
def save_route(request: Request, body: SaveRoute) -> SavedRoute:
    if body.options.loop is None and len(body.waypoints) < 2:
        raise Refused(400, f"give 2-{MAX_WAYPOINTS} points", field="waypoints")
    options = msgspec.to_builtins(body.options)
    options["road_rules"] = costs.rules_from_legacy(options)
    options.pop("secondary_is_main", None)
    options.pop("allow_unpaved", None)
    try:
        made = saved_routes.create(
            get_store(request), _owner(request), body.name,
            [{"lat": p.lat, "lon": p.lon, "label": p.label} for p in body.waypoints],
            options,
            {name: getattr(body.summary, name) for name in RouteSummary.__struct_fields__},
        )
    except saved_routes.TooMany as error:
        raise Refused(409, str(error)) from None
    return _reply(made, get_store(request).scope)


class RouteIDPath(RequestType):
    route_id: RouteID


@route(
    "GET /api/saved-routes/{route_id}", summary="One saved route",
    tag="Saved routes", errors=(404,),
    description="A saved route of yours, to plan it again.",
)
def get_saved_route(request: Request, body: RouteIDPath) -> SavedRoute:
    try:
        store = get_store(request)
        return _reply(saved_routes.get(store, _owner(request), body.route_id), store.scope)
    except saved_routes.NotFound as error:
        raise Refused(404, str(error)) from None


class RenameRoute(RequestType):
    route_id: RouteID
    name: RouteName
    expect: Annotated[str | None, Meta(description="The name you think it has now; a different one answers 409.")] = None


@route(
    "POST /api/saved-routes/{route_id}/rename", summary="Rename a saved route",
    tag="Saved routes", errors=(404, 409),
    description="Give a saved route a new name. With expect, a name changed elsewhere meanwhile is not overwritten.",
)
def rename_saved_route(request: Request, body: RenameRoute) -> SavedRoute:
    try:
        store = get_store(request)
        return _reply(saved_routes.rename(store, _owner(request), body.route_id, body.name, body.expect), store.scope)
    except saved_routes.NotFound as error:
        raise Refused(404, str(error)) from None
    except saved_routes.RenameConflict as conflict:
        raise Refused(409, str(conflict), name=conflict.current) from None


class RouteIDAction(RequestType):
    route_id: RouteID


class OkReply(Reply):
    ok: bool


@route(
    "POST /api/saved-routes/{route_id}/delete", summary="Delete a saved route",
    tag="Saved routes", errors=(404,),
    description="Hide a saved route. It can be restored for 10 minutes, then it is gone.",
)
def delete_saved_route(request: Request, body: RouteIDAction) -> OkReply:
    try:
        saved_routes.delete(get_store(request), _owner(request), body.route_id)
    except saved_routes.NotFound as error:
        raise Refused(404, str(error)) from None
    return OkReply(ok=True)


@route(
    "POST /api/saved-routes/{route_id}/restore", summary="Restore a deleted saved route",
    tag="Saved routes", errors=(404,),
    description="Bring back a saved route deleted in the last 10 minutes.",
)
def restore_saved_route(request: Request, body: RouteIDAction) -> SavedRoute:
    try:
        store = get_store(request)
        return _reply(saved_routes.restore(store, _owner(request), body.route_id), store.scope)
    except saved_routes.NotFound as error:
        raise Refused(404, str(error)) from None


# --- sharing ---------------------------------------------------------------------

MAX_TRIP_STEPS = 5000
MAX_TRIP_RUNS = 5000


class TripRoute(Reply):
    api_name: ClassVar[str] = "TripRoute"
    api_doc: ClassVar[str] = "A planned route's line and steps, as POST /api/route answered them."
    runs: Annotated[list[Run], Meta(min_length=1, max_length=MAX_TRIP_RUNS)]
    steps: Annotated[list[Step], Meta(max_length=MAX_TRIP_STEPS)] = msgspec.field(default_factory=list)
    seconds: float = 0
    meters: float = 0


MAX_TRIP_OTHERS = 40


class OtherRoute(Reply):
    api_name: ClassVar[str] = "OtherRoute"
    api_doc: ClassVar[str] = "Another route the planner offered, drawn faintly behind the one driven: its line only."
    runs: Annotated[list[Run], Meta(min_length=1, max_length=MAX_TRIP_RUNS)]


class PublicTrip(Reply):
    api_name: ClassVar[str] = "PublicTrip"
    api_doc: ClassVar[str] = ("What a public link shows: the route as planned when it was shared (its line and turn-by-turn steps) "
                              "and the stops it passes. Never its options, and never planned again.")
    route: TripRoute
    title: Annotated[str, Meta(max_length=200)] = ""
    stops: Annotated[list[Point], Meta(max_length=MAX_POINTS)] = msgspec.field(default_factory=list)
    others: Annotated[list[OtherRoute], Meta(max_length=MAX_TRIP_OTHERS, description="The other routes offered with it, to show beside it.")] = msgspec.field(default_factory=list)


class ShareRoute(RequestType):
    route_id: RouteID
    public: Annotated[bool | None, Meta(description="Let anyone at all view it, with no sign-in, at /v/<public_token>: the map and "
                                        "navigation only. Needs trip when it is turned on. Left out: unchanged. "
                                        "Turning it off and on again makes a new link.")] = None
    trip: Annotated[PublicTrip | None, Meta(description="The route as planned now, for the public link to show. "
                                            "Sent while public is on, it replaces the snapshot and keeps the link.")] = None
    users: Annotated[list[int], Meta(max_length=saved_routes.MAX_SHARED_USERS, description="User ids to share it with by name (GET /api/team). "
                                     "Replaces the list; ids of people who cannot sign in, and your own, are left out.",
                                     extra={"error": f"at most {saved_routes.MAX_SHARED_USERS} people"})] = msgspec.field(default_factory=list)


@route(
    "POST /api/saved-routes/{route_id}/share", summary="Share a saved route",
    tag="Saved routes", errors=(400, 404),
    description="Set who may view one of your routes: people by name (they open it with its link, /r/<token>, or "
                "from Shared with me), and/or anyone at all, no sign-in, with its public link (send the route as planned in trip). "
                "Send no users and public false to make it private again.",
)
def share_saved_route(request: Request, body: ShareRoute) -> SavedRoute:
    store = get_store(request)
    people = [user_id for user_id in dict.fromkeys(body.users) if _can_share_with(store, user_id)]
    owner = _owner(request)
    try:
        if body.public is not None or body.trip is not None:
            public = body.public if body.public is not None else bool(saved_routes.get(store, owner, body.route_id).public_token)
            if public and body.trip is None and not saved_routes.get(store, owner, body.route_id).public_trip:
                raise Refused(400, "a public link needs the route as planned (trip)")
            trip = msgspec.to_builtins(body.trip) if body.trip is not None else None
            saved_routes.set_public(store, owner, body.route_id, public, trip)
        return _reply(saved_routes.set_share(store, owner, body.route_id, people), store.scope)
    except saved_routes.NotFound as error:
        raise Refused(404, str(error)) from None


def _can_share_with(store, user_id: int) -> bool:
    user = users.get_user(store, user_id)
    return user is not None and not user.disabled and not user.is_service


def _owner_name(store, user_id: int) -> str:
    user = users.get_user(store, user_id)
    return user.display_name if user is not None else ""


class SharedRoute(Reply):
    api_name: ClassVar[str] = "SharedRoute"
    route: SavedRoute
    owner_name: Annotated[str, Meta(description="Who it belongs to.")]
    mine: Annotated[bool, Meta(description="It is your own route.")]


class SharedRoutesReply(Paged):
    routes: list[SharedRoute]


@route(
    "GET /api/shared-routes", summary="Routes shared with you",
    tag="Saved routes",
    description="Other people's routes they shared with you by name, most recently changed first, a page at a time. "
                "Routes shared only by link are not listed; open their link.",
)
def list_shared_routes(request: Request, body: Page) -> SharedRoutesReply:
    store = get_store(request)
    me = _owner(request)
    rows = [SharedRoute(route=_reply(route, store.scope, owner=False), owner_name=_owner_name(store, route.owner_id), mine=False)
            for route in saved_routes.shared_with(store, me)]
    page = cut_page(rows, body)
    return SharedRoutesReply(routes=page.pop("rows"), **page)


class TokenPath(RequestType):
    token: Annotated[str, PATH, Meta(max_length=64, description="The token from the route's link, /r/<token>.")]


class PublicTokenPath(RequestType):
    token: Annotated[str, PATH, Meta(max_length=80, description="What follows /v/ in the route's public link: <instance>.<token>.")]


def _public_store(request: Request, token: str) -> tuple[Store, str]:
    """The database a public link's token names, bound to the request, and the
    token itself. An unknown, archived or offline instance, or control, is
    the same 404 as a wrong token."""
    scope, _, raw = token.rpartition(".")
    if scope == instances.CONTROL_SCOPE or (scope and not instances.valid_iid(scope)):
        raise Refused(404, "no such route, or its public link is off")
    try:
        return security.bind_scope(request, scope), raw
    except instances.InstanceError:
        raise Refused(404, "no such route, or its public link is off") from None


@route(
    "GET /api/shared-routes/{token}", summary="A route by its link",
    tag="Saved routes", errors=(404,),
    description="The route behind a link, if it is yours or shared with you by name, to plan it again. "
                "A route not shared with you answers 404, the same as no route.",
)
def get_shared_route(request: Request, body: TokenPath) -> SharedRoute:
    store = get_store(request)
    me = _owner(request)
    try:
        route = saved_routes.find_by_token(store, body.token, me)
    except saved_routes.NotFound as error:
        raise Refused(404, str(error)) from None
    mine = route.owner_id == me
    return SharedRoute(route=_reply(route, store.scope, owner=mine), owner_name=_owner_name(store, route.owner_id), mine=mine)


def plan_body(route: saved_routes.SavedRoute, usable: Callable[[str], bool]) -> dict[str, Any]:
    """A saved route as POST /api/route takes it, the way the planner opens it
    (Planner.bodyFor in planner.js): its points and options, its sources that
    this person may use (else our own router), and the other engines when a
    point is off our map."""
    options = route.options or {}
    backroads = options.get("backroads", True) is not False
    picked = [source for source in (options.get("sources") or [OURS]) if source == OURS or usable(source)] or [OURS]
    body: dict[str, Any] = {
        "waypoints": [{"lat": point["lat"], "lon": point["lon"]} for point in route.waypoints],
        "penalty": options.get("penalty", 8.0) if backroads else 1,
        "road_rules": options.get("road_rules") or {},
        "road_factors": options.get("road_factors"),
        "compare_fastest": False,
        "sources": picked,
        "alternatives": options.get("alternatives") or 1,
        "off_map": "engines",
    }
    for legacy in ("secondary_is_main", "allow_unpaved"):
        if options.get(legacy) is not None:
            body[legacy] = options[legacy]
    loop = options.get("loop")
    if loop:
        body["loop"] = loop
        stop = route.waypoints[1] if loop.get("start") == "stop" and len(route.waypoints) > 1 else None
        body["waypoints"] = [{"lat": stop["lat"], "lon": stop["lon"]}] if stop else []
    if options.get("shape"):
        body["shape"] = [{"lat": point["lat"], "lon": point["lon"], "leg": point["leg"]} for point in options["shape"]]
    lock = options.get("lock")
    if lock:
        body["waypoints"] = [{"lat": point["lat"], "lon": point["lon"]} for point in lock["middle"]]
        body["keep"] = lock["keep"]
        body.pop("loop", None)
    if options.get("follow"):
        body["follow"] = options["follow"]
        for gone in ("loop", "shape", "keep"):
            body.pop(gone, None)
    return body


@route(
    "GET /api/shared-routes/{token}/plan", summary="Plan a route by its link",
    tag="Saved routes", errors=(400, 404, 503),
    description="Plans the route behind a link again, from its own points and options, exactly as opening it in "
                "the planner does, and answers what POST /api/route would. For anyone who may open the link (its "
                "owner, or someone it was shared with by name), viewers and view links included: it is how they "
                "open and navigate a saved route, since they may not plan routes of their own. "
                "A route not shared with you answers 404, the same as no route.",
)
def plan_shared_route(request: Request, body: TokenPath) -> PlanRouteReply:
    store = get_store(request)
    try:
        found = saved_routes.find_by_token(store, body.token, _owner(request))
    except saved_routes.NotFound as error:
        raise Refused(404, str(error)) from None
    access = access_of(request)
    try:
        trip = msgspec.convert(plan_body(found, access.usable), PlanRoute)
    except msgspec.ValidationError as error:
        raise Refused(400, f"this saved route can no longer be planned: {error}") from None
    return plan_trip(request, trip)


# --- public links (no sign-in) ------------------------------------------------------

class PublicRoute(Reply):
    api_name: ClassVar[str] = "PublicRoute"
    name: str
    owner_name: Annotated[str, Meta(description="Who shared it.")]
    trip: PublicTrip


@route(
    "GET /api/public-routes/{token}", summary="A route by its public link",
    tag="Saved routes", errors=(404,), access=PUBLIC,
    description="The route behind a public link (/v/<token>), for anyone, signed in or not: its name, who shared it, "
                "and the route as planned when it was shared. Nothing else about it (no options), and nothing is planned. "
                "A link that was turned off, or a deleted route, answers 404.",
)
def get_public_route(request: Request, body: PublicTokenPath) -> PublicRoute:
    store, token = _public_store(request, body.token)
    try:
        route = saved_routes.find_public(store, token)
    except saved_routes.NotFound as error:
        raise Refused(404, str(error)) from None
    return PublicRoute(name=route.name, owner_name=_owner_name(store, route.owner_id),
                       trip=msgspec.convert(route.public_trip, PublicTrip))
