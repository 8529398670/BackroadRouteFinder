"""Saved routes and planner settings in an account's move to another instance
(app/models/transfer.py): the export and import hooks saved_routes.py
registers, and what the delete after the move leaves."""
from __future__ import annotations

import io
import json
import tarfile
from typing import Any

from app.core.db import BUCKET_SAVED_ROUTES
from app.models import credentials, saved_routes, transfer, user_data, users
from app.tests.route_support import RoutesTestCase

POINTS = [{"lat": 40.0, "lon": -83.0, "label": "A"}, {"lat": 40.2, "lon": -83.2, "label": "B"}]
SUMMARY = {"seconds": 60.0, "meters": 1000.0, "main_seconds": 0.0, "main_meters": 0.0}
OPTIONS = {"backroads": True, "penalty": 3.0}
LIMIT = 1 << 30


def bundle_of(parts: dict[str, list[dict[str, Any]]], name: str = "Alice") -> bytes:
    """A bundle made by hand, for what an export would never write."""
    buffer = io.BytesIO()
    manifest = {
        "format": 1, "app": transfer.config.APP_SLUG, "exported_at": "2026-12-14T12:00:00Z",
        "account": {"id": 7, "display_name": name, "role": "user", "expires_at": None},
        "parts": [{"name": part, "records": len(lines)} for part, lines in parts.items()], "not_transferred": [],
    }
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        entries = [("manifest.json", json.dumps(manifest).encode())]
        entries += [(f"parts/{part}.jsonl", "".join(json.dumps(line) + "\n" for line in lines).encode()) for part, lines in parts.items()]
        for path, data in entries:
            info = tarfile.TarInfo(path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class SavedRoutesTransferTest(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.alice = users.create_user(self.store, "Alice", users.ROLE_USER)
        self.bob = users.create_user(self.store, "Bob", users.ROLE_USER)
        self.private = saved_routes.create(self.store, self.alice.id, "Private", POINTS, dict(OPTIONS), dict(SUMMARY))
        self.named = saved_routes.create(self.store, self.alice.id, "Shared by name", POINTS, dict(OPTIONS), dict(SUMMARY))
        saved_routes.set_share(self.store, self.alice.id, self.named.id, [self.user.id])
        self.public = saved_routes.create(self.store, self.alice.id, "Public link", POINTS, {}, dict(SUMMARY))
        self.public = saved_routes.set_public(self.store, self.alice.id, self.public.id, True, {"title": "trip"})
        gone = saved_routes.create(self.store, self.alice.id, "Gone", POINTS, {}, {})
        saved_routes.delete(self.store, self.alice.id, gone.id)
        # Someone else's route, shared with Alice: it stays where it is.
        self.theirs = saved_routes.create(self.store, self.user.id, "Theirs", POINTS, {}, {})
        saved_routes.set_share(self.store, self.user.id, self.theirs.id, [self.alice.id])
        saved_routes.set_prefs(self.store, self.alice.id, {"backroads": False, "penalty": 2.0, "map_labels": "english"})
        saved_routes.add_places(self.store, self.alice.id, [{"name": "Lake", "lat": 40.2, "lon": -83.2}])

    def export(self) -> bytes:
        chunks: list[bytes] = []
        transfer.export_user_data(self.store, self.alice.id, None, chunks.append)
        return b"".join(chunks)

    def load(self, data: bytes, **options: Any) -> transfer.ImportReport:
        return transfer.import_user_data(
            self.store, self.bob.id, None, io.BytesIO(data), transfer.ImportOptions(**options), LIMIT,
        )

    def part(self, report: transfer.ImportReport, name: str) -> user_data.PartReport:
        return next(part for part in report.parts if part.name == name)

    def test_the_export_lists_the_parts_and_leaves_others_routes_behind(self) -> None:
        data = self.export()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            names = tar.getnames()
            lines = [json.loads(line) for line in tar.extractfile("parts/saved_routes.jsonl").read().decode().splitlines()]
        self.assertIn("parts/saved_routes.jsonl", names)
        self.assertIn("parts/planner.jsonl", names)
        self.assertNotIn("parts/routes_shared_with_them.jsonl", names)
        self.assertEqual(sorted(line["name"] for line in lines), ["Private", "Public link", "Shared by name"])
        for line in lines:
            for own in ("token", "share", "public"):
                self.assertNotIn(own, line)

    def test_the_import_makes_the_targets_own_unshared_routes(self) -> None:
        report = self.load(self.export())
        self.assertEqual((self.part(report, "saved_routes").copied, self.part(report, "planner").copied), (3, 2))
        arrived = {route.name: route for route in saved_routes.list_routes(self.store, self.bob.id)}
        self.assertEqual(sorted(arrived), ["Private", "Public link", "Shared by name"])
        route = arrived["Private"]
        self.assertEqual((route.waypoints, route.options["penalty"], route.summary), (POINTS, 3.0, SUMMARY))
        self.assertEqual((route.share_users, route.public_token, route.public_trip), ([], "", None))
        self.assertNotIn(route.token, {self.private.token, self.named.token, self.public.token})
        self.assertEqual(saved_routes.get_prefs(self.store, self.bob.id)["map_labels"], "english")
        self.assertEqual([place["name"] for place in saved_routes.get_places(self.store, self.bob.id)], ["Lake"])
        # The source is untouched until the account is deleted.
        self.assertEqual(len(saved_routes.list_routes(self.store, self.alice.id)), 3)

    def test_clashes_and_existing_planner_values_follow_the_copy_rules(self) -> None:
        saved_routes.create(self.store, self.bob.id, "private", POINTS, {}, {})
        saved_routes.set_prefs(self.store, self.bob.id, {"backroads": True})
        report = self.load(self.export(), from_name="ignored")
        self.assertEqual(self.part(report, "saved_routes").clashes, ["Private"])
        self.assertEqual(self.part(report, "planner").skipped, 1)
        self.assertEqual(sorted(route.name for route in saved_routes.list_routes(self.store, self.bob.id)),
                         ["Private (from Alice)", "Public link", "Shared by name", "private"])
        self.assertEqual(saved_routes.get_prefs(self.store, self.bob.id), {"backroads": True})
        # Skip leaves the clashing route out.
        self.store.delete_where(BUCKET_SAVED_ROUTES, lambda _key, record: record["owner_id"] == self.bob.id and record["name"] != "private")
        report = self.load(self.export(), on_name_clash=user_data.CLASH_SKIP)
        self.assertEqual(self.part(report, "saved_routes").skipped, 1)

    def test_a_dry_run_writes_nothing(self) -> None:
        report = self.load(self.export(), dry_run=True)
        self.assertEqual(self.part(report, "saved_routes").copied, 3)
        self.assertEqual(saved_routes.list_routes(self.store, self.bob.id), [])
        self.assertIsNone(saved_routes.get_prefs(self.store, self.bob.id))

    def test_the_delete_after_the_move_takes_what_nobody_else_sees(self) -> None:
        credentials.delete_user(self.store, self.alice.id, None, moved=True)
        left = {record["name"]: record for _, record in self.store.all(BUCKET_SAVED_ROUTES) if record["owner_id"] == self.alice.id}
        # Shared with someone by name, or by a public link: the others keep it.
        self.assertEqual(sorted(left), ["Public link", "Shared by name"])
        self.assertEqual(left["Shared by name"]["share"]["users"], [self.user.id])
        self.assertEqual(left["Public link"]["public"]["token"], self.public.public_token)
        self.assertEqual([route.name for route in saved_routes.shared_with(self.store, self.user.id)], ["Shared by name"])
        # Someone else's route, shared with the account, is theirs and stays.
        self.assertEqual(saved_routes.get(self.store, self.user.id, self.theirs.id).name, "Theirs")

    def test_a_delete_that_is_not_after_a_move_leaves_every_route_as_before(self) -> None:
        credentials.delete_user(self.store, self.alice.id, None)
        self.assertEqual(sum(1 for _, record in self.store.all(BUCKET_SAVED_ROUTES) if record["owner_id"] == self.alice.id), 4)

    def test_a_malformed_record_is_a_bad_bundle(self) -> None:
        good = {"id": 1, "name": "Fine", "waypoints": POINTS, "options": {}, "summary": {}}
        cases = {
            "saved_routes": [
                {**good, "id": None},
                {**good, "name": ""},
                {**good, "waypoints": POINTS[:1]},
                {**good, "waypoints": [{"lat": 95, "lon": 0}, {"lat": 1, "lon": 1}]},
                {**good, "options": "x"},
                {**good, "options": {"penalty": 9999}},
                {**good, "updated_at": "yesterday"},
            ],
            "planner": [{"planner": "x"}, {"planner": {"penalty": 0}}, {"recent_places": [{"name": "", "lat": 0, "lon": 0}]}, {"recent_places": "x"}],
        }
        for part, lines in cases.items():
            for line in lines:
                with self.subTest(part=part, line=line):
                    with self.assertRaises(transfer.BadBundleError):
                        self.load(bundle_of({part: [line]}))
                    self.assertEqual(saved_routes.list_routes(self.store, self.bob.id), [])
        self.load(bundle_of({"saved_routes": [good]}))
        self.assertEqual([route.name for route in saved_routes.list_routes(self.store, self.bob.id)], ["Fine"])
