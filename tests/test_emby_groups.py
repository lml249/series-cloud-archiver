from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from series_cloud_archiver.emby_groups import (
    EmbyGroupsClient,
    main,
    select_canonical_movie,
    sync_emby_groups,
    validate_manifest,
)


def movie(item_id: str, tmdb_id: int, path: str, year: int = 2000) -> dict:
    return {
        "Id": item_id,
        "Name": f"Movie {tmdb_id}",
        "Path": path,
        "ProductionYear": year,
        "ProviderIds": {"Tmdb": str(tmdb_id)},
    }


def manifest(*, preferred_item_id: str = "") -> dict:
    first = {"tmdb_id": 101, "title": "First", "year": 2001}
    if preferred_item_id:
        first["preferred_item_id"] = preferred_item_id
    return {
        "version": 1,
        "allow_unowned_global_read_fallback": True,
        "expected": {
            "collections": 1,
            "collection_memberships": 2,
            "playlists": 1,
            "playlist_memberships": 2,
        },
        "groups": [
            {
                "type": "collection",
                "name": "Collection A",
                "items": [
                    first,
                    {"tmdb_id": 102, "title": "Second", "year": 2002},
                ],
            },
            {
                "type": "playlist",
                "name": "Playlist A",
                "items": [
                    {"tmdb_id": 102, "title": "Second", "year": 2002},
                    {"tmdb_id": 101, "title": "First", "year": 2001},
                ],
            },
        ],
    }


