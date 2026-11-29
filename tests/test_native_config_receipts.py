import json
import os
import unittest
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app
from tests import test_native_config_api as config_tests


class NativeConfigReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    headers = {"X-Token": TOKEN}

    def url(self, kind="save"):
        return f"/api/config/action-requests/{kind}/{self.request_id}"

    def seed(self, app, root, kind="save"):
        config_tests.NativeConfigApiTests().seed()
        client = app.test_client()
        revision = client.get("/api/config/settings", headers=self.headers).json["revision"]
        data = {"request_id": self.request_id, "expected_revision": revision}
        if kind == "save":
            data["settings"] = {"random_delay_seconds": 17}
        with patch("fls_manager.routes.config.native.cleanup_logs"), \
                patch("fls_manager.routes.config.native.reload_scheduler"):
            response = client.post("/api/config/settings" if kind == "save" else "/api/config/apply",
                                   headers=self.headers, json=data)
        self.assertEqual(response.status_code, 200, response.json)
        return root / "data/config_requests" / (self.request_id + ".json")

    def query(self, app, kind="save", headers=None):
        from fls_manager.routes.config import native
        from fls_manager import config
        with patch.object(native, "_resolve_prepared_save", side_effect=AssertionError("GET inferred current config")), \
                patch.object(native, "_config_snapshot", side_effect=AssertionError("GET read current config")), \
                patch.object(native, "_apply_config", side_effect=AssertionError("GET applied config")), \
                patch.object(native, "save_config", side_effect=AssertionError("GET saved config")), \
                patch.object(config, "save_config", side_effect=AssertionError("GET mutated config")):
            return app.test_client().get(self.url(kind), headers=headers or self.headers)

    def expected(self, kind="save", *, state="recorded", saved=True, apply_status="succeeded", reauth=False):
        return {"ok": True, "receipt": {
            "request_id": self.request_id, "kind": "config_" + kind, "state": state,
            "saved": saved, "apply_status": apply_status, "reauth_required": reauth, "results": []}}

    def test_original_save_and_apply_survive_later_config_changes_without_reading_or_writing_current_state(self):
        for kind in ("save", "apply"):
            with self.subTest(kind=kind), isolated_app() as (app, root):
                from fls_manager.config import save_config
                path = self.seed(app, root, kind)
                original = json.loads(path.read_bytes())
                save_config({"random_delay_seconds": 23, "online_script_source": "https://private.invalid/?secret=value"})
                before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
                response = self.query(app, kind)
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.json, self.expected(kind))
                self.assertEqual({str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}, before)
                for private in ("random_delay_seconds", "private.invalid", "secret", str(root),
                                original["fingerprint"], original["input_revision"], original["saved_revision"]):
                    self.assertNotIn(private, response.get_data(as_text=True))

    def test_incomplete_save_never_confirms_inferred_saved_flag_or_matching_revision(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            row = json.loads(path.read_bytes())
            for state in ("prepared", "failed", "unknown"):
                for saved in (True, False, None):
                    with self.subTest(state=state, saved=saved):
                        path.write_text(json.dumps(dict(row, state=state, saved=saved, apply_status="unknown")), encoding="utf-8")
                        before = path.read_bytes()
                        response = self.query(app)
                        self.assertEqual(response.status_code, 200, response.json)
                        self.assertEqual(response.json, self.expected(state="unknown", saved=None, apply_status="unknown"))
                        self.assertEqual(path.read_bytes(), before)

    def test_saved_and_applied_are_separate_and_pending_application_is_unknown(self):
        for kind in ("save", "apply"):
            with self.subTest(kind=kind), isolated_app() as (app, root):
                path = self.seed(app, root, kind)
                row = json.loads(path.read_bytes())
                for applied in ("succeeded", "failed", "unknown", "pending", None):
                    with self.subTest(applied=applied):
                        path.write_text(json.dumps(dict(row, apply_status=applied)), encoding="utf-8")
                        response = self.query(app, kind)
                        terminal = applied in ("succeeded", "failed")
                        self.assertEqual(response.status_code, 200, response.json)
                        self.assertEqual(response.json, self.expected(kind, state="recorded" if terminal else "unknown",
                            apply_status=applied if terminal else "unknown"))
                for state in ("prepared", "failed", "unknown"):
                    path.write_text(json.dumps(dict(row, state=state, apply_status="unknown")), encoding="utf-8")
                    response = self.query(app, kind)
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertEqual(response.json, self.expected(kind, state="unknown",
                        saved=True if kind == "apply" else None, apply_status="unknown"))

    def test_authentication_change_requires_new_login_but_keeps_original_receipt(self):
        with isolated_app() as (app, root), patch.dict("os.environ", {"FLS_TOKEN": ""}):
            helper = config_tests.NativeConfigApiTests()
            helper.seed()
            client, headers = helper.session(app)
            revision = client.get("/api/config/settings").json["revision"]
            with patch("fls_manager.routes.config.native.cleanup_logs"), \
                    patch("fls_manager.routes.config.native.reload_scheduler"):
                response = client.post("/api/config/settings", headers=headers, json={
                    "request_id": self.request_id, "expected_revision": revision,
                    "credentials": {"token_action": "replace", "admin_token": "private-replacement-token"}})
            self.assertEqual(response.status_code, 200, response.json)
            path = root / "data/config_requests" / (self.request_id + ".json")
            before = path.read_bytes()
            self.assertEqual(client.get(self.url()).status_code, 401)
            fresh, _ = helper.session(app, "private-replacement-token")
            recovered = fresh.get(self.url())
            self.assertEqual(recovered.status_code, 200, recovered.json)
            self.assertEqual(recovered.json, self.expected(reauth=True))
            self.assertEqual(path.read_bytes(), before)

    def test_partial_apply_failure_is_retained_without_repeating_cleanup_or_scheduler(self):
        with isolated_app() as (app, root):
            self.seed(app, root)
            client = app.test_client()
            revision = client.get("/api/config/settings", headers=self.headers).json["revision"]
            with patch("fls_manager.routes.config.native.cleanup_logs", side_effect=OSError("private failure")) as cleanup, \
                    patch("fls_manager.routes.config.native.reload_scheduler") as reload:
                response = client.post("/api/config/apply", headers=self.headers, json={
                    "request_id": "b" * 32, "expected_revision": revision})
                self.assertEqual(response.status_code, 200, response.json)
                path = root / "data/config_requests" / ("b" * 32 + ".json")
                before = path.read_bytes()
                result = client.get("/api/config/action-requests/apply/" + "b" * 32, headers=self.headers)
                self.assertEqual(result.status_code, 200, result.json)
                self.assertEqual(result.json["receipt"]["apply_status"], "failed")
                self.assertEqual(result.json["receipt"]["state"], "recorded")
                cleanup.assert_called_once()
                reload.assert_called_once()
                self.assertEqual(path.read_bytes(), before)
                self.assertNotIn("private failure", result.get_data(as_text=True))

    def test_missing_invalid_kind_query_and_auth_never_create_or_infer_receipts(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            self.assertEqual(client.get(self.url()).status_code, 401)
            response = client.get(self.url(), headers=self.headers)
            self.assertEqual(response.status_code, 404, response.json)
            self.assertEqual(response.json, {"ok": False, "error_code": "action_receipt_missing"})
            self.assertEqual(client.get(self.url("other"), headers=self.headers).status_code, 400)
            self.assertEqual(client.get("/api/config/action-requests/save/invalid", headers=self.headers).status_code, 400)
            self.assertEqual(client.get(self.url() + "?retry=1", headers=self.headers).status_code, 400)
            self.assertFalse((root / "data/config_requests").exists())

    def test_wrong_kind_corrupt_duplicate_and_oversize_receipts_are_unavailable_and_preserved(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            row = json.loads(path.read_bytes())
            self.assertEqual(self.query(app, "apply").status_code, 503)
            invalid = [b"{}", b'{"request_id":"a","request_id":"b"}', b"x" * (1024 * 1024 + 1)]
            for key, value in [("request_id", "b" * 32), ("kind", "other"), ("state", "other"),
                               ("saved", "true"), ("saved", None), ("apply_status", "running"),
                               ("reauth_required", 1), ("fingerprint", "bad"), ("input_revision", "bad"),
                               ("saved_revision", ""), ("target_revision", "bad")]:
                invalid.append(json.dumps(dict(row, **{key: value})).encode())
            for raw in invalid:
                with self.subTest(raw=raw[:100]):
                    path.write_bytes(raw)
                    result = self.query(app)
                    self.assertEqual(result.status_code, 503, result.json)
                    self.assertEqual(result.json, {"ok": False, "error_code": "action_receipt_unavailable"})
                    self.assertEqual(path.read_bytes(), raw)

    def test_installation_change_unavailable_and_restore_busy_guard_receipts(self):
        with isolated_app() as (app, root):
            from tests.test_native_storage_busy import NativeStorageBusyTests
            from fls_manager import action_receipts
            restoring = NativeStorageBusyTests().restore_after_auth(app)
            path = self.seed(app, root)
            before = path.read_bytes()
            identity = app.config["NATIVE_INSTALLATION"]["installation_id"]
            headers = dict(self.headers, **{"X-FLS-Installation": identity})
            marker = root / ".fls-installation.json"
            original = marker.read_bytes()
            with patch.object(action_receipts, "_read", side_effect=AssertionError("guard failed")):
                wrong = dict(headers, **{"X-FLS-Installation": "b" * 32})
                self.assertEqual(self.query(app, headers=wrong).status_code, 409)
                marker.write_bytes(b"preserve-invalid")
                self.assertEqual(self.query(app, headers=headers).status_code, 503)
                self.assertEqual(marker.read_bytes(), b"preserve-invalid")
                marker.write_bytes(original)
            with restoring():
                response = self.query(app, headers=headers)
            NativeStorageBusyTests().assert_busy(response)
            self.assertEqual(path.read_bytes(), before)

    @unittest.skipUnless(hasattr(os, "link"), "hardlinks unavailable in this Python build")
    def test_hardlink_is_unavailable(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            target = root / "private.json"
            target.write_bytes(path.read_bytes())
            path.unlink()
            os.link(target, path)
            self.assertEqual(self.query(app).status_code, 503)

    @unittest.skipIf(os.name == "nt", "POSIX symlink fixture")
    def test_symlinked_file_and_directory_are_unavailable(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            target = root / "private.json"
            target.write_bytes(path.read_bytes())
            path.unlink()
            path.symlink_to(target)
            self.assertEqual(self.query(app).status_code, 503)
            path.unlink()
            path.parent.rmdir()
            path.parent.symlink_to(root, target_is_directory=True)
            self.assertEqual(self.query(app).status_code, 503)
