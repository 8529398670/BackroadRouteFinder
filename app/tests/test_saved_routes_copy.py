"""Saved routes and planner settings in a copy of one account's data
(user_data.py) and in a mirror (mirrors.py): the parts saved_routes.py
registers."""
from __future__ import annotations

from app.core.db import BUCKET_SAVED_ROUTES
from app.models import mirrors, saved_routes, user_data, users
from app.tests.route_support import RoutesTestCase

POINTS = [{"lat": 40.0, "lon": -83.0, "label": "A"}, {"lat": 40.2, "lon": -83.2, "label": "B"}]


class SavedRoutesCopyTest(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.alice = users.create_user(self.store, "Alice", users.ROLE_USER)
        self.bob = users.create_user(self.store, "Bob", users.ROLE_USER)
        self.lake = saved_routes.create(self.store, self.alice.id, "To the lake", POINTS, {"backroads": True}, {"seconds": 60})
        saved_routes.set_share(self.store, self.alice.id, self.lake.id, [self.user.id])
        saved_routes.set_public(self.store, self.alice.id, self.lake.id, True, {"title": "lake"})
        gone = saved_routes.create(self.store, self.alice.id, "Gone", POINTS, {}, {})
        saved_routes.delete(self.store, self.alice.id, gone.id)
        saved_routes.set_prefs(self.store, self.alice.id, {"backroads": True, "penalty": 3})
        saved_routes.add_places(self.store, self.alice.id, [{"name": "Lake", "lat": 40.2, "lon": -83.2}])

    def copy(self, **options) -> user_data.CopyReport:
        return user_data.copy_user_data(self.store, self.bob.id, self.alice.id, None, user_data.CopyOptions(**options))

    def part(self, report: user_data.CopyReport, name: str) -> user_data.PartReport:
        return next(part for part in report.parts if part.name == name)

    def test_a_copy_is_the_new_accounts_own_route(self) -> None:
        report = self.copy()
        self.assertEqual(self.part(report, "saved_routes").copied, 1)
        self.assertEqual(self.part(report, "planner").copied, 2)
        self.assertIn("routes_shared_with_them", [part.name for part in report.not_copied])
        [copied] = saved_routes.list_routes(self.store, self.bob.id)
        self.assertEqual((copied.name, copied.waypoints, copied.options), ("To the lake", POINTS, {"backroads": True}))
        self.assertNotEqual(copied.token, self.lake.token)
        self.assertEqual((copied.share_users, copied.public_token, copied.public_trip), ([], "", None))
        self.assertEqual(saved_routes.get_prefs(self.store, self.bob.id), {"backroads": True, "penalty": 3})
        self.assertEqual([place["name"] for place in saved_routes.get_places(self.store, self.bob.id)], ["Lake"])
        # The original is untouched.
        original = saved_routes.get(self.store, self.alice.id, self.lake.id)
        self.assertEqual((original.share_users, bool(original.public_token)), ([self.user.id], True))

    def test_dry_run_writes_nothing_and_clashes_follow_the_rule(self) -> None:
        report = self.copy(dry_run=True)
        self.assertEqual(self.part(report, "saved_routes").copied, 1)
        self.assertEqual(saved_routes.list_routes(self.store, self.bob.id), [])
        saved_routes.create(self.store, self.bob.id, "to the LAKE", POINTS, {}, {})
        saved_routes.set_prefs(self.store, self.bob.id, {"backroads": False})
        report = self.copy()
        self.assertEqual(self.part(report, "saved_routes").clashes, ["To the lake"])
        self.assertEqual(sorted(route.name for route in saved_routes.list_routes(self.store, self.bob.id)),
                         ["To the lake (from Alice)", "to the LAKE"])
        self.assertEqual(self.part(report, "planner").skipped, 1)
        self.assertEqual(saved_routes.get_prefs(self.store, self.bob.id), {"backroads": False})
        report = self.copy(on_name_clash=user_data.CLASH_SKIP)
        self.assertEqual(self.part(report, "saved_routes").skipped, 1)


class SavedRoutesMirrorTest(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.alice = users.create_user(self.store, "Alice", users.ROLE_USER)
        self.bob = users.create_user(self.store, "Bob", users.ROLE_USER)
        self.lake = saved_routes.create(self.store, self.alice.id, "To the lake", POINTS, {}, {})

    def test_a_mirror_keeps_routes_in_step_and_each_side_its_own_links(self) -> None:
        mirror = mirrors.create_mirror(self.store, self.alice.id, self.bob.id, False, "", None)
        [copy] = saved_routes.list_routes(self.store, self.bob.id)
        self.assertNotEqual(copy.token, self.lake.token)
        saved_routes.set_public(self.store, self.bob.id, copy.id, True, {"title": "bob's"})
        saved_routes.rename(self.store, self.alice.id, self.lake.id, "To the big lake", None)
        mirrors.sync_mirror(self.store, mirror.id)
        copy = saved_routes.get(self.store, self.bob.id, copy.id)
        self.assertEqual(copy.name, "To the big lake")
        self.assertEqual(copy.public_trip, {"title": "bob's"})
        # Sharing on Alice's side is hers alone: nothing to mirror.
        saved_routes.set_share(self.store, self.alice.id, self.lake.id, [self.user.id])
        synced = mirrors.sync_mirror(self.store, mirror.id)
        self.assertEqual(saved_routes.get(self.store, self.bob.id, copy.id).share_users, [])
        self.assertFalse(synced.last_error)
        saved_routes.delete(self.store, self.alice.id, self.lake.id)
        mirrors.sync_mirror(self.store, mirror.id)
        self.assertEqual(saved_routes.list_routes(self.store, self.bob.id), [])
        self.assertIsNotNone(self.store.get(BUCKET_SAVED_ROUTES, copy.id)["deleted_at"])