class FakeClient:
    def __init__(self) -> None:
        self.movies = [
            movie("local-101", 101, "/local-test/hlink/movie/First.mkv", 2001),
            movie("strm-101", 101, "/local-test/mv3/strm/movie/First.strm", 2001),
            movie("local-102", 102, "/local-test/hlink/movie/Second.mkv", 2002),
        ]
        self.collection_rows = []
        self.playlist_rows = []
        self.collection_members = {}
        self.playlist_members = {}
        self.users = [
            {"Id": "user-1", "Name": "One", "Policy": {"IsDisabled": False, "IsAdministrator": True}},
            {"Id": "user-2", "Name": "Two", "Policy": {"IsDisabled": False, "IsAdministrator": False}},
            {"Id": "disabled", "Name": "Disabled", "Policy": {"IsDisabled": True, "IsAdministrator": True}},
        ]
        self.access = {}
        self.global_visibility = False
        self.calls = []
        self.fail_action = ""
        self.next_collection = 1
        self.next_playlist = 1

    def movie_items(self):
        self.calls.append(("movie_items",))
        return list(self.movies)

    def collections(self):
        self.calls.append(("collections",))
        return list(self.collection_rows)

    def collection_items(self, collection_id):
        self.calls.append(("collection_items", str(collection_id)))
        ids = self.collection_members.get(str(collection_id), [])
        by_id = {item["Id"]: item for item in self.movies}
        return [dict(by_id[item_id]) for item_id in ids]

    def playlists(self, user_id=""):
        self.calls.append(("playlists", user_id))
        return list(self.playlist_rows)

    def playlist_items(self, playlist_id, user_id=""):
        self.calls.append(("playlist_items", str(playlist_id), user_id))
        rows = []
        for index, item_id in enumerate(self.playlist_members.get(str(playlist_id), [])):
            item = next(row for row in self.movies if row["Id"] == item_id)
            rows.append({**item, "PlaylistItemId": f"entry-{item_id}-{index}"})
        return rows

    def enabled_users(self):
        self.calls.append(("enabled_users",))
        return [row for row in self.users if not row["Policy"]["IsDisabled"]]

    def authenticated_user(self, actor_user_id, actor_access_token):
        self.calls.append(("authenticated_user", actor_user_id, bool(actor_access_token)))
        return next((row for row in self.users if row["Id"] == actor_user_id), {})

    def create_collection(self, name, item_ids):
        self.calls.append(("create_collection", name, tuple(item_ids)))
        if self.fail_action == "create_collection":
            return {"ok": False, "http_status": 500, "response": {}}
        item_id = f"collection-{self.next_collection}"
        self.next_collection += 1
        self.collection_rows.append({"Id": item_id, "Name": name})
        self.collection_members[item_id] = list(item_ids)
        return {"ok": True, "http_status": 200, "response": {"Id": item_id}}

    def add_collection_items(self, collection_id, item_ids):
        self.calls.append(("add_collection_items", str(collection_id), tuple(item_ids)))
        if self.fail_action == "add_collection_items":
            return {"ok": False, "http_status": 500, "response": {}}
        current = self.collection_members[str(collection_id)]
        current.extend(item_id for item_id in item_ids if item_id not in current)
        return {"ok": True, "http_status": 204, "response": {}}

    def remove_collection_items(self, collection_id, item_ids):
        self.calls.append(("remove_collection_items", str(collection_id), tuple(item_ids)))
        if self.fail_action == "remove_collection_items":
            return {"ok": False, "http_status": 500, "response": {}}
        remove = set(item_ids)
        self.collection_members[str(collection_id)] = [
            item_id for item_id in self.collection_members[str(collection_id)] if item_id not in remove
        ]
        return {"ok": True, "http_status": 204, "response": {}}

    def create_playlist(self, name, item_ids, user_id=""):
        self.calls.append(("create_playlist", name, tuple(item_ids), user_id))
        if self.fail_action == "create_playlist":
            return {"ok": False, "http_status": 500, "response": {}}
        item_id = f"playlist-{self.next_playlist}"
        self.next_playlist += 1
        self.playlist_rows.append({"Id": item_id, "Name": name})
        self.playlist_members[item_id] = list(item_ids)
        return {"ok": True, "http_status": 200, "response": {"Id": item_id}}

    def add_playlist_items(self, playlist_id, item_ids, user_id=""):
        self.calls.append(("add_playlist_items", str(playlist_id), tuple(item_ids), user_id))
        if self.fail_action == "add_playlist_items":
            return {"ok": False, "http_status": 500, "response": {}}
        self.playlist_members[str(playlist_id)].extend(item_ids)
        return {"ok": True, "http_status": 204, "response": {}}

    def remove_playlist_items(self, playlist_id, entry_ids, user_id=""):
        self.calls.append(("remove_playlist_items", str(playlist_id), tuple(entry_ids), user_id))
        if self.fail_action == "remove_playlist_items":
            return {"ok": False, "http_status": 500, "response": {}}
        indexes = sorted((int(entry.rsplit("-", 1)[1]) for entry in entry_ids), reverse=True)
        for index in indexes:
            self.playlist_members[str(playlist_id)].pop(index)
        return {"ok": True, "http_status": 204, "response": {}}

    def move_playlist_item(self, playlist_id, entry_id, new_index):
        self.calls.append(("move_playlist_item", str(playlist_id), entry_id, new_index))
        if self.fail_action == "move_playlist_item":
            return {"ok": False, "http_status": 500, "response": {}}
        old_index = int(entry_id.rsplit("-", 1)[1])
        row = self.playlist_members[str(playlist_id)].pop(old_index)
        self.playlist_members[str(playlist_id)].insert(new_index, row)
        return {"ok": True, "http_status": 204, "response": {}}

    def share_read_access(self, item_ids, user_ids, actor_user_id, actor_access_token):
        self.calls.append(("share_read_access", tuple(item_ids), tuple(user_ids), actor_user_id))
        if self.fail_action == "share_read_access":
            return {"ok": False, "http_status": 500, "response": {}}
        if self.fail_action == "share_read_access_forbidden":
            return {"ok": False, "http_status": 403, "response": {}}
        for user_id in user_ids:
            self.access.setdefault(user_id, set()).update(item_ids)
        return {"ok": True, "http_status": 204, "response": {}}

    def visible_item_ids(self, user_id, item_ids):
        self.calls.append(("visible_item_ids", user_id, tuple(item_ids)))
        if self.global_visibility:
            return list(item_ids)
        allowed = self.access.get(user_id, set())
        return [item_id for item_id in item_ids if item_id in allowed]


def sync_fake(client: FakeClient, *, approve_sync: bool = False) -> dict:
    return sync_emby_groups(
        "http://emby",
        "token",
        manifest(),
        approve_sync=approve_sync,
        access_actor_user_id="user-1",
        access_token="user-token",
        client=client,
    )


