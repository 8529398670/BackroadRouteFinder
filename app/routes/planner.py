"""The route planner's API: plan a route, search for a place, the router's
state, and each person's planner defaults. The router itself is app/routing/;
this module only turns HTTP into calls to it and back."""
from __future__ import annotations

import json
import math
import time
from typing import Annotated, ClassVar, Literal

import msgspec
from msgspec import Meta
from starlette.requests import Request

from app.apidocs import QUERY, NoInput, Reply, route
from app.apidocs import Request as RequestType
from app.core.db import Store
from app.core.security import actor_from, manager_from
from app.models import saved_routes
from app.models.users import get_owner_id
from app.routes.helpers import Refused, get_config, get_store
from app.models import provider_keys
from app.routing import classes, costs, geocode, loop, maplinks, match, regions, router, sources, steps
from app.routing import maps as map_set
from app.routing.providers import ENGINES, OURS
from app.routing.search import NoRoute
from app.routing.snap import Snap

MAX_WAYPOINTS = 10
# Nudges: shape points a route is pulled through, and every point a plan
# drives through at most (the most some engines take in one request).
MAX_SHAPE = 12
MAX_POINTS = 25
MAX_KEEP_POINTS = 20000
SOURCE_IDS = (OURS, *ENGINES)

Source = Annotated[str, Meta(pattern="^(" + "|".join(SOURCE_IDS) + ")$", description="ours, or another engine: " + ", ".join(ENGINES) + ".",
                             extra={"error": "unknown source"})]
Combine = Annotated[str, Meta(pattern="^(best|all)$", description="Older than alternatives: best is 1 route, all is up to 36. Ignored when alternatives is given.",
                              extra={"error": "combine must be best or all"})]
Alternatives = Annotated[int, Meta(ge=1, le=36, description="How many routes to offer, best first: the best and up to this many less one alternatives on different roads.",
                                   extra={"error": "alternatives must be 1-36"})]

Penalty = Annotated[float, Meta(ge=1, le=100, description="How many times over a minute on a main road counts. 1 is the plain fastest route.", extra={"error": "penalty must be 1-100"})]

RuleKey = Literal["interstate", "us_highway", "state_route", "county_road", "local", "service", "track", "unpaved", "restricted"]
RuleValue = Literal["use", "avoid", "never"]
assert RuleKey.__args__ == classes.RULE_KEYS  # type: ignore[attr-defined]
RoadRules = Annotated[dict[RuleKey, RuleValue], Meta(
    description="What to do with each road type: use it, avoid it (each minute on it counts penalty times over), or "
    "never (only when there is no other way). Categories: interstate, us_highway, state_route, county_road, local, "
    "service, track; and any road that is unpaved or restricted (private, permit or farm access). Types left out take "
    "the defaults in GET /api/routing/status.",
    extra={"error": "road_rules: each road type is use, avoid or never"})]
RoadFactors = Annotated[dict[RuleKey, Annotated[float, Meta(ge=1, le=100)]], Meta(
    description="Avoid strengths of their own, by road type: how many times over a minute on that type counts when "
    "its rule is avoid (unpaved: 2 makes gravel count double however high the penalty). Types left out count the "
    "penalty. Left out altogether: the defaults in GET /api/routing/status.",
    extra={"error": "road_factors: each strength is 1-100"})]
LegacySecondary = Annotated[bool | None, Meta(description="Deprecated, use road_rules: false is state_route use.")]
LegacyUnpaved = Annotated[bool | None, Meta(description="Deprecated, use road_rules: true is unpaved and track use.")]


class RingEdit(Reply):
    api_name: ClassVar[str] = "RingEdit"
    api_doc: ClassVar[str] = "A change to one of a loop's ring points: dropped, or moved to lat/lon."
    sector: Annotated[int, Meta(ge=0, le=7, description="The ring point's sector, as ring_sectors gives it (0 due north, on clockwise).")]
    drop: Annotated[bool, Meta(description="Leave this ring point out.")] = False
    lat: Annotated[Annotated[float, Meta(ge=-90, le=90)] | None, Meta(description="Where the point goes instead (with lon), when not dropped.")] = None
    lon: Annotated[Annotated[float, Meta(ge=-180, le=180)] | None, Meta(description="Its longitude.")] = None


class LoopSpec(Reply):
    api_name: ClassVar[str] = "Loop"
    api_doc: ClassVar[str] = "A round trip circling a center at about radius miles, or radius minutes of fastest driving from it."
    center_lat: Annotated[float, Meta(ge=-90, le=90)]
    center_lon: Annotated[float, Meta(ge=-180, le=180)]
    radius: Annotated[float, Meta(ge=0.5, le=200, extra={"error": "radius must be 0.5-200"})]
    unit: Annotated[Literal["mi", "min"], Meta(description="mi: a circle of that radius; min: as far as that many minutes of the fastest drive reach.")] = "mi"
    start: Annotated[Literal["center", "ring", "stop"], Meta(
        description="center: out from the center and back; ring: on the circle itself; stop: from the first waypoint and back to it.")] = "center"
    direction: Annotated[Literal["cw", "ccw"], Meta(description="Clockwise or anticlockwise round the ring.")] = "cw"
    points: Annotated[Annotated[int, Meta(ge=4, le=8)] | None, Meta(description="How many points the ring has (4-8); left out, routing.loop_points.")] = None
    reuse: Annotated[Annotated[float, Meta(ge=1, le=10)] | None, Meta(description="How many times over a road already driven counts on the "
                                                                    "rest of the loop (1-10; 1 lets it double back); left out, routing.loop_reuse.")] = None
    edits: Annotated[Annotated[list[RingEdit], Meta(max_length=8)] | None, Meta(description="Ring points dropped or moved, by sector.")] = None


def rules_of(request: Request, road_rules: dict | None, secondary_is_main: bool | None = None, allow_unpaved: bool | None = None) -> dict[str, str]:
    """Every road type's rule: the ones given, the server's defaults for the rest."""
    return costs.rules_from_legacy({"road_rules": road_rules or {}, "secondary_is_main": secondary_is_main, "allow_unpaved": allow_unpaved},
                                   base=default_rules(request))


def factors_of(request: Request, road_factors: dict | None) -> dict[str, float]:
    """The avoid strengths: the ones given (all of them, when given), else the server's."""
    return costs.clean_factors(default_factors(request) if road_factors is None else road_factors)


class Point(Reply):
    api_name: ClassVar[str] = "Point"
    lat: Annotated[float, Meta(ge=-90, le=90)]
    lon: Annotated[float, Meta(ge=-180, le=180)]


class Via(Reply):
    api_name: ClassVar[str] = "Via"
    api_doc: ClassVar[str] = "A road the route follows, in order. An empty name is a road with no name in the map."
    name: str
    main: bool
    meters: float
    seconds: float


class Run(Reply):
    api_name: ClassVar[str] = "Run"
    api_doc: ClassVar[str] = "A stretch of the line that is all main road or all backroad, as [lat, lon] pairs."
    main: bool
    coords: list[list[float]]


