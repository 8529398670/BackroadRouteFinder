"""Routes people saved from the planner, and each person's planner defaults.

A saved route keeps what is needed to plan it again -- the points and the
options -- plus the summary from when it was saved, for the list. The line
itself is not stored: the map changes, and planning again takes a second.

Deleting is soft: the record is marked and hidden, and its owner can restore
it for RESTORE_WINDOW (the toast's Undo). After that it is removed for good
the next time the owner's list is read.

Sharing: every route has a random token, its link (/r/<token>). Its owner
can name the people who may view it (they also see it under "Shared with
me"), and the link opens it for them. Only the owner changes it. Viewing
re-plans it from the points and options, like opening your own. (A route
once could be opened by anyone signed in with the link; that option is gone,
and an old record's "link" is ignored.)

A public link (/v/<public_token>) is for people with no account at all. It
needs nothing planned on the server: turning it on stores a snapshot of the
route as planned (its line and turn-by-turn steps, the "trip"), and the link
shows only that -- the map and navigation, nothing else. Turning it off drops
the token and the snapshot, so turning it on again makes a new link and the
old one stops working. Saved routes are never re-planned in place (only
renamed), so the snapshot stays true to the route.

The planner defaults (backroads on or off, the penalty, the two toggles) and
the recent places (the stop boxes' quick picks) live
on the user's own record, the way keyboard shortcuts do, so they follow the
person to every browser.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from app.core.db import BUCKET_SAVED_ROUTES, BUCKET_USERS, Record, Store
from app.core.encryption import constant_time_equal, url_token
from app.models import from_iso, to_iso, utc_now

RESTORE_WINDOW = timedelta(minutes=10)
MAX_PER_USER = 500
NAME_MAX = 80
TOKEN_BYTES = 12
MAX_SHARED_USERS = 200


class NotFound(Exception):
    """No such route, or not this person's."""


class RenameConflict(Exception):
    def __init__(self, current: str) -> None:
        super().__init__("it was renamed somewhere else")
        self.current = current


class TooMany(Exception):
    pass


@dataclass
class SavedRoute:
    id: int
    owner_id: int
    name: str
    waypoints: list[dict[str, Any]]
    options: dict[str, Any]
    summary: dict[str, Any]
    created_at: str
    updated_at: str
    deleted_at: str | None = None
    token: str = ""
    share_users: list[int] = field(default_factory=list)
    public_token: str = ""
    public_trip: dict[str, Any] | None = None

    def can_view(self, user_id: int) -> bool:
        """Its owner, or someone it was shared with by name. Never once it is
        deleted."""
        if self.deleted_at is not None:
            return False
        return user_id == self.owner_id or user_id in self.share_users


def _from_record(key: int, record: Record) -> SavedRoute:
    share = record.get("share") or {}
    return SavedRoute(
        id=int(key),
        owner_id=int(record["owner_id"]),
        name=record.get("name", ""),
        waypoints=record.get("waypoints", []),
        options=record.get("options", {}),
        summary=record.get("summary", {}),
        created_at=record.get("created_at", ""),
        updated_at=record.get("updated_at", record.get("created_at", "")),
        deleted_at=record.get("deleted_at"),
        token=record.get("token", ""),
        share_users=[int(user_id) for user_id in share.get("users", [])],
        public_token=(record.get("public") or {}).get("token", ""),
        public_trip=(record.get("public") or {}).get("trip"),
    )


def _with_token(store: Store, key: int, record: Record) -> Record:
    """A route saved before links had no token: it gets one the first time
    it is read."""
    if record.get("token"):
        return record

    def mutate(stored: Record) -> None:
        if not stored.get("token"):
            stored["token"] = url_token(TOKEN_BYTES)

    return store.update_value(BUCKET_SAVED_ROUTES, key, mutate) or record


def clean_name(name: str) -> str:
    return " ".join(name.split())[:NAME_MAX]