class ManifestValidationTest(unittest.TestCase):
    def test_accepts_valid_manifest_and_rejects_duplicate_tmdb_and_count_mismatch(self) -> None:
        self.assertEqual(validate_manifest(manifest()), [])

        invalid = manifest()
        invalid["groups"][0]["items"][1]["tmdb_id"] = 101
        invalid["expected"]["collection_memberships"] = 99
        blockers = validate_manifest(invalid)

        self.assertIn("group_Collection A_duplicate_tmdb_id_101", blockers)
        self.assertIn("expected_collection_memberships_mismatch", blockers)


class CanonicalSelectionTest(unittest.TestCase):
    def test_prefers_local_over_strm_and_excludes_concert_paths(self) -> None:
        items = [
            movie("concert", 101, "/local-test/hlink/movie/concert/First.mkv"),
            movie("strm", 101, "/local-test/mv3/strm/movie/First.strm"),
            movie("local", 101, "/local-test/hlink/movie/First.mkv"),
        ]
        items[1]["MediaSources"] = [{"Path": "http://example.test/redirect"}]

        selected, blocker = select_canonical_movie(items, {"tmdb_id": 101, "title": "First", "year": 2001})

        self.assertEqual(selected["Id"], "local")
        self.assertEqual(blocker, "")

    def test_explicit_item_override_wins_and_tmdb_mismatch_blocks(self) -> None:
        items = [
            movie("local", 101, "/local-test/hlink/movie/First.mkv"),
            movie("special", 101, "/local-test/mv3/strm/movie/First.4Audio.strm"),
            movie("wrong", 999, "/local-test/hlink/movie/Wrong.mkv"),
        ]

        selected, blocker = select_canonical_movie(
            items,
            {"tmdb_id": 101, "title": "First", "year": 2001, "preferred_item_id": "special"},
        )
        self.assertEqual(selected["Id"], "special")
        self.assertEqual(blocker, "")

        selected, blocker = select_canonical_movie(
            items,
            {"tmdb_id": 101, "title": "First", "year": 2001, "preferred_item_id": "wrong"},
        )
        self.assertEqual(selected, {})
        self.assertEqual(blocker, "tmdb_101_preferred_item_tmdb_mismatch")

    def test_same_priority_duplicates_are_ambiguous(self) -> None:
        items = [
            movie("local-a", 101, "/local-test/library-a/First.A.mkv"),
            movie("local-b", 101, "/local-test/library-b/First.B.mkv"),
        ]

        selected, blocker = select_canonical_movie(items, {"tmdb_id": 101, "title": "First", "year": 2001})

        self.assertEqual(selected, {})
        self.assertEqual(blocker, "tmdb_101_canonical_version_ambiguous")