class Step(Reply):
    api_name: ClassVar[str] = "Step"
    api_doc: ClassVar[str] = ("A turn-by-turn step: what to do at a point on the line, worked out from the line and the roads "
                              "it follows, then how far and how long to the next step.")
    type: Annotated[str, Meta(description="depart, turn, continue (straight on onto another road), waypoint (a stop), arrive, "
                                          "roundabout, off_ramp, on_ramp, merge or fork.")]
    modifier: Annotated[str, Meta(description="For turn, continue and the maneuvers: straight, slight_left, left, sharp_left, "
                                              "slight_right, right, sharp_right or uturn (a roundabout: the way out against the "
                                              "way in); empty otherwise.")]
    road: Annotated[str, Meta(description="The road driven after this step; empty when it has no name.")]
    lat: float
    lon: float
    along_m: Annotated[float, Meta(description="Metres from the start of the line.")]
    meters: Annotated[float, Meta(description="To the next step.")]
    seconds: Annotated[float, Meta(description="To the next step.")]
    exit: Annotated[int, Meta(description="For roundabout: which exit to take, counting from 1; 0 otherwise.")] = 0
    ref: Annotated[str, Meta(description="The exit number on the sign (off_ramp, fork); empty when unknown.")] = ""
    toward: Annotated[str, Meta(description="Route numbers and places on the sign; empty when unknown.")] = ""


class PlannedRoute(Reply):
    api_name: ClassVar[str] = "PlannedRoute"
    kind: Annotated[str, Meta(description="backroads, or fastest for the plain fastest route.")]
    source: Annotated[str, Meta(description="Who planned it: ours, or another engine's id.")]
    source_name: str
    also: Annotated[list[str], Meta(description="Other sources that found the same roads.")]
    compare: Annotated[bool, Meta(description="The plain fastest route on our map, shown for comparison (always last).")]
    estimated: Annotated[bool, Meta(description="Planned by another engine: the time is its own, the main-road share is measured on our map.")]
    off_map_meters: Annotated[float, Meta(description="Of meters: not on our map (outside it, or roads it leaves out), counted as backroad.")]
    score: Annotated[float, Meta(description="seconds plus (penalty - 1) times main_seconds: lower is better.")]
    seconds: float
    meters: float
    main_seconds: float
    main_meters: float
    unpaved_meters: float
    delay_seconds: Annotated[float, Meta(description="Of seconds: turning, and waiting at traffic signals and stop signs.")]
    runs: list[Run]
    via: list[Via]
    steps: Annotated[list[Step], Meta(description="Turn-by-turn steps along the line, depart first and arrive last.")] = msgspec.field(default_factory=list)
    rank: Annotated[int, Meta(description="Its place among its source's own answers: 0 the source's best, then its alternatives.")] = 0


def _maps(request: Request) -> map_set.MapSet:
    return request.app.state.maps


# A loop reaches about this far per minute of its radius (unit min).
LOOP_METRES_PER_MINUTE = 1600.0


def _route_points(body: "PlanRoute") -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """The points a plan's map must have roads near, and the corners of the
    area a loop may reach (which a map should hold too, if one does)."""
    if body.follow is not None:
        line = body.follow.coords
        return [(p.lat, p.lon) for p in body.follow.trip] or [(line[0][0], line[0][1]), (line[-1][0], line[-1][1])], []
    points = [(p.lat, p.lon) for p in body.waypoints] + [(p.lat, p.lon) for p in body.shape]
    if body.keep is not None and body.keep.coords:
        points += [(body.keep.coords[0][0], body.keep.coords[0][1]), (body.keep.coords[-1][0], body.keep.coords[-1][1])]
    extent: list[tuple[float, float]] = []
    if body.loop is not None:
        spec = body.loop
        points.insert(0, (spec.center_lat, spec.center_lon))
        reach = spec.radius * (map_set.METRES_PER_DEGREE / 69.17 if spec.unit == "mi" else LOOP_METRES_PER_MINUTE)
        dlat = reach / map_set.METRES_PER_DEGREE
        dlon = dlat / max(0.1, math.cos(math.radians(spec.center_lat)))
        extent = [(spec.center_lat + a * dlat, spec.center_lon + b * dlon) for a in (-1, 1) for b in (-1, 1)]
    return points, extent


def _no_map(request: Request, body: "PlanRoute", options: costs.Options, picked: list[str], count: int,
            points: list[tuple[float, float]], max_snap: float) -> "PlanRouteReply":
    """No one map has roads near every point. A trip whose points each lie on
    some area's map gets a joined map of them queued; meanwhile (and when no
    map covers a point at all) the other engines plan it, if the request lets
    them (off_map=engines), else it is refused."""
    maps = _maps(request)
    routing = get_config(request).file.routing
    building = ""
    if points and routing.join_max_mb > 0 and map_set.can_build():
        areas, _why = maps.join_for(points, max_snap, routing.join_max_mb)
        if areas:
            map_set.queue_join(request.app.state.map_tasks, maps, areas)
            building = ", ".join(regions.name_of(a) for a in areas)
    plain = body.follow is None and body.keep is None and body.loop is None
    if body.off_map == "engines" and plain:
        partial = maps.partial(points, max_snap)
        reply = _plan_off_map(request, partial[1] if partial else None, body, options, picked, count)
        reply.building = building
        return reply
    if building:
        raise Refused(400, f"the points are on different maps: a joined map of {building} is being built for this trip; "
                      "try again in a few minutes", field="waypoints", off_map=True, building=building)
    if not maps.has_maps():
        raise Refused(400, "no map has been built yet: the owner can download and build one on the Map data screen",
                      field="waypoints", off_map=True)
    for index, point in enumerate(points[:len(body.waypoints)] if plain else points):
        if maps.partial([point], max_snap) is None:
            raise Refused(400, f"point {index + 1} is not near a road on any map built so far", field="waypoints",
                          index=index, off_map=True)
    raise Refused(400, "the points are on different maps, and none holds them all", field="waypoints", off_map=True)


# --- plan --------------------------------------------------------------------

class ShapePoint(Reply):
    api_name: ClassVar[str] = "ShapePoint"
    api_doc: ClassVar[str] = "A nudge: a point the route is pulled through, on one leg, without being a stop."
    lat: Annotated[float, Meta(ge=-90, le=90)]
    lon: Annotated[float, Meta(ge=-180, le=180)]
    leg: Annotated[int, Meta(ge=0, description="The leg it is on: 0 from the first point driven through to the next, and so on "
                                               "(with a loop, between the points it drives through, as snapped lists them).")]


class Keep(Reply):
    api_name: ClassVar[str] = "Keep"
    api_doc: ClassVar[str] = ("A locked route: its line, of which everything before coords[start] and after coords[end] stays as it "
                              "is. Only the middle is planned again, from waypoints' first point to its last.")
    coords: Annotated[list[Annotated[list[float], Meta(min_length=2, max_length=2)]], Meta(
        min_length=2, max_length=MAX_KEEP_POINTS, description="The route's whole line as [lat, lon] pairs, in driving order.")]
    seconds: Annotated[float, Meta(ge=0, description="The whole route's time when it was locked; the frozen parts take their share.")]
    start: Annotated[int, Meta(ge=0, description="Index in coords where the open middle begins.")]
    end: Annotated[int, Meta(ge=0, description="Index in coords where the open middle ends.")]
    trip: Annotated[list[Point], Meta(max_length=MAX_POINTS, description="The trip's own points, start to end, for the fastest route to compare with.")] = msgspec.field(default_factory=list)


