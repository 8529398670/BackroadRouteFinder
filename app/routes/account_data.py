"""Everything one person keeps here, as one JSON file they can download and
load again: on another server, into another account, or back after a mistake.

What it holds: their saved routes, their planner defaults, their recent
places, their keyboard
shortcuts, their themes and their own routing engine API keys -- and in the
owner's file, the shared keys and who may use them as well -- so moving to a
new install needs no keys typed in again. That makes the file a secret: the
card says so. The shared keys and their policy are the whole server's, so
they go in and out only with the owner's own session (security.is_owner),
never with a key. Both routes live in an instance: in control, where there
are no saved routes or planner data, they answer 404. The owner's whole-server backup (app/core/backup.py) is a
different thing and is unchanged.

Loading merges rather than replaces where that is safe: a saved route that is
already here (same name, points and options) is skipped, so loading the same
file twice adds nothing; themes are added by id, and recent places go behind
the ones already here. Planner defaults and
shortcuts are single settings, so the file's replace the current ones when it
has them.
"""
from __future__ import annotations

import json
import re
from typing import Annotated, Any, ClassVar

import msgspec
from msgspec import Meta
from starlette.requests import Request

from app.apidocs import NoInput, Reply, route
from app.apidocs import Request as RequestType
from starlette.responses import Response

from app.core import security
from app.core.security import Guard, actor_from, in_control
from app.models import provider_keys, saved_routes, shortcuts, themes, to_iso, utc_now
from app.models.users import get_user
from app.routes.helpers import Refused, get_config, get_store, not_found
from app.core.logs import KIND_ADMIN
from app.routes.logs import audit
from app.routes.planner import PlannerPrefs, RecentPlace, control_store
from app.routes.providers import save_shared_key
from app.routes.saved_routes import RouteName, RouteOptions, RouteSummary, Waypoint, _options
from app.routing import costs
from app.routing.providers import ENGINES

FORMAT = "backroad-route-finder/1"
MAX_FILE_ROUTES = saved_routes.MAX_PER_USER


class InstanceOnly(Guard):
    """404 in control: a person's data here (saved routes, planner defaults,
    places, own keys) lives in an instance, and control.db holds none of it
    (spec INST-8). /api/account/ is open to control for the account itself."""

    statuses = (404,)

    def refuse(self, request: Request) -> Response | None:
        return not_found("not found") if in_control(request) else None


class ExportedRoute(Reply):
    api_name: ClassVar[str] = "ExportedRoute"
    name: RouteName
    waypoints: Annotated[list[Waypoint], Meta(max_length=10)]
    options: RouteOptions
    summary: RouteSummary = msgspec.field(default_factory=RouteSummary)
    created_at: str = ""


class AccountData(Reply):
    api_name: ClassVar[str] = "AccountData"
    format: Annotated[str, Meta(description=f"Always {FORMAT}.")] = FORMAT
    exported_at: str = ""
    saved_routes: Annotated[list[ExportedRoute], Meta(max_length=MAX_FILE_ROUTES)] = msgspec.field(default_factory=list)
    planner_prefs: Annotated[PlannerPrefs | None, Meta(description="Null: you had not set your own.")] = None
    recent_places: Annotated[Annotated[list[RecentPlace], Meta(max_length=saved_routes.MAX_PLACES)] | None, Meta(description="Your recent places, newest first.")] = None
    shortcuts: Annotated[dict[str, str] | None, Meta(description="The keyboard shortcuts you changed.")] = None
    themes: Annotated[list[dict[str, Any]] | None, Meta(description="Your own themes; null while you follow the server's.")] = None
    theme_id: str = ""
    api_keys: Annotated[dict[str, str] | None, Meta(description="Your own routing engine API keys: engine id -> key.")] = None
    shared_api_keys: Annotated[dict[str, str] | None, Meta(description="The owner's file only: the shared keys.")] = None
    shared_key_policy: Annotated[dict[str, str] | None, Meta(description="The owner's file only: engine id -> shared or own.")] = None