class EmbyGroupSyncTest(unittest.TestCase):
    def test_item_access_request_uses_admin_actor_context_only_for_that_request(self) -> None:
        class CapturingClient(EmbyGroupsClient):
            def _post_json(self, path, body, query=None):
                self.captured_path = path
                self.captured_body = body
                self.captured_headers = self._auth_headers()
                return {"ok": True, "http_status": 204, "response": {}}

            def _get(self, path, query):
                self.captured_get_path = path
                self.captured_get_headers = self._auth_headers()
                return {"Id": "admin-1"}

        client = CapturingClient("http://emby", "test-token")

        result = client.share_read_access(["playlist-1"], ["user-1"], "admin-1", "user-token")

        self.assertTrue(result["ok"])
        self.assertEqual(client.captured_path, "/emby/Items/Access")
        self.assertEqual(client.captured_body["ItemAccess"], "Read")
        self.assertIn('UserId="admin-1"', client.captured_headers["X-Emby-Authorization"])
        self.assertNotIn("X-Emby-Authorization", client._auth_headers())
        self.assertEqual(client.api_key, "test-token")

        authenticated = client.authenticated_user("admin-1", "user-token")
        self.assertEqual(authenticated["Id"], "admin-1")
        self.assertTrue(client.captured_get_path.endswith("Users/admin-1"))
        self.assertIn('UserId="admin-1"', client.captured_get_headers["X-Emby-Authorization"])
        self.assertEqual(client.api_key, "test-token")

    def test_dry_run_has_zero_writes_and_reports_counts(self) -> None:
        client = FakeClient()

        report = sync_fake(client)

        self.assertTrue(report["ok"])
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["status"], "ready_for_sync_approval")
        self.assertEqual(report["summary"]["collection_count"], 1)
        self.assertEqual(report["summary"]["collection_membership_count"], 2)
        self.assertEqual(report["summary"]["playlist_count"], 1)
        self.assertEqual(report["summary"]["playlist_membership_count"], 2)
        self.assertFalse(any(call[0].startswith(("create", "add", "remove", "move", "share")) for call in client.calls))

    def test_missing_movie_or_duplicate_existing_group_blocks_entire_batch(self) -> None:
        client = FakeClient()
        client.movies = [item for item in client.movies if item["ProviderIds"]["Tmdb"] != "102"]
        client.collection_rows = [
            {"Id": "collection-a", "Name": "Collection A"},
            {"Id": "collection-b", "Name": "Collection A"},
        ]

        report = sync_fake(client, approve_sync=True)

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "blocked")
        self.assertIn("tmdb_102_movie_not_found", report["blockers"])
        self.assertIn("duplicate_existing_collection_name_Collection A", report["blockers"])
        self.assertFalse(any(call[0].startswith(("create", "add", "remove", "move", "share")) for call in client.calls))

    def test_missing_enabled_admin_blocks_access_sync_before_writes(self) -> None:
        client = FakeClient()
        for user in client.users:
            user["Policy"]["IsAdministrator"] = False

        report = sync_fake(client, approve_sync=True)

        self.assertFalse(report["ok"])
        self.assertIn("enabled_emby_administrator_required_for_playlist_sharing", report["blockers"])
        self.assertFalse(any(call[0].startswith(("create", "add", "remove", "move", "share")) for call in client.calls))

    def test_first_sync_creates_groups_orders_playlist_and_shares_enabled_users(self) -> None:
        client = FakeClient()

        report = sync_fake(client, approve_sync=True)

        self.assertTrue(report["ok"])
        self.assertFalse(report["dry_run"])
        self.assertEqual(report["status"], "synced_verified")
        self.assertEqual(client.collection_members["collection-1"], ["local-101", "local-102"])
        self.assertEqual(client.playlist_members["playlist-1"], ["local-102", "local-101"])
        self.assertEqual(client.access["user-1"], {"playlist-1"})
        self.assertEqual(client.access["user-2"], {"playlist-1"})
        self.assertNotIn("disabled", client.access)
        share = next(call for call in client.calls if call[0] == "share_read_access")
        self.assertEqual(share[-1], "user-1")
        create_playlist = next(call for call in client.calls if call[0] == "create_playlist")
        self.assertEqual(create_playlist[-1], "")

    def test_exact_update_removes_extras_adds_missing_and_reorders_playlist(self) -> None:
        client = FakeClient()
        client.movies.append(movie("extra", 999, "/local-test/hlink/movie/Extra.mkv"))
        client.collection_rows = [{"Id": "existing-collection", "Name": "Collection A"}]
        client.collection_members["existing-collection"] = ["local-101", "extra"]
        client.playlist_rows = [{"Id": "existing-playlist", "Name": "Playlist A"}]
        client.playlist_members["existing-playlist"] = ["local-101", "extra", "local-102"]

        report = sync_fake(client, approve_sync=True)

        self.assertTrue(report["ok"])
        self.assertEqual(client.collection_members["existing-collection"], ["local-101", "local-102"])
        self.assertEqual(client.playlist_members["existing-playlist"], ["local-102", "local-101"])
        self.assertTrue(any(call[0] == "remove_collection_items" for call in client.calls))
        self.assertTrue(any(call[0] == "add_collection_items" for call in client.calls))
        self.assertTrue(any(call[0] == "remove_playlist_items" for call in client.calls))
        self.assertTrue(any(call[0] == "move_playlist_item" for call in client.calls))

    def test_api_failure_stops_later_writes_and_reports_partial_completion(self) -> None:
        client = FakeClient()
        client.fail_action = "create_playlist"

        report = sync_fake(client, approve_sync=True)

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "partial_failure")
        self.assertIn("playlist_Playlist A_create_failed", report["blockers"])
        self.assertEqual(client.collection_members["collection-1"], ["local-101", "local-102"])
        self.assertFalse(any(call[0] == "share_read_access" for call in client.calls))

    def test_unowned_global_playlists_accept_forbidden_acl_only_after_visibility_verification(self) -> None:
        client = FakeClient()
        client.fail_action = "share_read_access_forbidden"
        client.global_visibility = True

        report = sync_fake(client, approve_sync=True)

        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "synced_verified")
        self.assertEqual(report["access"]["verification"]["access_mode"], "unowned_global_read")
        self.assertIn("emby_unowned_playlist_explicit_read_acl_not_supported", report["warnings"])

    def test_forbidden_acl_still_fails_when_any_user_cannot_read_global_playlist(self) -> None:
        client = FakeClient()
        client.fail_action = "share_read_access_forbidden"

        report = sync_fake(client, approve_sync=True)

        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "partial_failure")
        self.assertTrue(any("playlist_read_access_verification_failed" in blocker for blocker in report["blockers"]))

    def test_forbidden_acl_is_a_hard_failure_without_explicit_manifest_fallback(self) -> None:
        client = FakeClient()
        client.fail_action = "share_read_access_forbidden"
        client.global_visibility = True
        locked_manifest = manifest()
        locked_manifest["allow_unowned_global_read_fallback"] = False

        report = sync_emby_groups(
            "http://emby",
            "token",
            locked_manifest,
            approve_sync=True,
            access_actor_user_id="user-1",
            access_token="user-token",
            client=client,
        )

        self.assertFalse(report["ok"])
        self.assertIn("playlist_read_access_share_failed", report["blockers"])
        self.assertFalse(any(call[0] == "visible_item_ids" for call in client.calls))

    def test_non_forbidden_share_failure_stops_before_visibility_checks(self) -> None:
        client = FakeClient()
        client.fail_action = "share_read_access"

        report = sync_fake(client, approve_sync=True)

        self.assertFalse(report["ok"])
        self.assertIn("playlist_read_access_share_failed", report["blockers"])
        self.assertFalse(any(call[0] == "visible_item_ids" for call in client.calls))

    def test_access_credentials_are_required_during_preflight(self) -> None:
        client = FakeClient()

        report = sync_emby_groups("http://emby", "token", manifest(), approve_sync=True, client=client)

        self.assertFalse(report["ok"])
        self.assertIn("emby_access_user_id_required", report["blockers"])
        self.assertIn("emby_access_token_required", report["blockers"])
        self.assertFalse(any(call[0].startswith(("create", "add", "remove", "move", "share")) for call in client.calls))

    def test_idempotent_rerun_has_no_membership_writes(self) -> None:
        client = FakeClient()
        first = sync_fake(client, approve_sync=True)
        self.assertTrue(first["ok"])
        client.calls.clear()

        second = sync_fake(client, approve_sync=True)

        self.assertTrue(second["ok"])
        membership_writes = {"create_collection", "add_collection_items", "remove_collection_items", "create_playlist", "add_playlist_items", "remove_playlist_items", "move_playlist_item"}
        self.assertFalse(any(call[0] in membership_writes for call in client.calls))
        self.assertTrue(any(call[0] == "share_read_access" for call in client.calls))


class EmbyGroupsCliTest(unittest.TestCase):
    def test_cli_default_is_dry_run_and_writes_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            manifest_file = root / "manifest.json"
            output_file = root / "report.json"
            env_file.write_text("EMBY_BASE_URL=http://emby\nEMBY_API_KEY=token\n", encoding="utf-8")
            manifest_file.write_text(json.dumps(manifest()), encoding="utf-8")

            original = sync_emby_groups
            try:
                import series_cloud_archiver.emby_groups as module

                module.sync_emby_groups = lambda *args, **kwargs: {
                    "ok": True,
                    "dry_run": not kwargs.get("approve_sync", False),
                    "status": "ready_for_sync_approval",
                    "blockers": [],
                }
                code = main([
                    "--env-file", str(env_file),
                    "--manifest", str(manifest_file),
                    "--output", str(output_file),
                ])
            finally:
                module.sync_emby_groups = original

            self.assertEqual(code, 0)
            report = json.loads(output_file.read_text(encoding="utf-8"))
            self.assertTrue(report["dry_run"])


if __name__ == "__main__":
    unittest.main()