class Follow(Reply):
    api_name: ClassVar[str] = "Follow"
    api_doc: ClassVar[str] = ("A route drawn by hand from other routes (switching onto another route at a fork): "
                              "the whole line is driven as given and only measured on our map, not planned.")
    coords: Annotated[list[Annotated[list[float], Meta(min_length=2, max_length=2)]], Meta(
        min_length=2, max_length=MAX_KEEP_POINTS, description="The line as [lat, lon] pairs, in driving order.")]
    seconds: Annotated[Annotated[float, Meta(ge=0)] | None, Meta(description="Its time, from the routes it was made of; null times it at our own speeds.")] = None
    trip: Annotated[list[Point], Meta(max_length=MAX_POINTS, description="The trip's own points, start to end: its stops, "
                                      "and the fastest route to compare with.")] = msgspec.field(default_factory=list)


class PlanRoute(RequestType):
    waypoints: Annotated[list[Point], Meta(max_length=MAX_POINTS, description=f"Start, any stops, destination, in order (2-{MAX_WAYPOINTS}). "
                                           "With a loop: none, or the start alone for start=stop. With keep: the open middle's points, "
                                           f"from its first to its last (up to {MAX_POINTS}).", extra={"error": f"give 2-{MAX_WAYPOINTS} points"})] = msgspec.field(default_factory=list)
    penalty: Penalty = 8.0
    road_rules: RoadRules = msgspec.field(default_factory=dict)
    road_factors: RoadFactors | None = None
    secondary_is_main: LegacySecondary = None
    allow_unpaved: LegacyUnpaved = None
    loop: Annotated[LoopSpec | None, Meta(description="Plan a loop round a center instead of a trip through the waypoints.")] = None
    compare_fastest: Annotated[bool, Meta(description="Also plan the plain fastest route, for comparison.")] = True
    sources: Annotated[list[Source], Meta(min_length=1, max_length=len(SOURCE_IDS), description="Who to ask: our own router and/or other engines.",
                                          extra={"error": "pick at least one source"})] = msgspec.field(default_factory=lambda: [OURS])
    combine: Combine = "best"
    alternatives: Annotated[Alternatives | None, Meta(description="How many routes to offer, best first (1-36). Left out: 1 with combine=best, the most with combine=all.")] = None
    shape: Annotated[list[ShapePoint], Meta(max_length=MAX_SHAPE, description=f"Nudges: points every route is pulled through (up to {MAX_SHAPE}).",
                                            extra={"error": f"at most {MAX_SHAPE} nudges"})] = msgspec.field(default_factory=list)
    keep: Annotated[Keep | None, Meta(description="Lock a route's ends and plan only its middle again (not with a loop).")] = None
    follow: Annotated[Follow | None, Meta(description="Drive this exact line instead of planning one (no loop, keep or nudges); "
                                          "waypoints are ignored.")] = None
    off_map: Annotated[Literal["refuse", "engines"], Meta(
        description="When a point (or nudge) has no road on our map near it: refuse (400), or engines -- plan the trip "
        "with the other engines alone, through the points as given (the picked ones, else every usable one). Only for a "
        "plain trip, not a loop, keep or follow.", extra={"error": "off_map must be refuse or engines"})] = "refuse"


class Problem(Reply):
    api_name: ClassVar[str] = "SourceProblem"
    api_doc: ClassVar[str] = "A source that gave no route this time, and why."
    source: str
    source_name: str
    message: str


class PlanRouteReply(Reply):
    routes: list[PlannedRoute]
    problems: list[Problem]
    snapped: Annotated[list[Point], Meta(description="Where each waypoint met the road (with a loop: every point it drives through), nudges included.")]
    shape: Annotated[list[bool], Meta(description="For each point in snapped: whether it is a nudge (shape) rather than a waypoint.")]
    ring: Annotated[list[Point], Meta(description="With a loop: the ring's points, in driving order.")]
    ring_sectors: Annotated[list[int], Meta(description="With a loop: each ring point's sector, for LoopSpec.edits.")]
    road_rules: Annotated[dict[str, str], Meta(description="The road rules the plan used, every type filled in.")]
    road_factors: Annotated[dict[str, float], Meta(description="The avoid strengths the plan used; types left out counted the penalty.")]
    milliseconds: int
    off_map: Annotated[bool, Meta(description="Planned by the other engines alone, since a point is off our map (PlanRoute.off_map).")] = False
    map: Annotated[str, Meta(description="The map it was planned on (empty with off_map).")] = ""
    building: Annotated[str, Meta(description="With off_map: the areas a joined map is being built from for this trip, "
                                  "named; our router plans it once that is ready.")] = ""


def source_name(source: str) -> str:
    return "Our map" if source == OURS else ENGINES[source].name


def engine_urls(request: Request) -> dict[str, str]:
    providers = get_config(request).file.providers
    return {engine_id: getattr(providers, engine.url_key) for engine_id, engine in ENGINES.items() if engine.url_key}


def is_owner(request: Request) -> bool:
    """The owner: in control, or as the seat in an instance (the seat is
    each instance's owner), by session or key."""
    actor = actor_from(request)
    return actor is not None and actor.user.id == get_owner_id(get_store(request))


def control_store(request: Request) -> Store:
    """control.db, where the whole server's routing engine key policy and any
    shared key config.yaml could not take are kept (app/models/provider_keys.py).
    Nothing of an instance is ever read from it."""
    return manager_from(request).control


def access_of(request: Request) -> sources.Access:
    """The engines as the signed-in person may use them: their own keys, and
    the owner's shared ones where the policy lets them (provider_keys.effective)."""
    cfg = get_config(request)
    store = get_store(request)
    actor = actor_from(request)
    owner = is_owner(request)
    control = control_store(request)
    shared = provider_keys.get_all(control, cfg.file, store)
    own = provider_keys.get_user_keys(store, actor.user.id) if actor is not None else {}
    policy = provider_keys.get_policy(control)
    keys, _ = provider_keys.effective(shared, own, policy, owner)
    own_required = frozenset() if owner else frozenset(e for e, mode in policy.items() if mode == provider_keys.OWN)
    return sources.Access(keys=keys, urls=engine_urls(request), timeout=float(cfg.file.providers.timeout_s), own_required=own_required)


def google_key(request: Request) -> str:
    """The Google key this person may use, theirs or the shared one; "" for none."""
    return access_of(request).keys.get("google", "")


@route(
    "POST /api/route", summary="Plan a route",
    tag="Planner", errors=(400, 503),
    description="The route through the waypoints that keeps time on main roads down: each minute on a "
    "road type its road_rules avoid counts penalty times over (or the type's own strength in road_factors). "
    "Times include turns, traffic signals and stop signs (delay_seconds). "
    "sources picks who plans: our own router (ours) and/or other engines (see GET /api/routing/status), "
    "each asked for its backroads route and alternatives (our own router plans its own alternatives on "
    "different roads). Every route is measured on our map and scored the same way, and the best "
    "alternatives routes come back, best first. Plans are cached for 15 minutes. A source that "
    "fails is listed in problems and the rest still answer. "
    "With compare_fastest, the plain fastest route on our map comes last (compare=true). A waypoint with "
    "no road within routing.max_snap_m is refused with its index.",
)
def plan_route(request: Request, body: PlanRoute) -> PlanRouteReply:
    return plan(request, body)


