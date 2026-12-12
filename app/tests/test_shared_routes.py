"""Sharing a saved route (card: share a route within the app, as a view-only
link or with other people): its link, who may view it, "Shared with me",
and the public link."""
from __future__ import annotations

from app.core.db import BUCKET_SAVED_ROUTES
from app.models import saved_routes, users
from app.tests.route_support import RoutesTestCase

TRIP = {
    "title": "To the lake",
    "route": {"runs": [{"main": False, "coords": [[40.0, -83.0], [40.1, -83.1], [40.2, -83.2]]}],
              "steps": [{"type": "depart", "modifier": "", "road": "Lake Rd", "lat": 40.0, "lon": -83.0, "along_m": 0, "meters": 100, "seconds": 10},
                        {"type": "arrive", "modifier": "", "road": "", "lat": 40.2, "lon": -83.2, "along_m": 100, "meters": 0, "seconds": 0}],
              "seconds": 60, "meters": 100},
    "stops": [{"lat": 40.2, "lon": -83.2}],
    "others": [{"runs": [{"main": True, "coords": [[40.0, -83.0], [40.2, -83.0], [40.2, -83.2]]}]}],
}
POINTS = [{"lat": 40.0, "lon": -83.0, "label": "A"}, {"lat": 40.2, "lon": -83.2, "label": "B"}]