def _clean_keys(keys: dict[str, str] | None) -> dict[str, str]:
    """A file's keys, checked like the Settings screen checks a typed one."""
    out: dict[str, str] = {}
    for engine_id, key in (keys or {}).items():
        key = (key or "").strip() if isinstance(key, str) else ""
        if engine_id not in ENGINES or not ENGINES[engine_id].needs_key:
            continue
        if not re.fullmatch(r"[\x21-\x7e]{8,%d}" % provider_keys.MAX_KEY_LENGTH, key):
            raise Refused(400, f"api keys: the {engine_id} key is not a key (8-{provider_keys.MAX_KEY_LENGTH} characters, no spaces)", field="data")
        out[engine_id] = key
    return out


@route(
    "GET /api/account/export", summary="Download all your data",
    tag="Account", use=[InstanceOnly],
    description="Your saved routes, planner defaults, recent places, keyboard shortcuts, themes and routing engine API keys "
    "(the owner's also has the shared keys), as one file to keep or load into another account. Keep it private.",
)
def export_account(request: Request, body: NoInput) -> AccountData:
    store = get_store(request)
    cfg = get_config(request)
    user = actor_from(request).user
    record = get_user(store, user.id)
    owner = security.is_owner(request)
    routes = [
        ExportedRoute(name=r.name, waypoints=[Waypoint(**p) for p in r.waypoints], options=_options(r.options),
                      summary=RouteSummary(**r.summary), created_at=r.created_at)
        for r in reversed(saved_routes.list_routes(store, user.id))
    ]
    stored_prefs = saved_routes.get_prefs(store, user.id)
    prefs = None
    if stored_prefs:
        known = {k: v for k, v in stored_prefs.items() if k in PlannerPrefs.__struct_fields__}
        known["road_rules"] = costs.rules_from_legacy(stored_prefs)
        try:
            prefs = msgspec.convert(known, PlannerPrefs)
        except msgspec.ValidationError:
            prefs = None
    return AccountData(
        exported_at=to_iso(utc_now()),
        saved_routes=routes,
        planner_prefs=prefs,
        recent_places=[msgspec.convert(p, RecentPlace) for p in saved_routes.get_places(store, user.id)],
        shortcuts=dict(record.shortcuts) if record else {},
        themes=record.themes if record else None,
        theme_id=record.theme_id if record else "",
        api_keys=provider_keys.get_user_keys(store, user.id),
        shared_api_keys=provider_keys.get_all(control_store(request), cfg.file, store) if owner else None,
        shared_key_policy=provider_keys.get_policy(control_store(request)) if owner else None,
    )


class ImportAccount(RequestType):
    data: Annotated[AccountData, Meta(description="A file from GET /api/account/export.")]


class ImportReply(Reply):
    routes_added: int
    routes_skipped: int
    prefs_replaced: bool
    shortcuts_replaced: bool
    themes_added: int
    api_keys_restored: int = 0
    shared_keys_restored: int = 0
    places_added: int = 0


def _route_key(name: str, waypoints: list[dict], options: dict) -> str:
    """What makes two saved routes the same, for skipping duplicates. The
    options go through RouteOptions so a stored route and a file's compare
    alike."""
    clean = msgspec.to_builtins(_options(options))
    return json.dumps([saved_routes.clean_name(name), [[round(p["lat"], 6), round(p["lon"], 6), p.get("label", "")] for p in waypoints], clean],
                      sort_keys=True)


