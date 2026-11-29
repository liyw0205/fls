import copy
import json
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app
from tests import test_native_proxy_checks as check_tests


class NativeProxyCheckReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    headers = {"X-Token": TOKEN}

    def url(self, request_id=None):
        return "/api/proxy/check-requests/" + (request_id or self.request_id)

    def seed(self, app, root, *, draft=False, kind="quality", retry=False):
        from fls_manager import proxy_checks as checks
        helper = check_tests.NativeProxyCheckTests()
        helper.seed()
        data = helper.data()
        data["kind"] = kind
        if draft:
            data.pop("proxy_id")
            data.pop("version")
            data["draft"] = {"settings": {"name": "private-draft", "type": "http",
                "host": "private.example", "port": "8080", "enabled": True},
                "credentials": {"password_action": "replace", "password": "private-password"}}
        with patch.object(checks, "_launch"):
            response = helper.post(app.test_client(), data)
        self.assertEqual(response.status_code, 200, response.json)
        def probe(_proxy, _item):
            return dict(status="succeeded", reachable=True, http_success=True,
                        status_code=200, elapsed_ms=7, error_code="")
        with patch.object(checks, "_probe", side_effect=probe):
            checks._run(self.request_id, {}, app.secret_key)
        if retry:
            with patch.object(checks, "_launch"):
                result = helper.post(app.test_client(), {"request_id": "b" * 32, "version": data["version"]},
                                     "/api/proxy/checks/" + self.request_id + "/retry")
            self.assertEqual(result.status_code, 200, result.json)
        return root / "data/proxy_checks" / (self.request_id + ".json")

    def signed(self, app, path, row):
        from fls_manager.proxy_actions import _fingerprint
        row = {key: value for key, value in row.items() if key != "signature"}
        row["signature"] = _fingerprint(row, app.secret_key)
        path.write_text(json.dumps(row), encoding="utf-8")

    def query(self, app, request_id=None, headers=None):
        targets = ("_proxies", "get_check", "_public", "_index", "_legacy", "start_check", "_launch", "_probe", "_save")
        with ExitStack() as stack:
            for target in targets:
                stack.enter_context(patch("fls_manager.proxy_checks." + target,
                    side_effect=AssertionError("Recovery GET depended on current state or executed work")))
            stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("network")))
            return app.test_client().get(self.url(request_id), headers=headers or self.headers)

    def test_saved_and_draft_completed_receipts_survive_removed_targets_index_and_active_state(self):
        for draft in (False, True):
            for kind in ("test", "quality"):
                with self.subTest(draft=draft, kind=kind), isolated_app() as (app, root):
                    from fls_manager import models, proxy_checks as checks
                    path = self.seed(app, root, draft=draft, kind=kind)
                    models.save_proxies([])
                    checks.INDEX_FILE.write_text("[]", encoding="utf-8")
                    checks.ACTIVE.clear()
                    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
                    response = self.query(app)
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    receipt = response.json["receipt"]
                    self.assertEqual(receipt["kind"], "proxy_check")
                    self.assertEqual(receipt["request_id"], self.request_id)
                    self.assertEqual(receipt["check_kind"], kind)
                    self.assertEqual(receipt["source"], "draft" if draft else "saved")
                    self.assertEqual(receipt["status"], "succeeded")
                    self.assertEqual(receipt["state"], "recorded")
                    self.assertEqual(receipt["completed"], receipt["total"])
                    self.assertEqual([item["index"] for item in receipt["items"]], list(range(1, receipt["total"] + 1)))
                    raw = json.loads(path.read_bytes())
                    for secret in ("Alpha", "private", "https://", raw["signature"], raw["intent"], str(root)):
                        self.assertNotIn(secret, response.get_data(as_text=True))
                    self.assertNotIn("saved", receipt)
                    self.assertEqual({p: p.read_bytes() for p in root.rglob("*") if p.is_file()}, before)

    def test_inflight_states_stay_unknown_while_persisted_completed_items_remain_visible(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            original = json.loads(path.read_bytes())
            for status in ("queued", "running", "unknown"):
                with self.subTest(status=status):
                    row = copy.deepcopy(original)
                    row["status"] = status
                    row["items"][-1].update(status="running", reachable=None, http_success=None,
                        status_code=None, elapsed_ms=None, error_code="")
                    self.signed(app, path, row)
                    before = path.read_bytes()
                    response = self.query(app)
                    self.assertEqual(response.status_code, 200, response.json)
                    receipt = response.json["receipt"]
                    self.assertEqual((receipt["state"], receipt["status"]), ("unknown", "unknown"))
                    self.assertEqual(receipt["completed"], 2)
                    self.assertEqual(receipt["items"][-1]["status"], "unknown")
                    self.assertEqual(receipt["items"][0]["status"], "succeeded")
                    self.assertEqual(path.read_bytes(), before)

    def test_partial_failed_and_start_failed_describe_original_observations(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            original = json.loads(path.read_bytes())
            for status in ("partial", "failed", "start_failed"):
                with self.subTest(status=status):
                    row = copy.deepcopy(original)
                    row["status"] = "failed" if status == "start_failed" else status
                    for item in row["items"][-1:] if status == "partial" else row["items"]:
                        item.update(status="failed", reachable=False, http_success=None,
                            status_code=None, elapsed_ms=3, error_code="timeout")
                        if status == "start_failed":
                            item.update(status="pending", reachable=None, elapsed_ms=None, error_code="")
                    row["error_code"] = "start_failed" if status == "start_failed" else ""
                    self.signed(app, path, row)
                    response = self.query(app)
                    self.assertEqual(response.status_code, 200, response.json)
                    receipt = response.json["receipt"]
                    self.assertEqual(receipt["state"], "recorded")
                    self.assertEqual(receipt["status"], row["status"])
                    self.assertEqual(receipt["completed"], 0 if status == "start_failed" else 3)
                    self.assertEqual(receipt["error_code"], row["error_code"])

    def test_retry_is_a_separate_request_and_query_never_starts_another_attempt(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root, retry=True)
            before = path.read_bytes()
            self.assertEqual(self.query(app).json["receipt"]["retry_of"], "")
            retry = self.query(app, "b" * 32)
            self.assertEqual(retry.status_code, 200, retry.json)
            self.assertEqual(retry.json["receipt"]["retry_of"], self.request_id)
            self.assertEqual(retry.json["receipt"]["state"], "unknown")
            self.assertEqual(path.read_bytes(), before)

    def test_signed_malformed_and_contradictory_fields_are_rejected(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            original = json.loads(path.read_bytes())
            changes = [{"request_id": "b" * 32}, {"id": "b" * 32}, {"source": "legacy"},
                {"kind": "other"}, {"status": "partial"}, {"status": "failed"},
                {"error_code": "private-error"}, {"retry_of": "invalid"}, {"retry_of": self.request_id}, {"items": []},
                {"items": [dict(original["items"][0], elapsed_ms=True)]},
                {"items": [dict(original["items"][0], http_success=False)]},
                {"items": [dict(original["items"][0], status_code=99)]},
                {"items": [dict(original["items"][0], status="running")]},
                {"items": [dict(original["items"][0], mode="private-mode")]},
                {"items": [dict(original["items"][0], error_code="private-error")]},
                {"signature": "b" * 64}, {"intent": "invalid"}]
            for change in changes:
                with self.subTest(change=change):
                    self.signed(app, path, dict(original, **change))
                    if "signature" in change:
                        row = json.loads(path.read_bytes())
                        row["signature"] = change["signature"]
                        path.write_text(json.dumps(row), encoding="utf-8")
                    before = path.read_bytes()
                    self.assertEqual(self.query(app).status_code, 503)
                    self.assertEqual(path.read_bytes(), before)

    def test_corrupt_duplicate_oversized_and_wrong_key_preserve_original_bytes(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            original = path.read_bytes()
            for raw in (b"null", b"{}", b"\xff", original[:-1] + b', "status": "succeeded"}',
                        b" " * (64 * 1024) + original):
                with self.subTest(raw=raw[:30]):
                    path.write_bytes(raw)
                    response = self.query(app)
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertEqual(path.read_bytes(), raw)
            path.write_bytes(original)
            with patch.dict(app.config, SECRET_KEY="different-fixture-key"):
                self.assertEqual(self.query(app).status_code, 503)
            self.assertEqual(path.read_bytes(), original)

    def test_auth_ids_missing_receipt_and_extra_queries_have_no_writes(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            self.assertEqual(client.get(self.url()).status_code, 401)
            self.assertEqual(self.query(app).status_code, 404)
            self.assertEqual(client.get(self.url("invalid"), headers=self.headers).status_code, 400)
            self.assertEqual(client.get(self.url() + "?retry=1", headers=self.headers).status_code, 400)
            self.assertFalse((root / "data/proxy_checks").exists())

    def test_identity_and_restore_busy_guards_precede_receipt_reads(self):
        with isolated_app() as (app, root):
            from fls_manager import action_receipts
            from tests.test_native_storage_busy import NativeStorageBusyTests
            busy = NativeStorageBusyTests()
            restoring = busy.restore_after_auth(app)
            path = self.seed(app, root)
            before = path.read_bytes()
            identity = app.config["NATIVE_INSTALLATION"]["installation_id"]
            headers = dict(self.headers, **{"X-FLS-Installation": identity})
            with patch.object(action_receipts, "_read", side_effect=AssertionError("identity guard failed")):
                self.assertEqual(self.query(app, headers=dict(headers, **{"X-FLS-Installation": "b" * 32})).status_code, 409)
            with restoring():
                response = self.query(app, headers=headers)
            busy.assert_busy(response)
            self.assertEqual(path.read_bytes(), before)

    @unittest.skipUnless(hasattr(os, "link"), "hardlinks unavailable")
    def test_hardlinked_receipt_is_unavailable(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            os.link(path, root / "other.json")
            self.assertEqual(self.query(app).status_code, 503)

    @unittest.skipIf(os.name == "nt", "POSIX symlink fixture")
    def test_symlinked_receipt_and_directory_are_unavailable(self):
        with isolated_app() as (app, root):
            path = self.seed(app, root)
            other = root / "other.json"
            path.rename(other)
            path.symlink_to(other)
            self.assertEqual(self.query(app).status_code, 503)
            path.unlink()
            path.parent.rmdir()
            path.parent.symlink_to(root, target_is_directory=True)
            self.assertEqual(self.query(app).status_code, 503)
