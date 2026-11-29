import json
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN
from tests.test_notify_action_recovery import isolated_app
from tests import test_native_notify_api as notify_tests


class NativeNotifyReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    headers = {"X-Token": TOKEN}

    def url(self):
        return "/api/notify/action-requests/" + self.request_id

    def seed(self, app, root, action="edit"):
        helper = notify_tests.NativeNotifyApiTests()
        helper.seed()
        with patch("fls_manager.notify.send_one") as sender:
            response = helper.post(app.test_client(), helper.data(action))
        sender.assert_not_called()
        self.assertEqual(response.status_code, 200, response.json)
        path = root / "data/notify_requests" / (self.request_id + ".json")
        return path, response.json.get("item_id", "")

    def query(self, app, headers=None):
        targets = (
            "fls_manager.notify_actions.notification_config", "fls_manager.notify_actions.mutate_notification",
            "fls_manager.routes.notify.native.notification_config", "fls_manager.routes.notify.native.load_tasks",
            "fls_manager.routes.notify.native.mutate_notification", "fls_manager.routes.notify.native.read_receipt",
            "fls_manager.config.save_config", "fls_manager.notify.send_one",
            "fls_manager.notify_deliveries.start_delivery", "requests.sessions.Session.request",
        )
        with ExitStack() as stack:
            for target in targets:
                stack.enter_context(patch(target, side_effect=AssertionError("GET read current state or performed an action")))
            return app.test_client().get(self.url(), headers=headers or self.headers)

    def expected(self, action, target, *, complete=True):
        results = [] if action == "default" else [
            {"target_id": target, "status": "succeeded" if complete else "unknown"}]
        return {"ok": True, "receipt": {"request_id": self.request_id, "kind": "notify_config",
            "action": action, "state": "recorded" if complete else "unknown", "saved": True if complete else None,
            "results": results}}

    def write_signed(self, app, path, row):
        from fls_manager.notify_native import fingerprint
        row = {key: value for key, value in row.items() if key != "signature"}
        row["signature"] = fingerprint(row, app.secret_key)
        path.write_text(json.dumps(row), encoding="utf-8")

    def test_all_five_actions_recover_original_results_after_channels_and_defaults_change_without_current_reads(self):
        for action in ("new", "edit", "toggle", "delete", "default"):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager.config import save_config
                path, target = self.seed(app, root, action)
                row = json.loads(path.read_bytes())
                save_config({"notify_items": [], "notify_default_ids": []})
                before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
                response = self.query(app)
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json, self.expected(action, target))
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual({str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}, before)
                for private in ("private.example", "secret-token", "private-body", "private-device", "Alpha", "Edited",
                                "default_ids", "WEBHOOK", str(root), row["intent"], row["before"], row["after"], row["signature"]):
                    self.assertNotIn(private, response.get_data(as_text=True))

    def test_prepared_and_failed_are_unknown_even_when_current_configuration_matches(self):
        for action in ("new", "edit", "toggle", "delete", "default"):
            with self.subTest(action=action), isolated_app() as (app, root):
                path, target = self.seed(app, root, action)
                original = json.loads(path.read_bytes())
                for state in ("prepared", "failed"):
                    with self.subTest(state=state):
                        self.write_signed(app, path, dict(original, state=state))
                        before = path.read_bytes()
                        response = self.query(app)
                        self.assertEqual(response.status_code, 200, response.json)
                        self.assertEqual(response.json, self.expected(action, target, complete=False))
                        self.assertEqual(path.read_bytes(), before)

    def test_unsigned_and_tampered_native_receipts_are_unavailable(self):
        with isolated_app() as (app, root):
            path, _ = self.seed(app, root)
            row = json.loads(path.read_bytes())
            for field in ("signature", "intent_kind", "input_version"):
                with self.subTest(missing=field):
                    changed = {key: value for key, value in row.items() if key != field}
                    path.write_text(json.dumps(changed), encoding="utf-8")
                    raw = path.read_bytes()
                    self.assertEqual(self.query(app).status_code, 503)
                    self.assertEqual(path.read_bytes(), raw)
            for field in ("signature", "intent", "before", "after", "input_version", "state", "scope"):
                with self.subTest(tampered=field):
                    changed = dict(row, **{field: "b" * 64 if field != "state" else "prepared"})
                    path.write_text(json.dumps(changed), encoding="utf-8")
                    raw = path.read_bytes()
                    self.assertEqual(self.query(app).status_code, 503)
                    self.assertEqual(path.read_bytes(), raw)

    def test_signed_invalid_schema_scope_default_and_new_identity_are_rejected(self):
        with isolated_app() as (app, root):
            path, _ = self.seed(app, root)
            row = json.loads(path.read_bytes())
            invalid = [("state", "unknown"), ("request_id", "b" * 32), ("scope", "other:n"),
                       ("scope", "new:n"), ("scope", "edit:"), ("scope", "edit:n\n"),
                       ("scope", "edit:" + "n" * 201), ("scope", "default:n"),
                       ("updated_at", "invalid"), ("before", "invalid"), ("after", "invalid"),
                       ("intent_kind", "other"), ("input_version", "c" * 64)]
            for field, value in invalid:
                with self.subTest(field=field, value=value):
                    self.write_signed(app, path, dict(row, **{field: value}))
                    raw = path.read_bytes()
                    self.assertEqual(self.query(app).status_code, 503)
                    self.assertEqual(path.read_bytes(), raw)

    def test_corrupt_duplicate_oversize_and_wrong_signing_key_are_unavailable(self):
        with isolated_app() as (app, root):
            path, _ = self.seed(app, root)
            original = path.read_bytes()
            duplicate = original[:-1] + b', "state": "completed"}'
            for raw in (b"{}", b"null", b"\xff", duplicate, b"x" * (1024 * 1024 + 1)):
                with self.subTest(data=raw[:40]):
                    path.write_bytes(raw)
                    response = self.query(app)
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertEqual(response.json, {"ok": False, "error_code": "action_receipt_unavailable"})
                    self.assertEqual(path.read_bytes(), raw)
            path.write_bytes(original)
            with patch.dict(app.config, {"SECRET_KEY": "different-fixture-key"}):
                self.assertEqual(self.query(app).status_code, 503)
            self.assertEqual(path.read_bytes(), original)

    def test_auth_missing_invalid_ids_and_queries_never_create_receipts(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            self.assertEqual(client.get(self.url()).status_code, 401)
            response = self.query(app)
            self.assertEqual(response.status_code, 404, response.json)
            self.assertEqual(response.json, {"ok": False, "error_code": "action_receipt_missing"})
            self.assertEqual(client.get("/api/notify/action-requests/invalid", headers=self.headers).status_code, 400)
            self.assertEqual(client.get(self.url() + "?retry=1", headers=self.headers).status_code, 400)
            self.assertFalse((root / "data/notify_requests").exists())

    def test_installation_change_unavailable_and_restore_busy_guard_original_bytes(self):
        with isolated_app() as (app, root):
            from tests import test_native_storage_busy as busy_tests
            from fls_manager import action_receipts
            restoring = busy_tests.NativeStorageBusyTests().restore_after_auth(app)
            path, _ = self.seed(app, root)
            before = path.read_bytes()
            identity = app.config["NATIVE_INSTALLATION"]["installation_id"]
            headers = dict(self.headers, **{"X-FLS-Installation": identity})
            marker = root / ".fls-installation.json"
            original = marker.read_bytes()
            with patch.object(action_receipts, "_read", side_effect=AssertionError("identity guard failed")):
                self.assertEqual(self.query(app, dict(headers, **{"X-FLS-Installation": "b" * 32})).status_code, 409)
                marker.write_bytes(b"preserve-invalid")
                self.assertEqual(self.query(app, headers).status_code, 503)
                self.assertEqual(marker.read_bytes(), b"preserve-invalid")
                marker.write_bytes(original)
            with restoring():
                response = self.query(app, headers)
            busy_tests.NativeStorageBusyTests().assert_busy(response)
            self.assertEqual(path.read_bytes(), before)

    @unittest.skipUnless(hasattr(os, "link"), "hardlinks unavailable in this Python build")
    def test_hardlinked_receipt_is_unavailable(self):
        with isolated_app() as (app, root):
            path, _ = self.seed(app, root)
            target = root / "private.json"
            target.write_bytes(path.read_bytes())
            path.unlink()
            os.link(target, path)
            self.assertEqual(self.query(app).status_code, 503)

    @unittest.skipIf(os.name == "nt", "POSIX symlink fixture")
    def test_symlinked_file_and_directory_are_unavailable(self):
        with isolated_app() as (app, root):
            path, _ = self.seed(app, root)
            target = root / "private.json"
            target.write_bytes(path.read_bytes())
            path.unlink()
            path.symlink_to(target)
            self.assertEqual(self.query(app).status_code, 503)
            path.unlink()
            path.parent.rmdir()
            path.parent.symlink_to(root, target_is_directory=True)
            self.assertEqual(self.query(app).status_code, 503)
