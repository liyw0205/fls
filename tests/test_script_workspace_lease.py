import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

from tests.test_ui_route_components import TOKEN, isolated_app


class ScriptWorkspaceLeaseTests(unittest.TestCase):
    def exclusive(self):
        from fls_manager.script_workspace import script_workspace

        return script_workspace(exclusive=True)

    def assert_exclusive_busy(self):
        from fls_manager.data_access import PanelStorageBusy

        with self.assertRaises(PanelStorageBusy), self.exclusive():
            self.fail("scripts workspace unexpectedly idle")

    def wait_exclusive_available(self):
        from fls_manager.data_access import PanelStorageBusy

        deadline = time.monotonic() + 15
        while True:
            try:
                with self.exclusive():
                    return
            except PanelStorageBusy:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    def wait_tree_released(self, pids):
        from fls_manager.data_access import PanelStorageBusy
        from tests.test_backup_dependency_process import process_exited

        deadline = time.monotonic() + 15
        while True:
            try:
                with self.exclusive():
                    self.assertTrue(all(process_exited(pid) for pid in pids))
                    return
            except PanelStorageBusy:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    def test_exclusive_blocks_mutation_before_receipt_or_side_effects(self):
        with isolated_app() as (app, base):
            root = base / "scripts"
            (root / "demo.py").write_bytes(b"original")
            (root / "folder").mkdir()
            from fls_manager.routes.scripts import native_pull, native_repo_pull, debug
            from fls_manager.routes.online_scripts import install
            from fls_manager.directory_jobs import directory_job

            with directory_job():
                pass

            client = app.test_client()
            headers = {"X-Token": TOKEN}
            requests = [
                ("post", "/pull/new", {"data": {"name": "new.py", "item_type": "file"}}),
                ("post", "/scripts/view?file=demo.py", {"data": {"content": "changed"}}),
                ("post", "/scripts/rename", {"data": {"path": "demo.py", "new_name": "new.py"}}),
                ("post", "/scripts/rename-recovery/" + "f" * 32, {"data": {"action": "resume"}}),
                ("post", "/scripts/delete/folder", {}),
                ("post", "/api/scripts/file", {"json": {"path": "new.py", "kind": "file", "content": "new"}}),
                ("put", "/api/scripts/file", {"json": {"path": "demo.py", "content": "changed"}}),
                ("delete", "/api/scripts/file", {"json": {"path": "demo.py"}}),
                ("post", "/api/scripts/rename", {"json": {"path": "demo.py", "new_name": "new.py"}}),
                ("post", "/api/scripts/rename/" + "f" * 32 + "/recovery", {"json": {"action": "resume"}}),
                ("post", "/pull/fetch", {"data": {"url": "https://example.invalid/test.py"}}),
                ("post", "/pull/import", {"data": {"file": (io.BytesIO(b"new"), "new.py")}}),
                ("post", "/api/scripts/pull", {"json": {"url": "https://example.invalid/test.py", "path": "new.py", "request_id": "a" * 32}}),
                ("post", "/api/scripts/repo-pull", {"json": {"url": "https://example.invalid/repo", "path": "repo", "request_id": "b" * 32}}),
                ("post", "/api/scripts/import", {"data": {"file": (io.BytesIO(b"new"), "new.py"), "path": "new.py", "request_id": "c" * 32}}),
                ("post", "/api/scripts/debug-runs", {"json": {"path": "demo.py", "request_id": "d" * 32}}),
                ("get", "/scripts/debug/demo.py", {}),
                ("post", "/online-scripts/install/example", {}),
                ("post", "/api/online-scripts/install/example", {"json": {"request_id": "e" * 32}}),
                ("post", "/api/online-scripts/install-start-retry/" + "f" * 32, {}),
                ("post", "/api/online-scripts/install-retry/" + "f" * 32, {}),
            ]
            with self.exclusive():
                pass
            before = {str(path.relative_to(base)): path.read_bytes() if path.is_file() else None
                      for path in base.rglob("*")}
            with self.exclusive(), contextlib.ExitStack() as stack:
                guards = [stack.enter_context(patch.object(module, name)) for module, name in (
                    (native_pull, "_ensure_loaded"), (native_repo_pull, "_ensure_loaded"),
                    (debug, "debug_command_info"), (install, "get_online_script"),
                )]
                for method, url, options in requests:
                    with self.subTest(method=method, url=url):
                        response = getattr(client, method)(url, headers=headers, **options)
                        self.assertEqual(response.status_code, 503, response.get_data(as_text=True))
                        self.assertEqual(response.json["code"], "panel_storage_busy")
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                        self.assertEqual(response.headers["Retry-After"], "1")
                for guard in guards:
                    guard.assert_not_called()
            after = {str(path.relative_to(base)): path.read_bytes() if path.is_file() else None
                     for path in base.rglob("*")}
            self.assertEqual(after, before)

    def test_history_original_queries_and_other_directory_jobs_remain_available(self):
        with isolated_app() as (app, _):
            from fls_manager.directory_jobs import directory_job, start_directory_job

            client = app.test_client()
            with self.exclusive(), directory_job():
                for url in ("/api/scripts/tree", "/api/scripts/pull-history", "/api/scripts/repo-pull-history",
                            "/api/scripts/import-history", "/api/scripts/debug-runs",
                            "/api/scripts/rename/" + "f" * 32):
                    with self.subTest(url=url):
                        response = client.get(url, headers={"X-Token": TOKEN})
                        self.assertIn(response.status_code, (200, 404), response.get_data(as_text=True))
                done = threading.Event()
                worker = start_directory_job(done.set, name="non-script-job")
                worker.join(10)
                self.assertTrue(done.is_set())
                self.assertFalse(worker.is_alive())

    def test_shared_scope_allows_other_readers_and_releases_on_error(self):
        with isolated_app():
            from fls_manager.script_workspace import script_workspace

            with script_workspace(), script_workspace():
                self.assert_exclusive_busy()
            with self.exclusive():
                pass
            with self.assertRaisesRegex(RuntimeError, "test"), script_workspace():
                raise RuntimeError("test")
            with self.exclusive():
                pass

    def test_worker_acquires_before_start_and_holds_until_owner_cleanup(self):
        with isolated_app():
            from fls_manager.directory_jobs import start_directory_job

            entered, release, cleaning, cleaned = (threading.Event() for _ in range(4))

            def target():
                entered.set()
                release.wait(10)

            def close():
                cleaning.set()
                cleaned.wait(10)

            worker = None
            try:
                with patch("fls_manager.directory_jobs.threading.Thread.start", side_effect=lambda: self.assert_exclusive_busy()):
                    reserved = start_directory_job(lambda: None, name="unused", scripts=True)
                # A successful fake start never runs finally; run that reserved thread now.
                reserved.start()
                reserved.join(10)
                worker = start_directory_job(target, name="workspace-test", scripts=True, owner=Mock(close=close))
                self.assertTrue(entered.wait(10))
                self.assert_exclusive_busy()
                release.set()
                self.assertTrue(cleaning.wait(10))
                self.assert_exclusive_busy()
            finally:
                release.set()
                cleaned.set()
                if worker is not None:
                    worker.join(10)
                    self.assertFalse(worker.is_alive())
            with self.exclusive():
                pass

    def test_failed_worker_start_releases_all_admission_leases(self):
        with isolated_app():
            from fls_manager.directory_jobs import start_directory_job

            with patch("fls_manager.directory_jobs.threading.Thread.start", side_effect=RuntimeError("start failed")):
                with self.assertRaisesRegex(RuntimeError, "start failed"):
                    start_directory_job(lambda: None, name="unused", scripts=True)
            with self.exclusive():
                pass

    def test_busy_workspace_does_not_leak_restore_admission(self):
        with isolated_app() as (_, base):
            from fls_manager.backup_lease import release_process_lease, try_process_lease
            from fls_manager.data_access import PanelStorageBusy
            from fls_manager.directory_jobs import directory_job

            with self.exclusive():
                with self.assertRaises(PanelStorageBusy), directory_job(scripts=True):
                    self.fail("exclusive workspace allowed a writer")
                lease = try_process_lease(base / ".backup_native_restore.lock")
                try:
                    self.assertIsNotNone(lease)
                finally:
                    release_process_lease(lease)

    def test_task_start_failure_releases_workspace_even_if_owner_close_fails(self):
        with isolated_app():
            from fls_manager import task_execution_coordination as execution

            owner = Mock(close=Mock(side_effect=RuntimeError("owner close failed")))
            with patch.object(execution.IDENTITIES, "claim", return_value=owner), \
                    patch.object(execution, "_write", side_effect=OSError("receipt unavailable")):
                with self.assertRaisesRegex(RuntimeError, "owner close failed"):
                    execution.TaskExecution("test-task", "b" * 32)
            self.wait_exclusive_available()

    def test_task_admission_rejects_before_read_or_history(self):
        with isolated_app():
            from fls_manager.data_access import PanelStorageBusy
            from fls_manager import task_runner

            with self.exclusive(), patch.object(task_runner, "get_task") as get_task:
                with self.assertRaises(PanelStorageBusy):
                    task_runner.run_task_now("not-started")
                get_task.assert_not_called()

    def test_native_workers_hold_workspace_after_request_returns_until_cleanup(self):
        from tests.test_script_job_workers import ScriptJobWorkerTests

        helper = ScriptJobWorkerTests()
        for kind in ("pull", "repo-pull", "import"):
            with self.subTest(kind=kind), isolated_app() as (_, base):
                helper.setup_repo(base, kind)
                with helper.worker(base, kind, "a") as (_, rpc):
                    status, body = rpc("submit", data={
                        "request_id": "a" * 32, "path": "repo" if kind == "repo-pull" else "test.py",
                    })
                    self.assertEqual(status, 202, body)
                    helper.wait_started(base, "a")
                    self.assert_exclusive_busy()
                    (base / "a.release").touch()
                    helper.wait_status(rpc, kind, body["job"]["id"], {"complete"})
                    self.wait_exclusive_available()

    def test_orphan_history_cleanup_defers_script_changes_during_exclusive_maintenance(self):
        from tests.test_script_job_workers import ScriptJobWorkerTests

        helper = ScriptJobWorkerTests()
        for kind in ("pull", "repo-pull", "import"):
            with self.subTest(kind=kind), isolated_app() as (app, base):
                helper.setup_repo(base, kind)
                with helper.worker(base, kind, "a") as (owner, rpc):
                    status, body = rpc("submit", data={
                        "request_id": "a" * 32, "path": "repo" if kind == "repo-pull" else "test.py",
                    })
                    self.assertEqual(status, 202, body)
                    helper.wait_started(base, "a")
                    job_id = body["job"]["id"]
                    owner.kill()
                    owner.wait(timeout=10)
                    self.wait_exclusive_available()
                    artifacts = helper.artifacts(base / "scripts", job_id)
                    self.assertTrue(artifacts)
                    with self.exclusive():
                        response = app.test_client().get("/api/scripts/" + kind + "-history", headers={"X-Token": TOKEN})
                        self.assertEqual(response.status_code, 200, response.json)
                        self.assertEqual(response.json["items"][0]["status"], "unknown")
                        self.assertEqual(helper.artifacts(base / "scripts", job_id), artifacts)
                    response = app.test_client().get("/api/scripts/" + kind + "-history", headers={"X-Token": TOKEN})
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertEqual(helper.artifacts(base / "scripts", job_id), [])

    def test_independent_supervisor_holds_workspace_after_callers_scope_closes(self):
        with isolated_app() as (_, base):
            from fls_manager.directory_jobs import directory_job
            from fls_manager.directory_process import DirectoryProcess
            from fls_manager.script_workspace import script_workspace_lease_path

            command = [sys.executable, "-c", "import time;time.sleep(60)"]
            process = None
            try:
                with directory_job(scripts=True):
                    process = DirectoryProcess(
                        command, workspace=base / "scripts", cwd=base / "scripts", env=os.environ.copy(),
                        lease_path=base / ".backup_native_restore.lock",
                        admission_lease_paths=[script_workspace_lease_path()], stderr=subprocess.DEVNULL,
                    )
                    process.start()
                self.assert_exclusive_busy()
                process.stop()
                self.wait_exclusive_available()
            finally:
                if process is not None:
                    process.stop()

    def test_task_worker_death_keeps_workspace_busy_until_command_tree_exits(self):
        from tests.test_task_execution_workers import TaskExecutionWorkerTests

        helper = TaskExecutionWorkerTests()
        with isolated_app() as (_, base):
            helper.seed(base, child=True)
            with helper.worker(base) as (owner, rpc):
                status, body = rpc("post", "/api/task/action/run/a", {"request_id": "d" * 32})
                self.assertEqual(status, 200, body)
                helper.wait_for(lambda: (base / "started").exists())
                child_pid = int((base / "child-pid").read_text(encoding="utf-8"))
                self.assert_exclusive_busy()
                owner.kill()
                owner.wait(timeout=10)
                self.wait_tree_released([child_pid])

    def test_debug_worker_death_keeps_workspace_busy_until_child_cleanup(self):
        from tests.test_script_debug_workers import ScriptDebugWorkerTests

        helper = ScriptDebugWorkerTests()
        with isolated_app() as (_, base):
            helper.script(base, child=True)
            with helper.worker(base) as (owner, rpc):
                status, body = rpc("post", "/api/scripts/debug-runs", {"path": "demo.py", "request_id": "f" * 32})
                self.assertEqual(status, 202, body)
                helper.wait_for(lambda: (base / "started").exists())
                child_pid = int((base / "child-pid").read_text(encoding="utf-8"))
                self.assert_exclusive_busy()
                owner.kill()
                owner.wait(timeout=10)
                self.wait_tree_released([child_pid])

    def test_online_download_and_independent_install_commands_hold_workspace(self):
        from tests.test_online_install_workers import OnlineInstallWorkerTests

        helper = OnlineInstallWorkerTests()
        for mode in ("download", "command"):
            with self.subTest(mode=mode), isolated_app() as (_, base):
                helper.prepare(command=mode == "command")
                with helper.worker(base, "a", mode) as (owner, rpc):
                    status, body = helper.submit(rpc, "a" * 32)
                    self.assertEqual(status, 200, body)
                    helper.wait_started(base, "a")
                    self.assert_exclusive_busy()
                    if mode == "download":
                        (base / "a.release").touch()
                        helper.state(rpc, "a" * 32, {"已完成"})
                        self.wait_exclusive_available()
                    else:
                        pids = json.loads((base / "a.children.json").read_text(encoding="utf-8"))
                        owner.kill()
                        owner.wait(timeout=10)
                        self.wait_tree_released(pids)

    def test_task_execution_holds_workspace_through_delay_and_last_reference(self):
        with isolated_app():
            from fls_manager.task_execution_coordination import TaskExecution

            execution = TaskExecution("test-task", "e" * 32)
            try:
                execution.phase("delaying")
                execution.retain()
                execution.release()
                self.assert_exclusive_busy()
            finally:
                execution.release()
            self.wait_exclusive_available()

    def test_linked_lock_cannot_admit_writer(self):
        with isolated_app() as (_, base):
            from fls_manager import script_workspace as workspace
            from fls_manager.data_access import PanelStorageBusy

            path = workspace.script_workspace_lease_path()
            try:
                path.symlink_to(base / "other-lock")
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are unavailable on this host")
            with self.assertRaises(PanelStorageBusy), workspace.script_workspace():
                self.fail("linked workspace gate accepted")
            self.assertFalse((base / "other-lock").exists())

    def test_changed_lock_identity_cannot_admit_writer_or_leak_lease(self):
        with isolated_app():
            from fls_manager import script_workspace as workspace
            from fls_manager.data_access import PanelStorageBusy

            with patch.object(workspace.os, "fstat", side_effect=lambda fd: Mock(
                st_dev=-1, st_ino=-1, st_nlink=1, st_mode=0o100600,
            )):
                with self.assertRaises(PanelStorageBusy), workspace.script_workspace():
                    self.fail("changed workspace gate accepted")
            self.wait_exclusive_available()


if __name__ == "__main__":
    unittest.main()
