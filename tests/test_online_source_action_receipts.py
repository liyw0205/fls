import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class OnlineSourceActionReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    original_id = "b" * 32
    endpoint = "/api/online-scripts/source-action-requests/" + request_id
    headers = {"X-Token": TOKEN}

    def test_missing_original_and_capabilities_are_readonly(self):
        with isolated_app() as (app, root):
            from fls_manager import online_source_actions as actions
            from fls_manager.routes.online_scripts import refresh, source_json
            client = app.test_client()
            self.assertEqual(client.get(self.endpoint).status_code, 401)
            with patch.object(actions, "_locked", side_effect=AssertionError("writer")), \
                    patch.object(refresh, "get_online_refresh_state", side_effect=AssertionError("history")), \
                    patch.object(source_json, "read_cache_text", side_effect=AssertionError("cache")):
                missing = client.get(self.endpoint, headers=self.headers)
                caps = client.get("/api/online-scripts/source-action-capabilities", headers=self.headers)
            self.assertEqual(missing.status_code, 404, missing.json)
            self.assertEqual(missing.headers["Cache-Control"], "no-store")
            self.assertEqual(caps.json["capabilities"], {"version": 1, "original_results": True,
                "actions": list(actions.ACTIONS), "max_records": 4096,
                "max_record_bytes": 16384, "automatic_expiry": False})
            self.assertFalse((root / ".online_source_requests").exists())
            self.assertFalse((root / ".online_source_requests.lock").exists())
            for path in (self.endpoint + "?repair=true", "/api/online-scripts/source-action-capabilities?fresh=true"):
                self.assertEqual(client.get(path, headers=self.headers).status_code, 400)

    def test_frozen_results_bind_all_five_actions_without_storing_inputs(self):
        cases = (("source_save", None, "saved", "source_saved"),
                 ("refresh", None, "accepted", "refresh_accepted"),
                 ("refresh_retry", self.original_id, "accepted", "retry_accepted"),
                 ("refresh_confirm", self.original_id, "confirmed", "published"),
                 ("refresh_confirm", self.original_id, "confirmed", "not_published"),
                 ("refresh_recover", self.original_id, "repaired", "receipt_recovered"),
                 ("refresh", None, "unknown", "legacy_request_exists"),
                 ("source_save", None, "unknown", "operation_unavailable"),
                 ("refresh_retry", self.original_id, "rejected", "conflict"))
        for action, parent, status, code in cases:
            with self.subTest(action=action, code=code), isolated_app() as (app, root):
                from fls_manager import online_source_actions as actions
                context, created = actions.prepare(self.request_id, action, parent,
                    {"json_text": "private-script-data", "proxy_id": "private-proxy"}, app.secret_key)
                self.assertTrue(created)
                self.assertEqual(actions.original_result(self.request_id, app.secret_key)["state"], "unknown")
                actions.finish(context, status, code)
                path = root / ".online_source_requests" / (self.request_id + ".json")
                raw = path.read_bytes()
                self.assertNotIn(b"private", raw)
                self.assertNotIn(app.secret_key.encode(), raw)
                with self.assertRaises(actions.SourceActionError):
                    actions.finish(context, "unknown", "operation_unavailable")
                self.assertEqual(path.read_bytes(), raw)
                receipt = actions.original_result(self.request_id, app.secret_key)
                self.assertEqual(set(receipt), {"request_id", "kind", "action", "state", "status",
                    "refresh_request_id", "original_request_id", "code"})
                self.assertEqual((receipt["status"], receipt["code"]), (status, code))
                self.assertEqual(receipt["original_request_id"], parent)

    def test_same_id_has_one_claim_across_threads_and_processes(self):
        with isolated_app() as (app, _):
            from fls_manager import online_source_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: actions.prepare(self.request_id, "source_save", None,
                    {"json_text": "[]"}, app.secret_key)[1], range(4)))
            self.assertEqual(results.count(True), 1)
            code = (
                "from fls_manager.online_source_actions import prepare\nimport os\n"
                "print(int(prepare('c'*32,'source_save',None,{'json_text':'[]'},os.environ['FLS_SECRET_KEY'])[1]))\n"
            )
            children = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True) for _ in range(2)]
            try:
                outputs = [child.communicate(timeout=15) for child in children]
                for child, (_, errors) in zip(children, outputs):
                    self.assertEqual(child.returncode, 0, errors)
                self.assertEqual(sorted(out.strip() for out, _ in outputs), ["0", "1"])
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=5)

    def test_changed_intent_parent_or_action_conflicts(self):
        with isolated_app() as (app, _):
            from fls_manager import online_source_actions as actions
            actions.prepare(self.request_id, "refresh_retry", self.original_id, {"proxy_id": ""}, app.secret_key)
            for action, parent, data in (("refresh_retry", self.original_id, {"proxy_id": "changed"}),
                                         ("refresh_retry", "c" * 32, {"proxy_id": ""}),
                                         ("refresh_confirm", self.original_id, {"proxy_id": ""})):
                with self.subTest(action=action, parent=parent), self.assertRaises(actions.SourceActionError) as raised:
                    actions.prepare(self.request_id, action, parent, data, app.secret_key)
                self.assertEqual(raised.exception.code, "source_request_conflict")

    def test_original_get_does_not_take_held_writer_lock_or_change_bytes(self):
        with isolated_app() as (app, root):
            from fls_manager import online_source_actions as actions
            context, _ = actions.prepare(self.request_id, "source_save", None, {}, app.secret_key)
            actions.finish(context, "saved", "source_saved")
            path = root / ".online_source_requests" / (self.request_id + ".json")
            raw = path.read_bytes()
            with actions._locked():
                result = app.test_client().get(self.endpoint, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["receipt"]["status"], "saved")
            self.assertEqual(path.read_bytes(), raw)

    def test_capacity_and_failed_terminal_publication_preserve_original(self):
        with isolated_app() as (app, root):
            from fls_manager import online_source_actions as actions
            context, _ = actions.prepare(self.request_id, "source_save", None, {}, app.secret_key)
            path = root / ".online_source_requests" / (self.request_id + ".json")
            before = path.read_bytes()
            with patch.object(actions, "publish_receipt", side_effect=OSError("fixture publication failure")):
                with self.assertRaises(actions.SourceActionError):
                    actions.finish(context, "saved", "source_saved")
            self.assertEqual(path.read_bytes(), before)
            with patch.object(actions, "MAX_RECORDS", 1):
                self.assertFalse(actions.prepare(self.request_id, "source_save", None, {}, app.secret_key)[1])
                with self.assertRaises(actions.SourceActionError) as raised:
                    actions.prepare("c" * 32, "source_save", None, {}, app.secret_key)
            self.assertEqual(raised.exception.code, "source_receipts_full")

    def test_invalid_bindings_and_contradictory_results_are_rejected(self):
        with isolated_app() as (app, _):
            from fls_manager import online_source_actions as actions
            for action, parent in (("source_save", self.original_id), ("refresh", self.original_id),
                                   ("refresh_retry", None), ("refresh_retry", self.request_id),
                                   ("refresh_confirm", self.request_id), ("refresh_recover", "bad")):
                with self.subTest(action=action), self.assertRaises(actions.SourceActionError):
                    actions.prepare(self.request_id, action, parent, {}, app.secret_key)
            context, _ = actions.prepare(self.request_id, "refresh", None, {}, app.secret_key)
            for status, code in (("saved", "source_saved"), ("confirmed", "published"),
                                 ("accepted", "retry_accepted"), ("unknown", "source_saved")):
                with self.subTest(code=code), self.assertRaises(actions.SourceActionError):
                    actions.finish(context, status, code)

    def test_corrupt_signature_duplicate_fields_and_oversize_stay_unknown(self):
        for mode in ("signature", "duplicate", "oversize", "wrong-id", "bad-schema"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import online_source_actions as actions
                context, _ = actions.prepare(self.request_id, "source_save", None, {}, app.secret_key)
                path = root / ".online_source_requests" / (self.request_id + ".json")
                row = json.loads(path.read_bytes())
                if mode == "signature":
                    row["signature"] = "0" * 64
                    raw = json.dumps(row).encode()
                elif mode == "duplicate":
                    raw = b'{"version":1,' + path.read_bytes()[1:]
                elif mode == "oversize":
                    raw = b" " * (actions.MAX_RECORD_BYTES + 1)
                else:
                    row.pop("signature")
                    row["request_id" if mode == "wrong-id" else "status"] = "c" * 32 if mode == "wrong-id" else "saved"
                    raw = actions._encoded({**row, "signature": actions._signature(row, app.secret_key, b"receipt")})
                path.write_bytes(raw)
                result = app.test_client().get(self.endpoint, headers=self.headers)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertEqual(path.read_bytes(), raw)
                with self.assertRaises(actions.SourceActionError):
                    actions.finish(context, "saved", "source_saved")

    def test_symlink_receipts_are_not_followed(self):
        with isolated_app() as (app, root):
            from fls_manager import online_source_actions as actions
            actions.prepare(self.request_id, "source_save", None, {}, app.secret_key)
            path = root / ".online_source_requests" / (self.request_id + ".json")
            external = root / "external-receipt.json"
            path.rename(external)
            try:
                path.symlink_to(external)
            except OSError as exc:
                self.skipTest(str(exc))
            self.assertEqual(app.test_client().get(self.endpoint, headers=self.headers).status_code, 503)

    @unittest.skipUnless(hasattr(os, "link"), "host does not support hard links")
    def test_hardlink_receipts_are_not_followed(self):
        with isolated_app() as (app, root):
            from fls_manager import online_source_actions as actions
            actions.prepare(self.request_id, "source_save", None, {}, app.secret_key)
            path = root / ".online_source_requests" / (self.request_id + ".json")
            external = root / "external-receipt.json"
            path.rename(external)
            try:
                os.link(external, path)
            except OSError as exc:
                self.skipTest(str(exc))
            self.assertEqual(app.test_client().get(self.endpoint, headers=self.headers).status_code, 503)
