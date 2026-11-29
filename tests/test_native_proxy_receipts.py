import json
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app
from tests import test_native_proxy_api as proxy_tests


class NativeProxyReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    headers = {"X-Token": TOKEN}

    def url(self):
        return "/api/proxy/action-requests/" + self.request_id

    def seed(self, app, root, action="edit"):
        helper = proxy_tests.NativeProxyApiTests()
        helper.seed()
        response = helper.post(app.test_client(), helper.data(action))
        self.assertEqual(response.status_code, 200, response.json)
        path = root / "data/proxy_requests" / (self.request_id + ".json")
        return path, response.json["proxy_id"]

    def query(self, app, headers=None):
        targets = (
            "fls_manager.models.load_proxies", "fls_manager.models.save_proxies",
            "fls_manager.routes.proxy.native.load_proxies", "fls_manager.routes.proxy.native.load_tasks",
            "fls_manager.routes.proxy.native.mutate_proxy", "fls_manager.proxy_actions.mutate_proxy",
            "fls_manager.proxy_checks.start_check", "fls_manager.proxy_checks.get_check",
            "requests.sessions.Session.request",
        )
        with ExitStack() as stack:
            for target in targets:
                stack.enter_context(patch(target, side_effect=AssertionError("GET read current state or performed an action")))
            return app.test_client().get(self.url(), headers=headers or self.headers)

    def expected(self, action, target, *, complete=True):
        return {"ok": True, "receipt": {"request_id": self.request_id, "kind": "proxy_config",
            "action": action, "state": "recorded" if complete else "unknown", "saved": True if complete else None,
            "results": [{"target_id": target, "status": "succeeded" if complete else "unknown"}]}}

    def write_signed(self, app, path, row):
        from fls_manager.proxy_actions import _fingerprint
        row = {key: value for key, value in row.items() if key != "signature"}
        row["signature"] = _fingerprint(row, app.secret_key)
        path.write_text(json.dumps(row), encoding="utf-8")

    def test_all_four_actions_recover_original_results_after_target_changes_without_reading_current_state(self):
        for action in ("new", "edit", "toggle", "delete"):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import models
                path, target = self.seed(app, root, action)
                row = json.loads(path.read_bytes())
                models.save_proxies([])
                before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
                response = self.query(app)
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json, self.expected(action, target))
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual({str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}, before)
                for private in ("localhost", "private-user", "private-password", "Alpha", "Edited", str(root),
                                row["intent"], row["before"], row["after"], row["signature"]):
                    self.assertNotIn(private, response.get_data(as_text=True))

    def test_prepared_and_failed_are_unknown_even_when_current_proxy_matches(self):
        for action in ("new", "edit", "toggle", "delete"):
            with self.subTest(action=action), isolated_app() as (app, root):
                path, target = self.seed(app, root, action)
                original = json.loads(path.read_bytes())
                for state in ("prepared", "failed"):
                    with self.subTest(state=state):
                        self.write_signed(app, path, dict(original, state=state))
                        before = path.read_bytes()
                        result = self.query(app)
                        self.assertEqual(result.status_code, 200, result.json)
                        self.assertEqual(result.json, self.expected(action, target, complete=False))
                        self.assertEqual(path.read_bytes(), before)

    def test_unsigned_web_receipt_stays_legacy_only_and_new_endpoint_requires_valid_hmac(self):
        with isolated_app() as (app, root):
            path, _ = self.seed(app, root)
            row = json.loads(path.read_bytes())
            unsigned = {key: value for key, value in row.items() if key not in ("signature", "intent_kind", "input_version")}
            path.write_text(json.dumps(unsigned), encoding="utf-8")
            before = path.read_bytes()
            legacy = app.test_client().get("/api/proxy/requests/" + self.request_id, headers=self.headers)
            self.assertEqual(legacy.status_code, 200, legacy.json)
            self.assertTrue(legacy.json["saved"])
            self.assertEqual(self.query(app).status_code, 503)
            self.assertEqual(path.read_bytes(), before)
            for key in ("signature", "intent", "before", "after", "input_version", "state", "scope"):
                with self.subTest(field=key):
                    changed = dict(row, **{key: "b" * 64 if key != "state" else "prepared"})
                    path.write_text(json.dumps(changed), encoding="utf-8")
                    raw = path.read_bytes()
                    self.assertEqual(self.query(app).status_code, 503)
                    self.assertEqual(path.read_bytes(), raw)

    def test_signed_invalid_schema_scope_and_new_identity_are_rejected(self):
        with isolated_app() as (app, root):
            path, _ = self.seed(app, root)
            row = json.loads(path.read_bytes())
            invalid = [("state", "unknown"), ("request_id", "b" * 32), ("scope", "other:p"),
                       ("scope", "new:p"), ("scope", "edit:"), ("scope", "edit:p\n"),
                       ("scope", "edit:" + "p" * 201), ("updated_at", "invalid"),
                       ("before", "invalid"), ("after", "invalid"), ("intent_kind", "other"),
                       ("input_version", "c" * 64)]
            for key, value in invalid:
                with self.subTest(field=key, value=value):
                    self.write_signed(app, path, dict(row, **{key: value}))
                    raw = path.read_bytes()
                    self.assertEqual(self.query(app).status_code, 503)
                    self.assertEqual(path.read_bytes(), raw)

    def test_corrupt_duplicate_oversize_and_wrong_signing_key_are_unavailable(self):
        with isolated_app() as (app, root):
            path, _ = self.seed(app, root)
            raw = path.read_bytes()
            duplicate = raw[:-1] + b', "state": "completed"}'
            for data in (b"{}", b"null", b"\xff", duplicate, b"x" * (1024 * 1024 + 1)):
                with self.subTest(data=data[:40]):
                    path.write_bytes(data)
                    result = self.query(app)
                    self.assertEqual(result.status_code, 503, result.json)
                    self.assertEqual(result.json, {"ok": False, "error_code": "action_receipt_unavailable"})
                    self.assertEqual(path.read_bytes(), data)
            path.write_bytes(raw)
            with patch.dict(app.config, {"SECRET_KEY": "different-fixture-key"}):
                self.assertEqual(self.query(app).status_code, 503)
            self.assertEqual(path.read_bytes(), raw)

    def test_auth_missing_invalid_ids_and_queries_never_create_receipts(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            self.assertEqual(client.get(self.url()).status_code, 401)
            response = self.query(app)
            self.assertEqual(response.status_code, 404, response.json)
            self.assertEqual(response.json, {"ok": False, "error_code": "action_receipt_missing"})
            self.assertEqual(client.get("/api/proxy/action-requests/invalid", headers=self.headers).status_code, 400)
            self.assertEqual(client.get(self.url() + "?retry=1", headers=self.headers).status_code, 400)
            self.assertFalse((root / "data/proxy_requests").exists())

    def test_installation_change_unavailable_and_restore_busy_guard_original_bytes(self):
        with isolated_app() as (app, root):
            from tests.test_native_storage_busy import NativeStorageBusyTests
            from fls_manager import action_receipts
            restoring = NativeStorageBusyTests().restore_after_auth(app)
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
            NativeStorageBusyTests().assert_busy(response)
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
