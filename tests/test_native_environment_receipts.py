import json
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class ControlledInstallProcess:
    def __init__(self, returncode=0, released=True):
        self.returncode = returncode
        self.release = threading.Event()
        self.terminated = 0
        if released:
            self.release.set()

    def poll(self):
        return self.returncode if self.release.is_set() else None

    def wait(self, timeout=None):
        if not self.release.wait(5 if timeout is None else timeout):
            raise TimeoutError("fixture process not released")
        return self.returncode

    def terminate(self):
        self.terminated += 1
        self.release.set()

    def kill(self):
        self.terminate()


class NativeEnvironmentReceiptTests(unittest.TestCase):
    request_id = "a" * 32

    def headers(self, app):
        return {"X-Token": TOKEN, "X-FLS-Installation": app.config["NATIVE_INSTALLATION"]["installation_id"]}

    def original(self, app, request_id=None):
        response = app.test_client().get("/api/deps/action-requests/" + (request_id or self.request_id),
                                         headers=self.headers(app))
        self.assertEqual(response.status_code, 200, response.json)
        return response.json["receipt"]

    def wait_original(self, app, request_id=None):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.original(app, request_id)
            if result["state"] == "recorded":
                return result
            time.sleep(0.01)
        self.fail("original installation result was not recorded without polling the job")

    def test_install_exit_is_recorded_without_job_get_and_duplicate_never_reexecutes(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            process = ControlledInstallProcess()
            body = {"request_id": self.request_id, "record_result": True, "name": "private-fixture==1"}
            with patch.object(deps, "InstallProcess", return_value=process) as launch:
                response = app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))
                self.assertEqual(response.status_code, 200, response.json)
                receipt = self.wait_original(app)
                self.assertEqual(receipt["status"], "succeeded")
                self.assertEqual(receipt["returncode"], 0)
                history = root / "data/dependency_install_jobs.json"
                self.assertTrue(history.is_file())
                history.unlink()
                with patch.object(deps, "get_install_job", side_effect=AssertionError("duplicate read mutable jobs")):
                    duplicate = app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))
                self.assertEqual(duplicate.status_code, 200, duplicate.json)
                self.assertEqual(duplicate.json["receipt"], receipt)
                launch.assert_called_once()

    def test_uninstall_and_runtime_direct_exit_results_and_windows_runtime_rejection(self):
        for action in ("uninstall", "runtime"):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager.routes import deps, runtime
                module = deps if action == "uninstall" else runtime
                endpoint = "/api/deps/uninstall" if action == "uninstall" else "/api/install/runtime/node"
                body = {"request_id": self.request_id, "record_result": True}
                if action == "uninstall":
                    body["name"] = "fixture"
                with patch.object(deps, "_installed_packages", return_value=[{"name": "fixture", "version": "1"}]), \
                        patch.object(runtime, "runtime_install_command", return_value="fixture-command"), \
                        patch.object(module, "InstallProcess", return_value=ControlledInstallProcess(2)) as launch:
                    response = app.test_client().post(endpoint, json=body, headers=self.headers(app))
                    if action == "runtime" and runtime.os.name == "nt":
                        self.assertEqual(response.status_code, 409, response.json)
                        self.assertEqual(self.original(app)["code"], "unsupported")
                        launch.assert_not_called()
                    else:
                        self.assertEqual(response.status_code, 200, response.json)
                        receipt = self.wait_original(app)
                        self.assertEqual((receipt["action"], receipt["status"], receipt["returncode"]), (action, "failed", 2))
                        launch.assert_called_once()

    def test_cancel_acceptance_does_not_override_successful_exit_and_replay_never_signals(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            process = ControlledInstallProcess(0, released=False)
            client = app.test_client()
            start = {"request_id": self.request_id, "record_result": True, "name": "fixture"}
            try:
                with patch.object(deps, "InstallProcess", return_value=process):
                    response = client.post("/api/deps/install", json=start, headers=self.headers(app))
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertEqual(self.original(app)["state"], "unknown")
                    cancel_id = "c" * 32
                    body = {"request_id": cancel_id, "record_result": True}
                    endpoint = "/api/deps/install-cancel/" + self.request_id
                    result = client.post(endpoint, json=body, headers=self.headers(app))
                    self.assertEqual(result.status_code, 200, result.json)
                    self.assertEqual(self.original(app, cancel_id)["status"], "accepted")
                    self.assertEqual(self.wait_original(app)["status"], "succeeded")
                    client.post(endpoint, json=body, headers=self.headers(app))
                    self.assertEqual(process.terminated, 1)
            finally:
                process.release.set()

    def test_retry_binds_new_child_and_stopped_confirmation_has_its_own_id(self):
        with isolated_app() as (app, root):
            from fls_manager.install_records import persist_install_job
            from fls_manager.routes import deps
            parent_id = "b" * 32
            persist_install_job({"id": parent_id, "request_id": parent_id, "kind": "dependency",
                "package": "fixture", "operation": "install", "status": "unknown", "running": False,
                "finished": True, "returncode": None, "retry_confirmation_required": True})
            client = app.test_client()
            body = {"request_id": "c" * 32, "record_result": True, "confirm_not_running": True}
            response = client.post("/api/deps/install-recovery-confirm/" + parent_id, json=body, headers=self.headers(app))
            self.assertEqual(response.status_code, 200, response.json)
            receipt = self.original(app, "c" * 32)
            self.assertEqual((receipt["status"], receipt["install_id"]), ("confirmed", parent_id))
            retry = {"request_id": self.request_id, "record_result": True}
            with patch.object(deps, "InstallProcess", return_value=ControlledInstallProcess()):
                response = client.post("/api/deps/install-retry/" + parent_id, json=retry, headers=self.headers(app))
                self.assertEqual(response.status_code, 200, response.json)
                receipt = self.wait_original(app)
            self.assertEqual((receipt["action"], receipt["install_id"], receipt["status"]), ("retry", self.request_id, "succeeded"))
            self.assertEqual(self.original(app, "c" * 32)["status"], "confirmed")

    def test_invalid_flags_and_missing_installation_never_open_logs_or_launch_commands(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            for value, headers in ((False, self.headers(app)), (True, {"X-Token": TOKEN})):
                with patch.object(deps, "InstallProcess") as launch, patch.object(deps, "open_log_file") as log:
                    result = app.test_client().post("/api/deps/install", json={"request_id": self.request_id,
                        "name": "fixture", "record_result": value}, headers=headers)
                    self.assertEqual(result.status_code, 400, result.json)
                    launch.assert_not_called()
                    log.assert_not_called()

    def test_restore_busy_prevents_original_reservation_and_all_side_effects(self):
        with isolated_app() as (app, root):
            from fls_manager.backup_lease import release_process_lease, try_process_lease
            from fls_manager.routes import deps
            lease = try_process_lease(root / ".backup_native_restore.lock")
            self.assertIsNotNone(lease)
            try:
                with patch.object(deps, "InstallProcess") as launch, patch.object(deps, "open_log_file") as log:
                    response = app.test_client().post("/api/deps/install", json={"request_id": self.request_id,
                        "name": "fixture", "record_result": True}, headers=self.headers(app))
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertEqual(response.json["code"], "panel_storage_busy")
                    self.assertFalse((root / ".environment_requests").exists())
                    launch.assert_not_called()
                    log.assert_not_called()
            finally:
                release_process_lease(lease)

    def test_old_json_contract_does_not_gain_the_new_protocol_body_limit(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            with patch.object(deps, "InstallProcess", return_value=ControlledInstallProcess()) as launch:
                result = app.test_client().post("/api/deps/install", json={"request_id": self.request_id,
                    "name": "fixture", "legacy_extra": "x" * (65 * 1024)}, headers=self.headers(app))
                self.assertEqual(result.status_code, 200, result.json)
                launch.assert_called_once()
            self.assertFalse((root / ".environment_requests").exists())

    def test_observer_failure_records_unknown_instead_of_leaking_a_thread_exception(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            process = ControlledInstallProcess(released=False)
            with patch.object(process, "wait", side_effect=subprocess.SubprocessError("fixture supervisor failure")), \
                    patch.object(deps, "InstallProcess", return_value=process):
                response = app.test_client().post("/api/deps/install", json={"request_id": self.request_id,
                    "name": "fixture", "record_result": True}, headers=self.headers(app))
                self.assertEqual(response.status_code, 200, response.json)
                receipt = self.wait_original(app)
                self.assertEqual((receipt["status"], receipt["code"], receipt["returncode"]),
                    ("unknown", "supervisor_failed", None))

    def test_reservation_or_binding_failure_never_opens_logs_or_launches(self):
        for phase in ("prepare", "bind_install"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager.environment_actions import EnvironmentActionError
                from fls_manager.routes import deps, environment_actions
                body = {"request_id": self.request_id, "name": "fixture", "record_result": True}
                with patch.object(environment_actions, phase, side_effect=EnvironmentActionError()), \
                        patch.object(deps, "InstallProcess") as launch, patch.object(deps, "open_log_file") as log:
                    response = app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))
                    self.assertEqual(response.status_code, 503, response.json)
                    launch.assert_not_called()
                    log.assert_not_called()
                if phase == "bind_install":
                    with patch.object(deps, "InstallProcess") as launch:
                        replay = app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))
                        self.assertEqual(replay.json["receipt"]["status"], "unknown")
                        launch.assert_not_called()

    def test_observer_start_failure_is_rejected_before_command_creation(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            start = threading.Thread.start

            def start_thread(worker):
                if worker.name.startswith("fls-environment-result-"):
                    raise RuntimeError("fixture thread start failed")
                return start(worker)

            with patch.object(threading.Thread, "start", start_thread), patch.object(deps, "InstallProcess") as launch:
                app.test_client().post("/api/deps/install", json={"request_id": self.request_id,
                    "name": "fixture", "record_result": True}, headers=self.headers(app))
                receipt = self.original(app)
                self.assertEqual((receipt["status"], receipt["code"]), ("rejected", "launch_failed"))
                launch.assert_not_called()

    def test_factory_exception_remains_unknown_and_replay_never_launches_again(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            body = {"request_id": self.request_id, "name": "fixture", "record_result": True}
            with patch.object(deps, "InstallProcess", side_effect=OSError("fixture partial start")) as launch:
                app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))
                receipt = self.wait_original(app)
                self.assertEqual((receipt["status"], receipt["code"]), ("unknown", "supervisor_failed"))
                replay = app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))
                self.assertEqual(replay.json["receipt"], receipt)
                launch.assert_called_once()

    def test_final_receipt_failure_keeps_original_unknown_without_replaying(self):
        with isolated_app() as (app, root):
            from fls_manager.environment_actions import EnvironmentActionError
            from fls_manager.routes import deps, environment_actions
            process = ControlledInstallProcess(released=False)
            body = {"request_id": self.request_id, "name": "fixture", "record_result": True}
            with patch.object(deps, "InstallProcess", return_value=process) as launch:
                app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))
                path = root / ".environment_requests" / (self.request_id + ".json")
                before = path.read_bytes()
                observers = [worker for worker in threading.enumerate()
                             if worker.name == "fls-environment-result-" + self.request_id]
                self.assertEqual(len(observers), 1)
                with patch.object(environment_actions, "finish", side_effect=EnvironmentActionError()):
                    process.release.set()
                    observers[0].join(5)
                    self.assertFalse(observers[0].is_alive())
                self.assertEqual(self.original(app)["status"], "unknown")
                self.assertEqual(path.read_bytes(), before)
                replay = app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))
                self.assertEqual(replay.json["receipt"]["status"], "unknown")
                launch.assert_called_once()

    def test_observer_releases_parent_log_without_job_get_on_exit_and_failures(self):
        for failure in (None, "receipt", "supervisor"):
            with self.subTest(failure=failure), isolated_app() as (app, root):
                from fls_manager.backup_lease import release_process_lease, try_process_lease
                from fls_manager.environment_actions import EnvironmentActionError
                from fls_manager.log_access import log_file_access
                from fls_manager.routes import deps, environment_actions
                process = ControlledInstallProcess(released=False)
                captured = {}

                def launch(*args, **kwargs):
                    captured["log"] = kwargs["stdout"]
                    return process

                original_wait = process.wait

                def wait():
                    result = original_wait()
                    if failure == "supervisor":
                        raise subprocess.SubprocessError("controlled supervisor failure")
                    return result

                try:
                    with patch.object(deps, "InstallProcess", side_effect=launch), \
                            patch.object(process, "wait", side_effect=wait):
                        response = app.test_client().post("/api/deps/install", json={
                            "request_id": self.request_id, "name": "fixture", "record_result": True,
                        }, headers=self.headers(app))
                        self.assertEqual(response.status_code, 200, response.json)
                        observer = next(worker for worker in threading.enumerate()
                            if worker.name == "fls-environment-result-" + self.request_id)
                        log = captured["log"]
                        self.assertFalse(log.closed)
                        path = root / ".environment_requests" / (self.request_id + ".json")
                        prepared = path.read_bytes()
                        finish = environment_actions.finish
                        with patch.object(environment_actions, "finish",
                                side_effect=EnvironmentActionError() if failure == "receipt" else finish), \
                                patch.object(deps, "_poll_install_process",
                                    side_effect=AssertionError("observer queried mutable job")):
                            process.release.set()
                            observer.join(5)
                            self.assertFalse(observer.is_alive())
                        self.assertTrue(log.closed, "parent log remained open after original observation")
                        with log_file_access(log.access.path, exclusive=True):
                            pass
                        lease = try_process_lease(root / ".backup_native_restore.lock")
                        try:
                            self.assertIsNotNone(lease, "parent log still blocks restore after observer exit")
                        finally:
                            release_process_lease(lease)
                        receipt = self.original(app)
                        if failure == "receipt":
                            self.assertEqual(path.read_bytes(), prepared)
                            self.assertEqual(receipt["state"], "unknown")
                        else:
                            self.assertEqual(receipt["status"], "unknown" if failure else "succeeded")
                finally:
                    process.release.set()

    def test_real_supervised_fixture_records_exit_without_job_queries(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            factory = deps.InstallProcess

            def launch(_command, **kwargs):
                return factory([sys.executable, "-u", "-c", "print('controlled fixture');raise SystemExit(7)"], **kwargs)

            with patch.object(deps, "InstallProcess", side_effect=launch) as command:
                response = app.test_client().post("/api/deps/install", json={"request_id": self.request_id,
                    "name": "fixture", "record_result": True}, headers=self.headers(app))
                self.assertEqual(response.status_code, 200, response.json)
                receipt = self.wait_original(app)
                self.assertEqual((receipt["status"], receipt["returncode"]), ("failed", 7))
                command.assert_called_once()
            raw = (root / ".environment_requests" / (self.request_id + ".json")).read_bytes()
            with patch.object(deps, "get_install_job", side_effect=AssertionError("original queried mutable job")), \
                    patch.object(deps, "_installed_packages", side_effect=AssertionError("original queried inventory")), \
                    patch.object(deps, "tail_file", side_effect=AssertionError("original scanned log")):
                self.assertEqual(self.original(app), receipt)
            self.assertEqual((root / ".environment_requests" / (self.request_id + ".json")).read_bytes(), raw)

    def test_native_session_csrf_and_installation_mismatch_precede_reservation(self):
        with isolated_app() as (app, root):
            from fls_manager.native_sessions import create_native_session
            from fls_manager.routes import deps
            with app.app_context():
                session_id, csrf, _ = create_native_session(TOKEN, remember=True, verified=True)
            client = app.test_client()
            client.set_cookie("fls_native_session", session_id)
            body = {"request_id": self.request_id, "name": "fixture", "record_result": True}
            headers = {"X-FLS-Installation": self.headers(app)["X-FLS-Installation"]}
            with patch.object(deps, "InstallProcess", return_value=ControlledInstallProcess()) as launch:
                result = client.post("/api/deps/install", json=body, headers=headers)
                self.assertEqual(result.status_code, 400, result.json)
                result = client.post("/api/deps/install", json=body,
                    headers={"X-CSRF-Token": csrf, "X-FLS-Installation": "f" * 32})
                self.assertEqual(result.status_code, 409, result.json)
                self.assertFalse((root / ".environment_requests").exists())
                launch.assert_not_called()
                accepted = client.post("/api/deps/install", json=body, headers={**headers, "X-CSRF-Token": csrf})
                self.assertEqual(accepted.status_code, 200, accepted.json)
                self.assertEqual(self.wait_original(app)["status"], "succeeded")
                launch.assert_called_once()

    def test_completed_cancel_and_unconfirmed_retry_have_specific_rejections(self):
        for action in ("cancel", "retry"):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager.install_records import persist_install_job
                from fls_manager.routes import deps
                parent = "b" * 32
                persist_install_job({"id": parent, "request_id": parent, "kind": "dependency",
                    "package": "fixture", "operation": "install", "status": "unknown", "running": False,
                    "finished": True, "returncode": None, "retry_confirmation_required": action == "retry"})
                with patch.object(deps, "InstallProcess") as launch:
                    result = app.test_client().post("/api/deps/install-" + action + "/" + parent,
                        json={"request_id": self.request_id, "record_result": True}, headers=self.headers(app))
                    self.assertEqual(result.status_code, 409, result.json)
                    expected = "not_cancellable" if action == "cancel" else "confirmation_required"
                    self.assertEqual(self.original(app)["code"], expected)
                    launch.assert_not_called()

    def test_concurrent_identical_posts_launch_once_and_conflicting_input_never_launches(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            process = ControlledInstallProcess(released=False)
            body = {"request_id": self.request_id, "name": "fixture", "record_result": True}
            try:
                with patch.object(deps, "InstallProcess", return_value=process) as launch:
                    def post(_):
                        return app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))

                    with ThreadPoolExecutor(max_workers=4) as pool:
                        replies = list(pool.map(post, range(4)))
                    for reply in replies:
                        self.assertEqual(reply.status_code, 200, reply.json)
                        self.assertEqual(reply.json["receipt"]["status"], "unknown")
                    conflict = app.test_client().post("/api/deps/install", json={**body, "name": "different"},
                        headers=self.headers(app))
                    self.assertEqual(conflict.status_code, 409, conflict.json)
                    self.assertEqual(conflict.json["code"], "environment_request_conflict")
                    launch.assert_called_once()
            finally:
                process.release.set()

    def test_cancel_receipt_failure_before_signal_never_signals_or_replays(self):
        with isolated_app() as (app, root):
            from fls_manager.environment_actions import EnvironmentActionError
            from fls_manager.routes import deps, environment_actions
            process = ControlledInstallProcess(released=False)
            try:
                with patch.object(deps, "InstallProcess", return_value=process):
                    client = app.test_client()
                    client.post("/api/deps/install", json={"request_id": self.request_id,
                        "name": "fixture", "record_result": True}, headers=self.headers(app))
                    body = {"request_id": "c" * 32, "record_result": True}
                    endpoint = "/api/deps/install-cancel/" + self.request_id
                    with patch.object(environment_actions, "finish", side_effect=EnvironmentActionError()):
                        result = client.post(endpoint, json=body, headers=self.headers(app))
                    self.assertEqual(result.status_code, 503, result.json)
                    self.assertEqual(process.terminated, 0)
                    replay = client.post(endpoint, json=body, headers=self.headers(app))
                    self.assertEqual(replay.json["receipt"]["status"], "unknown")
                    self.assertEqual(process.terminated, 0)
            finally:
                process.release.set()

    def test_result_observer_holds_restore_guard_until_original_result_is_saved(self):
        with isolated_app() as (app, root):
            from fls_manager.backup_lease import release_process_lease, try_process_lease
            from fls_manager.routes import deps, environment_actions
            entered, release = threading.Event(), threading.Event()
            original_finish = environment_actions.finish

            def finish(*args, **kwargs):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("fixture receipt persistence was not released")
                return original_finish(*args, **kwargs)

            try:
                with patch.object(environment_actions, "finish", side_effect=finish), \
                        patch.object(deps, "InstallProcess", return_value=ControlledInstallProcess()):
                    result = app.test_client().post("/api/deps/install", json={"request_id": self.request_id,
                        "name": "fixture", "record_result": True}, headers=self.headers(app))
                    self.assertEqual(result.status_code, 200, result.json)
                    self.assertTrue(entered.wait(5))
                    lease = try_process_lease(root / ".backup_native_restore.lock")
                    try:
                        self.assertIsNone(lease, "restore admitted before original result persistence completed")
                    finally:
                        release_process_lease(lease)
                    release.set()
                    self.assertEqual(self.wait_original(app)["status"], "succeeded")
            finally:
                release.set()

    def test_separate_workers_share_one_launch_and_restart_reads_only_original_receipt(self):
        with isolated_app() as (app, root):
            command = [sys.executable, "-u", "-c", (
                "import json,pathlib,threading\n"
                "from unittest.mock import patch\n"
                "from fls_manager.app import create_app\n"
                "from fls_manager.routes import deps\n"
                "from tests.test_native_environment_receipts import ControlledInstallProcess\n"
                "app=create_app()\n"
                "def launch(*args,**kwargs):\n"
                f" with open({str(root / 'launch-count')!r},'ab',buffering=0) as output:output.write(b'launch\\n')\n"
                " return ControlledInstallProcess()\n"
                "with patch.object(deps,'InstallProcess',side_effect=launch):\n"
                " result=app.test_client().post('/api/deps/install',json={'request_id':'a'*32,'name':'fixture','record_result':True},"
                f"headers={{'X-Token':{TOKEN!r},'X-FLS-Installation':app.config['NATIVE_INSTALLATION']['installation_id']}})\n"
                " print('RESULT '+json.dumps({'status':result.status_code,'body':result.json}),flush=True)\n"
                " for worker in threading.enumerate():\n"
                "  if worker.name.startswith('fls-environment-result-'):worker.join(5)\n"
            )]
            workers = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                       for _ in range(3)]
            try:
                for worker in workers:
                    output, error = worker.communicate(timeout=15)
                    self.assertEqual(worker.returncode, 0, error)
                    replies = [json.loads(line[7:]) for line in output.splitlines() if line.startswith("RESULT ")]
                    self.assertEqual(len(replies), 1, output)
                    self.assertEqual(replies[0]["status"], 200, replies[0])
                self.assertEqual((root / "launch-count").read_bytes(), b"launch\n")
                receipt = self.original(app)
                self.assertEqual((receipt["status"], receipt["returncode"]), ("succeeded", 0))
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                    worker.communicate()

    def test_log_and_history_failures_preserve_unknown_and_never_replay_a_command(self):
        for phase in ("log", "history"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager.routes import deps
                target = "open_log_file" if phase == "log" else "persist_install_job"
                body = {"request_id": self.request_id, "name": "fixture", "record_result": True}
                with patch.object(deps, target, side_effect=OSError("fixture storage failed")), \
                        patch.object(deps, "InstallProcess") as launch:
                    app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))
                    launch.assert_not_called()
                receipt = self.original(app)
                self.assertEqual(receipt["status"], "unknown")
                with patch.object(deps, "InstallProcess") as launch, patch.object(deps, "get_install_job") as history:
                    replay = app.test_client().post("/api/deps/install", json=body, headers=self.headers(app))
                    self.assertEqual(replay.json["receipt"], receipt)
                    launch.assert_not_called()
                    history.assert_not_called()

    def test_strict_new_body_rejects_duplicates_oversize_unknown_fields_and_shared_ids(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            body = {"request_id": self.request_id, "name": "fixture", "record_result": True}
            cases = [json.dumps({**body, "extra": 1}), json.dumps({**body, "name": "x" * 65536}),
                     json.dumps(body)[:-1] + ',"record_result":true}',
                     json.dumps({**body, "request_id": "A" * 32})]
            with patch.object(deps, "InstallProcess") as launch, patch.object(deps, "open_log_file") as log:
                for raw in cases:
                    result = app.test_client().post("/api/deps/install", data=raw,
                        content_type="application/json", headers=self.headers(app))
                    self.assertIn(result.status_code, (400, 413), result.json)
                for action in ("cancel", "retry", "recovery-confirm"):
                    result = app.test_client().post("/api/deps/install-" + action + "/" + self.request_id,
                        json={"request_id": self.request_id, "record_result": True}, headers=self.headers(app))
                    self.assertEqual(result.status_code, 400, result.json)
                self.assertFalse((root / ".environment_requests").exists())
                launch.assert_not_called()
                log.assert_not_called()

    def test_killed_request_worker_leaves_unknown_and_restart_post_cannot_relaunch(self):
        with isolated_app() as (app, root):
            from fls_manager.routes import deps
            marker = root / "worker-accepted.json"
            command = [sys.executable, "-u", "-c", (
                "import json,pathlib,time\n"
                "from unittest.mock import patch\n"
                "from fls_manager.app import create_app\n"
                "from fls_manager.routes import deps\n"
                "from tests.test_native_environment_receipts import ControlledInstallProcess\n"
                "app=create_app()\n"
                "with patch.object(deps,'InstallProcess',return_value=ControlledInstallProcess(released=False)):\n"
                " result=app.test_client().post('/api/deps/install',json={'request_id':'a'*32,'name':'fixture','record_result':True},"
                f"headers={{'X-Token':{TOKEN!r},'X-FLS-Installation':app.config['NATIVE_INSTALLATION']['installation_id']}})\n"
                f" pathlib.Path({str(marker)!r}).write_text(json.dumps({{'status':result.status_code,'body':result.json}}))\n"
                " time.sleep(60)\n"
            )]
            worker = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 10
                while not marker.exists() and worker.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.is_file(), "worker did not accept controlled operation")
                self.assertEqual(json.loads(marker.read_text())["status"], 200)
                worker.kill()
                worker.communicate(timeout=10)
                receipt = self.original(app)
                self.assertEqual((receipt["state"], receipt["status"], receipt["returncode"]),
                    ("unknown", "unknown", None))
                with patch.object(deps, "InstallProcess") as launch, \
                        patch.object(deps, "get_install_job", side_effect=AssertionError("restart read job history")):
                    replay = app.test_client().post("/api/deps/install", json={"request_id": self.request_id,
                        "name": "fixture", "record_result": True}, headers=self.headers(app))
                    self.assertEqual(replay.json["receipt"], receipt)
                    launch.assert_not_called()
            finally:
                if worker.poll() is None:
                    worker.kill()
                worker.communicate()
