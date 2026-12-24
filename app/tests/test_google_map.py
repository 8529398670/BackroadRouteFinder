"""Google's map and place search (app/routing/google_tiles.py,
app/routes/google_map.py, geocode.search_google) and what falls back to the
open ones. Nothing here reaches the network."""
from __future__ import annotations

import contextlib
import io
import time
import unittest
from dataclasses import replace
from unittest import mock

from app.core.middleware import BUDGET_GENERAL, BUDGET_MAP, budget_for
from app.models import provider_keys, saved_routes
from app.routing import geocode, google_tiles
from app.routing.providers.base import ProviderError
from app.tests.route_support import RoutesTestCase

KEY = "g" * 20
TILE = "/api/map/google/tiles/1/1/0"
CREDIT = "/api/map/google/credit?zoom=5&south=39&west=-85&north=41&east=-83"
SEARCH = "/api/geocode?q=Ash+Cave&near=39,-83,40,-82"
FOUND = {"places": [
    {"displayName": {"text": "Ash Cave"}, "formattedAddress": "26400 OH-56, Ohio", "location": {"latitude": 39.4, "longitude": -82.5}},
    {"displayName": {"text": "12 Main St"}, "formattedAddress": "12 Main St, Logan, OH", "location": {"latitude": 39.5, "longitude": -82.4}},
    {"displayName": {"text": "Nowhere"}},
]}


