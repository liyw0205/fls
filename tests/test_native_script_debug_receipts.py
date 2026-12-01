import json
import sys
import threading
import time
import unittest
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class NativeScriptDebugReceiptTests(unittest.TestCase):
    start_id = "a" * 32
    stop_id = "b" * 32
    endpoint = "/api/scripts/debug-runs"

    def headers(self, app):
        return {"X-Token": TOKEN, "X-FLS-Installation": app.config["NATIVE_INSTALLATION"]["installation_id"]}

    def original(self, app, request_id):
        response = app.test_client().get("/api/scripts/debug-action-requests/" + request_id,
            headers=self.headers(app))
        self.assertEqual(response.status_code, 200, response.json)
        return response.json["receipt"]

    def body(self):
        return {"request_id": self.start_id, "record_result": True, "path": "demo.py"}

    def command(self, root, *, wait=False):
        code = (
            "import pathlib,time\n"
            f"p=pathlib.Path({str(root / 'effects')!r})\n"
            "with p.open('a') as f: f.write('started\\n')\n"
            + ("time.sleep(15)\n" if wait else "")
        )
        return {"cmd": [sys.executable, "-c", code], "display_cmd": "fixture", "cwd": str(root), "shell": False}

    def wait_for(self, predicate, message):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail(message)

    def test_start_admission_survives_history_removal_and_original_get_has_no_effects(self):
        with isolated_app() as (app, root):
            from fls_manager import script_debug_actions as actions
            from fls_manager.routes.scripts import debug, native_debug
            (root / "scripts/demo.py").write_text("print('fixture')\n", encoding="utf-8")
            with patch.object(debug, "debug_command_info", return_value=self.command(root)):
                started = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
            self.assertEqual(started.status_code, 202, started.json)
            self.assertEqual(started.json["receipt"]["code"], "start_accepted")
            self.wait_for(lambda: (root / "effects").exists(), "actual script did not run")
            self.wait_for(lambda: not debug.debug_active(self.start_id), "owner did not release")
            debug.SCRIPT_DEBUG_RUNS_FILE.unlink()
            (root / "scripts/demo.py").unlink()
            path = root / ".script_debug_requests" / (self.start_id + ".json")
            before, effects = path.read_bytes(), (root / "effects").read_bytes()
            with patch.object(native_debug, "_find_request", side_effect=AssertionError("history")), \
                    patch.object(native_debug, "_debug_current_record", side_effect=AssertionError("current")), \
                    patch.object(native_debug, "tail_file", side_effect=AssertionError("log")), \
                    patch.object(native_debug, "request_debug_stop", side_effect=AssertionError("stop")), \
                    patch.object(native_debug, "_start_script_debug_run", side_effect=AssertionError("launch")), \
                    patch.object(actions, "_locked", side_effect=AssertionError("writer lock")), \
                    patch.object(actions, "_write", side_effect=AssertionError("write")):
                receipt = self.original(app, self.start_id)
            with patch.object(native_debug, "_find_request", side_effect=AssertionError("history")), \
                    patch.object(native_debug, "_start_script_debug_run", side_effect=AssertionError("launch")), \
                    patch.object(actions, "_write", side_effect=AssertionError("write")):
                duplicate = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
            self.assertEqual(receipt["status"], "accepted")
            self.assertEqual(duplicate.status_code, 200, duplicate.json)
            self.assertEqual(duplicate.json["receipt"], receipt)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual((root / "effects").read_bytes(), effects)
            with patch.object(native_debug, "_start_script_debug_run", side_effect=AssertionError("unmarked replay")):
                unmarked = app.test_client().post(self.endpoint,
                    json={"path": "demo.py", "request_id": self.start_id}, headers=self.headers(app))
            self.assertEqual(unmarked.status_code, 409, unmarked.json)
            self.assertEqual(unmarked.json["code"], "debug_request_recorded")

    def test_prepared_storage_failure_and_capacity_send_no_debug_command(self):
        for case in ("prepare", "full"):
            with self.subTest(case=case), isolated_app() as (app, root):
                from fls_manager import script_debug_actions as actions
                from fls_manager.routes.scripts import native_debug
                (root / "scripts/demo.py").write_text("print('fixture')\n", encoding="utf-8")
                if case == "full":
                    actions.prepare("c" * 32, "start", "c" * 32, {}, app.secret_key)
                replacement = patch.object(actions, "_write", side_effect=OSError("fixture full")) if case == "prepare" \
                    else patch.object(actions, "MAX_RECORDS", 1)
                with replacement, patch.object(native_debug, "_start_script_debug_run") as launch:
                    result = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
                self.assertEqual(result.status_code, 503, result.json)
                launch.assert_not_called()
                self.assertFalse((root / ".script_debug_requests" / (self.start_id + ".json")).exists())

    def test_effect_then_terminal_write_failure_preserves_unknown_without_relaunch(self):
        with isolated_app() as (app, root):
            from fls_manager import script_debug_actions as actions
            from fls_manager.routes.scripts import debug
            (root / "scripts/demo.py").write_text("print('fixture')\n", encoding="utf-8")
            write = actions._write

            def fail_terminal(row, key):
                if row["state"] == "finished":
                    raise OSError("fixture terminal persistence failure")
                return write(row, key)

            with patch.object(actions, "_write", side_effect=fail_terminal), \
                    patch.object(debug, "debug_command_info", return_value=self.command(root)):
                result = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
            self.assertEqual(result.status_code, 503, result.json)
            self.wait_for(lambda: (root / "effects").exists(), "actual effect missing")
            receipt = self.original(app, self.start_id)
            self.assertEqual((receipt["status"], receipt["state"]), ("unknown", "unknown"))
            before = (root / "effects").read_bytes()
            duplicate = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
            self.assertEqual(duplicate.status_code, 200, duplicate.json)
            self.assertEqual(duplicate.json["receipt"], receipt)
            self.assertEqual((root / "effects").read_bytes(), before)

    def test_validation_authentication_and_new_protocol_never_stop_implicitly(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_debug
            client = app.test_client()
            headers = self.headers(app)
            stop = self.endpoint + "/" + self.start_id + "/stop"
            cases = ((self.endpoint, {**self.body(), "record_result": False}),
                     (self.endpoint, {**self.body(), "extra": "not allowed"}),
                     (self.endpoint, {**self.body(), "request_id": "invalid"}),
                     (stop, {"request_id": self.start_id, "record_result": True}),
                     (stop, {"request_id": self.stop_id, "record_result": True, "path": "demo.py"}))
            with patch.object(native_debug, "_start_script_debug_run") as launch, \
                    patch.object(native_debug, "request_debug_stop") as terminate:
                for endpoint, body in cases:
                    response = client.post(endpoint, json=body, headers=headers)
                    self.assertEqual(response.status_code, 400, response.json)
                response = client.post(stop, data='{"record_result":true,"record_result":true}',
                    content_type="application/json", headers=headers)
                self.assertEqual(response.status_code, 400, response.json)
                response = client.post(stop, data='{bad-json', content_type="application/json", headers=headers)
                self.assertEqual(response.status_code, 400, response.json)
                self.assertEqual(client.post(self.endpoint, json=self.body()).status_code, 400)
                no_identity = client.post(self.endpoint, json=self.body(), headers={"X-Token": TOKEN})
                self.assertEqual(no_identity.status_code, 400, no_identity.json)
                launch.assert_not_called()
                terminate.assert_not_called()
            self.assertFalse((root / ".script_debug_requests").exists())

    def test_missing_script_is_original_rejection_and_conflicting_id_cannot_launch(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_debug
            response = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
            self.assertEqual(response.status_code, 404, response.json)
            self.assertEqual(self.original(app, self.start_id)["status"], "rejected")
            with patch.object(native_debug, "_start_script_debug_run") as launch:
                conflict = app.test_client().post(self.endpoint,
                    json={**self.body(), "path": "other.py"}, headers=self.headers(app))
            self.assertEqual(conflict.status_code, 409, conflict.json)
            self.assertEqual(conflict.json["code"], "debug_request_conflict")
            launch.assert_not_called()

    def test_stop_original_records_intent_before_worker_exit_and_never_rewrites_start(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import debug, native_debug
            (root / "scripts/demo.py").write_text("print('fixture')\n", encoding="utf-8")
            release = threading.Event()
            watch = debug._managed_debug_watch

            def delayed_watch(*args):
                if not release.wait(10):
                    raise AssertionError("fixture watch was not released")
                return watch(*args)

            try:
                with patch.object(debug, "debug_command_info", return_value=self.command(root, wait=True)), \
                        patch.object(debug, "_managed_debug_watch", side_effect=delayed_watch):
                    started = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
                    self.assertEqual(started.status_code, 202, started.json)
                self.wait_for(lambda: (root / "effects").exists(), "actual script was not ready")
                start_path = root / ".script_debug_requests" / (self.start_id + ".json")
                start_bytes = start_path.read_bytes()
                endpoint = self.endpoint + "/" + self.start_id + "/stop"
                body = {"request_id": self.stop_id, "record_result": True}
                result = app.test_client().post(endpoint, json=body, headers=self.headers(app))
                self.assertEqual(result.status_code, 202, result.json)
                self.assertEqual(self.original(app, self.stop_id)["code"], "stop_requested")
                row = debug.get_script_debug_run(self.start_id)
                self.assertEqual(row["stop_request_id"], self.stop_id)
                self.assertTrue(row["active"])
                with patch.object(native_debug, "request_debug_stop", side_effect=AssertionError("duplicate stop")):
                    duplicate = app.test_client().post(endpoint, json=body, headers=self.headers(app))
                self.assertEqual(duplicate.status_code, 200, duplicate.json)
                release.set()
                self.wait_for(lambda: not debug.debug_active(self.start_id), "actual tree did not exit")
                self.assertEqual(debug.get_script_debug_run(self.start_id)["status"], "stopped")
                debug.SCRIPT_DEBUG_RUNS_FILE.unlink()
                (root / "scripts/demo.py").unlink()
                self.assertEqual(self.original(app, self.stop_id)["status"], "accepted")
                self.assertEqual(start_path.read_bytes(), start_bytes)
            finally:
                release.set()

    def test_stop_terminal_persistence_failure_never_resends_signal(self):
        with isolated_app() as (app, root):
            from fls_manager import script_debug_actions as actions
            from fls_manager.routes.scripts import debug, native_debug
            (root / "scripts/demo.py").write_text("print('fixture')\n", encoding="utf-8")
            with patch.object(debug, "debug_command_info", return_value=self.command(root, wait=True)):
                started = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
            self.assertEqual(started.status_code, 202, started.json)
            self.wait_for(lambda: (root / "effects").exists(), "actual script not ready")
            write = actions._write

            def fail_stop_terminal(row, key):
                if row["action"] == "stop" and row["state"] == "finished":
                    raise OSError("fixture stop result failure")
                return write(row, key)

            endpoint = self.endpoint + "/" + self.start_id + "/stop"
            body = {"request_id": self.stop_id, "record_result": True}
            with patch.object(actions, "_write", side_effect=fail_stop_terminal):
                result = app.test_client().post(endpoint, json=body, headers=self.headers(app))
            self.assertEqual(result.status_code, 503, result.json)
            self.assertEqual(self.original(app, self.stop_id)["state"], "unknown")
            with patch.object(native_debug, "request_debug_stop", side_effect=AssertionError("resent stop")):
                duplicate = app.test_client().post(endpoint, json=body, headers=self.headers(app))
            self.assertEqual(duplicate.status_code, 200, duplicate.json)
            self.assertEqual(duplicate.json["receipt"]["status"], "unknown")
            self.wait_for(lambda: not debug.debug_active(self.start_id), "stopped tree still active")

    def test_second_stop_does_not_claim_existing_stop_and_terminal_run_is_unchanged(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import debug, native_debug
            info = {"id": self.start_id, "managed": True, "status": "stopping", "active": True,
                    "running": True, "request_id": self.start_id, "rel": "demo.py",
                    "stop_request_id": "c" * 32}
            endpoint = self.endpoint + "/" + self.start_id + "/stop"
            body = {"request_id": self.stop_id, "record_result": True}
            with patch.object(native_debug, "_debug_current_record", return_value=info), \
                    patch.object(native_debug, "request_debug_stop", return_value=info):
                result = app.test_client().post(endpoint, json=body, headers=self.headers(app))
            self.assertEqual(result.status_code, 202, result.json)
            self.assertEqual(self.original(app, self.stop_id)["code"], "stop_already_requested")
            info = dict(info, status="succeeded", active=False, running=False)
            with patch.object(native_debug, "_debug_current_record", return_value=info), \
                    patch.object(native_debug, "request_debug_stop", return_value=info):
                result = app.test_client().post(endpoint,
                    json={"request_id": "d" * 32, "record_result": True}, headers=self.headers(app))
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(self.original(app, "d" * 32)["code"], "already_terminal")

    def test_run_disappearing_during_stop_preserves_unknown_and_never_repeats_stop(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_debug
            info = {"id": self.start_id, "managed": True, "status": "running", "active": True}
            endpoint = self.endpoint + "/" + self.start_id + "/stop"
            body = {"request_id": self.stop_id, "record_result": True}
            with patch.object(native_debug, "_debug_current_record", return_value=info), \
                    patch.object(native_debug, "request_debug_stop", return_value=None) as stop:
                result = app.test_client().post(endpoint, json=body, headers=self.headers(app))
            self.assertEqual(result.status_code, 503, result.json)
            self.assertEqual(result.json["code"], "debug_operation_unavailable")
            stop.assert_called_once_with(self.start_id, request_id=self.stop_id)
            receipt = self.original(app, self.stop_id)
            self.assertEqual((receipt["state"], receipt["status"], receipt["code"]),
                ("recorded", "unknown", "operation_unavailable"))
            path = root / ".script_debug_requests" / (self.stop_id + ".json")
            before = path.read_bytes()
            with patch.object(native_debug, "_debug_current_record", side_effect=AssertionError("current")), \
                    patch.object(native_debug, "request_debug_stop", side_effect=AssertionError("repeated stop")):
                duplicate = app.test_client().post(endpoint, json=body, headers=self.headers(app))
                self.assertEqual(self.original(app, self.stop_id), receipt)
            self.assertEqual(duplicate.status_code, 200, duplicate.json)
            self.assertEqual(duplicate.json["receipt"], receipt)
            self.assertEqual(path.read_bytes(), before)

    def test_legacy_start_receipt_cannot_be_upgraded_to_new_admission_evidence(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import debug
            (root / "scripts/demo.py").write_text("print('fixture')\n", encoding="utf-8")
            with patch.object(debug, "debug_command_info", return_value=self.command(root)):
                old = app.test_client().post(self.endpoint,
                    json={"path": "demo.py", "request_id": self.start_id}, headers=self.headers(app))
            self.assertEqual(old.status_code, 202, old.json)
            self.assertNotIn("receipt", old.json)
            new = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
            self.assertEqual(new.status_code, 200, new.json)
            self.assertEqual(self.original(app, self.start_id)["code"], "legacy_request_exists")

    def test_native_session_requires_csrf_and_old_protocol_response_is_unchanged(self):
        with isolated_app() as (app, root):
            from fls_manager.native_sessions import create_native_session
            with app.app_context():
                session, csrf, _ = create_native_session(TOKEN, remember=True, verified=True)
            client = app.test_client()
            client.set_cookie("fls_native_session", session)
            headers = {"X-FLS-Installation": self.headers(app)["X-FLS-Installation"]}
            denied = client.post(self.endpoint, json=self.body(), headers=headers)
            self.assertEqual(denied.status_code, 400, denied.json)
            self.assertFalse((root / ".script_debug_requests").exists())
            accepted = client.post(self.endpoint, json=self.body(), headers={**headers, "X-CSRF-Token": csrf})
            self.assertEqual(accepted.status_code, 404, accepted.json)
            self.assertEqual(accepted.json["receipt"]["status"], "rejected")

    def test_restore_exclusion_and_corrupt_original_block_new_effects(self):
        with isolated_app() as (app, root):
            from fls_manager.backup_lease import release_process_lease, try_process_lease
            from fls_manager import script_debug_actions as actions
            from fls_manager.routes.scripts import native_debug
            lease = try_process_lease(root / ".backup_native_restore.lock")
            self.assertIsNotNone(lease)
            try:
                response = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(response.json["code"], "panel_storage_busy")
                self.assertFalse((root / ".script_debug_requests").exists())
            finally:
                release_process_lease(lease)
            actions.prepare(self.start_id, "start", self.start_id, self.body(), app.secret_key)
            path = root / ".script_debug_requests" / (self.start_id + ".json")
            row = json.loads(path.read_bytes())
            row["signature"] = "f" * 64
            path.write_text(json.dumps(row), encoding="utf-8")
            before = path.read_bytes()
            with patch.object(native_debug, "_start_script_debug_run") as launch:
                response = app.test_client().post(self.endpoint, json=self.body(), headers=self.headers(app))
            self.assertEqual(response.status_code, 503, response.json)
            launch.assert_not_called()
            self.assertEqual(path.read_bytes(), before)