def plan(request: Request, body: PlanRoute) -> PlanRouteReply:
    """POST /api/route's work, also used to plan a saved route again by its
    link (GET /api/shared-routes/{token}/plan in saved_routes.py)."""
    cfg = get_config(request)
    options = costs.Options(penalty=body.penalty, rules=rules_of(request, body.road_rules, body.secondary_is_main, body.allow_unpaved),
                            factors=factors_of(request, body.road_factors))
    routing = cfg.file.routing
    picked = list(dict.fromkeys(body.sources))
    max_snap = cfg.file.routing.max_snap_m
    count = body.alternatives or (1 if body.combine == "best" else sources.MAX_ROUTES)
    _maps(request).configure(routing.open_maps, routing.map_idle_minutes)
    points, extent = _route_points(body)
    found = _maps(request).pick(points, max_snap, options, extent) if points else None
    if found is None:
        return _no_map(request, body, options, picked, count, points, max_snap)
    graph = found[1]
    ring: list = []
    ring_sectors: list[int] = []
    plain = body.follow is None and body.keep is None and body.loop is None
    try:
        shape_snaps = _snap_shape(graph, body.shape, max_snap, options)
    except Refused:
        if body.off_map == "engines" and plain:
            return _plan_off_map(request, graph, body, options, picked, count)
        raise
    try:
        if body.follow is not None:
            result = _plan_followed(graph, body, options, max_snap)
        elif body.keep is not None:
            result = _plan_kept(request, graph, body, options, picked, count, max_snap, shape_snaps)
        elif body.loop is not None:
            spec = body.loop
            if spec.start == "stop" and len(body.waypoints) != 1:
                raise Refused(400, "a loop from your own start takes that start as its one waypoint", field="waypoints")
            if spec.start != "stop" and body.waypoints:
                raise Refused(400, "a loop from its center or ring takes no waypoints", field="waypoints")
            start = (body.waypoints[0].lat, body.waypoints[0].lon) if body.waypoints else None
            circle = loop.plan(graph, (spec.center_lat, spec.center_lon), spec.radius, spec.unit, spec.start, spec.direction,
                               options, max_snap, start_point=start, count=spec.points or routing.loop_points,
                               edits=_ring_edits(spec.edits))
            ring = circle.ring
            ring_sectors = circle.sectors
            stops = _shaped(circle.stops, shape_snaps)
            result = sources.plan(graph, [(s.lat, s.lon) for s in stops], options, picked, count,
                                  body.compare_fastest, max_snap, access_of(request), snapped=stops,
                                  reuse_factor=spec.reuse if spec.reuse is not None else float(routing.loop_reuse))
        else:
            if not 2 <= len(body.waypoints) <= MAX_WAYPOINTS:
                raise Refused(400, f"give 2-{MAX_WAYPOINTS} points", field="waypoints")
            snapped = _shaped(router.snap_all(graph, [(p.lat, p.lon) for p in body.waypoints], max_snap, options), shape_snaps)
            result = sources.plan(graph, [(s.lat, s.lon) for s in snapped], options, picked, count,
                                  body.compare_fastest, max_snap, access_of(request), snapped=snapped)
    except router.PointOffNetwork as off:
        if body.off_map == "engines" and plain:
            return _plan_off_map(request, graph, body, options, picked, count)
        raise Refused(400, f"point {off.index + 1} is not near a road on the map ({off})", field="waypoints", index=off.index,
                      off_map=True) from None
    except NoRoute as error:
        raise Refused(400, str(error)) from None
    reply = _reply(result, shape_snaps, ring, ring_sectors, options, body)
    reply.map = found[0]
    return reply


def _plan_off_map(request: Request, graph, body: PlanRoute, options: costs.Options, picked: list[str], count: int) -> PlanRouteReply:
    """A trip our map does not cover, planned by the other engines alone
    (PlanRoute.off_map): the points and nudges as given, in driving order."""
    if not 2 <= len(body.waypoints) <= MAX_WAYPOINTS:
        raise Refused(400, f"give 2-{MAX_WAYPOINTS} points", field="waypoints")
    if len(body.waypoints) + len(body.shape) > MAX_POINTS:
        raise Refused(400, f"a route drives through at most {MAX_POINTS} points, nudges included", field="shape")
    points: list[sources.Spot] = []
    nudges: list[tuple[int, sources.Spot]] = []
    for index, waypoint in enumerate(body.waypoints):
        points.append(sources.Spot(waypoint.lat, waypoint.lon))
        for nudge in body.shape:
            if nudge.leg == index:
                at = sources.Spot(nudge.lat, nudge.lon, soft=True)
                points.append(at)
                nudges.append((nudge.leg, at))
    access = access_of(request)
    engines = [s for s in picked if s != OURS] or sources.default_engines(access)
    try:
        result = sources.plan_off_map(graph, points, options, engines, count, access)
    except NoRoute as error:
        raise Refused(400, f"off our map: {error}") from None
    reply = _reply(result, nudges, [], [], options, body)
    reply.off_map = True
    return reply


def _reply(result: sources.Plan, shape_snaps: list, ring: list, ring_sectors: list[int], options: costs.Options,
           body: PlanRoute) -> PlanRouteReply:
    nudges = {id(at) for _, at in shape_snaps}
    # The stops between start and end, for the steps: not on a loop's ring
    # (its points are only there to steer it) or a locked route's middle.
    if body.follow is not None:
        stops = [(p.lat, p.lon) for p in body.follow.trip[1:-1]]
    else:
        stops = [] if body.loop is not None or body.keep is not None else \
            [(s.lat, s.lon) for s in result.snapped[1:-1] if id(s) not in nudges]
    routes = [
        PlannedRoute(
            kind=choice.kind,
            source=choice.source,
            source_name=source_name(choice.source),
            also=choice.also,
            compare=choice.compare,
            rank=choice.rank,
            estimated=choice.estimated,
            off_map_meters=round(choice.off_map_meters, 1),
            score=round(choice.score, 1),
            seconds=round(choice.summary.seconds, 1),
            meters=round(choice.summary.meters, 1),
            main_seconds=round(choice.summary.main_seconds, 1),
            main_meters=round(choice.summary.main_meters, 1),
            unpaved_meters=round(choice.summary.unpaved_meters, 1),
            delay_seconds=round(choice.summary.delay_seconds, 1),
            runs=[Run(main=run.main, coords=run.coords) for run in choice.summary.runs],
            via=[Via(name=v.name, main=v.main, meters=round(v.meters, 1), seconds=round(v.seconds, 1)) for v in choice.summary.via],
            steps=[Step(**vars(step)) for step in steps.build(steps.flatten([run.coords for run in choice.summary.runs]),
                                                                choice.summary.via, choice.summary.seconds, stops,
                                                                marks=choice.summary.marks)],
        )
        for choice in result.routes
    ]
    problems = [Problem(source=p.source, source_name=source_name(p.source), message=p.message) for p in result.problems]
    snapped = [Point(lat=round(s.lat, 6), lon=round(s.lon, 6)) for s in result.snapped]
    is_shape = [id(s) in nudges for s in result.snapped]
    ring_points = [Point(lat=round(s.lat, 6), lon=round(s.lon, 6)) for s in ring]
    return PlanRouteReply(routes=routes, problems=problems, snapped=snapped, shape=is_shape, ring=ring_points, ring_sectors=ring_sectors, road_rules=options.rules,
                          road_factors=options.factors, milliseconds=result.milliseconds)