class GoogleCase(RoutesTestCase):
    def patch(self, where: object, name: str, **options: object) -> mock.Mock:
        patcher = mock.patch.object(where, name, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def with_key(self) -> None:
        provider_keys.set_user_key(self.store, self.user.id, "google", KEY)

    def get(self, path: str, cookie: str | None = None) -> tuple[int, object]:
        return self.call("GET", path, cookie=cookie or self.user_cookie)


class GoogleTiles(GoogleCase):
    def setUp(self) -> None:
        super().setUp()
        google_tiles._sessions.clear()
        self.addCleanup(google_tiles._sessions.clear)
        self.made = self.patch(google_tiles, "request_json", side_effect=lambda *_, **__: {"session": "s1", "expiry": str(int(time.time()) + 86400)})
        self.fetched = self.patch(google_tiles, "_fetch", return_value=(b"png", {"content-type": "image/png", "cache-control": "private, max-age=600"}))

    def test_no_key_no_google(self) -> None:
        self.assertEqual(self.get("/api/map/google"), (200, {"available": False}))
        self.assertEqual(self.get(TILE)[0], 409)
        self.made.assert_not_called()

    def test_the_shared_key_follows_the_policy(self) -> None:
        file = self.holder.get().file
        self.set_config(file=replace(file, provider_keys=replace(file.provider_keys, google=KEY)))
        self.assertEqual(self.get("/api/map/google"), (200, {"available": True}))
        provider_keys.set_policy(self.control, {"google": provider_keys.OWN})
        self.assertEqual(self.get("/api/map/google"), (200, {"available": False}))

    def test_one_session_serves_the_map(self) -> None:
        self.with_key()
        self.assertEqual(self.get("/api/map/google"), (200, {"available": True}))
        reply = self.client.get(TILE, headers={"cookie": self.user_cookie})
        self.assertEqual((reply.status_code, reply.content, reply.headers["content-type"], reply.headers["cache-control"]),
                         (200, b"png", "image/png", "private, max-age=600, must-revalidate"))
        self.assertEqual(self.made.call_count, 1)
        self.assertEqual(self.get("/api/map/google/tiles/1/2/0")[0], 404)
        self.fetched.return_value = (b'{"copyright": "Map data"}', {})
        self.assertEqual(self.get(CREDIT), (200, {"credit": "Map data"}))
        for path in ("/api/map/google", TILE, CREDIT):
            self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(self.call("GET", path, key=self.user_key)[0], 403)

    def test_a_refusal_is_remembered_and_then_asked_again(self) -> None:
        self.made.side_effect = ProviderError("HTTP 403: Permission denied")
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            self.assertEqual([google_tiles.session(KEY), google_tiles.session(KEY)], ["", ""])
        self.assertEqual(self.made.call_count, 1)
        self.assertNotIn(KEY, printed.getvalue())
        self.made.side_effect = None
        self.made.return_value = {"session": "s2", "expiry": str(int(time.time()) + 86400)}
        with mock.patch.object(google_tiles.time, "time", return_value=time.time() + google_tiles.REFUSED_SECONDS + 1):
            self.assertEqual(google_tiles.session(KEY), "s2")

    def test_a_session_google_ended_is_replaced(self) -> None:
        self.fetched.side_effect = google_tiles.TileError("refused", 403)
        with self.assertRaises(google_tiles.TileError):
            google_tiles.tile(KEY, 1, 0, 0)
        self.fetched.side_effect = None
        self.assertEqual(google_tiles.tile(KEY, 1, 0, 0).body, b"png")
        self.assertEqual(self.made.call_count, 2)

    def test_only_pictures_are_passed_on(self) -> None:
        self.fetched.return_value = (b"<html>", {"content-type": "text/html"})
        with self.assertRaises(google_tiles.TileError):
            google_tiles.tile(KEY, 1, 0, 0)

    def test_a_failed_fetch_does_not_name_the_key(self) -> None:
        mock.patch.stopall()
        with mock.patch.object(google_tiles.http.client, "HTTPSConnection") as connection:
            connection.return_value.request.side_effect = OSError(f"/v1/2dtiles?key={KEY}")
            with self.assertRaises(google_tiles.TileError) as raised:
                google_tiles._fetch(f"/v1/2dtiles/1/0/0?key={KEY}")
        self.assertNotIn(KEY, str(raised.exception))

    def test_tiles_have_a_budget_of_their_own(self) -> None:
        self.assertEqual(budget_for("GET", TILE), BUDGET_MAP)
        self.assertEqual(budget_for("GET", "/api/map/google"), BUDGET_GENERAL)


class GoogleSearch(GoogleCase):
    def setUp(self) -> None:
        super().setUp()
        self.asked = self.patch(geocode, "request_json", return_value=FOUND)
        self.open = self.patch(geocode, "search", return_value=[geocode.Place("Open place", 1.0, 2.0)])

    def test_google_answers_whoever_has_a_key(self) -> None:
        self.with_key()
        status, reply = self.get(SEARCH + "&lang=en")
        self.assertEqual((status, reply["source"]), (200, "google"))
        self.assertEqual([p["name"] for p in reply["places"]], ["Ash Cave, 26400 OH-56, Ohio", "12 Main St, Logan, OH"])
        body = self.asked.call_args.kwargs["body"]
        self.assertEqual(body["languageCode"], "en")
        self.assertEqual(body["locationBias"]["rectangle"]["low"], {"latitude": 39.0, "longitude": -83.0})
        self.assertNotIn(KEY, self.asked.call_args.args[0])
        self.open.assert_not_called()

    def test_a_view_wider_than_the_world_is_clamped(self) -> None:
        geocode.search_google(KEY, "Ash Cave", [-95, -400, 95, 400])
        box = self.asked.call_args.kwargs["body"]["locationBias"]["rectangle"]
        self.assertEqual((box["low"], box["high"]), ({"latitude": -90.0, "longitude": -180.0}, {"latitude": 90.0, "longitude": 180.0}))

    def test_no_key_a_refusal_or_nothing_found_asks_the_open_search(self) -> None:
        self.assertEqual(self.get(SEARCH)[1]["source"], "open")
        self.asked.assert_not_called()
        self.with_key()
        self.asked.return_value = {}
        self.assertEqual(self.get(SEARCH)[1]["source"], "open")
        self.asked.side_effect = ProviderError("HTTP 403: Permission denied")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.get(SEARCH)[1]["places"][0]["name"], "Open place")

    def test_another_map_picked_means_the_open_search(self) -> None:
        self.with_key()
        for picked in ("open", "self"):
            saved_routes.set_prefs(self.store, self.user.id, {"map_source": picked})
            self.assertEqual(self.get(SEARCH)[1]["source"], "open")
        self.asked.assert_not_called()


class MapSource(GoogleCase):
    def shown(self) -> str:
        return self.get("/api/planner/prefs")[1]["prefs"]["map_source"]

    def pick(self, source: str) -> str:
        body = {"map_source": source, "csrf_token": self.csrf(self.user_cookie)}
        return self.call("POST", "/api/planner/map-source", cookie=self.user_cookie, body=body)[1]["prefs"]["map_source"]

    def test_only_the_default_changes(self) -> None:
        self.assertEqual(self.shown(), "google")
        # The old default, saved with everything else.
        for stored, now in (("public", "google"), ("self", "self"), ("open", "open")):
            saved_routes.set_prefs(self.store, self.user.id, {"penalty": 3.0, "map_source": stored})
            self.assertEqual(self.shown(), now)

    def test_a_pick_is_kept_when_the_other_defaults_are_saved(self) -> None:
        self.assertEqual(self.pick("open"), "open")
        body = {"backroads": True, "penalty": 5, "compare_fastest": True, "csrf_token": self.csrf(self.user_cookie)}
        self.assertEqual(self.call("POST", "/api/planner/prefs", cookie=self.user_cookie, body=body)[1]["prefs"]["map_source"], "open")
        self.assertEqual(self.pick("public"), "google")


if __name__ == "__main__":
    unittest.main()
