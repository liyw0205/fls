import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class ScriptDebugActionReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    debug_id = "b" * 32
    endpoint = "/api/scripts/debug-action-requests/" + request_id
    headers = {"X-Token": TOKEN}

    def test_missing_query_does_not_create_storage_or_consult_history(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_debug
            client = app.test_client()
            self.assertEqual(client.get(self.endpoint).status_code, 401)
            with patch.object(native_debug, "_find_request", side_effect=AssertionError("read history")):
                result = client.get(self.endpoint, headers=self.headers)
            self.assertEqual(result.status_code, 404, result.json)
            self.assertEqual(result.json["code"], "debug_receipt_missing")
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertFalse((root / ".script_debug_requests").exists())
            self.assertFalse((root / ".script_debug_requests.lock").exists())

    def test_capabilities_are_readonly_and_reject_query_or_changed_installation(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_debug
            with patch.object(native_debug, "prepare", side_effect=AssertionError("prepare")), \
                    patch.object(native_debug, "load_script_debug_runs", side_effect=AssertionError("history")):
                response = app.test_client().get("/api/scripts/debug-action-capabilities", headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["capabilities"], {"version": 1, "original_results": True,
                "actions": ["start", "stop"], "max_records": 4096,
                "max_record_bytes": 16384, "automatic_expiry": False})
            for path in ("/api/scripts/debug-action-capabilities?refresh=true", self.endpoint + "?repair=true"):
                response = app.test_client().get(path, headers=self.headers)
                self.assertEqual(response.status_code, 400, response.json)
            changed = app.test_client().get("/api/scripts/debug-action-capabilities",
                headers={**self.headers, "X-FLS-Installation": "f" * 32})
            self.assertEqual(changed.status_code, 409, changed.json)
            self.assertEqual(changed.json["error_code"], "installation_changed")
            self.assertFalse((root / ".script_debug_requests").exists())

    def test_all_results_hide_input_and_reject_late_overwrites(self):
        cases = (("start", "accepted", "start_accepted"),
                 ("stop", "accepted", "stop_requested"),
                 ("stop", "unchanged", "already_terminal"),
                 ("stop", "unchanged", "stop_already_requested"),
                 ("start", "unknown", "legacy_request_exists"),
                 ("stop", "unknown", "operation_unavailable"),
                 ("start", "rejected", "busy"))
        for action, status, code in cases:
            with self.subTest(action=action, code=code), isolated_app() as (app, root):
                from fls_manager import script_debug_actions as actions
                target = self.request_id if action == "start" else self.debug_id
                context, created = actions.prepare(self.request_id, action, target,
                    {"path": "private-script.py", "command": "private-command"}, app.secret_key)
                self.assertTrue(created)
                self.assertEqual(actions.original_result(self.request_id, app.secret_key)["state"], "unknown")
                actions.finish(context, status, code)
                path = root / ".script_debug_requests" / (self.request_id + ".json")
                raw = path.read_bytes()
                self.assertNotIn(b"private", raw)
                self.assertNotIn(app.secret_key.encode(), raw)
                with self.assertRaises(actions.DebugActionError):
                    actions.finish(context, "unknown", "operation_unavailable")
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(actions.original_result(self.request_id, app.secret_key), {
                    "request_id": self.request_id, "kind": "script_debug", "action": action,
                    "debug_id": target, "state": "recorded", "status": status, "code": code})

    def test_duplicate_intent_returns_original_without_new_claim(self):
        with isolated_app() as (app, root):
            from fls_manager import script_debug_actions as actions
            data = {"path": "demo.py"}
            first, created = actions.prepare(self.request_id, "start", self.request_id, data, app.secret_key)
            self.assertTrue(created)
            actions.finish(first, "accepted", "start_accepted")
            second, created = actions.prepare(self.request_id, "start", self.request_id, data, app.secret_key)
            self.assertFalse(created)
            self.assertEqual(first.row, second.row)
            for action, target, body in (("start", self.request_id, {"path": "other.py"}),
                                         ("stop", self.debug_id, data)):
                with self.assertRaises(actions.DebugActionError) as raised:
                    actions.prepare(self.request_id, action, target, body, app.secret_key)
                self.assertEqual(raised.exception.code, "debug_request_conflict")

    def test_same_id_threads_and_processes_have_one_claim(self):
        with isolated_app() as (app, root):
            from fls_manager import script_debug_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: actions.prepare(self.request_id, "start", self.request_id,
                    {"path": "demo.py"}, app.secret_key)[1], range(4)))
            self.assertEqual(results.count(True), 1)
            code = (
                "from fls_manager.script_debug_actions import prepare\n"
                "import os\n"
                "print(int(prepare('c'*32, 'start', 'c'*32, {'path':'demo.py'}, os.environ['FLS_SECRET_KEY'])[1]))\n"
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

    def test_capacity_and_failed_publication_do_not_claim_or_replace_original(self):
        with isolated_app() as (app, root):
            from fls_manager import script_debug_actions as actions
            context, _ = actions.prepare(self.request_id, "start", self.request_id, {}, app.secret_key)
            path = root / ".script_debug_requests" / (self.request_id + ".json")
            before = path.read_bytes()
            with patch.object(actions, "publish_receipt", side_effect=OSError("fixture write failure")):
                with self.assertRaises(actions.DebugActionError):
                    actions.finish(context, "accepted", "start_accepted")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(actions.original_result(self.request_id, app.secret_key)["status"], "unknown")
            with patch.object(actions, "MAX_RECORDS", 1):
                with self.assertRaises(actions.DebugActionError) as raised:
                    actions.prepare(self.debug_id, "start", self.debug_id, {}, app.secret_key)
            self.assertEqual(raised.exception.code, "debug_receipts_full")
            self.assertFalse((path.parent / (self.debug_id + ".json")).exists())
            self.assertEqual(list(path.parent.glob(".debug-action-*")), [])

    def test_tampered_or_contradictory_receipts_fail_without_repair(self):
        cases = ("signature", "schema", "duplicate", "oversize", "identity", "directory", "hardlink")
        for case in cases:
            with self.subTest(case=case), isolated_app() as (app, root):
                if case == "hardlink" and not hasattr(os, "link"):
                    self.skipTest("host Python does not expose hard links")
                from fls_manager import script_debug_actions as actions
                context, _ = actions.prepare(self.request_id, "start", self.request_id, {}, app.secret_key)
                path = root / ".script_debug_requests" / (self.request_id + ".json")
                row = json.loads(path.read_bytes())
                if case == "signature":
                    row["signature"] = "f" * 64
                elif case == "schema":
                    row.update(state="finished", status="accepted", code="stop_requested")
                    row.pop("signature")
                    row["signature"] = actions._signature(row, app.secret_key, b"receipt")
                elif case == "identity":
                    row.update(request_id="c" * 32, debug_id="c" * 32)
                    row.pop("signature")
                    row["signature"] = actions._signature(row, app.secret_key, b"receipt")
                if case in ("signature", "schema", "identity"):
                    path.write_text(json.dumps(row), encoding="utf-8")
                elif case == "duplicate":
                    path.write_text('{"request_id":"a","request_id":"a"}', encoding="utf-8")
                elif case == "oversize":
                    path.write_bytes(b" " * (actions.MAX_RECORD_BYTES + 1))
                elif case == "directory":
                    path.unlink()
                    path.mkdir()
                else:
                    os.link(path, path.parent / "linked.json")
                before = None if path.is_dir() else path.read_bytes()
                result = app.test_client().get(self.endpoint, headers=self.headers)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertEqual(result.json["code"], "debug_receipt_unavailable")
                if before is not None:
                    self.assertEqual(path.read_bytes(), before)
                else:
                    self.assertTrue(path.is_dir())

    @unittest.skipIf(os.name == "nt", "POSIX permissions and symlinks")
    def test_nonprivate_files_and_linked_parents_are_rejected(self):
        for case in ("permissions", "symlink", "parent"):
            with self.subTest(case=case), isolated_app() as (app, root):
                from fls_manager import script_debug_actions as actions
                actions.prepare(self.request_id, "start", self.request_id, {}, app.secret_key)
                path = root / ".script_debug_requests" / (self.request_id + ".json")
                if case == "permissions":
                    path.chmod(0o644)
                elif case == "symlink":
                    target = root / "original.json"
                    path.rename(target)
                    path.symlink_to(target)
                else:
                    target = root / "original-directory"
                    path.parent.rename(target)
                    path.parent.symlink_to(target, target_is_directory=True)
                with self.assertRaises(actions.DebugActionError):
                    actions.original_result(self.request_id, app.secret_key)
