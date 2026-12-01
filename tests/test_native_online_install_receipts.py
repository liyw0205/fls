import contextlib
import json
import os
import shlex
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


@contextlib.contextmanager
def script_source():
    calls = []
    raw = b"#!/bin/sh\nprintf 'installed\\n'\n"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, name="install-receipt-fixture")
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/demo.sh", calls, raw
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)
        if worker.is_alive():
            raise AssertionError("script source fixture did not finish")


class NativeOnlineInstallReceiptTests(unittest.TestCase):
    request_id, install_id = "a" * 32, "d" * 32
    prefix = "/api/online-scripts/"

    def headers(self, app):
        return {"X-Token": TOKEN, "X-FLS-Installation": app.config["NATIVE_INSTALLATION"]["installation_id"]}

    def body(self, action, request_id=None):
        body = {"request_id": request_id or self.request_id, "record_result": True}
        if action in ("install", "install_retry"):
            body.update(proxy_id="", force=True)
        if action == "install":
            body.update(import_task=False, enable_task=False, task_indexes=[])
        return body

    def route(self, action):
        return self.prefix + action.replace("_", "-") + "/" + ("demo" if action == "install" else self.install_id)

    def post(self, app, action, body=None):
        return app.test_client().post(self.route(action), json=body or self.body(action), headers=self.headers(app))

    def original(self, app, request_id=None):
        result = app.test_client().get(self.prefix + "install-action-requests/" + (request_id or self.request_id), headers=self.headers(app))
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        return result.json["receipt"]

    def seed(self, root, *, link="https://fixture.invalid/demo.sh", startup=False):
        from fls_manager.online_scripts import constants, install, source
        from fls_manager.online_scripts.logs import online_install_log_file
        from fls_manager.routes.online_scripts.install import _online_install_script_fingerprint, get_online_script
        item = {"id": "demo", "name": "Private script", "type": "raw", "link": link, "link_name": "demo.sh",
                "task_cron": [{"name": "Daily", "command": "echo fixture", "cron": ""}]}
        source.save_online_script_cache([item])
        item = get_online_script("demo")
        target = root / "scripts" / "demo.sh"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"original\n")
        log = online_install_log_file(self.install_id, item["name"])
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("downloaded\n", encoding="utf-8")
        info = {"id": self.install_id, "script_id": "demo", "script_name": item["name"], "log_file": str(log),
                "running": False, "status": "启动失败" if startup else "失败",
                "phase": "startup_receipt_failed" if startup else "importing_tasks",
                "returncode": None, "error": "fixture failure", "proxy_id": "", "force": True,
                "import_task": not startup, "enable_task": False,
                "selected_task_indexes": [] if startup else ["1"], "selected_tasks": [] if startup else item["task_cron"],
                "target_path": str(target), "start_time": 1, "retry_of": "",
                "script_fingerprint": _online_install_script_fingerprint(item)}
        install.capture_install_outputs(info, target)
        constants.persist_online_install(info)
        return item, info

    def assert_frozen(self, app, root, action, expected):
        from fls_manager import online_install_actions as actions
        from fls_manager.online_scripts import constants, source
        from fls_manager.routes.online_scripts import install
        path = root / ".online_install_actions" / (self.request_id + ".json")
        before = path.read_bytes()
        constants.ONLINE_INSTALL_RUNNING.clear()
        constants.ONLINE_INSTALL_JOBS_FILE.unlink(missing_ok=True)
        source.save_online_script_cache([])
        with patch.object(install, "get_online_install_job", side_effect=AssertionError("current installation")), \
                patch.object(install, "_claim_install_operation", side_effect=AssertionError("claim")), \
                patch.object(install, "_start_install_job", side_effect=AssertionError("start")), \
                patch.object(install, "reload_scheduler", side_effect=AssertionError("reload")), \
                patch.object(actions, "_locked", side_effect=AssertionError("writer")):
            self.assertEqual(self.original(app), expected)
        with patch.object(install, "get_online_install_job", side_effect=AssertionError("replay current")), \
                patch.object(install, "_start_install_job", side_effect=AssertionError("replay start")):
            replay = self.post(app, action)
        self.assertEqual(replay.status_code, 200, replay.json)
        self.assertEqual(replay.json["receipt"], expected)
        self.assertEqual(path.read_bytes(), before)

    def test_three_start_actions_use_real_download_and_freeze_acceptance_not_later_status(self):
        for action in ("install", "install_retry", "install_start_retry"):
            with self.subTest(action=action), script_source() as (url, calls, raw), isolated_app() as (app, root):
                from fls_manager.online_scripts import install as worker, tasks, constants
                from fls_manager.routes.online_scripts import install
                self.seed(root, link=url, startup=action == "install_start_retry")
                with patch.object(install, "start_install_thread", side_effect=worker.install_worker) as start, \
                        patch.object(tasks, "reload_scheduler"):
                    result = self.post(app, action)
                self.assertEqual(result.status_code, 200, result.json)
                receipt = result.json["receipt"]
                self.assertEqual(receipt["status"], "accepted")
                self.assertEqual(receipt["publication"], "unknown")
                self.assertEqual(receipt["scheduler"], "unknown")
                self.assertEqual(receipt["install_id"], self.request_id if action == "install" else self.install_id)
                child = start.call_args.kwargs["install_id"]
                self.assertEqual(receipt["child_install_id"], child if action == "install_retry" else None)
                self.assertEqual(constants.get_online_install_job(child)["phase"], "completed")
                self.assertEqual((root / "scripts" / "demo.sh").read_bytes(), raw)
                self.assertEqual(calls, ["/demo.sh"])
                self.assert_frozen(app, root, action, receipt)
                self.assertEqual(calls, ["/demo.sh"])

    def test_task_retry_records_actual_publication_reload_and_unchanged_before_log_failure(self):
        for mode in ("applied", "pending", "unchanged", "log_after_write"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import models
                from fls_manager.online_scripts import tasks
                item, _ = self.seed(root)
                if mode == "unchanged":
                    with patch.object(tasks, "reload_scheduler"):
                        tasks.import_task_if_needed(item, selected_task_indexes=["1"])
                with patch.object(tasks, "reload_scheduler", side_effect=RuntimeError("reload failed") if mode == "pending" else None) as reload, \
                        patch.object(tasks, "append_log", side_effect=OSError("log failed") if mode == "log_after_write" else None):
                    result = self.post(app, "install_task_retry")
                self.assertEqual(result.status_code, 503 if mode in ("pending", "log_after_write") else 200, result.json)
                receipt = result.json["receipt"]
                self.assertEqual(receipt["status"], {"applied": "imported", "pending": "scheduler_pending",
                    "unchanged": "unchanged", "log_after_write": "imported"}[mode])
                self.assertEqual(receipt["publication"], "unchanged" if mode == "unchanged" else "published")
                self.assertEqual(receipt["scheduler"], "not_attempted" if mode == "unchanged" else "failed" if mode == "pending" else "applied")
                self.assertEqual(len(models.load_tasks()), 1)
                self.assertEqual(reload.call_count, 0 if mode == "unchanged" else 1)
                self.assert_frozen(app, root, "install_task_retry", receipt)

    def test_confirmation_observes_fingerprint_even_if_old_install_receipt_cannot_be_saved(self):
        for after in (False, True):
            with self.subTest(after=after), isolated_app() as (app, root):
                from fls_manager import models, storage
                from fls_manager.online_scripts import tasks
                from fls_manager.routes.online_scripts import install
                self.seed(root)
                real_write = storage._write_json_unlocked

                def interrupted(path, data):
                    if path == models.TASK_FILE:
                        if after:
                            real_write(path, data)
                        raise OSError("task acknowledgement lost")
                    return real_write(path, data)

                with patch.object(storage, "_write_json_unlocked", side_effect=interrupted):
                    result = app.test_client().post(self.route("install_task_retry"), headers=self.headers(app))
                self.assertEqual(result.status_code, 503, result.json)
                with patch.object(install, "persist_online_install_task_recovery", side_effect=OSError("legacy receipt failed")), \
                        patch.object(install, "reload_scheduler", side_effect=AssertionError("confirm reload")), \
                        patch.object(tasks, "import_task_if_needed", side_effect=AssertionError("confirm import")):
                    result = self.post(app, "install_task_confirm")
                self.assertEqual(result.status_code, 503, result.json)
                receipt = result.json["receipt"]
                self.assertEqual(receipt["status"], "confirmed")
                self.assertEqual(receipt["publication"], "published" if after else "not_published")
                self.assertEqual(receipt["scheduler"], "not_attempted")
                self.assert_frozen(app, root, "install_task_confirm", receipt)

    def test_reload_records_real_call_separately_from_validation_and_later_receipt_failure(self):
        for mode in ("applied", "pending", "legacy_unknown", "receipt_failure", "before_call"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager.online_scripts import tasks, constants
                from fls_manager.routes.online_scripts import install
                self.seed(root)
                with patch.object(tasks, "reload_scheduler", side_effect=RuntimeError("fixture pending")):
                    pending = app.test_client().post(self.route("install_task_retry"), headers=self.headers(app))
                self.assertEqual(pending.status_code, 503)
                info = constants.get_online_install_job(self.install_id)
                if mode == "legacy_unknown":
                    info.pop("task_recovery", None)
                    constants.persist_online_install(info)
                    constants.ONLINE_INSTALL_RUNNING.clear()
                with patch.object(install, "reload_scheduler", side_effect=RuntimeError("failed") if mode == "pending" else None) as reload, \
                        patch.object(install, "persist_online_install_scheduler_reload", side_effect=OSError("save failed") if mode == "receipt_failure" else constants.persist_online_install_scheduler_reload), \
                        patch.object(install, "task_import_publication_state", side_effect=RuntimeError("cannot inspect") if mode == "before_call" else None,
                            wraps=None if mode == "before_call" else tasks.task_import_publication_state):
                    result = self.post(app, "install_reload")
                receipt = result.json["receipt"]
                self.assertEqual(result.status_code, 503 if mode in ("pending", "receipt_failure", "before_call") else 200, result.json)
                self.assertEqual(receipt["scheduler"], "unknown" if mode == "before_call" else "failed" if mode == "pending" else "applied")
                self.assertEqual(receipt["publication"], "unknown" if mode in ("legacy_unknown", "before_call") else "published")
                self.assertEqual(reload.call_count, 0 if mode == "before_call" else 1)
                self.assert_frozen(app, root, "install_reload", receipt)

    def test_stop_distinguishes_saved_request_from_exit_and_existing_request(self):
        for mode in ("saved", "signal_failure", "already", "storage_failure"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager.online_scripts import install as worker, constants
                from fls_manager.routes.online_scripts import install
                _, info = self.seed(root)
                info.update(running=True, status="停止中" if mode == "already" else "运行中",
                            phase="installing", stop_requested=mode == "already")
                constants.persist_online_install(info)
                constants.ONLINE_INSTALL_RUNNING[self.install_id] = info
                with constants.ONLINE_INSTALL_LOCK:
                    constants.ONLINE_INSTALL_LOCK.claim(self.install_id)
                if mode == "signal_failure":
                    from unittest.mock import Mock
                    info["process"] = Mock()
                    info["process"].poll.return_value = None
                real_persist = worker._persist_install_state
                with patch.object(worker, "_persist_install_state", side_effect=RuntimeError("disk failed") if mode == "storage_failure" else real_persist), \
                        patch.object(worker, "_interrupt_install_command", return_value=(False, "still alive")) as signal:
                    result = self.post(app, "install_stop")
                receipt = result.json["receipt"]
                self.assertEqual(receipt["stop"], "already_requested" if mode == "already" else "unknown" if mode == "storage_failure" else "persisted")
                self.assertNotIn("exited", receipt.values())
                self.assertTrue(info["running"])
                self.assertEqual(signal.call_count, 1 if mode == "signal_failure" else 0)
                self.assertEqual(result.status_code, 500 if mode == "storage_failure" else 409 if mode == "signal_failure" else 200, result.json)
                self.assert_frozen(app, root, "install_stop", receipt)

    @unittest.skipIf(os.name == "nt", "Installation commands use sh")
    def test_native_stop_preserves_original_receipt_after_real_download_and_process_exit(self):
        with script_source() as (url, calls, _), isolated_app() as (app, root):
            from fls_manager.online_scripts import constants, install, source
            item, _ = self.seed(root, link=url)
            ready = root / "process-ready"
            code = f"import pathlib,time; pathlib.Path({str(ready)!r}).touch(); time.sleep(30)"
            item["install"] = f"exec {shlex.quote(sys.executable)} -c {shlex.quote(code)}"
            source.save_online_script_cache([item])
            original_id = "b" * 32
            client, headers = app.test_client(), self.headers(app)
            try:
                accepted = self.post(app, "install", self.body("install", original_id))
                self.assertEqual(accepted.status_code, 200, accepted.json)
                deadline = time.monotonic() + 8
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready.exists(), "real installation command did not start")
                path = self.prefix + "install-stop/" + original_id
                stopped = client.post(path, json=self.body("install_stop"), headers=headers)
                self.assertEqual(stopped.status_code, 200, stopped.json)
                receipt = stopped.json["receipt"]
                self.assertEqual(receipt["stop"], "persisted")
                self.assertNotIn("exited", receipt.values())
                deadline = time.monotonic() + 5
                while constants.get_online_install_job(original_id).get("running") and time.monotonic() < deadline:
                    time.sleep(0.01)
                info = constants.get_online_install_job(original_id)
                self.assertFalse(info["running"])
                self.assertEqual(info["status"], "已停止")
                self.assertIsNone(constants.ONLINE_INSTALL_RUNNING[original_id].get("process"))
                self.assertEqual(self.original(app), receipt)
                replay = client.post(path, json=self.body("install_stop"), headers=headers)
                self.assertEqual(replay.json["receipt"], receipt)
                self.assertEqual(calls, ["/demo.sh"])
            finally:
                info = constants.ONLINE_INSTALL_RUNNING.get(original_id, {})
                proc = info.get("process")
                if proc and proc.poll() is None:
                    install.terminate_install_process(proc)

    def test_failed_final_record_stays_unknown_and_replay_never_reclaims(self):
        with isolated_app() as (app, root):
            from fls_manager import online_install_actions as actions
            from fls_manager.routes.online_scripts import install
            self.seed(root)
            real = actions._write

            def fail_terminal(row, key):
                if row["state"] == "finished":
                    raise OSError("final write failed")
                return real(row, key)

            with patch.object(actions, "_write", side_effect=fail_terminal), patch.object(install, "start_install_thread") as start:
                result = self.post(app, "install_retry")
            self.assertEqual(result.status_code, 503, result.json)
            start.assert_called_once()
            self.assertEqual(self.original(app)["code"], "interrupted")
            self.assert_frozen(app, root, "install_retry", self.original(app))

    def test_all_actions_reserve_before_execution_and_preserve_prepared_after_failed_final_write(self):
        for action in ("install", "install_stop", "install_retry", "install_start_retry",
                       "install_task_confirm", "install_task_retry", "install_reload"):
            for stage in ("prepare", "finish"):
                with self.subTest(action=action, stage=stage), isolated_app() as (app, root):
                    from fls_manager import online_install_actions as actions
                    from fls_manager.online_scripts import tasks
                    from fls_manager.routes.online_scripts import install
                    self.seed(root, startup=action == "install_start_retry")
                    if action in ("install_task_confirm", "install_reload"):
                        with patch.object(tasks, "reload_scheduler", side_effect=RuntimeError("pending")), \
                                patch.object(install, "_save_install_task_result", side_effect=OSError("unconfirmed") if action == "install_task_confirm" else install._save_install_task_result):
                            result = app.test_client().post(self.route("install_task_retry"), headers=self.headers(app))
                        self.assertEqual(result.status_code, 503, result.json)
                    real = actions._write

                    def write(row, key):
                        if row["state"] == ("prepared" if stage == "prepare" else "finished"):
                            raise OSError("receipt failure")
                        return real(row, key)

                    with patch.object(actions, "_write", side_effect=write), \
                            patch.object(install, "start_install_thread") as start, \
                            patch.object(install, "request_stop_online_install", side_effect=AssertionError("unreserved stop") if stage == "prepare" else None) as stop, \
                            patch.object(install, "reload_scheduler") as reload, patch.object(tasks, "reload_scheduler") as task_reload:
                        result = self.post(app, action)
                    self.assertEqual(result.status_code, 503, result.json)
                    if stage == "prepare":
                        for effect in (start, stop, reload, task_reload):
                            effect.assert_not_called()
                        missing = app.test_client().get(self.prefix + "install-action-requests/" + self.request_id, headers=self.headers(app))
                        self.assertEqual(missing.status_code, 404)
                    else:
                        receipt = self.original(app)
                        self.assertEqual(receipt["code"], "interrupted")
                        self.assert_frozen(app, root, action, receipt)

    def test_existing_retry_relationship_is_not_reported_as_new_acceptance(self):
        with isolated_app() as (app, root):
            from fls_manager.online_scripts import constants
            from fls_manager.routes.online_scripts import install
            self.seed(root)
            with patch.object(install, "start_install_thread") as start:
                initial = self.post(app, "install_retry", self.body("install_retry", "b" * 32))
                self.assertEqual(initial.status_code, 200, initial.json)
                child_id = initial.json["receipt"]["child_install_id"]
                child = constants.get_online_install_job(child_id)
                child.update(running=False, status="失败")
                constants.persist_online_install(child)
                constants.ONLINE_INSTALL_RUNNING.clear()
                result = self.post(app, "install_retry")
            self.assertEqual(result.status_code, 200, result.json)
            start.assert_called_once()
            receipt = result.json["receipt"]
            self.assertEqual(receipt["status"], "unchanged")
            self.assertEqual(receipt["code"], "retry_already_exists")
            self.assertEqual(receipt["child_install_id"], child_id)
            self.assert_frozen(app, root, "install_retry", receipt)

    def test_child_collision_is_rejected_before_publishing_or_starting(self):
        for collision in (self.request_id, self.install_id):
            with self.subTest(collision=collision), isolated_app() as (app, root):
                from fls_manager.online_scripts import constants
                from fls_manager.routes.online_scripts import install
                self.seed(root)
                before = constants.ONLINE_INSTALL_JOBS_FILE.read_bytes()
                fake_uuid = SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=collision))
                with patch.object(install, "uuid", fake_uuid), patch.object(install, "start_install_thread") as start:
                    result = self.post(app, "install_retry")
                self.assertEqual(result.status_code, 409, result.json)
                self.assertEqual(result.json["receipt"]["status"], "rejected")
                self.assertIsNone(result.json["receipt"]["child_install_id"])
                self.assertEqual(constants.ONLINE_INSTALL_JOBS_FILE.read_bytes(), before)
                start.assert_not_called()

    def test_concurrent_submissions_start_once_and_changed_selection_conflicts(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.online_scripts import install
            self.seed(root)
            with patch.object(install, "start_install_thread") as start, ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(lambda _: self.post(app, "install_retry"), range(3)))
            self.assertTrue(all(result.status_code == 200 for result in results), [result.json for result in results])
            start.assert_called_once()
            result = self.post(app, "install_retry", {**self.body("install_retry"), "force": False})
            self.assertEqual(result.status_code, 409, result.json)

    def test_legacy_ids_and_native_ids_cannot_restart_through_old_submission_protocol(self):
        with isolated_app() as (app, root):
            from fls_manager.online_scripts import constants
            from fls_manager.routes.online_scripts import install
            _, info = self.seed(root, startup=True)
            body = self.body("install", self.install_id)
            with patch.object(install, "start_install_thread", side_effect=AssertionError("legacy start")):
                result = self.post(app, "install", body)
            self.assertEqual(result.json["receipt"]["code"], "legacy_request_exists", result.json)
            with patch.object(install, "start_install_thread", side_effect=AssertionError("legacy restart")):
                for path in (self.prefix + "install/demo", "/online-scripts/install/demo"):
                    result = app.test_client().post(path, json={key: value for key, value in body.items() if key != "record_result"}, headers=self.headers(app)) if path.startswith("/api/") else app.test_client().post(path, data={"request_id": self.install_id}, headers=self.headers(app))
                    self.assertEqual(result.status_code, 409, result.get_data(as_text=True))
            # Explicit startup recovery uses a fresh action ID and the original installation ID.
            with patch.object(install, "start_install_thread") as start:
                result = self.post(app, "install_start_retry")
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["receipt"]["install_id"], self.install_id)
            start.assert_called_once()

    def test_strict_bodies_identity_authentication_and_readonly_missing_results(self):
        with isolated_app() as (app, root):
            client, path = app.test_client(), self.route("install")
            headers, body = self.headers(app), self.body("install")
            for invalid in ({**body, "extra": "no"}, {**body, "force": 1}, {**body, "record_result": False},
                    {**body, "enable_task": True}, {**body, "task_indexes": ["1"]},
                    {**body, "import_task": True, "task_indexes": ["1", "1"]},
                    {**body, "import_task": True, "task_indexes": [True]},
                    {**body, "import_task": True, "task_indexes": ["１"]},
                    {**body, "proxy_id": "x" * 201}):
                self.assertEqual(client.post(path, json=invalid, headers=headers).status_code, 400)
            self.assertEqual(client.post(path + "?force=1", json=body, headers=headers).status_code, 400)
            self.assertEqual(client.post(path, data='{"record_result":true,"record_result":false}', content_type="application/json", headers=headers).status_code, 400)
            self.assertEqual(client.post(path, json={**body, "extra": " " * 16385}, headers=headers).status_code, 413)
            self.assertEqual(client.post(path, data=body, headers=headers).status_code, 400)
            self.assertEqual(client.post(path, json=body, headers={"X-Token": TOKEN}).status_code, 400)
            self.assertEqual(client.post(path, json=body, headers={**headers, "X-FLS-Installation": "f" * 32}).status_code, 409)
            with client.session_transaction() as session:
                session.update(csrf_token="fixture")
            cookie_headers = {"X-CSRF-Token": "fixture", "X-FLS-Installation": headers["X-FLS-Installation"]}
            self.assertEqual(client.post(path, json=body, headers=cookie_headers).status_code, 401)
            with client.session_transaction() as session:
                session.update(token=TOKEN, token_expire_at=4102444800, security_verified=True)
            self.assertEqual(client.post(path, json=body, headers={"X-FLS-Installation": headers["X-FLS-Installation"]}).status_code, 400)
            result_path = self.prefix + "install-action-requests/" + self.request_id
            self.assertEqual(client.get(result_path, headers=headers).status_code, 404)
            self.assertEqual(client.get(result_path + "?repair=1", headers=headers).status_code, 400)
            self.assertEqual(client.get(result_path, headers={**headers, "X-FLS-Installation": "f" * 32}).status_code, 409)
            capabilities = client.get(self.prefix + "install-action-capabilities", headers=headers)
            self.assertEqual(capabilities.status_code, 200)
            self.assertEqual(len(capabilities.json["capabilities"]["actions"]), 7)
            self.assertFalse((root / ".online_install_actions").exists())
            self.assertFalse((root / ".online_install_actions.lock").exists())