class SharingCase(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.route = saved_routes.create(self.store, self.owner.id, "To the lake", POINTS, {"backroads": True}, {"seconds": 60})
        self.third = users.create_user(self.store, "Third", users.ROLE_USER)
        self.third_cookie = self.session(self.third.id)

    def share(self, body: dict, cookie: str = "", route_id: int = 0) -> tuple[int, dict]:
        cookie = cookie or self.owner_cookie
        return self.call("POST", f"/api/saved-routes/{route_id or self.route.id}/share", cookie=cookie,
                         body={**body, "csrf_token": self.csrf(cookie)})

    def by_link(self, cookie: str) -> tuple[int, dict]:
        return self.call("GET", f"/api/shared-routes/{self.route.token}", cookie=cookie)



class SharedRoutesTest(SharingCase):
    def test_new_routes_have_a_token_and_start_private(self) -> None:
        self.assertGreaterEqual(len(self.route.token), 16)
        status, reply = self.call("GET", f"/api/saved-routes/{self.route.id}", cookie=self.owner_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(reply["token"], self.route.token)
        self.assertEqual(reply["share"], {"users": [], "public": False, "public_token": ""})
        self.assertEqual(self.by_link(self.user_cookie)[0], 404)
        status, reply = self.by_link(self.owner_cookie)
        self.assertEqual((status, reply["mine"], reply["owner_name"]), (200, True, "Owner"))

    def test_the_signed_in_link_option_is_gone(self) -> None:
        # Sharing "with anyone signed in who has the link" no longer exists:
        # the field is refused, and an old record that had it on is ignored.
        status, _ = self.share({"link": True})
        self.assertEqual(status, 400)

        def old_link(record: dict) -> None:
            record["share"] = {"link": True, "users": []}

        self.store.update_value(BUCKET_SAVED_ROUTES, self.route.id, old_link)
        for cookie in (self.user_cookie, self.third_cookie):
            self.assertEqual(self.by_link(cookie)[0], 404)
        self.assertEqual(self.by_link("")[0], 401)
        self.assertEqual(self.by_link(self.owner_cookie)[0], 200)

    def test_shared_by_name(self) -> None:
        status, reply = self.share({"users": [self.user.id, self.owner.id, 9999]})
        self.assertEqual(reply["share"]["users"], [self.user.id])  # not yourself, not nobody
        self.assertEqual(self.by_link(self.user_cookie)[0], 200)
        self.assertEqual(self.by_link(self.third_cookie)[0], 404)
        status, reply = self.call("GET", "/api/shared-routes", cookie=self.user_cookie)
        self.assertEqual(status, 200)
        self.assertEqual([(r["route"]["id"], r["owner_name"]) for r in reply["routes"]], [(self.route.id, "Owner")])
        self.assertEqual(self.call("GET", "/api/shared-routes", cookie=self.third_cookie)[1]["routes"], [])

    def test_only_the_owner_shares(self) -> None:
        status, _ = self.share({"users": [self.user.id]}, cookie=self.user_cookie)
        self.assertEqual(status, 404)
        self.assertEqual(self.by_link(self.user_cookie)[0], 404)

    def test_viewer_role_can_view_not_share(self) -> None:
        viewer = users.create_user(self.store, "Viewer", users.ROLE_VIEWER)
        cookie = self.session(viewer.id)
        self.share({"users": [viewer.id]})
        self.assertEqual(self.by_link(cookie)[0], 200)
        mine = saved_routes.create(self.store, viewer.id, "Mine", POINTS, {}, {})
        status, _ = self.share({"users": [self.user.id]}, cookie=cookie, route_id=mine.id)
        self.assertEqual(status, 403)

    def test_deleted_route_link_is_gone(self) -> None:
        self.share({"users": [self.user.id]})
        saved_routes.delete(self.store, self.owner.id, self.route.id)
        self.assertEqual(self.by_link(self.user_cookie)[0], 404)
        self.assertEqual(self.by_link(self.owner_cookie)[0], 404)

    def test_old_route_gets_a_token_when_read(self) -> None:
        def strip(record: dict) -> None:
            record.pop("token")
            record.pop("share")

        self.store.update_value(BUCKET_SAVED_ROUTES, self.route.id, strip)
        status, reply = self.call("GET", f"/api/saved-routes/{self.route.id}", cookie=self.owner_cookie)
        self.assertEqual(status, 200)
        self.assertTrue(reply["token"])
        self.assertEqual(self.store.get(BUCKET_SAVED_ROUTES, self.route.id)["token"], reply["token"])

    def test_link_page_is_the_app(self) -> None:
        response = self.client.get(f"/r/{self.route.token}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")


class PublicLinkTest(SharingCase):
    """The public link (/v/<token>): no sign-in, the snapshot only."""

    def public(self, token: str, cookie: str = "") -> tuple[int, dict]:
        return self.call("GET", f"/api/public-routes/{token}", cookie=cookie)

    def test_public_link_needs_no_sign_in_and_shows_only_the_trip(self) -> None:
        status, reply = self.share({"public": True, "trip": TRIP})
        self.assertEqual(status, 200, reply)
        token = reply["share"]["public_token"]
        self.assertTrue(reply["share"]["public"])
        self.assertGreaterEqual(len(token), 16)
        self.assertNotEqual(token, self.route.token)
        status, reply = self.public(token)
        self.assertEqual(status, 200, reply)
        self.assertEqual(set(reply), {"name", "owner_name", "trip"})
        self.assertEqual((reply["name"], reply["owner_name"]), ("To the lake", "Owner"))
        self.assertEqual(reply["trip"]["route"]["runs"], TRIP["route"]["runs"])
        self.assertEqual(len(reply["trip"]["route"]["steps"]), 2)
        self.assertEqual(reply["trip"]["others"], TRIP["others"])
        # Anonymous people still get nothing else.
        self.assertEqual(self.by_link("")[0], 401)
        self.assertEqual(self.call("GET", f"/api/saved-routes/{self.route.id}")[0], 401)
        self.assertEqual(self.call("POST", "/api/route", body={"waypoints": POINTS})[0], 401)

    def test_turning_it_off_and_on_again_makes_a_new_link(self) -> None:
        first = self.share({"public": True, "trip": TRIP})[1]["share"]["public_token"]
        # Saving the other settings with public left out keeps it.
        self.assertEqual(self.share({"users": [self.user.id]})[1]["share"]["public_token"], first)
        self.assertEqual(self.public(first)[0], 200)
        reply = self.share({"public": False})[1]
        self.assertEqual((reply["share"]["public"], reply["share"]["public_token"]), (False, ""))
        self.assertEqual(self.public(first)[0], 404)
        second = self.share({"public": True, "trip": TRIP})[1]["share"]["public_token"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.public(first)[0], 404)
        self.assertEqual(self.public(second)[0], 200)

    def test_needs_a_trip_and_the_owner(self) -> None:
        self.assertEqual(self.share({"public": True})[0], 400)
        self.assertEqual(self.share({"public": True, "trip": TRIP}, cookie=self.user_cookie)[0], 404)
        self.assertEqual(self.public("nope-not-a-token")[0], 404)

    def test_deleted_route_link_stops(self) -> None:
        token = self.share({"public": True, "trip": TRIP})[1]["share"]["public_token"]
        saved_routes.delete(self.store, self.owner.id, self.route.id)
        self.assertEqual(self.public(token)[0], 404)


class PlanByLinkTest(SharingCase):
    """GET /api/shared-routes/{token}/plan: how a viewer opens and navigates a
    saved route without planning routes of their own."""

    def setUp(self) -> None:
        super().setUp()
        from unittest import mock

        from app.routes import planner as planner_routes
        from app.routes import saved_routes as saved_route_routes

        self.planned: list = []

        def fake_plan(request, body):
            self.planned.append(body)
            return planner_routes.PlanRouteReply(routes=[], problems=[], snapped=[], shape=[], ring=[], ring_sectors=[],
                                                 road_rules={}, road_factors={}, milliseconds=0)

        patcher = mock.patch.object(saved_route_routes, "plan_trip", fake_plan)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.viewer = users.create_user(self.store, "Watcher", users.ROLE_VIEWER)
        self.viewer_cookie = self.session(self.viewer.id)

    def plan(self, cookie: str) -> int:
        return self.call("GET", f"/api/shared-routes/{self.route.token}/plan", cookie=cookie)[0]

    def test_its_owner_and_a_viewer_it_is_shared_with_may_plan_it(self) -> None:
        self.assertEqual(self.plan(self.owner_cookie), 200)
        body = self.planned[-1]
        self.assertEqual([(point.lat, point.lon) for point in body.waypoints], [(40.0, -83.0), (40.2, -83.2)])
        self.assertEqual((body.sources, body.compare_fastest, body.off_map), (["ours"], False, "engines"))
        self.assertEqual(self.plan(self.viewer_cookie), 404)
        self.share({"users": [self.viewer.id]})
        self.assertEqual(self.plan(self.viewer_cookie), 200)

    def test_a_viewer_still_may_not_plan_routes_of_their_own(self) -> None:
        status, _ = self.call("POST", "/api/route", cookie=self.viewer_cookie,
                              body={"waypoints": POINTS, "csrf_token": self.csrf(self.viewer_cookie)})
        self.assertEqual(status, 403)

    def test_the_body_follows_the_saved_options(self) -> None:
        from app.routes.saved_routes import plan_body

        loop = {"center_lat": 40.0, "center_lon": -83.0, "radius": 10, "unit": "mi", "start": "stop", "direction": "cw"}
        route = saved_routes.SavedRoute(id=1, owner_id=1, name="x", waypoints=POINTS, created_at="", updated_at="", summary={},
                                        options={"backroads": False, "penalty": 5, "sources": ["ours", "nokey"], "loop": loop})
        body = plan_body(route, lambda engine: False)
        self.assertEqual((body["penalty"], body["sources"], body["loop"], body["waypoints"]), (1, ["ours"], loop, [{"lat": 40.2, "lon": -83.2}]))
        route.options = {"lock": {"middle": POINTS, "keep": {"coords": []}}, "loop": loop}
        body = plan_body(route, lambda engine: True)
        self.assertNotIn("loop", body)
        self.assertEqual(body["keep"], {"coords": []})
