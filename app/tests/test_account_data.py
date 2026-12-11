"""Downloading all of one person's data and loading it into another account."""
from __future__ import annotations

from app.models import api_keys, provider_keys, saved_routes, users
from app.tests.route_support import RoutesTestCase


class AccountDataTest(RoutesTestCase):
    def post(self, cookie: str, path: str, body: dict) -> tuple[int, dict]:
        return self.call("POST", path, cookie=cookie, body={**body, "csrf_token": self.csrf(cookie)})

    def test_round_trip(self) -> None:
        options = {"backroads": True, "penalty": 8.0, "road_rules": {}, "sources": ["ours"], "combine": "best"}
        saved_routes.create(self.store, self.owner.id, "To the lake", [{"lat": 40.0, "lon": -83.0, "label": "A"},
                                                                       {"lat": 40.1, "lon": -83.1, "label": "B"}],
                            options, {"seconds": 600, "meters": 9000, "main_seconds": 0, "main_meters": 0})
        saved_routes.set_prefs(self.store, self.owner.id, {"backroads": False, "penalty": 12.0})
        status, data = self.call("GET", "/api/account/export", cookie=self.owner_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(data["format"], "backroad-route-finder/1")
        self.assertEqual(len(data["saved_routes"]), 1)
        self.assertEqual(data["planner_prefs"]["penalty"], 12.0)
        self.assertNotIn("keys", data)

        status, reply = self.post(self.user_cookie, "/api/account/import", {"data": data})
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["routes_added"], 1)
        self.assertTrue(reply["prefs_replaced"])
        mine = saved_routes.list_routes(self.store, self.user.id)
        self.assertEqual([r.name for r in mine], ["To the lake"])
        self.assertEqual(saved_routes.get_prefs(self.store, self.user.id)["penalty"], 12.0)

        # The same file again adds nothing.
        status, reply = self.post(self.user_cookie, "/api/account/import", {"data": data})
        self.assertEqual((reply["routes_added"], reply["routes_skipped"]), (0, 1))
        self.assertEqual(len(saved_routes.list_routes(self.store, self.user.id)), 1)

    def test_routes_only_file_keeps_the_rest(self) -> None:
        """The Saved routes zip's manifest: only routes (one followed by hand), nothing else touched."""
        saved_routes.set_prefs(self.store, self.user.id, {"backroads": False, "penalty": 3.0})
        follow = {"coords": [[40.0, -83.0], [40.05, -83.05], [40.1, -83.1]], "seconds": 700,
                  "trip": [{"lat": 40.0, "lon": -83.0}, {"lat": 40.1, "lon": -83.1}]}
        data = {"format": "backroad-route-finder/1", "saved_routes": [{
            "name": "Woven", "waypoints": [{"lat": 40.0, "lon": -83.0, "label": "A"}, {"lat": 40.1, "lon": -83.1, "label": "B"}],
            "options": {"backroads": True, "penalty": 8.0, "follow": follow},
            "summary": {"seconds": 700, "meters": 9000, "main_seconds": 0, "main_meters": 0}}]}
        status, reply = self.post(self.user_cookie, "/api/account/import", {"data": data})
        self.assertEqual(status, 200, reply)
        self.assertEqual((reply["routes_added"], reply["prefs_replaced"]), (1, False))
        self.assertEqual(saved_routes.get_prefs(self.store, self.user.id)["penalty"], 3.0)
        status, listed = self.call("GET", "/api/saved-routes", cookie=self.user_cookie)
        self.assertEqual(listed["routes"][0]["options"]["follow"]["coords"], follow["coords"])

    def test_wrong_format(self) -> None:
        status, _ = self.post(self.user_cookie, "/api/account/import", {"data": {"format": "something-else"}})
        self.assertEqual(status, 400)