def create(store: Store, owner_id: int, name: str, waypoints: list[dict], options: dict, summary: dict) -> SavedRoute:
    if len(list_routes(store, owner_id)) >= MAX_PER_USER:
        raise TooMany(f"at most {MAX_PER_USER} saved routes")
    key = store.next_sequence(BUCKET_SAVED_ROUTES)
    now = to_iso(utc_now())
    record = {
        "owner_id": owner_id,
        "name": clean_name(name),
        "waypoints": waypoints,
        "options": options,
        "summary": summary,
        "created_at": now,
        "updated_at": now,
        "token": url_token(TOKEN_BYTES),
        "share": {"users": []},
    }
    store.put(BUCKET_SAVED_ROUTES, key, record)
    return _from_record(key, record)


def _purge_expired(store: Store, owner_id: int) -> None:
    cutoff = utc_now() - RESTORE_WINDOW

    def expired(_key: Any, record: Record) -> bool:
        deleted = record.get("deleted_at")
        return record.get("owner_id") == owner_id and deleted is not None and from_iso(deleted) < cutoff

    store.delete_where(BUCKET_SAVED_ROUTES, expired)


def list_routes(store: Store, owner_id: int) -> list[SavedRoute]:
    """The owner's routes that are not deleted, newest change first."""
    _purge_expired(store, owner_id)
    rows = [_from_record(key, _with_token(store, key, record)) for key, record in store.all(BUCKET_SAVED_ROUTES)
            if record.get("owner_id") == owner_id and record.get("deleted_at") is None]
    return sorted(rows, key=lambda route: route.updated_at, reverse=True)


def get(store: Store, owner_id: int, route_id: int) -> SavedRoute:
    record = store.get(BUCKET_SAVED_ROUTES, route_id)
    if record is None or record.get("owner_id") != owner_id or record.get("deleted_at") is not None:
        raise NotFound("no such saved route")
    return _from_record(route_id, _with_token(store, route_id, record))


def _mutate(store: Store, owner_id: int, route_id: int, change, want_deleted: bool = False) -> SavedRoute:
    problem: list[Exception] = []

    def mutate(record: Record) -> None:
        if record.get("owner_id") != owner_id or (record.get("deleted_at") is not None) != want_deleted:
            problem.append(NotFound("no such saved route"))
            return
        try:
            change(record)
        except Exception as error:  # noqa: BLE001 -- handed back below
            problem.append(error)

    updated = store.update_value(BUCKET_SAVED_ROUTES, route_id, mutate)
    if updated is None:
        raise NotFound("no such saved route")
    if problem:
        raise problem[0]
    return _from_record(route_id, updated)


def rename(store: Store, owner_id: int, route_id: int, name: str, expect: str | None) -> SavedRoute:
    def change(record: Record) -> None:
        if expect is not None and record.get("name") != expect:
            raise RenameConflict(record.get("name", ""))
        record["name"] = clean_name(name)
        record["updated_at"] = to_iso(utc_now())

    return _mutate(store, owner_id, route_id, change)


def delete(store: Store, owner_id: int, route_id: int) -> SavedRoute:
    def change(record: Record) -> None:
        record["deleted_at"] = to_iso(utc_now())

    return _mutate(store, owner_id, route_id, change)


def restore(store: Store, owner_id: int, route_id: int) -> SavedRoute:
    def change(record: Record) -> None:
        if from_iso(record["deleted_at"]) < utc_now() - RESTORE_WINDOW:
            raise NotFound("too late to restore it")
        record.pop("deleted_at", None)

    return _mutate(store, owner_id, route_id, change, want_deleted=True)


# --- sharing -------------------------------------------------------------------

def set_share(store: Store, owner_id: int, route_id: int, user_ids: list[int]) -> SavedRoute:
    """Who may view it besides its owner. user_ids should already be people
    who can sign in; the owner is left out."""
    people = list(dict.fromkeys(user_id for user_id in user_ids if user_id != owner_id))[:MAX_SHARED_USERS]

    def change(record: Record) -> None:
        if not record.get("token"):
            record["token"] = url_token(TOKEN_BYTES)
        record["share"] = {"users": people}

    return _mutate(store, owner_id, route_id, change)


