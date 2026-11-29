import json
import os
import unittest
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app, sample_task


class NativeEnvReceiptTests(unittest.TestCase):
    headers = {"X-Token": TOKEN}
    request_id = "a" * 32
    prefix = "/api/env/action-requests/"

    def seed(self, app, root, action="edit"):
        from fls_manager import models
        from fls_manager.global_env import env_version

        models.save_global_env({"PRIVATE_KEY": "original-secret"})
        models.save_tasks([sample_task("source-task", env={"IMPORTED_KEY": "source-secret"})])
        fields = {
            "new": {"key": "NEW_KEY", "value": "new-secret"},
            "edit": {"key": "PRIVATE_KEY", "original_key": "PRIVATE_KEY", "value": "edited-secret"},
            "delete": {"original_key": "PRIVATE_KEY"},
            "replace": {"env_text": 'REPLACED_KEY="replacement-secret"'},
            "import": {"items": ["source-task::IMPORTED_KEY"], "overwrite": False,
                       "sources": {"source-task::IMPORTED_KEY": env_version({"IMPORTED_KEY": "source-secret"})}},
        }[action]
        version = env_version(models.load_global_env(), ["PRIVATE_KEY"] if action in ("edit", "delete") else None)
        result = app.test_client().post("/api/env/mutate", headers=self.headers,
            json=dict(action=action, request_id=self.request_id, version=version, **fields))
        self.assertEqual(result.status_code, 200, result.json)
        return root / "data/global_env_requests" / (self.request_id + ".json")

    def query_without_current_state(self, app):
        from fls_manager import global_env, models
        from fls_manager.routes.env import native

        with patch.object(global_env, "mutate_global_env", side_effect=AssertionError("GET mutated variables")), \
                patch.object(native, "mutate_global_env", side_effect=AssertionError("GET replayed variables")), \
                patch.object(native, "load_global_env", side_effect=AssertionError("GET inferred current values")), \
                patch.object(models, "load_global_env", side_effect=AssertionError("GET read current variables")), \
                patch.object(global_env, "env_version", side_effect=AssertionError("GET compared fingerprints")):
            return app.test_client().get(self.prefix + self.request_id, headers=self.headers)

    def test_completed_all_actions_survive_later_edits_without_current_state_or_writes(self):
        for action in ("new", "edit", "delete", "replace", "import"):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import models

                path = self.seed(app, root, action)
                original = json.loads(path.read_bytes())
                models.save_global_env({"PRIVATE_KEY": "later-secret"})
                before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
                response = self.query_without_current_state(app)
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.json, {"ok": True, "receipt": {
                    "request_id": self.request_id, "kind": "global_env", "action": action,
                    "state": "recorded", "saved": True, "results": [],
                    "changed_count": original["changed_count"], "skipped_count": original["skipped_count"]}})
                self.assertEqual({str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}, before)
                for private in ("PRIVATE_KEY", "IMPORTED_KEY", "secret", str(root), original["before"], original["input_version"]):
                    self.assertNotIn(private, response.get_data(as_text=True))

    def test_prepared_and_failed_never_infer_success_from_matching_current_values(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            row = json.loads(path.read_bytes())
            for state in ("prepared", "failed"):
                with self.subTest(state=state):
                    path.write_text(json.dumps(dict(row, state=state)), encoding="utf-8")
                    before = path.read_bytes()
                    response = self.query_without_current_state(app)
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertEqual(response.json["receipt"], {
                        "request_id": self.request_id, "kind": "global_env", "action": "edit",
                        "state": "unknown", "saved": None, "results": [],
                        "changed_count": None, "skipped_count": None})
                    self.assertEqual(path.read_bytes(), before)

    def test_missing_invalid_query_and_authentication_do_not_create_receipts(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            path = self.prefix + self.request_id
            self.assertEqual(client.get(path).status_code, 401)
            missing = client.get(path, headers=self.headers)
            self.assertEqual(missing.status_code, 404, missing.json)
            self.assertEqual(missing.json, {"ok": False, "error_code": "action_receipt_missing"})
            self.assertEqual(client.get(self.prefix + "invalid", headers=self.headers).status_code, 400)
            self.assertEqual(client.get(path + "?replay=1", headers=self.headers).status_code, 400)
            self.assertFalse((root / "data/global_env_requests").exists())

    def test_corrupt_incomplete_duplicate_and_oversize_receipts_are_preserved(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            row = json.loads(path.read_bytes())
            invalid = [b"{}", b'{"request_id":"a","request_id":"b"}', b"x" * (1024 * 1024 + 1)]
            for field, value in [("request_id", "b" * 32), ("state", "other"), ("action", "run"),
                                 ("scope", "all"), ("keys", [1]), ("before", "bad"),
                                 ("changed_count", True), ("skipped_count", -1)]:
                invalid.append(json.dumps(dict(row, **{field: value})).encode())
            invalid.append(json.dumps({k: v for k, v in row.items() if k != "after"}).encode())
            for raw in invalid:
                with self.subTest(raw=raw[:100]):
                    path.write_bytes(raw)
                    response = self.query_without_current_state(app)
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertEqual(response.json, {"ok": False, "error_code": "action_receipt_unavailable"})
                    self.assertEqual(path.read_bytes(), raw)

    def test_installation_change_unavailable_and_restore_busy_never_read_receipt(self):
        with isolated_app() as (app, root):
            from tests.test_native_storage_busy import NativeStorageBusyTests
            from fls_manager import action_receipts

            restoring = NativeStorageBusyTests().restore_after_auth(app)
            path = self.seed(app, root)
            before = path.read_bytes()
            client = app.test_client()
            identity = app.config["NATIVE_INSTALLATION"]["installation_id"]
            headers = dict(self.headers, **{"X-FLS-Installation": identity})
            marker = root / ".fls-installation.json"
            original = marker.read_bytes()
            with patch.object(action_receipts, "_read", side_effect=AssertionError("guard read receipt")):
                wrong = dict(headers, **{"X-FLS-Installation": "b" * 32})
                self.assertEqual(client.get(self.prefix + self.request_id, headers=wrong).status_code, 409)
                marker.write_bytes(b"invalid-preserve")
                self.assertEqual(client.get(self.prefix + self.request_id, headers=headers).status_code, 503)
                self.assertEqual(marker.read_bytes(), b"invalid-preserve")
                marker.write_bytes(original)
            with restoring():
                result = client.get(self.prefix + self.request_id, headers=headers)
            NativeStorageBusyTests().assert_busy(result)
            self.assertEqual(path.read_bytes(), before)

    @unittest.skipUnless(hasattr(os, "link"), "hardlinks unavailable in this Python build")
    def test_hardlink_is_unavailable(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            target = root / "private.json"
            target.write_bytes(path.read_bytes())
            path.unlink()
            os.link(target, path)
            response = self.query_without_current_state(app)
            self.assertEqual(response.status_code, 503, response.json)

    @unittest.skipIf(os.name == "nt", "POSIX symlink fixture")
    def test_symlinked_file_and_parent_are_unavailable(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            target = root / "private.json"
            target.write_bytes(path.read_bytes())
            path.unlink()
            path.symlink_to(target)
            self.assertEqual(self.query_without_current_state(app).status_code, 503)
            path.unlink()
            path.parent.rmdir()
            path.parent.symlink_to(root, target_is_directory=True)
            self.assertEqual(self.query_without_current_state(app).status_code, 503)


if __name__ == "__main__":
    unittest.main()