def _ring_edits(edits: list[RingEdit] | None) -> dict[int, tuple[float, float] | None]:
    """A loop's ring edits as loop.plan takes them: sector to new place, or None to drop."""
    out: dict[int, tuple[float, float] | None] = {}
    for edit in edits or []:
        if edit.drop:
            out[edit.sector] = None
        elif edit.lat is not None and edit.lon is not None:
            out[edit.sector] = (edit.lat, edit.lon)
        else:
            raise Refused(400, "a ring edit drops its point or gives lat and lon", field="loop")
    return out


def _snap_shape(graph, shape: list[ShapePoint], max_snap: float, options: costs.Options) -> list[tuple[int, object]]:
    """Each nudge on its road, with its leg."""
    if not shape:
        return []
    try:
        snaps = router.snap_all(graph, [(p.lat, p.lon) for p in shape], max_snap, options, soft=True)
    except router.PointOffNetwork as off:
        raise Refused(400, f"nudge {off.index + 1} is not near a road on the map ({off})", field="shape", index=off.index,
                      off_map=True) from None
    return [(p.leg, at) for p, at in zip(shape, snaps)]


def _shaped(points: list, shape_snaps: list[tuple[int, object]]) -> list:
    """The points driven through with the nudges put in; refuses a nudge on a
    leg that is not there, or too many points in all."""
    for index, (leg, _) in enumerate(shape_snaps):
        if leg >= len(points) - 1:
            raise Refused(400, f"nudge {index + 1} is on leg {leg + 1}, and the route has {len(points) - 1}", field="shape", index=index)
    if len(points) + len(shape_snaps) > MAX_POINTS:
        raise Refused(400, f"a route drives through at most {MAX_POINTS} points, nudges included", field="shape")
    return sources.with_shape(points, shape_snaps)


def _plan_kept(request: Request, graph, body: PlanRoute, options: costs.Options, picked: list[str], count: int,
               max_snap: float, shape_snaps: list) -> sources.Plan:
    """A locked route: the middle planned again through its points and
    nudges, the ends as they were, joined into each route."""
    keep = body.keep
    assert keep is not None
    if body.loop is not None:
        raise Refused(400, "a locked route takes its middle's points as waypoints, not a loop", field="loop")
    if not 0 <= keep.start < keep.end < len(keep.coords):
        raise Refused(400, "keep: start must come before end, both inside coords", field="keep")
    if len(body.waypoints) < 2:
        raise Refused(400, "a locked route's middle needs its first and last point", field="waypoints")
    snapped = _shaped(router.snap_all(graph, [(p.lat, p.lon) for p in body.waypoints], max_snap, options), shape_snaps)
    middle = sources.plan(graph, [(s.lat, s.lon) for s in snapped], options, picked, count, False, max_snap,
                          access_of(request), snapped=snapped)
    coords = [(float(c[0]), float(c[1])) for c in keep.coords]
    before, after, off_map = match.measure_parts(graph, coords, keep.seconds, costs.rating(graph, options), keep.start, keep.end)
    sources.splice(middle, before, after, off_map)
    if body.compare_fastest and options.penalty > 1 and len(keep.trip) >= 2:
        try:
            fastest = router.plan(graph, [(p.lat, p.lon) for p in keep.trip], options, True, max_snap, chosen=False)
        except (router.PointOffNetwork, NoRoute):
            fastest = None
        if fastest is not None and fastest.routes:
            planned = fastest.routes[0]
            middle.routes.append(sources.Choice(OURS, "fastest", planned.summary, planned.summary.seconds, compare=True))
    return middle


def _plan_followed(graph, body: PlanRoute, options: costs.Options, max_snap: float) -> sources.Plan:
    """A line made by hand (switching onto other routes at forks): driven as
    given, measured on our map like another engine's line."""
    follow = body.follow
    assert follow is not None
    if body.loop is not None or body.keep is not None or body.shape:
        raise Refused(400, "a followed line takes no loop, lock or nudges", field="follow")
    began = time.monotonic()
    coords = [(float(c[0]), float(c[1])) for c in follow.coords]
    summary, off_map = match.measure(graph, coords, follow.seconds, costs.rating(graph, options))
    out = sources.Plan()
    out.routes.append(sources.Choice(OURS, "backroads", summary, sources.score(summary), off_map_meters=off_map))
    out.snapped = [Snap(segment=-1, along=0.0, lat=p.lat, lon=p.lon, distance=0.0) for p in follow.trip]
    if body.compare_fastest and options.penalty > 1 and len(follow.trip) >= 2:
        try:
            fastest = router.plan(graph, [(p.lat, p.lon) for p in follow.trip], options, True, max_snap, chosen=False)
        except (router.PointOffNetwork, NoRoute):
            fastest = None
        if fastest is not None and fastest.routes:
            planned = fastest.routes[0]
            out.routes.append(sources.Choice(OURS, "fastest", planned.summary, planned.summary.seconds, compare=True))
    out.milliseconds = int((time.monotonic() - began) * 1000)
    return out


# --- status ------------------------------------------------------------------

class SourceInfo(Reply):
    api_name: ClassVar[str] = "SourceInfo"
    api_doc: ClassVar[str] = "A source the planner can ask, and whether it can be asked now."
    id: str
    name: str
    usable: bool
    needs_key: bool
    why_not: Annotated[str, Meta(description="Why it cannot be asked, while usable is false.")]
    backroads: Annotated[str, Meta(description="How it stays off main roads.")]
    honours: Annotated[list[str], Meta(description="The road rules it can be told: freeways (interstate), major (us_highway, "
                                       "state_route), unpaved, tracks. The rest are still counted when its routes are scored.")]


def source_list(request: Request) -> list[SourceInfo]:
    access = access_of(request)
    out = [SourceInfo(id=OURS, name=source_name(OURS), usable=True, needs_key=False, why_not="",
                      backroads="Counts each minute on a main road penalty times over; turns and stops priced.",
                      honours=["freeways", "major", "unpaved", "tracks"])]
    for engine_id, engine in ENGINES.items():
        usable = access.usable(engine_id)
        out.append(SourceInfo(id=engine_id, name=engine.name, usable=usable, needs_key=engine.needs_key,
                              why_not="" if usable else access.why_not(engine_id), backroads=engine.backroads,
                              honours=sorted(engine.honours)))
    return out


class RoadType(Reply):
    api_name: ClassVar[str] = "RoadType"
    api_doc: ClassVar[str] = "A road type the planner's road_rules can name, and what it does with it by default."
    id: str
    flag: Annotated[bool, Meta(description="A property any road can have (unpaved, restricted), not a category of its own.")]
    default: str
    default_strength: Annotated[float | None, Meta(description="Its own avoid strength by default; null counts the penalty.")] = None