def set_public(store: Store, owner_id: int, route_id: int, on: bool, trip: dict[str, Any] | None) -> SavedRoute:
    """Turn the public link on (with this snapshot) or off. Already on with a
    new trip: the snapshot is replaced and the link kept."""
    def change(record: Record) -> None:
        if not on:
            record.pop("public", None)
            return
        current = record.get("public") or {}
        record["public"] = {"token": current.get("token") or url_token(TOKEN_BYTES), "trip": trip if trip is not None else current.get("trip")}

    return _mutate(store, owner_id, route_id, change)


def find_public(store: Store, token: str) -> SavedRoute:
    """The route behind a public link, for anyone. NotFound when there is no
    such link, it was turned off, or the route was deleted."""
    if token:
        for key, record in store.all(BUCKET_SAVED_ROUTES):
            stored = (record.get("public") or {}).get("token", "")
            if stored and constant_time_equal(stored, token):
                route = _from_record(key, record)
                if route.deleted_at is None and route.public_trip:
                    return route
                break
    raise NotFound("no such route, or its public link is off")


def find_by_token(store: Store, token: str, viewer_id: int) -> SavedRoute:
    """The route behind a link, if viewer_id may see it. A route that exists
    but is not shared with them is the same NotFound as no route at all."""
    if token:
        for key, record in store.all(BUCKET_SAVED_ROUTES):
            stored = record.get("token", "")
            if stored and constant_time_equal(stored, token):
                route = _from_record(key, record)
                if route.can_view(viewer_id):
                    return route
                break
    raise NotFound("no such route, or it is not shared with you")


def shared_with(store: Store, user_id: int) -> list[SavedRoute]:
    """Routes other people shared with user_id by name, newest change first."""
    rows = []
    for key, record in store.all(BUCKET_SAVED_ROUTES):
        if record.get("owner_id") == user_id or record.get("deleted_at") is not None:
            continue
        if user_id in (record.get("share") or {}).get("users", []):
            rows.append(_from_record(key, _with_token(store, key, record)))
    return sorted(rows, key=lambda route: route.updated_at, reverse=True)


# --- planner defaults, on the user's record ---------------------------------

def get_prefs(store: Store, user_id: int) -> dict[str, Any] | None:
    record = store.get(BUCKET_USERS, user_id)
    return None if record is None else record.get("planner")


def set_prefs(store: Store, user_id: int, prefs: dict[str, Any]) -> bool:
    def mutate(record: Record) -> None:
        record["planner"] = prefs

    return store.update_value(BUCKET_USERS, user_id, mutate) is not None


# --- recent places, on the user's record --------------------------------------
#
# Places picked from search and the stops of saved or opened routes, newest
# first, so the stop boxes can offer them before (and without) a search. A
# place near one already kept (or with its name) takes that one's place.

MAX_PLACES = 30
PLACE_NAME_MAX = 200
SAME_PLACE_M = 50.0


def _apart_m(a: dict[str, Any], b: dict[str, Any]) -> float:
    x = (b["lon"] - a["lon"]) * math.cos(math.radians((a["lat"] + b["lat"]) / 2))
    return math.hypot(x, b["lat"] - a["lat"]) * 111195.0


def get_places(store: Store, user_id: int) -> list[dict[str, Any]]:
    record = store.get(BUCKET_USERS, user_id)
    return [] if record is None else list(record.get("recent_places") or [])


