"""nav_return, what navigation does after the map is moved by hand: kept on the
account with the planner's defaults, and saved on its own."""
from __future__ import annotations

from app.models import saved_routes
from app.tests.route_support import RoutesTestCase


class NavReturnTest(RoutesTestCase):
    def send(self, path: str, body: dict) -> tuple[int, dict]:
        return self.call("POST", path, cookie=self.user_cookie, body={**body, "csrf_token": self.csrf(self.user_cookie)})

    def test_saved_alone_and_kept(self) -> None:
        status, reply = self.call("GET", "/api/planner/prefs", cookie=self.user_cookie)
        self.assertEqual((status, reply["prefs"]["nav_return"]), (200, "recenter"))
        status, reply = self.send("/api/planner/nav-return", {"nav_return": "follow"})
        self.assertEqual((status, reply["prefs"]["nav_return"]), (200, "follow"), reply)
        # The planner's defaults saved without it leave it alone.
        status, reply = self.send("/api/planner/prefs", {"backroads": True, "penalty": 4, "compare_fastest": True})
        self.assertEqual((status, reply["prefs"]["nav_return"]), (200, "follow"), reply)
        # Someone else's is their own.
        status, reply = self.call("GET", "/api/planner/prefs", cookie=self.owner_cookie)
        self.assertEqual(reply["prefs"]["nav_return"], "recenter")

    def test_a_bad_value_is_refused(self) -> None:
        status, _ = self.send("/api/planner/nav-return", {"nav_return": "sideways"})
        self.assertEqual(status, 400)
        self.assertIsNone(saved_routes.get_prefs(self.store, self.user.id))