class MapBrief(Reply):
    api_name: ClassVar[str] = "MapBrief"
    api_doc: ClassVar[str] = "A map built so far: each route uses the smallest one with roads near all its points."
    name: str
    areas: Annotated[list[str], Meta(description="The areas it holds (slugs): one for an area's own map, several for a joined map.")]
    bbox: Annotated[list[float], Meta(description="[south, west, north, east].")]
    open: Annotated[bool, Meta(description="Opened now (it opens when a route first needs it).")]


class RoutingStatusReply(Reply):
    state: Annotated[str, Meta(description="ready once any map is built, else missing.")]
    error: str
    region: Annotated[str, Meta(description="The map shown first: the last one a route used.")]
    built_at: str
    nodes: int
    segments: int
    bbox: Annotated[list[float], Meta(description="[south, west, north, east] of the map shown first.")]
    place_search: Annotated[bool, Meta(description="Whether GET /api/geocode is available.")]
    default_penalty: float
    secondary_is_main: Annotated[bool, Meta(description="Deprecated: see road_types.")]
    loop_radius: Annotated[float, Meta(description="How the loop planner opens: radius, unit, ring points and reuse (routing.loop_*).")]
    loop_unit: str
    loop_points: int
    loop_reuse: float
    road_types: Annotated[list[RoadType], Meta(description="The road types road_rules names, in the order to show them, with the server's defaults.")]
    restricted_on_map: Annotated[bool, Meta(description="Whether the loaded map holds restricted roads (one built before them leaves them out).")]
    sources: Annotated[list[SourceInfo], Meta(description="Our router and the other engines, in the order to show them.")]
    maps: Annotated[list[MapBrief], Meta(description="Every map built so far.")] = msgspec.field(default_factory=list)
    building: Annotated[list[str], Meta(description="Maps being built or waiting to be (their task titles).")] = msgspec.field(default_factory=list)


def default_rules(request: Request) -> dict[str, str]:
    """routing.road_rules over the built-in defaults (and the old
    routing.secondary_is_main, where a config.yaml still sets it false)."""
    routing = get_config(request).file.routing
    rules = costs.full_rules(costs.parse_pairs(routing.road_rules, "routing.road_rules"))
    if routing.secondary_is_main is False:
        rules["state_route"] = costs.USE
    return rules


def default_factors(request: Request) -> dict[str, float]:
    routing = get_config(request).file.routing
    return costs.clean_factors({k: float(v) for k, v in costs.parse_pairs(routing.avoid_strength, "routing.avoid_strength").items()})


def road_types(request: Request) -> list[RoadType]:
    rules, factors = default_rules(request), default_factors(request)
    return [RoadType(id=key, flag=key in classes.FLAGS, default=rules[key], default_strength=factors.get(key))
            for key in classes.RULE_KEYS]


@route(
    "GET /api/routing/status", summary="The router's state",
    tag="Planner",
    description="Which maps are built and what they cover, and the server's planner defaults.",
)
def routing_status(request: Request, body: NoInput) -> RoutingStatusReply:
    maps = _maps(request)
    routing = get_config(request).file.routing
    shown = maps.shown()
    opened = set(maps.open_names())
    runner = request.app.state.map_tasks
    building = ([runner.task.title] if runner.busy() and runner.task is not None else []) + [t.title for t in runner.waiting]
    meta: dict = {}
    if shown is not None:
        try:
            meta = json.loads((shown.path / "meta.json").read_text())
        except (OSError, ValueError):
            meta = {}
    return RoutingStatusReply(
        state="ready" if shown is not None else "missing",
        error="; ".join(f"{name}: {why}" for name, why in maps.errors.items()),
        region=shown.name if shown is not None else "",
        built_at=meta.get("built_at", ""),
        nodes=meta.get("nodes", 0),
        segments=meta.get("segments", 0),
        bbox=meta.get("bbox", []),
        maps=[MapBrief(name=m.name, areas=m.areas, bbox=m.bbox, open=m.name in opened) for m in maps.maps.values()],
        building=building,
        place_search=routing.geocoder_url != "",
        default_penalty=float(routing.default_penalty),
        secondary_is_main=default_rules(request)["state_route"] != costs.USE,
        loop_radius=float(routing.loop_radius),
        loop_unit=routing.loop_unit,
        loop_points=routing.loop_points,
        loop_reuse=float(routing.loop_reuse),
        road_types=road_types(request),
        restricted_on_map="restricted_segments" in meta,
        sources=source_list(request),
    )


# --- place search ------------------------------------------------------------

class Geocode(RequestType):
    q: Annotated[str, QUERY, Meta(min_length=2, max_length=200, description="An address or place name.", extra={"error": "type 2-200 characters"})] = ""
    near: Annotated[str, QUERY, Meta(pattern=r"^$|^-?[0-9.]+,-?[0-9.]+,-?[0-9.]+,-?[0-9.]+$",
                                     description="south,west,north,east of the map in view: places there come first.",
                                     extra={"error": "near is south,west,north,east"})] = ""
    lang: Annotated[str, QUERY, Meta(pattern=r"^$|^[a-z]{2}$", description="Names in this language where known (e.g. en); empty: the local names.",
                                     extra={"error": "lang is a two-letter language code"})] = ""


class Place(Reply):
    api_name: ClassVar[str] = "Place"
    name: str
    lat: float
    lon: float


class GeocodeReply(Reply):
    places: list[Place]
    source: Annotated[Literal["google", "open"], Meta(description="Who answered: Google, whose name then has to be shown with the places, or routing.geocoder_url.")] = "open"


def find_places(request: Request, base: str, query: str, near: list[float], *, limit: int = 6, lang: str = "") -> tuple[list[geocode.Place], str]:
    """Places for a search, and who answered. Google for whoever has a key for
    it and has not picked another map; the Nominatim server at base for
    everyone else, and when Google refuses or finds nothing."""
    key = google_key(request) if actor_from(request) is not None and _stored(request, "map_source", MAP_SOURCES) == "google" else ""
    if key:
        try:
            if found := geocode.search_google(key, query, near, limit=limit, lang=lang):
                return found, "google"
        except geocode.GeocodeError as error:
            print(f"[search] {error}", flush=True)
    return geocode.search(base, query, near, limit=limit, lang=lang), "open"


@route(
    "GET /api/geocode", summary="Search for a place",
    tag="Planner", errors=(404, 503),
    description="Addresses and places matching q, anywhere, those in the map in view (near) first. The server asks "
    "Google when you have a Google key (your own or the shared one) and have not picked another map (map_source); "
    "otherwise, or when Google refuses or finds nothing, routing.geocoder_url, at most once a second for everyone "
    "together. 404 while place search is off.",
)
def search_places(request: Request, body: Geocode) -> GeocodeReply:
    if len(body.q.strip()) < 2:
        raise Refused(400, "type 2-200 characters", field="q")
    base = get_config(request).file.routing.geocoder_url
    if not base:
        raise Refused(404, "place search is switched off")
    near = [float(v) for v in body.near.split(",")] if body.near else []
    if not near:
        shown = _maps(request).shown()
        near = list(shown.bbox) if shown is not None else []
    try:
        found, source = find_places(request, base, body.q, near, lang=body.lang)
    except geocode.GeocodeError as error:
        raise Refused(503, str(error)) from None
    return GeocodeReply(places=[Place(name=p.name, lat=p.lat, lon=p.lon) for p in found], source=source)