class ProviderKeysTransferTest(RoutesTestCase):
    """Routing engine keys: the owner's shared ones live in config.yaml, and an
    account file carries keys across."""

    def post(self, cookie: str, path: str, body: dict) -> tuple[int, dict]:
        return self.call("POST", path, cookie=cookie, body={**body, "csrf_token": self.csrf(cookie)})

    def test_shared_key_is_saved_in_config_yaml(self) -> None:
        status, reply = self.post(self.owner_cookie, "/api/owner/providers/graphhopper/key", {"key": "gh-shared-1234567"})
        self.assertEqual(status, 200, reply)
        self.assertIn('graphhopper: "gh-shared-1234567"', self.path.read_text(encoding="utf-8"))
        self.assertEqual(self.holder.get().file.provider_keys.graphhopper, "gh-shared-1234567")
        cfg = self.holder.get()
        self.assertEqual(provider_keys.get_all(self.control, cfg.file, self.store), {"graphhopper": "gh-shared-1234567"})
        # Not shown on the Settings screen.
        status, settings = self.call("GET", "/api/owner/settings", cookie=self.owner_cookie)
        self.assertEqual(status, 200)
        self.assertNotIn("gh-shared-1234567", str(settings))

        status, reply = self.post(self.owner_cookie, "/api/owner/providers/graphhopper/key/delete", {})
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.holder.get().file.provider_keys.graphhopper, "")

    def test_old_database_keys_move_to_config_yaml(self) -> None:
        # A shared key an instance kept from before instances (the moved database's).
        provider_keys.set_key(self.store, "ors", "ors-old-key-123456")
        self.assertEqual(provider_keys.get_all(self.control, None, self.store), {"ors": "ors-old-key-123456"})
        self.assertEqual(provider_keys.migrate_shared_to_config(self.store, self.holder), ["ors"])
        self.assertEqual(self.holder.get().file.provider_keys.ors, "ors-old-key-123456")
        self.assertEqual(provider_keys._open_all(self.store.get("meta", provider_keys.META_KEY) or {}, self.store.root), {})

    def test_export_and_import_carry_keys(self) -> None:
        provider_keys.set_user_key(self.store, self.owner.id, "tomtom", "tomtom-mine-123456")
        self.post(self.owner_cookie, "/api/owner/providers/here/key", {"key": "here-shared-123456"})
        status, data = self.call("GET", "/api/account/export", cookie=self.owner_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(data["api_keys"], {"tomtom": "tomtom-mine-123456"})
        self.assertEqual(data["shared_api_keys"], {"here": "here-shared-123456"})

        # Someone else loading the owner's file gets the personal keys, never the shared ones.
        status, reply = self.post(self.user_cookie, "/api/account/import", {"data": data})
        self.assertEqual(status, 200, reply)
        self.assertEqual((reply["api_keys_restored"], reply["shared_keys_restored"]), (1, 0))
        self.assertEqual(provider_keys.get_user_keys(self.store, self.user.id), {"tomtom": "tomtom-mine-123456"})

        # The owner loading it on a fresh install restores the shared keys into config.yaml.
        self.post(self.owner_cookie, "/api/owner/providers/here/key/delete", {})
        status, reply = self.post(self.owner_cookie, "/api/account/import", {"data": data})
        self.assertEqual(reply["shared_keys_restored"], 1)
        self.assertEqual(self.holder.get().file.provider_keys.here, "here-shared-123456")

        status, data = self.call("GET", "/api/account/export", cookie=self.user_cookie)
        self.assertIsNone(data["shared_api_keys"])

    def test_a_bad_key_in_the_file_is_refused(self) -> None:
        data = {"format": "backroad-route-finder/1", "api_keys": {"tomtom": "has space"}}
        status, _ = self.post(self.user_cookie, "/api/account/import", {"data": data})
        self.assertEqual(status, 400)

    def test_owner_copies_own_keys_to_shared(self) -> None:
        provider_keys.set_user_key(self.store, self.owner.id, "graphhopper", "gh-personal-123456")
        provider_keys.set_user_key(self.store, self.owner.id, "google", "google-personal-1234")
        status, reply = self.post(self.owner_cookie, "/api/owner/providers/copy-mine", {})
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["copied"], 2)
        keys = self.holder.get().file.provider_keys
        self.assertEqual((keys.graphhopper, keys.google), ("gh-personal-123456", "google-personal-1234"))
        status, _ = self.post(self.user_cookie, "/api/owner/providers/copy-mine", {})
        self.assertIn(status, (403, 404))


