import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class EnvironmentActionReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    install_id = "b" * 32
    endpoint = "/api/deps/action-requests/" + request_id
    headers = {"X-Token": TOKEN}

    def test_missing_query_is_authenticated_readonly_and_does_not_create_records(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            self.assertEqual(client.get(self.endpoint).status_code, 401)
            response = client.get(self.endpoint, headers=self.headers)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json, {"ok": False, "code": "environment_receipt_missing"})
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            self.assertFalse((root / ".environment_requests").exists())
            self.assertFalse((root / ".environment_requests.lock").exists())

    def test_capabilities_report_six_actions_without_reading_jobs_or_preparing_records(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            from fls_manager.routes import deps

            client = app.test_client()
            path = "/api/deps/action-capabilities"
            self.assertEqual(client.get(path).status_code, 401)
            with patch.object(actions, "prepare", side_effect=AssertionError("capability prepared record")), \
                    patch.object(actions, "original_result", side_effect=AssertionError("capability read receipt")), \
                    patch.object(deps, "get_install_job", side_effect=AssertionError("capability read history")), \
                    patch.object(deps, "deps_install_result", side_effect=AssertionError("capability polled process")), \
                    patch.object(deps, "pip_cmd", side_effect=AssertionError("capability ran package command")):
                response = client.get(path, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json, {"ok": True, "capabilities": {
                "version": 1, "original_results": True,
                "actions": ["install", "uninstall", "runtime", "cancel", "retry", "confirm_stopped"],
                "max_records": 4096, "max_record_bytes": 16384, "automatic_expiry": False}})
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            invalid = client.get(path + "?refresh=true", headers=self.headers)
            self.assertEqual(invalid.status_code, 400)
            self.assertEqual(invalid.json, {"ok": False, "code": "invalid_environment_query"})
            self.assertEqual(invalid.headers.get("Cache-Control"), "no-store")
            mismatch = client.get(path, headers={**self.headers, "X-FLS-Installation": "f" * 32})
            self.assertEqual(mismatch.status_code, 409, mismatch.json)
            self.assertEqual(mismatch.json["error_code"], "installation_changed")
            self.assertFalse((root / ".environment_requests").exists())
            self.assertFalse((root / ".environment_requests.lock").exists())

    def test_capabilities_respect_restore_exclusion_without_creating_records(self):
        with isolated_app() as (app, root):
            from fls_manager.backup_lease import release_process_lease, try_process_lease

            lease = try_process_lease(root / ".backup_native_restore.lock")
            self.assertIsNotNone(lease)
            try:
                response = app.test_client().get("/api/deps/action-capabilities", headers=self.headers)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(response.json["code"], "panel_storage_busy")
                self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            finally:
                release_process_lease(lease)
            self.assertFalse((root / ".environment_requests").exists())
            self.assertFalse((root / ".environment_requests.lock").exists())

    def test_all_six_actions_expose_only_original_evidence_and_no_input(self):
        cases = (("install", "succeeded", "exit_zero", 0),
                 ("uninstall", "failed", "exit_nonzero", 2),
                 ("runtime", "succeeded", "exit_zero", 0),
                 ("retry", "failed", "exit_nonzero", -15),
                 ("cancel", "accepted", "cancel_requested", None),
                 ("confirm_stopped", "confirmed", "stop_acknowledged", None))
        for action, status, code, returncode in cases:
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import environment_actions as actions
                context, created = actions.prepare(self.request_id, action,
                    {"name": "private-requirement", "path": "private-path"}, app.secret_key)
                self.assertTrue(created)
                actions.bind_install(context, self.install_id)
                self.assertEqual(actions.original_result(self.request_id, app.secret_key)["state"], "unknown")
                actions.finish(context, status, code, returncode=returncode)
                receipt = app.test_client().get(self.endpoint, headers=self.headers).json["receipt"]
                self.assertEqual(receipt, {"request_id": self.request_id, "kind": "environment",
                    "action": action, "state": "recorded", "status": status,
                    "install_id": self.install_id, "code": code, "returncode": returncode})
                raw = (root / ".environment_requests" / (self.request_id + ".json")).read_bytes()
                self.assertNotIn(b"private", raw)
                self.assertNotIn(app.secret_key.encode(), raw)

    def test_restarted_query_ignores_history_logs_inventory_and_processes_and_never_writes(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            from fls_manager.routes import deps
            context, _ = actions.prepare(self.request_id, "runtime", {}, app.secret_key)
            actions.bind_install(context, self.install_id)
            actions.finish(context, "succeeded", "exit_zero", returncode=0)
            path = root / ".environment_requests" / (self.request_id + ".json")
            raw = path.read_bytes()
            with patch.object(actions, "_locked", side_effect=AssertionError("GET acquired receipt writer lock")), \
                    patch.object(actions, "_write", side_effect=AssertionError("GET wrote receipt")), \
                    patch.object(deps, "deps_install_result", side_effect=AssertionError("GET polled process")), \
                    patch.object(deps, "get_install_job", side_effect=AssertionError("GET read mutable history")), \
                    patch.object(deps, "find_install_log_context", side_effect=AssertionError("GET scanned logs")), \
                    patch.object(deps, "pip_cmd", side_effect=AssertionError("GET executed pip")):
                result = app.test_client().get(self.endpoint, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["receipt"]["status"], "succeeded")
            self.assertEqual(path.read_bytes(), raw)

    def test_duplicate_input_is_not_claimed_and_final_result_cannot_change(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            context, _ = actions.prepare(self.request_id, "install", {"name": "fixture"}, app.secret_key)
            actions.bind_install(context, self.install_id)
            actions.finish(context, "failed", "exit_nonzero", returncode=3)
            path = root / ".environment_requests" / (self.request_id + ".json")
            raw = path.read_bytes()
            previous, created = actions.prepare(self.request_id, "install", {"name": "fixture"}, app.secret_key)
            self.assertFalse(created)
            self.assertEqual(previous.row, context.row)
            for action, data in (("install", {"name": "different"}), ("uninstall", {"name": "fixture"})):
                with self.assertRaises(actions.EnvironmentActionError) as conflict:
                    actions.prepare(self.request_id, action, data, app.secret_key)
                self.assertEqual(conflict.exception.status, 409)
            with self.assertRaises(actions.EnvironmentActionError):
                actions.finish(context, "succeeded", "exit_zero", returncode=0)
            self.assertEqual(path.read_bytes(), raw)

    def test_cancel_acceptance_and_stopped_acknowledgement_never_change_start_result(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            start, _ = actions.prepare(self.request_id, "install", {}, app.secret_key)
            actions.bind_install(start, self.install_id)
            for request_id, action, status, code in (("c" * 32, "cancel", "accepted", "cancel_requested"),
                    ("d" * 32, "confirm_stopped", "confirmed", "stop_acknowledged")):
                context, _ = actions.prepare(request_id, action, {"install_id": self.install_id}, app.secret_key)
                actions.bind_install(context, self.install_id)
                actions.finish(context, status, code)
            self.assertEqual(actions.original_result(self.request_id, app.secret_key)["state"], "unknown")
            actions.finish(start, "succeeded", "exit_zero", returncode=0)
            self.assertEqual(actions.original_result("c" * 32, app.secret_key)["status"], "accepted")
            self.assertEqual(actions.original_result("d" * 32, app.secret_key)["status"], "confirmed")

    def test_contradictory_statuses_and_non_exit_evidence_are_rejected(self):
        cases = (("install", "succeeded", "exit_zero", None), ("install", "succeeded", "exit_zero", True),
                 ("install", "failed", "exit_nonzero", 0), ("install", "succeeded", "exit_zero", 2),
                 ("install", "failed", "exit_nonzero", 2 ** 32), ("install", "failed", "exit_nonzero", -2 ** 31 - 1),
                 ("cancel", "succeeded", "exit_zero", 0), ("confirm_stopped", "accepted", "cancel_requested", None),
                 ("retry", "confirmed", "stop_acknowledged", None), ("install", "unknown", "exit_zero", None))
        for action, status, code, returncode in cases:
            with self.subTest(case=(action, status, code, returncode)), isolated_app() as (app, root):
                from fls_manager import environment_actions as actions
                context, _ = actions.prepare(self.request_id, action, {}, app.secret_key)
                actions.bind_install(context, self.install_id)
                with self.assertRaises(actions.EnvironmentActionError):
                    actions.finish(context, status, code, returncode=returncode)
                self.assertEqual(actions.original_result(self.request_id, app.secret_key)["state"], "unknown")

    def test_unbound_operation_cannot_claim_success_or_acceptance(self):
        for action, status, code, rc in (("install", "succeeded", "exit_zero", 0),
                ("cancel", "accepted", "cancel_requested", None),
                ("confirm_stopped", "confirmed", "stop_acknowledged", None)):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import environment_actions as actions
                context, _ = actions.prepare(self.request_id, action, {}, app.secret_key)
                with self.assertRaises(actions.EnvironmentActionError):
                    actions.finish(context, status, code, returncode=rc)
                actions.finish(context, "rejected", "invalid_request")
                self.assertIsNone(actions.original_result(self.request_id, app.secret_key)["install_id"])

    def test_invalid_record_never_falls_back_to_current_installation_state(self):
        for mutation in ("duplicate", "signature", "oversize", "contradictory", "hardlink"):
            with self.subTest(mutation=mutation), isolated_app() as (app, root):
                from fls_manager import environment_actions as actions
                actions.prepare(self.request_id, "runtime", {}, app.secret_key)
                path = root / ".environment_requests" / (self.request_id + ".json")
                if mutation == "duplicate":
                    path.write_bytes(b'{"version":1,' + path.read_bytes()[1:])
                elif mutation == "signature":
                    row = json.loads(path.read_bytes())
                    row["signature"] = "0" * 64
                    path.write_text(json.dumps(row), encoding="utf-8")
                elif mutation == "oversize":
                    path.write_bytes(b" " * (actions.MAX_RECORD_BYTES + 1))
                elif mutation == "contradictory":
                    row = json.loads(path.read_bytes())
                    row.pop("signature")
                    row.update(state="finished", status="succeeded", code="exit_zero", returncode=None)
                    row["signature"] = actions._signature(row, app.secret_key, b"receipt")
                    path.write_text(json.dumps(row), encoding="utf-8")
                else:
                    if hasattr(sys, "getandroidapilevel"):
                        self.skipTest("Termux does not permit hardlink creation")
                    os.link(path, root / "other.json")
                raw = path.read_bytes()
                response = app.test_client().get(self.endpoint, headers=self.headers)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(response.json, {"ok": False, "code": "environment_receipt_unavailable"})
                self.assertEqual(path.read_bytes(), raw)

    def test_capacity_and_threads_never_evict_existing_requests(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: actions.prepare(self.request_id, "retry", {}, app.secret_key), range(4)))
            self.assertEqual(sum(created for _, created in results), 1)
            with patch.object(actions, "MAX_RECORDS", 1):
                with self.assertRaises(actions.EnvironmentActionError) as full:
                    actions.prepare("c" * 32, "cancel", {}, app.secret_key)
                self.assertEqual(full.exception.code, "environment_receipts_full")
                self.assertFalse(actions.prepare(self.request_id, "retry", {}, app.secret_key)[1])
            self.assertEqual(len(list((root / ".environment_requests").glob("*.json"))), 1)

    def test_separate_workers_reserve_one_original_and_restart_query_stays_unknown(self):
        with isolated_app() as (app, root):
            command = [sys.executable, "-c", (
                "from fls_manager.environment_actions import prepare\n"
                "context,created=prepare('a'*32,'runtime',{},'route-component-secret')\n"
                "print(int(created))\n")]
            workers = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
            try:
                created = []
                for worker in workers:
                    output, error = worker.communicate(timeout=10)
                    self.assertEqual(worker.returncode, 0, error)
                    created.append(int(output.strip()))
                self.assertEqual(sum(created), 1)
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                    worker.communicate()
            response = app.test_client().get(self.endpoint, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["receipt"]["status"], "unknown")

    def test_failed_publication_keeps_old_bytes_and_never_claims_exit_success(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            context, _ = actions.prepare(self.request_id, "install", {}, app.secret_key)
            actions.bind_install(context, self.install_id)
            path = root / ".environment_requests" / (self.request_id + ".json")
            raw = path.read_bytes()
            with patch.object(actions, "publish_receipt", side_effect=OSError("fixture publish failed")):
                with self.assertRaises(actions.EnvironmentActionError):
                    actions.finish(context, "succeeded", "exit_zero", returncode=0)
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(actions.original_result(self.request_id, app.secret_key)["status"], "unknown")

    def test_query_validation_and_installation_mismatch_preserve_evidence(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            actions.prepare(self.request_id, "install", {}, app.secret_key)
            path = root / ".environment_requests" / (self.request_id + ".json")
            raw = path.read_bytes()
            client = app.test_client()
            for endpoint in (self.endpoint + "?current=true", "/api/deps/action-requests/invalid"):
                self.assertEqual(client.get(endpoint, headers=self.headers).status_code, 400)
            mismatch = client.get(self.endpoint, headers={**self.headers, "X-FLS-Installation": "f" * 32})
            self.assertEqual(mismatch.status_code, 409, mismatch.json)
            self.assertEqual(path.read_bytes(), raw)

    def test_native_session_can_query_without_a_write_csrf_token(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            from fls_manager.native_sessions import create_native_session
            actions.prepare(self.request_id, "install", {}, app.secret_key)
            with app.app_context():
                session_id, _, _ = create_native_session(TOKEN, remember=True, verified=True)
            client = app.test_client()
            client.set_cookie("fls_native_session", session_id)
            result = client.get(self.endpoint, headers={
                "X-FLS-Installation": app.config["NATIVE_INSTALLATION"]["installation_id"]})
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["receipt"]["state"], "unknown")

    def test_restore_guard_does_not_allow_query_to_touch_an_unavailable_panel(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            from fls_manager.backup_lease import release_process_lease, try_process_lease
            actions.prepare(self.request_id, "install", {}, app.secret_key)
            path = root / ".environment_requests" / (self.request_id + ".json")
            raw = path.read_bytes()
            lease = try_process_lease(root / ".backup_native_restore.lock")
            self.assertIsNotNone(lease)
            try:
                result = app.test_client().get(self.endpoint, headers=self.headers)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertEqual(result.headers.get("Cache-Control"), "no-store")
            finally:
                release_process_lease(lease)
            self.assertEqual(path.read_bytes(), raw)

    @unittest.skipIf(os.name == "nt", "symlink creation requires Windows privileges")
    def test_symlink_record_and_replaced_parent_fail_closed(self):
        for replace_parent in (False, True):
            with self.subTest(parent=replace_parent), isolated_app() as (app, root):
                from fls_manager import environment_actions as actions
                actions.prepare(self.request_id, "install", {}, app.secret_key)
                original = root / ".environment_requests"
                if replace_parent:
                    other = root / "other-receipts"
                    original.rename(other)
                    original.symlink_to(other, target_is_directory=True)
                else:
                    path = original / (self.request_id + ".json")
                    other = root / "unrelated.json"
                    path.rename(other)
                    path.symlink_to(other)
                result = app.test_client().get(self.endpoint, headers=self.headers)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertTrue(other.exists())

    def test_file_flush_failure_preserves_prepared_checkpoint_and_releases_lock(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            context, _ = actions.prepare(self.request_id, "retry", {}, app.secret_key)
            actions.bind_install(context, self.install_id)
            path = root / ".environment_requests" / (self.request_id + ".json")
            raw = path.read_bytes()
            with patch.object(actions.os, "fsync", side_effect=OSError("fixture flush unavailable")):
                with self.assertRaises(actions.EnvironmentActionError):
                    actions.finish(context, "failed", "exit_nonzero", returncode=1)
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(list(path.parent.glob(".environment-receipt-*")), [])
            actions.finish(context, "failed", "exit_nonzero", returncode=1)
            self.assertEqual(actions.original_result(self.request_id, app.secret_key)["status"], "failed")

    def test_reader_may_finish_an_already_opened_checkpoint_during_atomic_publication(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            context, _ = actions.prepare(self.request_id, "install", {}, app.secret_key)
            actions.bind_install(context, self.install_id)
            open_original = actions.open_receipt

            def open_then_publish(path):
                fd = open_original(path)
                actions.finish(context, "succeeded", "exit_zero", returncode=0)
                return fd

            with patch.object(actions, "open_receipt", side_effect=open_then_publish) as reader:
                # Finish needs its own old-row read, so intercept only the first open.
                def once(path):
                    reader.side_effect = open_original
                    return open_then_publish(path)
                reader.side_effect = once
                checkpoint = actions.original_result(self.request_id, app.secret_key)
            self.assertEqual(checkpoint["state"], "unknown")
            self.assertEqual(actions.original_result(self.request_id, app.secret_key)["status"], "succeeded")

    def test_parent_flush_failure_after_atomic_replace_does_not_acknowledge_persistence_or_reclaim_id(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            context, _ = actions.prepare(self.request_id, "install", {}, app.secret_key)
            actions.bind_install(context, self.install_id)
            with patch.object(actions.backup_commit, "_sync_directory", side_effect=OSError("fixture directory flush failed")):
                with self.assertRaises(actions.EnvironmentActionError):
                    actions.finish(context, "succeeded", "exit_zero", returncode=0)
            # Publication preceded the failing flush. Its direct exit evidence may be readable,
            # but the failed writer has not acknowledged durability or advanced its context.
            self.assertEqual(context.row["state"], "prepared")
            previous, created = actions.prepare(self.request_id, "install", {}, app.secret_key)
            self.assertFalse(created)
            self.assertEqual(previous.row["returncode"], 0)
            with self.assertRaises(actions.EnvironmentActionError):
                actions.finish(context, "unknown", "receipt_persistence_failed")

    def test_invalid_ids_and_actions_create_no_receipt_directory(self):
        with isolated_app() as (app, root):
            from fls_manager import environment_actions as actions
            for request_id, action in (("invalid", "install"), ("A" * 32, "install"),
                                       (self.request_id, "refresh")):
                with self.assertRaises(actions.EnvironmentActionError) as invalid:
                    actions.prepare(request_id, action, {}, app.secret_key)
                self.assertEqual(invalid.exception.status, 400)
            self.assertFalse((root / ".environment_requests").exists())