@route(
    "POST /api/account/import", summary="Load your data from a file",
    tag="Account", errors=(409,), use=[InstanceOnly],
    description="Merge a file from GET /api/account/export into your account. Saved routes already here are "
    "skipped and themes are added by id; planner defaults, shortcuts and API keys in the file replace yours. "
    "The owner's file also restores the shared keys and their policy, but only when the owner loads it.",
)
def import_account(request: Request, body: ImportAccount) -> ImportReply:
    data = body.data
    if data.format != FORMAT:
        raise Refused(400, f"not a {FORMAT} file", field="data")
    store = get_store(request)
    user_id = actor_from(request).user.id

    if data.shortcuts is not None:
        try:
            wanted_shortcuts = shortcuts.check(data.shortcuts)
        except shortcuts.ShortcutsError as invalid:
            raise Refused(400, f"shortcuts: {invalid}", field="data") from None
    own_keys = _clean_keys(data.api_keys)
    owner = security.is_owner(request)
    shared_keys = _clean_keys(data.shared_api_keys) if owner else {}
    current = get_user(store, user_id)
    if current is None:
        raise Refused.internal("import: the signed-in account has no record")
    merged_themes = None
    themes_added = 0
    if data.themes:
        base, own, seen = themes.mine(store, current.themes, current.themes_builtins)
        base = list(base or [])
        have = {t.get("id") for t in base}
        fresh = [t for t in data.themes if t.get("id") not in have]
        if fresh:
            try:
                merged_themes = themes.check(base + fresh)
            except themes.ThemesError as invalid:
                raise Refused(400, f"themes: {invalid}", field="data") from None
            themes_added = len(fresh)

    existing = saved_routes.list_routes(store, user_id)
    seen_keys = {_route_key(r.name, r.waypoints, r.options) for r in existing}
    room = saved_routes.MAX_PER_USER - len(existing)
    added = skipped = 0
    for item in data.saved_routes:
        waypoints = [{"lat": p.lat, "lon": p.lon, "label": p.label} for p in item.waypoints]
        if item.options.loop is None and len(waypoints) < 2:
            skipped += 1
            continue
        options = msgspec.to_builtins(item.options)
        options["road_rules"] = costs.rules_from_legacy(options)
        options.pop("secondary_is_main", None)
        options.pop("allow_unpaved", None)
        key = _route_key(item.name, waypoints, options)
        if key in seen_keys:
            skipped += 1
            continue
        if room <= 0:
            raise Refused(409, f"at most {saved_routes.MAX_PER_USER} saved routes: {added} were added before the limit")
        saved_routes.create(store, user_id, item.name, waypoints, options,
                            {name: getattr(item.summary, name) for name in RouteSummary.__struct_fields__})
        seen_keys.add(key)
        room -= 1
        added += 1

    prefs_replaced = False
    if data.planner_prefs is not None:
        saved_routes.set_prefs(store, user_id, msgspec.to_builtins(data.planner_prefs))
        prefs_replaced = True
    places_added = 0
    if data.recent_places:
        places_added = saved_routes.import_places(store, user_id, [msgspec.to_builtins(p) for p in data.recent_places])
    shortcuts_replaced = False
    if data.shortcuts is not None:
        shortcuts.set_shortcuts(store, user_id, wanted_shortcuts)
        shortcuts_replaced = True
    if merged_themes is not None:
        themes.set_user_themes(store, user_id, merged_themes, data.theme_id or current.theme_id, current.themes_builtins)
    for engine_id, key in own_keys.items():
        provider_keys.set_user_key(store, user_id, engine_id, key)
    for engine_id, key in shared_keys.items():
        save_shared_key(request, engine_id, key)
    if owner and data.shared_key_policy:
        provider_keys.set_policy(control_store(request), {k: v for k, v in data.shared_key_policy.items() if v in provider_keys.POLICIES})
    if own_keys or shared_keys:
        audit(request, KIND_ADMIN, "routing engine keys restored from a file",
              {"own": sorted(own_keys), "shared": sorted(shared_keys)})
    return ImportReply(routes_added=added, routes_skipped=skipped, prefs_replaced=prefs_replaced,
                       shortcuts_replaced=shortcuts_replaced, themes_added=themes_added,
                       api_keys_restored=len(own_keys), shared_keys_restored=len(shared_keys),
                       places_added=places_added)