class InstanceKeysTest(RoutesTestCase):
    """Routing engine keys under instances: a person's own keys are sealed
    under their instance's root key, and the shared keys and the policy are
    the whole server's, kept in control.db."""

    def post(self, cookie: str, path: str, body: dict) -> tuple[int, dict]:
        return self.call("POST", path, cookie=cookie, body={**body, "csrf_token": self.csrf(cookie)})

    def test_own_keys_are_sealed_under_the_instance_root(self) -> None:
        from app.core import encryption

        self.assertNotEqual(self.store.root, self.holder.get().secret_key)
        provider_keys.set_user_key(self.store, self.user.id, "tomtom", "tomtom-mine-123456")
        sealed = self.store.get("users", self.user.id)[provider_keys.FIELD_PREFIX + "tomtom"]
        with self.assertRaises(encryption.CipherTextError):
            encryption.xchacha_decrypt_string(encryption.subkey(self.holder.get().secret_key, encryption.PURPOSE_PROVIDERS), sealed)
        self.assertEqual(provider_keys.get_user_keys(self.store, self.user.id), {"tomtom": "tomtom-mine-123456"})
        # The same sealed field copied into another instance does not open there.
        _, other, _ = self.second_instance()
        other_user = users.create_user(other, "Elsewhere", users.ROLE_USER)
        other.update_value("users", other_user.id, lambda record: record.update({provider_keys.FIELD_PREFIX + "tomtom": sealed}))
        self.assertEqual(provider_keys.get_user_keys(other, other_user.id), {})

    def test_the_policy_is_the_whole_servers(self) -> None:
        status, reply = self.post(self.owner_cookie, "/api/owner/providers/policy", {"engines": {"tomtom": "own"}})
        self.assertEqual(status, 200, reply)
        self.assertEqual(provider_keys.get_policy(self.control)["tomtom"], "own")
        self.assertIsNone(self.store.get("meta", provider_keys.POLICY_KEY))
        # The owner's control session sees and sets the same policy.
        status, reply = self.call("GET", "/api/owner/providers", cookie=self.control_cookie)
        self.assertEqual(status, 200, reply)
        self.assertEqual({e["id"]: e["policy"] for e in reply["engines"]}["tomtom"], "own")
        # An instance admin is not the owner: the shared keys are not theirs.
        status, _ = self.post(self.session(self.instance_admin.id), "/api/owner/providers/policy", {"engines": {"tomtom": "shared"}})
        self.assertEqual(status, 404)

    def test_an_old_policy_moves_into_control(self) -> None:
        self.store.put("meta", provider_keys.POLICY_KEY, {"engines": {"here": "own"}})
        self.assertTrue(provider_keys.migrate_policy_to_control(self.store, self.control))
        self.assertEqual(provider_keys.get_policy(self.control)["here"], "own")
        self.assertIsNone(self.store.get("meta", provider_keys.POLICY_KEY))
        self.assertFalse(provider_keys.migrate_policy_to_control(self.control, self.control))

    def test_a_shared_key_config_yaml_cannot_take_goes_to_control(self) -> None:
        from unittest import mock

        from app.core.config import ConfigError

        with mock.patch.object(type(self.holder), "set_secret_values", side_effect=ConfigError("read-only")):
            status, reply = self.post(self.owner_cookie, "/api/owner/providers/here/key", {"key": "here-shared-123456"})
        self.assertEqual(status, 200, reply)
        self.assertEqual(provider_keys._stored(self.control), {"here": "here-shared-123456"})
        self.assertEqual(provider_keys._stored(self.store), {})
        # Every instance uses it.
        _, other, _ = self.second_instance()
        self.assertEqual(provider_keys.get_all(self.control, None, other), {"here": "here-shared-123456"})

    def test_account_data_is_not_in_control(self) -> None:
        status, _ = self.call("GET", "/api/account/export", cookie=self.control_cookie)
        self.assertEqual(status, 404)
        status, _ = self.post(self.control_cookie, "/api/account/import", {"data": {"format": "backroad-route-finder/1"}})
        self.assertEqual(status, 404)

    def test_shared_keys_leave_only_with_the_owners_session(self) -> None:
        self.post(self.owner_cookie, "/api/owner/providers/here/key", {"key": "here-shared-123456"})
        status, data = self.call("GET", "/api/account/export", cookie=self.owner_cookie)
        self.assertEqual(data["shared_api_keys"], {"here": "here-shared-123456"})
        owner_key, _ = api_keys.issue_api_key(self.store, self.owner.id, "mine", users.ROLE_USER, 3600)
        status, data = self.call("GET", "/api/account/export", key=owner_key)
        self.assertEqual(status, 200, data)
        self.assertIsNone(data["shared_api_keys"])
        self.assertIsNone(data["shared_key_policy"])