def merge_places(kept: list[dict[str, Any]], places: list[dict[str, Any]], now: str) -> list[dict[str, Any]]:
    """kept with places put in front (the first of places first), each
    replacing any kept one at the same spot or with the same name."""
    out = list(kept)
    for place in reversed(places):
        name = str(place.get("name", "")).strip()[:PLACE_NAME_MAX]
        if not name:
            continue
        item = {"name": name, "lat": float(place["lat"]), "lon": float(place["lon"]), "used_at": place.get("used_at") or now}
        out = [old for old in out if old["name"].casefold() != name.casefold() and _apart_m(old, item) >= SAME_PLACE_M]
        out.insert(0, item)
    return out[:MAX_PLACES]


def add_places(store: Store, user_id: int, places: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """None: no such user."""
    now = to_iso(utc_now())
    result: list[dict[str, Any]] = []

    def mutate(record: Record) -> None:
        nonlocal result
        result = merge_places(list(record.get("recent_places") or []), places, now)
        record["recent_places"] = result

    return result if store.update_value(BUCKET_USERS, user_id, mutate) is not None else None


def clear_places(store: Store, user_id: int) -> bool:
    def mutate(record: Record) -> None:
        record.pop("recent_places", None)

    return store.update_value(BUCKET_USERS, user_id, mutate) is not None


def import_places(store: Store, user_id: int, places: list[dict[str, Any]]) -> int:
    """Places from an account file, behind the ones already kept (which win
    where both have the same place). How many of the file's were added."""
    now = to_iso(utc_now())
    added = 0

    def mutate(record: Record) -> None:
        nonlocal added
        current = list(record.get("recent_places") or [])
        merged = merge_places(merge_places([], places, now), current, now)
        added = len(merged) - len(merge_places([], current, now))
        record["recent_places"] = merged

    store.update_value(BUCKET_USERS, user_id, mutate)
    return max(0, added)


# --- copy and mirror (app/models/user_data.py, app/models/mirrors.py) ---------
#
# What a person keeps here, for "Duplicate a person", "Import data from
# someone" and mirrors:
# - saved routes: copied and mirrored. A copy is the new account's own route:
#   it gets its own link token, is shared with nobody and has no public link,
#   since who sees a route is its owner's choice. A mirror keeps the points,
#   options, summary, name and soft delete in step, and leaves each side's
#   link, share list and public link alone.
# - planner defaults and recent places (on the user record): copied only when
#   the target has none of its own, like themes and shortcuts; not mirrored.
# - routes other people shared with the person: theirs, not copied.
# - routing engine API keys (provider_keys.py): a credential, never copied.

from app.core.db import Transaction  # noqa: E402
from app.models.mirrors import MirrorFields, MirrorSync  # noqa: E402
from app.models.user_data import (  # noqa: E402
    CLASH_SKIP,
    SETTINGS_NOT_MIRRORED,
    CopyOptions,
    IDMap,
    PartReport,
    name_key,
    register_user_data,
    register_user_data_not_copied,
    suffixed_name,
)
from app.models.users import User  # noqa: E402

# A route's own fields: each account keeps its own, so a copy or a mirror
# never takes them from the other side, and a change to them is not a change
# to mirror.
_OWN_FIELDS = ("token", "share", "public")


def _content(key: Any, record: Record) -> Record:
    """A route as copies and mirrors see it: its id, and none of its own fields."""
    body = {name: value for name, value in record.items() if name not in _OWN_FIELDS}
    body["id"] = int(key)
    return body


def copy_routes(tx: Transaction, from_user: User, to_user: User, ids: IDMap, options: CopyOptions) -> PartReport:
    """Copies from_user's saved routes (not deleted ones) to to_user, each a new
    route with its own token, unshared, with no public link. A name to_user
    already has follows the clash rule (merge is suffix: a route has no items
    to merge). Routes past MAX_PER_USER are skipped."""
    theirs = [(key, _content(key, record)) for key, record in tx.all(BUCKET_SAVED_ROUTES)
              if record.get("deleted_at") is None and record.get("owner_id") == from_user.id]
    return _add_routes(tx, to_user, theirs, ids, options, keep_times=False)


def _add_routes(tx: Transaction, to_user: User, theirs: list[tuple[Any, Record]], ids: IDMap, options: CopyOptions, keep_times: bool) -> PartReport:
    """Each of theirs (old id, content without link, share list and public
    link) made a new route of to_user's, with its own token, unshared: from an
    account here (a copy) or read from a transfer bundle. keep_times keeps
    the content's updated_at instead of now."""
    report = PartReport()
    taken: set[str] = set()
    count = 0
    for _, record in tx.all(BUCKET_SAVED_ROUTES):
        if record.get("owner_id") == to_user.id and record.get("deleted_at") is None:
            taken.add(name_key(str(record.get("name", ""))))
            count += 1
    existing = set(taken)
    now = to_iso(utc_now())
    for key, content in theirs:
        name = str(content.get("name", ""))
        if name_key(name) in existing:
            report.clash(name)
            if options.on_name_clash == CLASH_SKIP:
                report.skipped += 1
                continue
            name = options.suffixed_name(name, NAME_MAX, lambda candidate: name_key(candidate) in taken)
        if count >= MAX_PER_USER:
            report.skipped += 1
            continue
        taken.add(name_key(name))
        made = dict(content)
        made.pop("id", None)
        made.update({"owner_id": to_user.id, "name": name, "token": url_token(TOKEN_BYTES), "share": {"users": []}})
        if not (keep_times and made.get("updated_at")):
            made["updated_at"] = now
        new_id = tx.next_sequence(BUCKET_SAVED_ROUTES)
        tx.put(BUCKET_SAVED_ROUTES, new_id, made)
        ids.set("saved_routes", key, new_id)
        report.copied += 1
        count += 1
    return report


class SavedRoutesMirror:
    """Keeps saved routes in step. The engine compares what _content shows,
    so a change to a side's link, share list or public link is not mirrored,
    and write keeps the target's own."""

    def fields(self) -> MirrorFields:
        def rename(name: str, source_name: str, taken) -> str:
            return suffixed_name(name, "", source_name, lambda text: len(text) <= NAME_MAX, taken)

        return MirrorFields(user_field="owner_id", name_field="name", rename=rename)

    def list(self, tx: Transaction, user: User) -> dict[str, Record]:
        return {str(key): _content(key, record) for key, record in tx.all(BUCKET_SAVED_ROUTES) if record.get("owner_id") == user.id}

    def write(self, tx: Transaction, user: User, record_id: str, record: Record, sync: MirrorSync) -> tuple[str, Record]:
        key = int(record_id) if record_id else tx.next_sequence(BUCKET_SAVED_ROUTES)
        current = tx.get(BUCKET_SAVED_ROUTES, key) if record_id else None
        stored = {name: value for name, value in record.items() if name not in _OWN_FIELDS and name != "id"}
        stored["owner_id"] = user.id
        if current is not None:
            for name in _OWN_FIELDS:
                if name in current:
                    stored[name] = current[name]
        else:
            stored["token"] = url_token(TOKEN_BYTES)
            stored["share"] = {"users": []}
        tx.put(BUCKET_SAVED_ROUTES, key, stored)
        return str(key), _content(key, stored)

    def delete(self, tx: Transaction, user: User, record: Record, sync: MirrorSync) -> None:
        tx.delete(BUCKET_SAVED_ROUTES, int(record["id"]))


def copy_planner(tx: Transaction, from_user: User, to_user: User, ids: IDMap, options: CopyOptions) -> PartReport:
    """Gives to_user from_user's planner defaults and recent places, each only
    when to_user has none of their own. Counted as one for the defaults and
    one per place."""
    report = PartReport()
    source = tx.get(BUCKET_USERS, from_user.id) or {}
    target = tx.get(BUCKET_USERS, to_user.id)
    if target is None:
        return report
    changed = False
    if source.get("planner"):
        if target.get("planner"):
            report.skipped += 1
        else:
            target["planner"] = dict(source["planner"])
            report.copied += 1
            changed = True
    places = list(source.get("recent_places") or [])
    if places:
        if target.get("recent_places"):
            report.skipped += len(places)
        else:
            target["recent_places"] = [dict(place) for place in places]
            report.copied += len(places)
            changed = True
    if changed:
        tx.put(BUCKET_USERS, to_user.id, target)
    return report


# --- moving an account to another instance (app/models/transfer.py) ----------
#
# The house rule for what goes with the account:
# - saved routes the account owns and nobody else can see (shared with no one
#   by name, no public link) MOVE: exported, imported as the target's own, and
#   removed at the source (left_routes) when the account is deleted after the
#   move.
# - saved routes it owns and shares (by name or by a public link) are COPIED:
#   exported and imported like the rest, but the original stays at the source
#   for the people it is shared with, as an account delete always left it
#   (its owner shows as a missing person).
# - routes others own and shared with it stay behind (not exported at all).
# A moved or copied route arrives with its own link, unshared, with no public
# link: who sees a route is its owner's choice, on the new instance.
# - planner defaults and recent places are on the account's record, which the
#   delete removes: they move with nothing to clean up (no left).


def _is_shared(record: Record) -> bool:
    """Seen by someone besides its owner: named people, or a public link."""
    return bool((record.get("share") or {}).get("users")) or bool((record.get("public") or {}).get("token"))


def export_routes(tx: Transaction, user: User, out: Any) -> None:
    """One line per saved route of the account's that is not deleted: its
    content (id included) without link, share list and public link."""
    for key, record in tx.all(BUCKET_SAVED_ROUTES):
        if record.get("owner_id") == user.id and record.get("deleted_at") is None:
            out.write(_content(key, record))


def _bad(why: str) -> Exception:
    from app.models.transfer import BadBundleError

    return BadBundleError(f"saved_routes: {why}")


def _checked_route(line: dict[str, Any]) -> Record:
    """A route line as the save route's own write path takes it: the same
    types and limits, a route saved before road rules given the rules its
    toggles meant. BadBundleError for anything else."""
    import msgspec

    from app.routes.saved_routes import RouteOptions, RouteSummary, SaveRoute
    from app.routing import costs

    old_id = line.get("id")
    if not isinstance(old_id, (int, str)) or isinstance(old_id, bool):
        raise _bad("a route has no id")
    options = line.get("options")
    if not isinstance(options, dict):
        raise _bad("a route's options are not an object")
    known = {name: value for name, value in options.items() if name in RouteOptions.__struct_fields__}
    try:
        known["road_rules"] = costs.rules_from_legacy(options)
        body = msgspec.convert({"name": line.get("name"), "waypoints": line.get("waypoints"), "options": known, "summary": line.get("summary")}, SaveRoute)
    except (msgspec.ValidationError, ValueError, TypeError, KeyError, AttributeError) as fault:
        raise _bad(f"route {old_id}: {fault}") from None
    if body.options.loop is None and len(body.waypoints) < 2:
        raise _bad(f"route {old_id}: needs 2 or more points")
    stored = msgspec.to_builtins(body.options)
    stored["road_rules"] = costs.rules_from_legacy(stored)
    stored.pop("secondary_is_main", None)
    stored.pop("allow_unpaved", None)
    made: Record = {
        "id": old_id,
        "name": body.name,
        "waypoints": [{"lat": p.lat, "lon": p.lon, "label": p.label} for p in body.waypoints],
        "options": stored,
        "summary": {name: getattr(body.summary, name) for name in RouteSummary.__struct_fields__},
    }
    for stamp in ("created_at", "updated_at"):
        value = line.get(stamp)
        if value is None or value == "":
            continue
        try:
            from_iso(value)
        except (TypeError, ValueError, AttributeError):
            raise _bad(f"route {old_id}: {stamp} is not a time") from None
        made[stamp] = value
    made.setdefault("created_at", made.get("updated_at") or to_iso(utc_now()))
    return made


def import_routes(tx: Transaction, user: User, reader: Any, ids: IDMap, options: CopyOptions) -> PartReport:
    """Saved routes read back as new routes of the account's, by the clash
    rule and the limit a copy has (copy_routes)."""
    theirs = []
    for line in reader:
        made = _checked_route(line)
        theirs.append((made["id"], made))
    return _add_routes(tx, user, theirs, ids, options, keep_times=True)


def left_routes(tx: Transaction, user: User) -> None:
    """The account's routes that nobody else sees go with it, deleted ones
    too (the account is gone, so nobody restores them). A route it shared
    stays, as an account delete leaves it, for the people it is shared with."""
    tx.delete_where(
        BUCKET_SAVED_ROUTES,
        lambda _key, record: record.get("owner_id") == user.id and (record.get("deleted_at") is not None or not _is_shared(record)),
    )


_PLANNER_FIELDS = ("planner", "recent_places")


def export_planner(tx: Transaction, user: User, out: Any) -> None:
    """One line, {planner, recent_places}, with whichever the account has."""
    record = tx.get(BUCKET_USERS, user.id) or {}
    line = {name: record[name] for name in _PLANNER_FIELDS if record.get(name)}
    if line:
        out.write(line)


def import_planner(tx: Transaction, user: User, reader: Any, ids: IDMap, options: CopyOptions) -> PartReport:
    """export_planner's line given to the account, each only when it has none
    of its own, as copy_planner does. Counted as one for the defaults and one
    per place."""
    import msgspec

    from app.routes.planner import PlannerPrefs, RecentPlace
    from app.routing import costs

    report = PartReport()
    for line in reader:
        prefs = line.get("planner")
        places = line.get("recent_places")
        stored_prefs: dict[str, Any] | None = None
        if prefs:
            if not isinstance(prefs, dict):
                raise _bad_planner("planner is not an object")
            known = {name: value for name, value in prefs.items() if name in PlannerPrefs.__struct_fields__}
            try:
                known["road_rules"] = costs.rules_from_legacy(prefs)
                built = msgspec.to_builtins(msgspec.convert(known, PlannerPrefs))
            except (msgspec.ValidationError, ValueError, TypeError, KeyError, AttributeError) as fault:
                raise _bad_planner(str(fault)) from None
            stored_prefs = {name: built[name] for name in known}
        kept_places: list[dict[str, Any]] = []
        if places:
            if not isinstance(places, list):
                raise _bad_planner("recent_places is not a list")
            try:
                kept_places = [msgspec.to_builtins(msgspec.convert(place, RecentPlace)) for place in places][:MAX_PLACES]
            except (msgspec.ValidationError, ValueError, TypeError) as fault:
                raise _bad_planner(f"a recent place: {fault}") from None
        target = tx.get(BUCKET_USERS, user.id)
        if target is None:
            continue
        changed = False
        if stored_prefs:
            if target.get("planner"):
                report.skipped += 1
            else:
                target["planner"] = stored_prefs
                report.copied += 1
                changed = True
        if kept_places:
            if target.get("recent_places"):
                report.skipped += len(kept_places)
            else:
                target["recent_places"] = kept_places
                report.copied += len(kept_places)
                changed = True
        if changed:
            tx.put(BUCKET_USERS, user.id, target)
    return report


def _bad_planner(why: str) -> Exception:
    from app.models.transfer import BadBundleError

    return BadBundleError(f"planner: {why}")


register_user_data("saved_routes", copy_routes, export=export_routes, import_=import_routes, mirror=SavedRoutesMirror(), left=left_routes)
register_user_data("planner", copy_planner, export=export_planner, import_=import_planner, not_mirrored=SETTINGS_NOT_MIRRORED)
register_user_data_not_copied(
    "routes_shared_with_them", "other people's routes, shared with this person by name: their owners share them again"
)
