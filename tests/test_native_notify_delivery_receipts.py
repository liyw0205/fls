import json
import os
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

from tests.test_bulk_workflows import TOKEN
from tests.test_notify_action_recovery import isolated_app
from tests import test_native_notify_deliveries as fixtures

HeldThread = fixtures.HeldThread


class NativeNotifyDeliveryReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    headers = {"X-Token": TOKEN}

    def url(self, request_id=None):
        return "/api/notify/delivery-action-requests/" + (request_id or self.request_id)

    def seed(self, app, root, status="unknown", code="timeout"):
        from fls_manager.notify_transport import SendResult
        helper = fixtures.NativeNotifyDeliveriesTests()
        helper.seed()
        sender = Mock(return_value=SendResult(status, code))
        try:
            result = helper.start(app, sender=sender)
        finally:
            HeldThread.finish()
        sender.assert_called_once()
        path = root / "data/native_notify_deliveries" / (self.request_id + ".json")
        return path, result["delivery_id"]

    def query(self, app, request_id=None, headers=None):
        targets = ("fls_manager.notify_deliveries._history", "fls_manager.notify_deliveries.notification_config",
                   "fls_manager.notify_deliveries._public_receipt", "fls_manager.notify_deliveries._read",
                   "fls_manager.notify_deliveries._save", "fls_manager.notify_deliveries.start_delivery",
                   "fls_manager.notify_deliveries._run", "fls_manager.notify_deliveries.send_native",
                   "fls_manager.notify_deliveries.write_json", "fls_manager.notify.send_one",
                   "requests.sessions.Session.request")
        with ExitStack() as stack:
            for target in targets:
                stack.enter_context(patch(target, side_effect=AssertionError("Original GET accessed live state or acted")))
            return app.test_client().get(self.url(request_id), headers=headers or self.headers)

    def signed(self, app, path, row):
        from fls_manager.notify_native import fingerprint
        row = {key: value for key, value in row.items() if key != "signature"}
        row["signature"] = fingerprint(row, app.secret_key)
        path.write_text(json.dumps(row), encoding="utf-8")

    def test_original_results_survive_later_attempt_history_removal_and_channel_deletion(self):
        with isolated_app() as (app, root):
            from fls_manager import notify_deliveries as service, notify
            from fls_manager.config import save_config
            from fls_manager.notify_transport import SendResult
            path, delivery_id = self.seed(app, root)
            original = path.read_bytes()
            helper = fixtures.NativeNotifyDeliveriesTests()
            detail = service.delivery_detail(delivery_id)
            data = dict(helper.data("b" * 32), version=detail["version"], expected_attempt=1, confirm_truncated=False)
            sender = Mock(return_value=SendResult("succeeded", "accepted"))
            try:
                helper.start(app, data, delivery_id=delivery_id, sender=sender)
            finally:
                HeldThread.finish()
            sender.assert_called_once()
            service.write_json(notify.NOTIFY_HISTORY_FILE, [])
            save_config({"notify_items": [], "notify_default_ids": []})
            before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            for request_id, action, attempt, status, code in (
                    (self.request_id, "test", 1, "unknown", "timeout"), ("b" * 32, "retry", 2, "succeeded", "accepted")):
                response = self.query(app, request_id)
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json, {"ok": True, "receipt": {
                    "request_id": request_id, "kind": "notify_delivery", "action": action,
                    "state": "recorded", "delivery_id": delivery_id, "attempt": attempt, "status": status, "code": code}})
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                for secret in ("private.example", "secret-body", "Test", "item_id", "claim", "intent", "signature", "current_", str(root)):
                    self.assertNotIn(secret, response.get_data(as_text=True))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual({str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}, before)

    def test_prepared_and_running_remain_unknown_even_with_live_active_markers(self):
        with isolated_app() as (app, root):
            from fls_manager import notify_deliveries as service
            path, delivery_id = self.seed(app, root)
            row = json.loads(path.read_bytes())
            for state in ("prepared", "running"):
                with self.subTest(state=state):
                    self.signed(app, path, dict(row, state=state, status="running", code=""))
                    raw = path.read_bytes()
                    service.ACTIVE.add(self.request_id)
                    try:
                        response = self.query(app)
                    finally:
                        service.ACTIVE.discard(self.request_id)
                    self.assertEqual(response.status_code, 200, response.json)
                    receipt = response.json["receipt"]
                    self.assertEqual((receipt["state"], receipt["status"], receipt["code"]), ("unknown", "unknown", "interrupted"))
                    self.assertEqual(receipt["delivery_id"], delivery_id)
                    self.assertEqual(path.read_bytes(), raw)

    def test_every_transport_conclusion_preserves_acceptance_and_uncertainty(self):
        cases = [("succeeded", "accepted"), ("failed", "invalid_config"),
                 *(("unknown", code) for code in ("upstream_rejected", "invalid_response", "network_error", "timeout",
                                                  "response_limit", "redirect", "interrupted"))]
        for status, code in cases:
            with self.subTest(status=status, code=code), isolated_app() as (app, root):
                self.seed(app, root, status, code)
                response = self.query(app)
                self.assertEqual(response.status_code, 200, response.json)
                receipt = response.json["receipt"]
                self.assertEqual((receipt["state"], receipt["status"], receipt["code"]), ("recorded", status, code))

    def test_thread_start_failure_proves_no_send_but_completion_write_failure_stays_unknown(self):
        for failure in ("start", "completion"):
            with self.subTest(failure=failure), isolated_app() as (app, root):
                from fls_manager import notify_deliveries as service
                from fls_manager.notify_transport import SendResult
                helper = fixtures.NativeNotifyDeliveriesTests()
                helper.seed()
                sender = Mock(return_value=SendResult("succeeded", "accepted"))
                if failure == "start":
                    factory = Mock(return_value=Mock(start=Mock(side_effect=RuntimeError("thread failed"))))
                    with self.assertRaises(RuntimeError):
                        service.start_delivery(helper.data(), app.secret_key, sender=sender, thread_factory=factory)
                    sender.assert_not_called()
                else:
                    helper.start(app, sender=sender)
                    with patch.object(service, "_save", side_effect=OSError("receipt unavailable")):
                        HeldThread.finish()
                    sender.assert_called_once()
                response = self.query(app)
                self.assertEqual(response.status_code, 200, response.json)
                receipt = response.json["receipt"]
                self.assertEqual((receipt["state"], receipt["status"], receipt["code"]),
                                 ("recorded", "failed", "start_failed") if failure == "start" else ("unknown", "unknown", "interrupted"))

    def test_signed_contradictory_schema_and_identity_are_rejected_without_repair(self):
        with isolated_app() as (app, root):
            path, _ = self.seed(app, root)
            row = json.loads(path.read_bytes())
            changes = [{"state": "completed", "status": "running", "code": ""},
                       {"status": "succeeded", "code": "timeout"}, {"status": "failed", "code": "accepted"},
                       {"status": "unknown", "code": "accepted"}, {"status": "unknown", "code": "invalid_config"},
                       {"state": "running", "status": "succeeded", "code": "accepted"},
                       {"attempt": True}, {"attempt": 0}, {"attempt": 10**9}, {"kind": "retry"},
                       {"kind": "test", "attempt": 2}, {"delivery_id": "b" * 32},
                       {"item_id": "n\n"}, {"request_id": "b" * 32}, {"created_at": "invalid"},
                       {"updated_at": "invalid"}, {"intent": "bad"}, {"claim": "bad"}]
            for change in changes:
                with self.subTest(change=change):
                    self.signed(app, path, dict(row, **change))
                    raw = path.read_bytes()
                    response = self.query(app)
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertEqual(path.read_bytes(), raw)

    def test_corrupt_duplicate_oversized_and_invalid_signature_are_unavailable(self):
        with isolated_app() as (app, root):
            path, _ = self.seed(app, root)
            original = path.read_bytes()
            for raw in (b"{}", b"null", b"\xff", original[:-1] + b', "status": "unknown"}', b"x" * (16 * 1024 + 1),
                        original.replace(b'"timeout"', b'"network_error"')):
                with self.subTest(raw=raw[:32]):
                    path.write_bytes(raw)
                    response = self.query(app)
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertEqual(response.json, {"ok": False, "error_code": "action_receipt_unavailable"})
                    self.assertEqual(path.read_bytes(), raw)
            path.write_bytes(original)
            with patch.dict(app.config, {"SECRET_KEY": "other-signing-key"}):
                self.assertEqual(self.query(app).status_code, 503)

    def test_auth_missing_invalid_query_identity_and_busy_never_mutate(self):
        with isolated_app() as (app, root):
            from tests.test_native_storage_busy import NativeStorageBusyTests
            from fls_manager import action_receipts
            restoring = NativeStorageBusyTests().restore_after_auth(app)
            client = app.test_client()
            self.assertEqual(client.get(self.url()).status_code, 401)
            self.assertEqual(self.query(app).status_code, 404)
            self.assertEqual(client.get(self.url("invalid"), headers=self.headers).status_code, 400)
            self.assertEqual(client.get(self.url() + "?retry=1", headers=self.headers).status_code, 400)
            path, _ = self.seed(app, root)
            before = path.read_bytes()
            identity = app.config["NATIVE_INSTALLATION"]["installation_id"]
            headers = dict(self.headers, **{"X-FLS-Installation": identity})
            marker = root / ".fls-installation.json"
            original = marker.read_bytes()
            with patch.object(action_receipts, "_read", side_effect=AssertionError("identity guard failed")):
                self.assertEqual(self.query(app, headers=dict(headers, **{"X-FLS-Installation": "b" * 32})).status_code, 409)
                marker.write_bytes(b"invalid-preserved")
                self.assertEqual(self.query(app, headers=headers).status_code, 503)
                self.assertEqual(marker.read_bytes(), b"invalid-preserved")
                marker.write_bytes(original)
            with restoring():
                response = self.query(app, headers=headers)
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
    def test_symlinked_receipt_and_directory_are_unavailable(self):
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