# --- live navigation: a shared map link -> a destination -------------------------

class LiveResolve(RequestType):
    text: Annotated[str, Meta(min_length=1, max_length=2000, description="A Google Maps or Apple Maps link, or shared text containing one.",
                              extra={"error": "send 1-2000 characters"})]


class LiveResolveReply(Reply):
    lat: float
    lon: float
    label: Annotated[str, Meta(description="The place's name where the link or place search gave one; empty otherwise.")]


@route(
    "POST /api/live/resolve", summary="Turn a map link into a destination",
    tag="Planner", errors=(400, 404),
    description="Finds the point a Google Maps or Apple Maps link (or shared text with one in it) means. Short links "
    "are followed by the server, https and map hosts only. A link with a place name but no coordinates is looked up "
    "like GET /api/geocode (404 while place search is off, or when nothing is found); 400 when the text holds no "
    "map link or it could not be followed (not https, not a map site, too many redirects, unreachable).",
)
def live_resolve(request: Request, body: LiveResolve) -> LiveResolveReply:
    try:
        found = maplinks.resolve(body.text)
    except maplinks.MapLinkError as error:
        raise Refused(400, str(error), field="text") from None
    if found is None:
        raise Refused(400, "that is not a Google Maps or Apple Maps link", field="text")
    if isinstance(found, maplinks.Point):
        return LiveResolveReply(lat=found.lat, lon=found.lon, label=found.label)
    base = get_config(request).file.routing.geocoder_url
    if not base:
        raise Refused(404, "place search is switched off")
    shown = _maps(request).shown()
    near = list(shown.bbox) if shown is not None else []
    try:
        places, _ = find_places(request, base, found.text, near, limit=1)
    except geocode.GeocodeError:
        raise Refused(404, "the place in that link could not be looked up") from None
    if not places:
        raise Refused(404, "no place found")
    return LiveResolveReply(lat=places[0].lat, lon=places[0].lon, label=places[0].name)


# --- planner defaults ---------------------------------------------------------

LoopRadius = Annotated[float, Meta(ge=0.5, le=200, extra={"error": "loop_radius must be 0.5-200"})]
LoopUnit = Literal["mi", "min"]
LoopPoints = Annotated[int, Meta(ge=4, le=8, extra={"error": "loop_points must be 4-8"})]
LoopReuse = Annotated[float, Meta(ge=1, le=10, extra={"error": "loop_reuse must be 1-10"})]
MapLabels = Annotated[Literal["local", "english"], Meta(description="local: names as OpenStreetMap's map prints them; "
                                                        "english: Latin/English names above the local ones, and place search in English.")]
MapSource = Annotated[Literal["google", "open", "self", "public"], Meta(
    description="google: Google's map in the planner and Google's place search, for whoever has a Google key (their own or the shared "
    "one), and the open map otherwise; open: the map from OpenStreetMap's and OpenFreeMap's tile servers; self: the map from this "
    "server's own tiles, when the owner has cut them (/tiles/tiles.json); public: the name of the default before Google's map, "
    "read as google.")]
# The default first. "public" is not one: before Google's map it was saved with
# every other planner default whether or not anyone had picked it, so it does
# not say that someone wants the open map. "open" does.
MAP_SOURCES = ("google", "open", "self")

NavReturn = Annotated[Literal["recenter", "auto", "follow"], Meta(description="What navigation does after you move the map by hand. recenter: it stays "
                                                                 "until you tap Recenter; auto: it returns to the car after 10 seconds; "
                                                                 "follow: it keeps following the car at the angle you chose.")]


class PlannerPrefs(Reply):
    api_name: ClassVar[str] = "PlannerPrefs"
    backroads: Annotated[bool, Meta(description="Backroads mode on; off plans the plain fastest route.")] = True
    penalty: Penalty = 8.0
    road_rules: RoadRules = msgspec.field(default_factory=dict)
    road_factors: RoadFactors = msgspec.field(default_factory=dict)
    compare_fastest: bool = True
    sources: list[Source] = msgspec.field(default_factory=lambda: [OURS])
    combine: Combine = "best"
    alternatives: Alternatives = 5
    off_map_engines: Annotated[bool, Meta(description="Off our map, plan with the other engines alone (PlanRoute.off_map=engines).")] = True
    loop_radius: LoopRadius = 20.0
    loop_unit: LoopUnit = "mi"
    loop_points: LoopPoints = 6
    loop_reuse: LoopReuse = 3.0
    map_labels: MapLabels = "local"
    map_source: MapSource = "google"
    nav_return: NavReturn = "recenter"


class PrefsReply(Reply):
    prefs: PlannerPrefs
    saved: Annotated[bool, Meta(description="False while these are the server's defaults, not your own.")]


def _defaults(request: Request) -> PlannerPrefs:
    routing = get_config(request).file.routing
    return PlannerPrefs(penalty=float(routing.default_penalty), road_rules=default_rules(request), road_factors=default_factors(request),
                        alternatives=routing.alternatives,
                        loop_radius=float(routing.loop_radius), loop_unit=routing.loop_unit, loop_points=routing.loop_points,
                        loop_reuse=float(routing.loop_reuse))


@route(
    "GET /api/planner/prefs", summary="Your planner defaults",
    tag="Planner",
    description="How the planner opens for you: backroads on or off, the penalty, the road rules and their avoid "
    "strengths, and the loop settings. What you have not set yourself is the server's (config.yaml routing).",
)
def get_prefs(request: Request, body: NoInput) -> PrefsReply:
    return _prefs_reply(request)


def _prefs_reply(request: Request) -> PrefsReply:
    stored = saved_routes.get_prefs(get_store(request), actor_from(request).user.id)
    if not stored:
        return PrefsReply(prefs=_defaults(request), saved=False)
    defaults = _defaults(request)
    merged = {name: stored.get(name, getattr(defaults, name)) for name in PlannerPrefs.__struct_fields__}
    # Saved before road rules: their two toggles, as rules.
    merged["road_rules"] = costs.rules_from_legacy(stored, base=defaults.road_rules)
    merged["road_factors"] = costs.clean_factors(merged["road_factors"])
    merged["map_source"] = _map_source(merged["map_source"])
    return PrefsReply(prefs=msgspec.convert(merged, PlannerPrefs), saved=True)


class SetPrefs(RequestType):
    backroads: bool
    penalty: Penalty
    compare_fastest: bool
    sources: Annotated[list[Source], Meta(min_length=1, max_length=len(SOURCE_IDS), extra={"error": "pick at least one source"})] = msgspec.field(default_factory=lambda: [OURS])
    combine: Combine = "best"
    alternatives: Alternatives | None = None
    off_map_engines: bool = True
    road_rules: RoadRules = msgspec.field(default_factory=dict)
    road_factors: RoadFactors | None = None
    loop_radius: LoopRadius | None = None
    loop_unit: LoopUnit | None = None
    loop_points: LoopPoints | None = None
    loop_reuse: LoopReuse | None = None
    map_labels: MapLabels | None = None
    map_source: MapSource | None = None
    nav_return: NavReturn | None = None
    secondary_is_main: LegacySecondary = None
    allow_unpaved: LegacyUnpaved = None


@route(
    "POST /api/planner/prefs", summary="Change your planner defaults",
    tag="Planner",
    description="Save how the planner opens for you. Send the whole set; a loop setting or road_factors left out keeps the server's.",
)
def set_prefs(request: Request, body: SetPrefs) -> PrefsReply:
    defaults = _defaults(request)
    prefs = PlannerPrefs(backroads=body.backroads, penalty=body.penalty,
                         road_rules=rules_of(request, body.road_rules, body.secondary_is_main, body.allow_unpaved),
                         road_factors=factors_of(request, body.road_factors), compare_fastest=body.compare_fastest,
                         sources=list(dict.fromkeys(body.sources)), combine=body.combine,
                         alternatives=body.alternatives or defaults.alternatives, off_map_engines=body.off_map_engines,
                         loop_radius=body.loop_radius if body.loop_radius is not None else defaults.loop_radius,
                         loop_unit=body.loop_unit or defaults.loop_unit,
                         loop_points=body.loop_points or defaults.loop_points,
                         loop_reuse=body.loop_reuse if body.loop_reuse is not None else defaults.loop_reuse,
                         map_labels=body.map_labels or _stored(request, "map_labels", ("local", "english")),
                         map_source=_map_source(body.map_source or _stored(request, "map_source", MAP_SOURCES)),
                         nav_return=body.nav_return or _stored(request, "nav_return", ("recenter", "auto", "follow")))
    stored = msgspec.to_builtins(prefs)
    if not saved_routes.set_prefs(get_store(request), actor_from(request).user.id, stored):
        raise Refused.internal("planner prefs: the signed-in account has no record")
    return PrefsReply(prefs=prefs, saved=True)


def _map_source(value: object) -> str:
    return value if value in MAP_SOURCES else MAP_SOURCES[0]


def _stored(request: Request, name: str, allowed: tuple[str, ...]) -> str:
    """A map setting saved on its own (map-labels, map-source, nav-return), kept when the
    planner's defaults are saved without it; the first allowed is the default."""
    stored = saved_routes.get_prefs(get_store(request), actor_from(request).user.id) or {}
    return stored.get(name) if stored.get(name) in allowed else allowed[0]


class SetMapLabels(RequestType):
    map_labels: MapLabels


@route(
    "POST /api/planner/map-labels", summary="Change your map's labels",
    tag="Planner",
    description="Saves map_labels alone; the rest of your planner defaults stay as they are (the server's where you have saved none).",
)
def set_map_labels(request: Request, body: SetMapLabels) -> PrefsReply:
    store, user_id = get_store(request), actor_from(request).user.id
    stored = dict(saved_routes.get_prefs(store, user_id) or {})
    stored["map_labels"] = body.map_labels
    if not saved_routes.set_prefs(store, user_id, stored):
        raise Refused.internal("planner prefs: the signed-in account has no record")
    return _prefs_reply(request)


class SetMapSource(RequestType):
    map_source: MapSource


@route(
    "POST /api/planner/map-source", summary="Change where your map comes from",
    tag="Planner",
    description="Saves map_source alone: Google's map, the open map, or this server's own map tiles. The rest of your "
    "planner defaults stay as they are.",
)
def set_map_source(request: Request, body: SetMapSource) -> PrefsReply:
    store, user_id = get_store(request), actor_from(request).user.id
    stored = dict(saved_routes.get_prefs(store, user_id) or {})
    stored["map_source"] = _map_source(body.map_source)
    if not saved_routes.set_prefs(store, user_id, stored):
        raise Refused.internal("planner prefs: the signed-in account has no record")
    return _prefs_reply(request)


class SetNavReturn(RequestType):
    nav_return: NavReturn


@route(
    "POST /api/planner/nav-return", summary="Change what navigation does after you move the map",
    tag="Planner",
    description="Saves nav_return alone; the rest of your planner defaults stay as they are.",
)
def set_nav_return(request: Request, body: SetNavReturn) -> PrefsReply:
    store, user_id = get_store(request), actor_from(request).user.id
    stored = dict(saved_routes.get_prefs(store, user_id) or {})
    stored["nav_return"] = body.nav_return
    if not saved_routes.set_prefs(store, user_id, stored):
        raise Refused.internal("planner prefs: the signed-in account has no record")
    return _prefs_reply(request)


# --- recent places --------------------------------------------------------------

class RecentPlace(Reply):
    api_name: ClassVar[str] = "RecentPlace"
    name: Annotated[str, Meta(min_length=1, max_length=saved_routes.PLACE_NAME_MAX, extra={"error": "a place needs a name of up to 200 characters"})]
    lat: Annotated[float, Meta(ge=-90, le=90, extra={"error": "lat must be -90 to 90"})]
    lon: Annotated[float, Meta(ge=-180, le=180, extra={"error": "lon must be -180 to 180"})]
    used_at: Annotated[str, Meta(description="When it was last picked or saved (UTC, ISO 8601).")] = ""


class RecentPlacesReply(Reply):
    places: Annotated[list[RecentPlace], Meta(description=f"Newest first, at most {saved_routes.MAX_PLACES}.")]


class AddPlaces(RequestType):
    places: Annotated[list[RecentPlace], Meta(min_length=1, max_length=MAX_WAYPOINTS, extra={"error": f"send 1-{MAX_WAYPOINTS} places"})]


def _places_reply(places: list[dict]) -> RecentPlacesReply:
    return RecentPlacesReply(places=[msgspec.convert(p, RecentPlace) for p in places])


@route(
    "GET /api/planner/places", summary="Your recent places",
    tag="Planner",
    description="Places you picked from search and the stops of routes you saved or opened, newest first: "
    "the stop boxes offer them before a search.",
)
def get_places(request: Request, body: NoInput) -> RecentPlacesReply:
    return _places_reply(saved_routes.get_places(get_store(request), actor_from(request).user.id))


@route(
    "POST /api/planner/places", summary="Remember recent places",
    tag="Planner",
    description="Put these places at the front of your recent places, the first one first. One near a place "
    f"already kept (within {int(saved_routes.SAME_PLACE_M)} m) or with the same name takes its place; the oldest "
    f"go past {saved_routes.MAX_PLACES}. used_at is set by the server.",
)
def add_places(request: Request, body: AddPlaces) -> RecentPlacesReply:
    places = [{"name": p.name, "lat": p.lat, "lon": p.lon} for p in body.places]
    kept = saved_routes.add_places(get_store(request), actor_from(request).user.id, places)
    if kept is None:
        raise Refused.internal("recent places: the signed-in account has no record")
    return _places_reply(kept)


@route(
    "POST /api/planner/places/clear", summary="Forget your recent places",
    tag="Planner",
    description="Clear the list of recent places.",
)
def clear_places(request: Request, body: NoInput) -> RecentPlacesReply:
    if not saved_routes.clear_places(get_store(request), actor_from(request).user.id):
        raise Refused.internal("recent places: the signed-in account has no record")
    return RecentPlacesReply(places=[])
