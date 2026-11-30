import contextlib
import csv
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from html import escape
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlsplit
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "route-component-token"


@contextlib.contextmanager
def isolated_app():
    keys = ("FLS_BASE_DIR", "FLS_TOKEN", "FLS_SECRET_KEY", "PYTHONDONTWRITEBYTECODE")
    old_env = {key: os.environ.get(key) for key in keys}

    with tempfile.TemporaryDirectory(prefix="fls-route-component-") as temp_dir:
        os.environ["FLS_BASE_DIR"] = temp_dir
        os.environ["FLS_TOKEN"] = TOKEN
        os.environ["FLS_SECRET_KEY"] = "route-component-secret"
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

        purge_fls_modules()

        try:
            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))

            from fls_manager.app import create_app

            yield create_app(), Path(temp_dir).resolve()
        finally:
            for worker in threading.enumerate():
                if worker.name.startswith(("fls-script-pull-", "fls-repo-pull-", "fls-script-import-", "fls-repo-progress-", "fls-online-install-", "fls-online-scripts-refresh", "fls-script-debug-", "fls-script-directory-delete-", "fls-frontend-open", "fls-environment-result-")):
                    worker.join(10)
                    if worker.is_alive():
                        raise AssertionError(f"script worker did not finish: {worker.name}")
            shutdown_scheduler()
            coordination = sys.modules.get("fls_manager.script_debug_coordination")
            if coordination:
                for owner in list(coordination.DEBUG_IDENTITIES.owners.values()):
                    owner.close()
            coordination = sys.modules.get("fls_manager.online_scripts.install_coordination")
            if coordination:
                for owner in list(coordination.ONLINE_INSTALL_LOCK.owners.values()):
                    owner.close()
            coordination = sys.modules.get("fls_manager.online_scripts.task_import_coordination")
            if coordination:
                for owner in list(coordination.TASK_IMPORT_IDENTITIES.owners.values()):
                    owner.close()
            coordination = sys.modules.get("fls_manager.online_scripts.source_coordination")
            if coordination:
                for owner in list(coordination.TASK_LINK_IDENTITIES.owners.values()):
                    owner.close()
            coordination = sys.modules.get("fls_manager.online_scripts.refresh_coordination")
            if coordination:
                for owner in list(coordination.REFRESH_IDENTITIES.owners.values()):
                    owner.close()
            purge_fls_modules()

            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def purge_fls_modules():
    for name in list(sys.modules):
        if name == "fls_manager" or name.startswith("fls_manager."):
            sys.modules.pop(name, None)


def shutdown_scheduler():
    state = sys.modules.get("fls_manager.state")
    scheduler = getattr(state, "scheduler", None) if state else None

    if scheduler is not None:
        with contextlib.suppress(Exception):
            scheduler.shutdown(wait=False)


@contextlib.contextmanager
def ready_debug_process(ignore_sigterm=False):
    with tempfile.TemporaryDirectory(prefix="fls-debug-process-") as temp_dir:
        ready = Path(temp_dir) / "ready"
        handler = "SIG_IGN" if ignore_sigterm else "SIG_DFL"
        code = (
            "import pathlib, signal, sys, time\n"
            f"signal.signal(signal.SIGTERM, signal.{handler})\n"
            "pathlib.Path(sys.argv[1]).touch()\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(ready)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt",
        )
        try:
            deadline = time.monotonic() + 3
            while not ready.exists():
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise AssertionError("Debug child did not become ready within 3 seconds")
                time.sleep(0.01)
            if proc.poll() is not None:
                raise AssertionError("Debug child exited before the stop request")
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=3)


class UiRouteComponentTests(unittest.TestCase):
    def test_debug_stop_failure_keeps_process_and_returns_409(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING

            for running in (True, False):
                with self.subTest(running=running):
                    proc = SimpleNamespace(pid=4321, poll=Mock(return_value=None))
                    SCRIPT_DEBUG_RUNNING["d1"] = {
                        "running": running, "process": proc, "returncode": None, "error": "",
                    }
                    with patch("fls_manager.routes.scripts.debug.terminate_debug_process", return_value=False):
                        response = app.test_client().post("/scripts/debug-stop/d1", headers={"X-Token": TOKEN})

                    self.assertEqual(response.status_code, 409)
                    self.assertNotIn("Location", response.headers)
                    self.assertTrue(SCRIPT_DEBUG_RUNNING["d1"]["running"])
                    self.assertIs(SCRIPT_DEBUG_RUNNING["d1"]["process"], proc)
                    self.assertIsNone(SCRIPT_DEBUG_RUNNING["d1"]["returncode"])
                    self.assertIn("停止失败", response.get_data(as_text=True))

    def test_debug_stop_success_preserves_redirect_and_clears_process(self):
        with isolated_app() as (app, base_dir):
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING

            proc = SimpleNamespace(pid=4321, poll=Mock(side_effect=[None, -15]))
            log_file = base_dir / "log" / "script-debug-d1.log"
            SCRIPT_DEBUG_RUNNING["d1"] = {
                "running": True, "process": proc, "returncode": None, "error": "",
                "log_file": str(log_file),
            }
            with patch("fls_manager.routes.scripts.debug.terminate_debug_process", return_value=True):
                response = app.test_client().post("/scripts/debug-stop/d1?back=/pull", headers={"X-Token": TOKEN})

            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], "/pull")
            self.assertFalse(SCRIPT_DEBUG_RUNNING["d1"]["running"])
            self.assertIsNone(SCRIPT_DEBUG_RUNNING["d1"]["process"])
            self.assertEqual(SCRIPT_DEBUG_RUNNING["d1"]["returncode"], -15)
            self.assertEqual(SCRIPT_DEBUG_RUNNING["d1"]["error"], "用户手动停止")
            self.assertEqual(log_file.read_text(encoding="utf-8").count("用户手动停止调试"), 1)

            repeated = app.test_client().post("/scripts/debug-stop/d1", headers={"X-Token": TOKEN})
            self.assertEqual(repeated.status_code, 302)
            self.assertEqual(log_file.read_text(encoding="utf-8").count("用户手动停止调试"), 1)

    def test_debug_stop_missing_record_returns_404_without_stopping(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING

            with patch("fls_manager.routes.scripts.debug.terminate_debug_process") as terminate:
                client = app.test_client()
                response = client.post("/scripts/debug-stop/missing", headers={"X-Token": TOKEN})

            self.assertEqual(response.status_code, 404)
            self.assertIn("调试记录不存在", response.get_data(as_text=True))
            self.assertNotIn("Location", response.headers)
            self.assertEqual(SCRIPT_DEBUG_RUNNING, {})
            terminate.assert_not_called()
            self.assertEqual(client.get("/logs?back=%2Fpull", headers={"X-Token": TOKEN}).status_code, 200)

    def test_debug_stop_completed_record_preserves_result_and_log(self):
        with isolated_app() as (app, base_dir):
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING

            log_file = base_dir / "log" / "script-debug-d1.log"
            log_file.write_text("original result\n", encoding="utf-8")
            for return_code, error in ((0, ""), (7, "original error")):
                with self.subTest(returncode=return_code):
                    info = {
                        "running": False, "process": None, "returncode": return_code,
                        "error": error, "log_file": str(log_file),
                    }
                    SCRIPT_DEBUG_RUNNING["d1"] = info.copy()
                    with patch("fls_manager.routes.scripts.debug.terminate_debug_process") as terminate:
                        response = app.test_client().post("/scripts/debug-stop/d1?back=/pull?p=nested", headers={"X-Token": TOKEN})

                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.headers["Location"], "/pull?p=nested")
                    self.assertEqual(SCRIPT_DEBUG_RUNNING["d1"], info)
                    self.assertEqual(log_file.read_text(encoding="utf-8"), "original result\n")
                    terminate.assert_not_called()

    def test_debug_stop_exited_process_updates_stale_record_without_manual_stop(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING

            for running in (True, False):
                with self.subTest(running=running):
                    proc = SimpleNamespace(poll=Mock(return_value=7))
                    SCRIPT_DEBUG_RUNNING["d1"] = {
                        "running": running, "process": proc, "returncode": None, "error": "original error",
                    }
                    with patch("fls_manager.routes.scripts.debug.terminate_debug_process") as terminate:
                        response = app.test_client().post("/scripts/debug-stop/d1", headers={"X-Token": TOKEN})

                    self.assertEqual(response.status_code, 302)
                    self.assertFalse(SCRIPT_DEBUG_RUNNING["d1"]["running"])
                    self.assertIsNone(SCRIPT_DEBUG_RUNNING["d1"]["process"])
                    self.assertEqual(SCRIPT_DEBUG_RUNNING["d1"]["returncode"], 7)
                    self.assertEqual(SCRIPT_DEBUG_RUNNING["d1"]["error"], "original error")
                    terminate.assert_not_called()

    def test_debug_stop_missing_process_cannot_confirm_exit(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING

            SCRIPT_DEBUG_RUNNING["d1"] = {"running": True, "process": None, "returncode": None}
            with patch("fls_manager.routes.scripts.debug.terminate_debug_process") as terminate:
                response = app.test_client().post("/scripts/debug-stop/d1", headers={"X-Token": TOKEN})

            self.assertEqual(response.status_code, 409)
            self.assertTrue(SCRIPT_DEBUG_RUNNING["d1"]["running"])
            self.assertIsNone(SCRIPT_DEBUG_RUNNING["d1"]["returncode"])
            terminate.assert_not_called()

    def test_debug_stop_poll_error_keeps_process_and_returns_409(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING

            proc = SimpleNamespace(poll=Mock(side_effect=OSError("poll failed")))
            SCRIPT_DEBUG_RUNNING["d1"] = {"running": True, "process": proc, "returncode": None}
            response = app.test_client().post("/scripts/debug-stop/d1", headers={"X-Token": TOKEN})

            self.assertEqual(response.status_code, 409)
            self.assertTrue(SCRIPT_DEBUG_RUNNING["d1"]["running"])
            self.assertIs(SCRIPT_DEBUG_RUNNING["d1"]["process"], proc)

    def test_debug_stop_rechecks_exit_after_termination(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING

            for confirmed, final_code, expected_http in ((True, None, 409), (False, 7, 302)):
                with self.subTest(confirmed=confirmed):
                    proc = SimpleNamespace(poll=Mock(side_effect=[None, final_code]))
                    SCRIPT_DEBUG_RUNNING["d1"] = {
                        "running": True, "process": proc, "returncode": None, "error": "",
                    }
                    with patch("fls_manager.routes.scripts.debug.terminate_debug_process", return_value=confirmed):
                        response = app.test_client().post("/scripts/debug-stop/d1", headers={"X-Token": TOKEN})

                    self.assertEqual(response.status_code, expected_http)
                    self.assertEqual(SCRIPT_DEBUG_RUNNING["d1"]["running"], final_code is None)
                    self.assertEqual(SCRIPT_DEBUG_RUNNING["d1"]["returncode"], final_code)
                    self.assertNotEqual(SCRIPT_DEBUG_RUNNING["d1"]["error"], "用户手动停止")

    def test_debug_stop_failure_page_encodes_link_and_preserves_back_url(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING

            debug_id = 'd<bad & "x">'
            encoded_id = quote(debug_id, safe="")
            back_url = '/pull?p=nested&name=<bad & "x">'
            log_url = f"/scripts/debug-log/{encoded_id}?back={quote(back_url, safe='')}"
            SCRIPT_DEBUG_RUNNING[debug_id] = {
                "running": True, "process": SimpleNamespace(poll=Mock(return_value=None)),
                "returncode": None, "error": "",
            }
            client = app.test_client()
            with patch("fls_manager.routes.scripts.debug.terminate_debug_process", return_value=False):
                response = client.post(f"/scripts/debug-stop/{encoded_id}?back={quote(back_url, safe='')}", headers={"X-Token": TOKEN})

            html = response.get_data(as_text=True)
            self.assertEqual(response.status_code, 409)
            self.assertIn('<h1 class="page-title">停止失败</h1>', html)
            self.assertIn("无法确认调试进程已退出", html)
            self.assertIn(f'href="{escape(log_url, quote=True)}"', html)
            self.assertNotIn(debug_id, html)
            self.assertNotIn(back_url, html)
            self.assertIn('name="viewport"', html)
            self.assertIn('id="main-content"', html)
            for css in ("fls.css", "fls_responsive.css", "fls_theme.css", "fls_density.css"):
                self.assertEqual(client.get(f"/static/{css}", headers={"X-Token": TOKEN}).status_code, 200)

            log_response = client.get(log_url, headers={"X-Token": TOKEN})
            self.assertEqual(log_response.status_code, 200)
            self.assertIn("停止调试运行", log_response.get_data(as_text=True))
            self.assertIn(f'href="{escape(back_url, quote=True)}"', log_response.get_data(as_text=True))

    def test_debug_stop_live_process_and_watcher_exit_without_fixed_delay(self):
        with isolated_app() as (app, base_dir):
            from fls_manager.routes.scripts import debug

            log_file = base_dir / "log" / "script-debug-live.log"
            watcher = None
            with open(log_file, "ab", buffering=0) as log_fp:
                try:
                    with ready_debug_process() as proc:
                        debug.SCRIPT_DEBUG_RUNNING["live"] = {
                            "running": True, "process": proc, "returncode": None,
                            "error": "", "log_file": str(log_file),
                        }
                        watcher = threading.Thread(target=debug.script_debug_watch, args=("live", proc, log_fp), daemon=True)
                        watcher.start()
                        client = app.test_client()
                        started = time.monotonic()
                        response = client.post("/scripts/debug-stop/live", headers={"X-Token": TOKEN})
                        elapsed = time.monotonic() - started

                        self.assertEqual(response.status_code, 302)
                        self.assertLess(elapsed, 0.9, f"Stop took {elapsed:.3f}s")
                        self.assertIsNotNone(proc.poll())
                        result = client.get("/api/scripts/debug-log/live", headers={"X-Token": TOKEN}).get_json()
                        self.assertFalse(result["running"])
                        self.assertEqual(result["returncode"], proc.returncode)
                        self.assertEqual(result["error"], "用户手动停止")
                        self.assertIsNone(debug.SCRIPT_DEBUG_RUNNING["live"]["process"])
                finally:
                    if watcher is not None:
                        watcher.join(timeout=3)
                        self.assertFalse(watcher.is_alive())
            log_text = log_file.read_text(encoding="utf-8")
            self.assertIn("调试运行结束", log_text)
            self.assertEqual(log_text.count("用户手动停止调试"), 1)

    @unittest.skipIf(os.name == "nt", "SIGTERM-ignore escalation requires POSIX")
    def test_debug_stop_live_sigterm_ignoring_process_escalates_with_bounded_delay(self):
        with isolated_app() as (app, _base_dir), ready_debug_process(ignore_sigterm=True) as proc:
            from fls_manager.routes.scripts import debug

            debug.SCRIPT_DEBUG_RUNNING["live"] = {"running": True, "process": proc, "returncode": None, "error": ""}
            started = time.monotonic()
            response = app.test_client().post("/scripts/debug-stop/live", headers={"X-Token": TOKEN})
            elapsed = time.monotonic() - started

            self.assertEqual(response.status_code, 302)
            self.assertGreaterEqual(elapsed, 0.9)
            self.assertLess(elapsed, 2.5, f"Stop took {elapsed:.3f}s")
            self.assertEqual(proc.poll(), -signal.SIGKILL)
            self.assertEqual(debug.SCRIPT_DEBUG_RUNNING["live"]["returncode"], -signal.SIGKILL)
            self.assertFalse(debug.SCRIPT_DEBUG_RUNNING["live"]["running"])
            self.assertIsNone(debug.SCRIPT_DEBUG_RUNNING["live"]["process"])

    @unittest.skipIf(os.name == "nt", "Process-group permission failure requires POSIX")
    def test_debug_stop_live_process_failure_is_retryable_and_stays_running(self):
        with isolated_app() as (app, base_dir), ready_debug_process() as proc:
            from fls_manager.routes.scripts import debug

            log_file = base_dir / "log" / "script-debug-live.log"
            log_file.write_text("running\n", encoding="utf-8")
            debug.SCRIPT_DEBUG_RUNNING["live"] = {
                "running": True, "process": proc, "returncode": None,
                "error": "", "log_file": str(log_file),
            }
            client = app.test_client()
            started = time.monotonic()
            with patch.object(debug.os, "killpg", side_effect=PermissionError("denied")), \
                    patch.object(proc, "terminate", side_effect=PermissionError("denied")), \
                    patch.object(proc, "kill", side_effect=PermissionError("denied")):
                response = client.post("/scripts/debug-stop/live", headers={"X-Token": TOKEN})
            elapsed = time.monotonic() - started

            self.assertEqual(response.status_code, 409)
            self.assertLess(elapsed, 2.5, f"Failed stop took {elapsed:.3f}s")
            self.assertIsNone(proc.poll())
            self.assertIs(debug.SCRIPT_DEBUG_RUNNING["live"]["process"], proc)
            result = client.get("/api/scripts/debug-log/live", headers={"X-Token": TOKEN}).get_json()
            self.assertTrue(result["running"])
            self.assertIsNone(result["returncode"])
            self.assertIn("停止失败", result["error"])
            self.assertEqual(log_file.read_text(encoding="utf-8"), "running\n")
            log_response = client.get("/scripts/debug-log/live", headers={"X-Token": TOKEN})
            self.assertEqual(log_response.status_code, 200)
            self.assertIn("停止调试运行", log_response.get_data(as_text=True))

            retried = client.post("/scripts/debug-stop/live", headers={"X-Token": TOKEN})
            self.assertEqual(retried.status_code, 302)
            self.assertIsNotNone(proc.poll())
            self.assertFalse(debug.SCRIPT_DEBUG_RUNNING["live"]["running"])
            self.assertEqual(debug.SCRIPT_DEBUG_RUNNING["live"]["returncode"], proc.returncode)
            self.assertEqual(debug.SCRIPT_DEBUG_RUNNING["live"]["error"], "用户手动停止")
            self.assertEqual(log_file.read_text(encoding="utf-8").count("用户手动停止调试"), 1)

    def test_debug_termination_missing_or_completed_process(self):
        with isolated_app():
            from fls_manager.routes.scripts import debug

            self.assertFalse(debug.terminate_debug_process(None))
            proc = SimpleNamespace(poll=Mock(return_value=7), wait=Mock(), terminate=Mock(), kill=Mock())
            self.assertTrue(debug.terminate_debug_process(proc))
            proc.wait.assert_not_called()
            proc.terminate.assert_not_called()
            proc.kill.assert_not_called()

    def test_debug_termination_waits_without_sleep_for_graceful_exit(self):
        with isolated_app():
            from fls_manager.routes.scripts import debug

            proc = SimpleNamespace(
                pid=4321, poll=Mock(side_effect=[None, 0]), wait=Mock(return_value=0),
                terminate=Mock(), kill=Mock(),
            )
            with patch.object(debug, "os", SimpleNamespace(name="nt")), \
                    patch.object(debug.time, "sleep") as sleep:
                self.assertTrue(debug.terminate_debug_process(proc))

            proc.terminate.assert_called_once_with()
            proc.wait.assert_called_once_with(timeout=1)
            proc.kill.assert_not_called()
            sleep.assert_not_called()

    def test_debug_termination_escalates_and_waits_for_posix_group_exit(self):
        with isolated_app():
            from fls_manager.routes.scripts import debug

            proc = SimpleNamespace(
                pid=4321, poll=Mock(side_effect=[None, -9]),
                wait=Mock(side_effect=[debug.subprocess.TimeoutExpired("debug", 1), -9]),
            )
            fake_os = SimpleNamespace(name="posix", getpgid=Mock(return_value=4321), killpg=Mock())
            fake_signal = SimpleNamespace(SIGTERM=15, SIGKILL=9)
            with patch.object(debug, "os", fake_os), patch.object(debug, "signal", fake_signal):
                self.assertTrue(debug.terminate_debug_process(proc))

            self.assertEqual(fake_os.killpg.call_args_list, [
                unittest.mock.call(4321, fake_signal.SIGTERM),
                unittest.mock.call(4321, fake_signal.SIGKILL),
            ])
            self.assertEqual(proc.wait.call_count, 2)

    def test_debug_termination_returns_false_when_process_survives(self):
        with isolated_app():
            from fls_manager.routes.scripts import debug

            proc = SimpleNamespace(
                pid=4321, poll=Mock(return_value=None),
                wait=Mock(side_effect=debug.subprocess.TimeoutExpired("debug", 1)),
                terminate=Mock(side_effect=PermissionError("denied")),
                kill=Mock(side_effect=PermissionError("denied")),
            )
            with patch.object(debug, "os", SimpleNamespace(name="nt")):
                self.assertFalse(debug.terminate_debug_process(proc))

            proc.terminate.assert_called_once_with()
            proc.kill.assert_called_once_with()
            self.assertEqual(proc.wait.call_count, 2)

    def test_debug_termination_falls_back_when_posix_group_signal_fails(self):
        with isolated_app():
            from fls_manager.routes.scripts import debug

            proc = SimpleNamespace(
                pid=4321, poll=Mock(side_effect=[None, 0]), wait=Mock(return_value=0),
                terminate=Mock(), kill=Mock(),
            )
            fake_os = SimpleNamespace(name="posix", getpgid=Mock(side_effect=OSError("no group")))
            with patch.object(debug, "os", fake_os):
                self.assertTrue(debug.terminate_debug_process(proc))

            proc.terminate.assert_called_once_with()
            proc.wait.assert_called_once_with(timeout=1)
            proc.kill.assert_not_called()

    def test_debug_termination_wait_error_does_not_claim_success(self):
        with isolated_app():
            from fls_manager.routes.scripts import debug

            proc = SimpleNamespace(
                poll=Mock(return_value=None), wait=Mock(side_effect=OSError("wait failed")),
                terminate=Mock(), kill=Mock(),
            )
            with patch.object(debug, "os", SimpleNamespace(name="nt")):
                self.assertFalse(debug.terminate_debug_process(proc))

    def test_static_js_formats_structured_bulk_action_messages(self):
        js = (ROOT / "fls_manager" / "static" / "fls.js").read_text(
            encoding="utf-8"
        )

        self.assertIn("function flsBulkActionMessage", js)
        self.assertIn("submitted_count", js)
        self.assertIn("stopped_count", js)
        self.assertIn("skipped_count", js)
        self.assertIn("deleted_count", js)
        self.assertIn("failures", js)
        self.assertIn("删除失败", js)

    def test_scripts_new_get_does_not_render_empty_result_message(self):
        with isolated_app() as (app, _base_dir):
            response = app.test_client().get(
                "/pull/new",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertNotIn('style="color:#6b7280;"', html)
            self.assertNotIn("暂无操作", html)

    def test_scripts_page_renders_command_example_code_card(self):
        with isolated_app() as (app, _base_dir):
            response = app.test_client().get(
                "/pull",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<h1 class="page-title">脚本</h1>', html)
            self.assertIn('<h2 class="section-title">脚本文件</h2>', html)
            self.assertIn('<div class="card-title">任务命令示例</div>', html)
            self.assertIn('<div class="code">', html)
            self.assertIn("task 1.py<br>", html)
            self.assertIn("task folder/main.py<br>", html)
            self.assertIn("task /root/fls/scripts/demo.sh arg1 arg2", html)

    def test_script_tree_keeps_primary_actions_and_compact_secondary_menu(self):
        with isolated_app() as (app, base_dir):
            (base_dir / "scripts" / "nested").mkdir()
            (base_dir / "scripts" / "nested" / "demo.py").write_text("print('ok')\n", encoding="utf-8")
            response = app.test_client().get("/pull", headers={"X-Token": TOKEN})
            html = response.get_data(as_text=True)
            nested_response = app.test_client().get(
                "/pull?p=nested",
                headers={"X-Token": TOKEN},
            )
            nested_html = nested_response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertEqual(nested_response.status_code, 200)
            self.assertIn('class="script-tree-row script-tree-directory"', html)
            self.assertIn('class="detail-disclosure script-tree-more"', html)
            self.assertIn("重命名目录", html)
            self.assertIn('class="script-tree-row script-tree-file"', nested_html)
            self.assertIn('class="detail-disclosure script-tree-more"', nested_html)
            self.assertIn("更多操作", nested_html)
            self.assertIn("调试脚本", nested_html)
            self.assertIn("删除脚本", nested_html)

    def test_scripts_new_failure_renders_error_message_and_preserves_form(self):
        with isolated_app() as (app, base_dir):
            with patch(
                "fls_manager.routes.scripts.files.publish_script_file",
                side_effect=RuntimeError('<bad & "x">'),
            ):
                response = app.test_client().post(
                    "/pull/new",
                    data={
                        "item_type": "file",
                        "name": "new <file>.py",
                        "content": 'print("<x>")\n',
                    },
                    headers={"X-Token": TOKEN},
                )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 500)
            self.assertIn('style="color:#dc2626;font-weight:800;"', html)
            self.assertIn("新建失败：&lt;bad &amp; &quot;x&quot;&gt;", html)
            self.assertIn('value="new &lt;file&gt;.py"', html)
            self.assertIn("print(&quot;&lt;x&gt;&quot;)", html)
            self.assertNotIn("<bad", html)
            self.assertNotIn("new <file>.py", html)
            self.assertFalse((base_dir / "scripts" / "new <file>.py").exists())

    def test_scripts_view_save_failure_preserves_posted_content(self):
        with isolated_app() as (app, base_dir):
            script_file = base_dir / "scripts" / "demo.py"
            script_file.write_text('print("old")\n', encoding="utf-8")

            client = app.test_client()
            page = client.get("/scripts/view?path=demo.py", headers={"X-Token": TOKEN})
            revision = re.search(r'name="file_revision" value="([^"]+)"', page.get_data(as_text=True)).group(1)
            with patch("fls_manager.script_files.os.replace", side_effect=RuntimeError('<bad & "x">')):
                response = client.post(
                    "/scripts/view?path=demo.py",
                    data={"content": 'print("updated <x>")\n', "file_revision": revision},
                    headers={"X-Token": TOKEN},
                )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 500)
            self.assertIn('style="color:#dc2626;font-weight:800;"', html)
            self.assertIn("保存失败：&lt;bad &amp; &quot;x&quot;&gt;", html)
            self.assertIn("print(&quot;updated &lt;x&gt;&quot;)", html)
            self.assertNotIn("<bad", html)
            self.assertEqual(script_file.read_text(encoding="utf-8"), 'print("old")\n')

    def test_scripts_rename_failure_renders_error_message_and_preserves_name(self):
        with isolated_app() as (app, base_dir):
            script_file = base_dir / "scripts" / "demo.py"
            script_file.write_text('print("old")\n', encoding="utf-8")
            new_name = '<renamed & "x">.py'

            from tests.test_task_save_recovery import TaskFormParser
            client = app.test_client()
            page = client.get("/scripts/rename?path=demo.py", headers={"X-Token": TOKEN})
            fields = TaskFormParser(page.get_data(as_text=True)).forms[0]["fields"]
            with patch("fls_manager.script_rename._move_no_replace", side_effect=RuntimeError('<bad & "x">')):
                response = client.post(
                    "/scripts/rename?path=demo.py",
                    data={**fields, "new_name": new_name, "confirm": "1"},
                    headers={"X-Token": TOKEN},
                )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 503)
            self.assertIn('style="color:#dc2626;font-weight:800;"', html)
            self.assertIn("改名未完成：&lt;bad &amp; &quot;x&quot;&gt;", html)
            self.assertIn('&lt;renamed &amp; &quot;x&quot;&gt;.py', html)
            self.assertNotIn("<bad", html)
            self.assertNotIn(new_name, html)
            self.assertEqual(script_file.read_text(encoding="utf-8"), 'print("old")\n')
            self.assertFalse((base_dir / "scripts" / new_name).exists())

    def test_pull_fetch_renders_error_message_card(self):
        with isolated_app() as (app, _base_dir):
            response = app.test_client().post(
                "/pull/fetch",
                data={"url": ""},
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<div class="card-title">结果</div>', html)
            self.assertIn('style="color:#dc2626;font-weight:800;"', html)
            self.assertIn("URL 不能为空", html)

    def test_pull_fetch_success_renders_success_message_card(self):
        with isolated_app() as (app, _base_dir):
            with patch(
                "fls_manager.routes.scripts.pull.fetch_file_bytes",
                return_value=b"print('ok')\n",
            ):
                response = app.test_client().post(
                    "/pull/fetch",
                    data={
                        "url": "https://example.invalid/demo.py",
                        "filename": "demo.py",
                        "pull_type": "file",
                    },
                    headers={"X-Token": TOKEN},
                )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<div class="card-title">结果</div>', html)
            self.assertIn('style="color:#18a058;font-weight:800;"', html)
            self.assertIn("远程文件导入成功", html)

    def test_pull_fetch_failure_escapes_message_card(self):
        with isolated_app() as (app, _base_dir):
            with patch(
                "fls_manager.routes.scripts.pull.fetch_file_bytes",
                side_effect=RuntimeError('<bad & "x">'),
            ):
                response = app.test_client().post(
                    "/pull/fetch",
                    data={
                        "url": "https://example.invalid/demo.py",
                        "filename": "demo.py",
                        "pull_type": "file",
                    },
                    headers={"X-Token": TOKEN},
                )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('style="color:#dc2626;font-weight:800;"', html)
            self.assertIn("脚本导入失败：&lt;bad &amp; &quot;x&quot;&gt;", html)
            self.assertNotIn("<bad", html)

    def test_pull_import_renders_error_message_card(self):
        with isolated_app() as (app, _base_dir):
            response = app.test_client().post(
                "/pull/import",
                data={},
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<div class="card-title">结果</div>', html)
            self.assertIn('style="color:#dc2626;font-weight:800;"', html)
            self.assertIn("请选择要导入的文件", html)

    def test_pull_import_success_renders_success_message_card(self):
        with isolated_app() as (app, _base_dir):
            response = app.test_client().post(
                "/pull/import",
                data={"file": (io.BytesIO(b"print('ok')\n"), "demo.py")},
                headers={"X-Token": TOKEN},
                content_type="multipart/form-data",
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<div class="card-title">结果</div>', html)
            self.assertIn('style="color:#18a058;font-weight:800;"', html)
            self.assertIn("文件导入成功", html)

    def test_task_config_save_success_renders_message_card(self):
        with isolated_app() as (app, base_dir):
            tasks_file = base_dir / "data" / "tasks.json"
            tasks_file.parent.mkdir(parents=True, exist_ok=True)
            tasks_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "task-config",
                            "name": "配置任务",
                            "command": "task demo.py",
                            "config_path": "conf/app.yml",
                        }
                    ]
                ),
                encoding="utf-8",
            )

            client = app.test_client()
            page = client.get("/task/config/task-config", headers={"X-Token": TOKEN})
            revision = re.search(r'name="config_revision" value="([^"]+)"', page.get_data(as_text=True)).group(1)
            response = client.post(
                "/task/config/task-config",
                data={"content": "key: value\n", "config_revision": revision},
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('style="color:#18a058;font-weight:800;"', html)
            self.assertIn("保存成功", html)
            self.assertEqual(
                (base_dir / "scripts" / "conf" / "app.yml").read_text(
                    encoding="utf-8"
                ),
                "key: value\n",
            )
            self.assertIn(
                'formaction="/run/task-config?back=/tasks"',
                html,
            )
            self.assertIn('formmethod="post"', html)
            self.assertNotIn('href="/run/task-config', html)

    def test_task_config_save_failure_escapes_message_card(self):
        with isolated_app() as (app, base_dir):
            tasks_file = base_dir / "data" / "tasks.json"
            tasks_file.parent.mkdir(parents=True, exist_ok=True)
            tasks_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "task-config",
                            "name": "配置任务",
                            "command": "task demo.py",
                            "config_path": "conf/app.yml",
                        }
                    ]
                ),
                encoding="utf-8",
            )

            client = app.test_client()
            page = client.get("/task/config/task-config", headers={"X-Token": TOKEN})
            revision = re.search(r'name="config_revision" value="([^"]+)"', page.get_data(as_text=True)).group(1)
            with patch("fls_manager.routes.tasks.config_file.os.replace", side_effect=RuntimeError('<bad & "x">')):
                response = client.post(
                    "/task/config/task-config",
                    data={"content": "key: value\n", "config_revision": revision},
                    headers={"X-Token": TOKEN},
                )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 500)
            self.assertIn('style="color:#dc2626;font-weight:800;"', html)
            self.assertIn("保存失败：&lt;bad &amp; &quot;x&quot;&gt;", html)
            self.assertNotIn("<bad", html)

    def test_task_config_missing_task_returns_404_without_write(self):
        with isolated_app() as (app, base_dir):
            tasks_file = base_dir / "data" / "tasks.json"
            tasks_file.parent.mkdir(parents=True, exist_ok=True)
            tasks_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "task-config",
                            "name": "配置任务",
                            "command": "task demo.py",
                            "config_path": "conf/app.yml",
                        }
                    ]
                ),
                encoding="utf-8",
            )

            response = app.test_client().post(
                "/task/config/missing",
                data={"content": "key: value\n"},
                headers={"X-Token": TOKEN},
            )

            self.assertEqual(response.status_code, 404)
            self.assertFalse((base_dir / "scripts" / "conf" / "app.yml").exists())
            self.assertEqual(
                json.loads(tasks_file.read_text(encoding="utf-8"))[0]["id"],
                "task-config",
            )

    def test_task_config_without_config_path_renders_edit_prompt(self):
        with isolated_app() as (app, base_dir):
            tasks_file = base_dir / "data" / "tasks.json"
            tasks_file.parent.mkdir(parents=True, exist_ok=True)
            tasks_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "task-config",
                            "name": "配置任务",
                            "command": "task demo.py",
                            "config_path": "",
                        }
                    ]
                ),
                encoding="utf-8",
            )

            response = app.test_client().get(
                "/task/config/task-config?back=https://example.invalid/out",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<h2 class="section-title">任务配置文件</h2>', html)
            self.assertIn("该任务没有配置 config_path。", html)
            self.assertIn('href="/tasks"', html)
            self.assertIn('href="/task/edit/task-config?back=/tasks"', html)
            self.assertEqual(list((base_dir / "scripts").iterdir()), [])

    def test_task_config_illegal_path_renders_error_without_write(self):
        with isolated_app() as (app, base_dir):
            tasks_file = base_dir / "data" / "tasks.json"
            tasks_file.parent.mkdir(parents=True, exist_ok=True)
            tasks_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "task-config",
                            "name": "配置任务",
                            "command": "task demo.py",
                            "config_path": "../outside.yml",
                        }
                    ]
                ),
                encoding="utf-8",
            )

            response = app.test_client().post(
                "/task/config/task-config?back=/collections",
                data={"content": "key: value\n"},
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 400)
            self.assertIn('<h2 class="section-title">配置文件路径非法</h2>', html)
            self.assertIn("配置文件路径非法", html)
            self.assertIn('href="/collections"', html)
            self.assertIn('href="/task/edit/task-config?back=/collections"', html)
            self.assertFalse((base_dir / "outside.yml").exists())

    def test_task_edit_form_preserves_back_url_and_retry_fields(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "collections.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "c1",
                            "name": "合集一",
                            "remark": "",
                            "created_at": "2026-07-04 00:00:00",
                            "updated_at": "2026-07-04 00:00:00",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            (data_dir / "tasks.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "task-edit",
                            "name": "编辑任务",
                            "command": "task demo.py",
                            "collection_id": "c1",
                            "retry": {
                                "attempts": 2,
                                "interval_seconds": 90,
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )

            response = app.test_client().get(
                "/task/edit/task-edit?back=/collections%23collection-c1",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('name="back" value="/collections#collection-c1"', html)
            self.assertIn('href="/collections#collection-c1"', html)
            self.assertIn('name="retry_attempts" type="number" min="0" max="5" value="2"', html)
            self.assertIn('name="retry_interval_seconds" type="number" min="5" max="3600" value="90"', html)
            self.assertNotIn('name="retry_count"', html)

    def test_task_new_validation_error_renders_message_card_and_preserves_form(self):
        with isolated_app() as (app, _base_dir):
            response = app.test_client().post(
                "/task/new",
                data={
                    "name": 'Bad <task "x">',
                    "command": "",
                    "cron": "",
                    "back": "/tasks?q=bad",
                    "enabled": "1",
                },
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 400)
            self.assertIn('style="color:#dc2626;font-weight:800;"', html)
            self.assertIn("命令不能为空", html)
            self.assertIn(
                'value="Bad &lt;task &quot;x&quot;&gt;"',
                html,
            )
            self.assertIn('name="back" value="/tasks?q=bad"', html)
            self.assertIn('href="/tasks?q=bad"', html)
            self.assertNotIn('Bad <task "x">', html)

    def test_task_new_cron_validation_error_does_not_save_or_reload(self):
        with isolated_app() as (app, base_dir):
            with patch("fls_manager.routes.tasks.pages.save_tasks") as save_tasks:
                with patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload_scheduler:
                    response = app.test_client().post(
                        "/task/new",
                        data={
                            "name": "定时任务",
                            "command": "task demo.py",
                            "cron": "* *",
                            "back": "/tasks?q=cron",
                            "enabled": "1",
                        },
                        headers={"X-Token": TOKEN},
                    )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 400)
            self.assertIn("Cron 不合法：Cron 格式错误", html)
            self.assertIn('name="back" value="/tasks?q=cron"', html)
            self.assertIn('href="/tasks?q=cron"', html)
            save_tasks.assert_not_called()
            reload_scheduler.assert_not_called()
            self.assertFalse((base_dir / "data" / "tasks.json").exists())

    def test_task_new_missing_collection_does_not_save_or_reload(self):
        with isolated_app() as (app, base_dir):
            with patch("fls_manager.routes.tasks.pages.save_tasks") as save_tasks:
                with patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload_scheduler:
                    response = app.test_client().post(
                        "/task/new",
                        data={
                            "name": "合集任务",
                            "command": "task demo.py",
                            "cron": "",
                            "collection_id": "missing-collection",
                            "back": "/collections",
                            "enabled": "1",
                        },
                        headers={"X-Token": TOKEN},
                    )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 400)
            self.assertIn("合集不存在", html)
            self.assertIn('name="back" value="/collections"', html)
            self.assertIn('href="/collections"', html)
            save_tasks.assert_not_called()
            reload_scheduler.assert_not_called()
            self.assertFalse((base_dir / "data" / "tasks.json").exists())

    def test_task_edit_validation_error_keeps_safe_back_and_does_not_save(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            tasks_file = data_dir / "tasks.json"
            tasks_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "task-edit",
                            "name": "原任务",
                            "command": "task demo.py",
                            "collection_id": "",
                            "retry": {
                                "attempts": 1,
                                "interval_seconds": 30,
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )

            response = app.test_client().post(
                "/task/edit/task-edit?back=https://example.invalid/evil",
                data={
                    "name": 'Cron <bad>',
                    "command": "task demo.py",
                    "cron": "* *",
                    "retry_attempts": "2",
                    "retry_interval_seconds": "45",
                    "enabled": "1",
                },
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)
            task = json.loads(tasks_file.read_text(encoding="utf-8"))[0]

            self.assertEqual(response.status_code, 400)
            self.assertIn('style="color:#dc2626;font-weight:800;"', html)
            self.assertIn("Cron 不合法：Cron 格式错误", html)
            self.assertIn('name="back" value="/tasks"', html)
            self.assertIn('href="/tasks"', html)
            self.assertIn('value="Cron &lt;bad&gt;"', html)
            self.assertNotIn("Cron <bad>", html)
            self.assertEqual(task["name"], "原任务")
            self.assertEqual(task["retry"], {"attempts": 1, "interval_seconds": 30})

    def test_task_edit_missing_collection_keeps_safe_back_and_does_not_save(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "collections.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "c1",
                            "name": "合集一",
                            "remark": "",
                            "created_at": "2026-07-04 00:00:00",
                            "updated_at": "2026-07-04 00:00:00",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            tasks_file = data_dir / "tasks.json"
            tasks_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "task-edit",
                            "name": "原任务",
                            "command": "task demo.py",
                            "collection_id": "c1",
                            "retry": {
                                "attempts": 1,
                                "interval_seconds": 30,
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )

            with patch("fls_manager.routes.tasks.pages.save_tasks") as save_tasks:
                with patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload_scheduler:
                    response = app.test_client().post(
                        "/task/edit/task-edit",
                        data={
                            "back": "https://example.invalid/evil",
                            "name": "改名任务",
                            "command": "task other.py",
                            "cron": "",
                            "collection_id": "missing-collection",
                            "retry_attempts": "3",
                            "retry_interval_seconds": "90",
                            "enabled": "1",
                        },
                        headers={"X-Token": TOKEN},
                    )

            html = response.get_data(as_text=True)
            task = json.loads(tasks_file.read_text(encoding="utf-8"))[0]

            self.assertEqual(response.status_code, 400)
            self.assertIn("合集不存在", html)
            self.assertIn('name="back" value="/collections#collection-c1"', html)
            self.assertIn('href="/collections#collection-c1"', html)
            save_tasks.assert_not_called()
            reload_scheduler.assert_not_called()
            self.assertEqual(task["name"], "原任务")
            self.assertEqual(task["collection_id"], "c1")
            self.assertEqual(task["retry"], {"attempts": 1, "interval_seconds": 30})

    def test_task_edit_missing_task_aborts_without_side_effects(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            tasks_file = data_dir / "tasks.json"
            tasks_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "task-edit",
                            "name": "原任务",
                            "command": "task demo.py",
                            "cron": "",
                        }
                    ]
                ),
                encoding="utf-8",
            )

            with patch("fls_manager.routes.tasks.pages.save_tasks") as save_tasks:
                with patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload_scheduler:
                    response = app.test_client().post(
                        "/task/edit/missing",
                        data={
                            "name": "新任务名",
                            "command": "task other.py",
                            "cron": "",
                            "enabled": "1",
                        },
                        headers={"X-Token": TOKEN},
                    )

            self.assertEqual(response.status_code, 404)
            save_tasks.assert_not_called()
            reload_scheduler.assert_not_called()
            self.assertEqual(
                json.loads(tasks_file.read_text(encoding="utf-8"))[0]["name"],
                "原任务",
            )

    def test_task_edit_saves_retry_and_sanitizes_external_back_url(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "collections.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "c1",
                            "name": "合集一",
                            "remark": "",
                            "created_at": "2026-07-04 00:00:00",
                            "updated_at": "2026-07-04 00:00:00",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            tasks_file = data_dir / "tasks.json"
            tasks_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "task-edit",
                            "name": "编辑任务",
                            "command": "task demo.py",
                            "collection_id": "c1",
                            "retry": {
                                "attempts": 1,
                                "interval_seconds": 30,
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )

            response = app.test_client().post(
                "/task/edit/task-edit",
                data={
                    "back": "https://example.invalid/evil",
                    "name": "编辑任务2",
                    "command": "task demo2.py",
                    "collection_id": "c1",
                    "retry_attempts": "4",
                    "retry_interval_seconds": "120",
                    "enabled": "1",
                },
                headers={"X-Token": TOKEN},
            )

            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers.get("Location"), "/collections#collection-c1")

            task = json.loads(tasks_file.read_text(encoding="utf-8"))[0]

            self.assertEqual(task["name"], "编辑任务2")
            self.assertEqual(task["retry"], {"attempts": 4, "interval_seconds": 120})
            self.assertNotIn("retry_count", task)

    def test_tasks_page_keeps_ajax_actions_bulk_toolbar_and_collapsible_command(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "tasks.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "task-list",
                            "name": "普通任务",
                            "command": "task demo.py " + "--flag " * 24,
                            "config_path": "conf/app.yml",
                            "enabled": True,
                            "pinned": False,
                            "retry": {
                                "attempts": 0,
                                "interval_seconds": 60,
                            },
                        }
                    ]
                ),
                encoding="utf-8",
            )

            response = app.test_client().get(
                "/tasks",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn("fls-collapsible-code", html)
            self.assertIn("fls-value-preview", html)
            self.assertIn("task-bulk-toolbar", html)
            self.assertIn("task-bulk-btn", html)
            self.assertIn("taskBulkAction('enable')", html)
            self.assertIn("taskBulkAction('delete')", html)
            self.assertIn("flsSubmitTaskBulk(taskBulkOptions()", html)
            self.assertIn("task-action-more", html)
            self.assertIn("task-action-more-menu", html)
            self.assertIn("taskAjaxAction('copy','task-list')", html)
            self.assertIn("taskAjaxAction('pin','task-list')", html)
            self.assertIn("taskAjaxAction('stop','task-list')", html)
            self.assertIn('id="task-action-menu-task-list-mobile"', html)
            self.assertIn('href="/log/task-list?back=/tasks">查看任务日志</a>', html)
            self.assertIn("下次运行：", html)
            self.assertIn('href="/task/edit/task-list?back=/tasks"', html)
            self.assertIn('href="/task/config/task-list?back=/tasks"', html)
            self.assertNotIn('href="/task/pin/task-list', html)
            self.assertNotIn('href="/stop/task-list', html)
            self.assertNotIn('href="/task/delete/task-list', html)

    def test_tasks_pagination_uses_shared_card_and_preserves_filters(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.tasks.helpers import tasks_page_links

            html = tasks_page_links("Task <x>", 2, 4, "name")

            self.assertIn("第 <b>2</b> / <b>4</b> 页", html)
            self.assertIn(
                'href="/tasks?page=1&amp;q=Task%20%3Cx%3E&amp;sort=name"',
                html,
            )
            self.assertIn(
                'href="/tasks?page=3&amp;q=Task%20%3Cx%3E&amp;sort=name"',
                html,
            )
            self.assertEqual(tasks_page_links("", 1, 1), "")

    def test_tasks_page_pagination_preserves_filters_and_invalid_page_is_safe(self):
        with isolated_app() as (app, _base_dir):
            tasks = [
                {
                    "id": f"task-{idx}",
                    "name": f"Task {idx}",
                    "command": "echo task",
                    "collection_id": "",
                    "enabled": True,
                    "pinned": False,
                    "updated_at": "2026-09-18 00:00:00",
                    "created_at": "2026-09-18 00:00:00",
                }
                for idx in range(21)
            ]

            with patch(
                "fls_manager.routes.tasks.pages.load_tasks",
                return_value=tasks,
            ):
                with patch(
                    "fls_manager.routes.tasks.pages.load_collections",
                    return_value=[],
                ):
                    with patch(
                        "fls_manager.routes.tasks.pages.tasks_table",
                        return_value="<div>tasks</div>",
                    ):
                        response = app.test_client().get(
                            "/tasks?page=2&q=Task&sort=name",
                            headers={"X-Token": TOKEN},
                        )
                        invalid = app.test_client().get(
                            "/tasks?page=invalid",
                            headers={"X-Token": TOKEN},
                        )

            html = response.get_data(as_text=True)
            invalid_html = invalid.get_data(as_text=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn("第 <b>2</b> / <b>2</b> 页", html)
            self.assertIn(
                'href="/tasks?page=1&amp;q=Task&amp;sort=name"',
                html,
            )
            self.assertEqual(invalid.status_code, 200)
            self.assertIn("第 <b>1</b> / <b>2</b> 页", invalid_html)

    def test_logs_page_keeps_group_bulk_controls_and_post_delete_forms(self):
        with isolated_app() as (app, base_dir):
            log_dir = base_dir / "log"
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "alpha-one.log").write_text(
                "===== 启动任务: Alpha <x> =====\nalpha\n",
                encoding="utf-8",
            )
            (log_dir / "beta.log").write_text(
                "===== 启动任务: Beta =====\nbeta\n",
                encoding="utf-8",
            )

            response = app.test_client().get(
                "/logs",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn("log-bulk-toolbar", html)
            self.assertIn("logsSelectAllGroups", html)
            self.assertIn("logsDeleteSelectedGroupsBtn", html)
            self.assertIn("flsLogsToggleAllGroups", html)
            self.assertIn("flsLogsDeleteSelectedGroups", html)
            self.assertIn('fetch("/api/logs/groups/delete"', html)
            self.assertIn('class="log-group-select"', html)
            self.assertIn('data-log-group="Alpha &lt;x&gt;"', html)
            self.assertIn('value="Alpha &lt;x&gt;"', html)
            self.assertIn("任务：Alpha &lt;x&gt;", html)
            self.assertNotIn("Alpha <x>", html)
            self.assertIn(
                "flsLogsDeleteGroups([this.dataset.group]);",
                html,
            )
            self.assertIn(
                '<form class="inline-form" method="post" '
                'action="/logfile/delete/alpha-one.log?back=/logs">',
                html,
            )
            self.assertIn(
                '<a class="btn btn-orange" href="/logfile/alpha-one.log?back=/logs">',
                html,
            )
            self.assertNotIn('href="/logfile/delete/alpha-one.log', html)

    def test_logs_pagination_uses_shared_card_and_preserves_search(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.logs._common import page_links

            html = page_links("/logs", "Alpha <x>", 2, 4)

            self.assertIn("第 <b>2</b> / <b>4</b> 页", html)
            self.assertIn(
                'href="/logs?page=1&amp;q=Alpha%20%3Cx%3E"',
                html,
            )
            self.assertIn(
                'href="/logs?page=3&amp;q=Alpha%20%3Cx%3E"',
                html,
            )
            self.assertEqual(page_links("/logs", "", 1, 1), "")

    def test_logs_page_pagination_preserves_search_and_invalid_page_is_safe(self):
        with isolated_app() as (app, base_dir):
            groups = {}
            log_dir = base_dir / "log"
            log_dir.mkdir(parents=True, exist_ok=True)

            for idx in range(11):
                log_file = log_dir / f"task-{idx}.log"
                log_file.write_text(
                    f"===== 启动任务: Task {idx} =====\n",
                    encoding="utf-8",
                )
                groups[f"Task {idx}"] = [log_file]

            with patch(
                "fls_manager.routes.logs.pages.load_log_groups",
                return_value=groups,
            ):
                response = app.test_client().get(
                    "/logs?page=2&q=Task",
                    headers={"X-Token": TOKEN},
                )
                invalid = app.test_client().get(
                    "/logs?page=invalid",
                    headers={"X-Token": TOKEN},
                )

            html = response.get_data(as_text=True)
            invalid_html = invalid.get_data(as_text=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn("第 <b>2</b> / <b>2</b> 页", html)
            self.assertIn(
                'href="/logs?page=1&amp;q=task"',
                html,
            )
            self.assertEqual(invalid.status_code, 200)
            self.assertIn("第 <b>1</b> / <b>2</b> 页", invalid_html)

    def test_logfile_view_preserves_safe_back_and_sanitizes_external_back(self):
        with isolated_app() as (app, base_dir):
            log_dir = base_dir / "log"
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "live.log").write_text("live\n", encoding="utf-8")

            client = app.test_client()

            response = client.get(
                "/logfile/live.log?back=/history",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<div class="card-title">日志文件：live.log</div>', html)
            self.assertIn('<a class="btn btn-gray" href="/history">返回日志列表</a>', html)
            self.assertIn(
                'action="/logfile/delete/live.log?back=/history"',
                html,
            )
            self.assertIn('fetch("/api/logfile/live.log?lines=1500"', html)
            self.assertNotIn('href="/logfile/delete/live.log', html)

            response = client.get(
                "/logfile/live.log?back=https://example.invalid/evil",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<a class="btn btn-gray" href="/logs">返回日志列表</a>', html)
            self.assertIn(
                'action="/logfile/delete/live.log?back=/logs"',
                html,
            )
            self.assertNotIn("example.invalid", html)

    def test_api_logfile_rejects_symlink_outside_log_directory(self):
        with isolated_app() as (app, base_dir):
            outside_file = base_dir / "outside-secret.txt"
            outside_file.write_text("outside-log-secret-83", encoding="utf-8")
            log_dir = base_dir / "log"
            log_dir.mkdir(parents=True, exist_ok=True)
            symlink_path = log_dir / "external.log"
            symlink_path.symlink_to(outside_file)

            with patch("fls_manager.routes.logs.files.tail_file") as tail_file:
                response = app.test_client().get(
                    "/api/logfile/external.log?lines=20",
                    headers={"X-Token": TOKEN},
                )

            self.assertEqual(response.status_code, 404)
            self.assertNotIn(
                "outside-log-secret-83",
                response.get_data(as_text=True),
            )
            tail_file.assert_not_called()
            self.assertTrue(outside_file.exists())
            self.assertTrue(symlink_path.is_symlink())

    def test_api_logfile_invalid_lines_returns_text_error_without_reading_file(self):
        with isolated_app() as (app, base_dir):
            log_dir = base_dir / "log"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = log_dir / "live.log"
            log_file.write_text("log-content\n", encoding="utf-8")

            with patch("fls_manager.routes.logs.files.tail_file") as tail_file:
                response = app.test_client().get(
                    "/api/logfile/live.log?lines=invalid",
                    headers={"X-Token": TOKEN},
                )

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.content_type, "text/plain; charset=utf-8")
            self.assertEqual(response.get_data(as_text=True), "lines 必须为整数")
            tail_file.assert_not_called()
            self.assertEqual(log_file.read_text(encoding="utf-8"), "log-content\n")

    def test_task_log_invalid_lines_returns_400_without_reading(self):
        with isolated_app() as (app, base_dir):
            from fls_manager import models

            models.save_tasks([{"id": "t1", "name": "Demo", "command": "echo ok"}])
            with patch("fls_manager.routes.tasks.logs.tail_file") as tail_file:
                response = app.test_client().get("/api/log/t1?lines=invalid", headers={"X-Token": TOKEN})

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.content_type, "text/plain; charset=utf-8")
            self.assertEqual(response.get_data(as_text=True), "lines 必须为整数")
            tail_file.assert_not_called()

    def test_debug_log_invalid_lines_returns_400_without_mutating_record(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING

            info = {"running": True, "returncode": None, "log_file": "unused.log"}
            SCRIPT_DEBUG_RUNNING["d1"] = info.copy()
            with patch("fls_manager.routes.scripts.debug.tail_file") as tail_file:
                response = app.test_client().get("/api/scripts/debug-log/d1?lines=invalid", headers={"X-Token": TOKEN})

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json(), {
                "ok": False, "msg": "lines 必须为整数", "running": False, "log": "",
            })
            tail_file.assert_not_called()
            self.assertEqual(SCRIPT_DEBUG_RUNNING["d1"], info)

    def test_task_debug_and_file_log_apis_return_bounded_masked_tail(self):
        with isolated_app() as (app, base_dir):
            from fls_manager import logs, models, sensitive
            from fls_manager.state import DEPS_RUNNING
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING
            from fls_manager.routes.about.state import ABOUT_JOBS
            from fls_manager.online_scripts.constants import ONLINE_INSTALL_RUNNING

            models.save_tasks([{"id": "t1", "name": "Demo", "command": "echo ok"}])
            log_file = base_dir / "log" / "Demo-fixture.log"
            log_file.write_bytes(b"password=" + b"s" * (2 * logs.MAX_TAIL_BYTES) + b"\nready\npassword=complete-secret\n")
            info = {"running": False, "returncode": 0, "log_file": str(log_file), "finished": True}
            SCRIPT_DEBUG_RUNNING["d1"] = info.copy()
            deps_log = (base_dir / "log" / "deps-install-demo-i1.log").resolve()
            deps_log.write_bytes(log_file.read_bytes())
            DEPS_RUNNING["i1"] = {**info, "log_file": str(deps_log)}
            ABOUT_JOBS["j1"] = info.copy()
            online_log = base_dir / "log" / "online-script-install-o1.log"
            online_log.write_bytes(log_file.read_bytes())
            ONLINE_INSTALL_RUNNING["o1"] = {**info, "id": "o1", "log_file": str(online_log)}
            expected = "\n".join([
                logs.TAIL_TRUNCATION_NOTICE,
                "ready",
                "password=" + sensitive.mask_secret_value("complete-secret"),
            ])
            client = app.test_client()

            for url in (
                "/api/log/t1", "/api/logfile/Demo-fixture.log", "/api/scripts/debug-log/d1",
                "/api/deps/install-log/i1", "/api/about/job-log/j1", "/api/online-scripts/log/o1",
            ):
                with self.subTest(url=url):
                    response = client.get(url + "?lines=10", headers={"X-Token": TOKEN})
                    self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
                    actual = response.get_json()["log"] if response.is_json else response.get_data(as_text=True)
                    self.assertEqual(actual, expected)

    def test_all_log_apis_reject_invalid_lines_before_reading(self):
        with isolated_app() as (app, base_dir):
            from fls_manager import models
            from fls_manager.state import DEPS_RUNNING
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING
            from fls_manager.routes.about.state import ABOUT_JOBS
            from fls_manager.online_scripts.constants import ONLINE_INSTALL_RUNNING

            models.save_tasks([{"id": "t1", "name": "Demo", "command": "echo ok"}])
            log_file = base_dir / "log" / "Demo-fixture.log"
            log_file.write_text("original\n", encoding="utf-8")
            info = {"running": True, "returncode": None, "log_file": str(log_file)}
            records = [SCRIPT_DEBUG_RUNNING, DEPS_RUNNING, ABOUT_JOBS, ONLINE_INSTALL_RUNNING]
            for records_by_id in records:
                records_by_id["r1"] = info.copy()

            cases = (
                ("/api/log/t1", "fls_manager.routes.tasks.logs"),
                ("/api/logfile/Demo-fixture.log", "fls_manager.routes.logs.files"),
                ("/api/scripts/debug-log/r1", "fls_manager.routes.scripts.debug"),
                ("/api/deps/install-log/r1", "fls_manager.routes.deps"),
                ("/api/about/job-log/r1", "fls_manager.routes.about.jobs"),
                ("/api/online-scripts/log/r1", "fls_manager.routes.online_scripts.logs"),
            )
            client = app.test_client()
            for url, module in cases:
                for value in ("invalid", "", "1.5"):
                    with self.subTest(url=url, value=value), patch(module + ".tail_file") as tail:
                        response = client.get(url, query_string={"lines": value}, headers={"X-Token": TOKEN})
                        self.assertEqual(response.status_code, 400)
                        error = response.get_json()["msg"] if response.is_json else response.get_data(as_text=True)
                        self.assertEqual(error, "lines 必须为整数")
                        tail.assert_not_called()

            for records_by_id in records:
                self.assertEqual(records_by_id["r1"], info)
            self.assertEqual(log_file.read_text(encoding="utf-8"), "original\n")

    def test_all_log_apis_keep_defaults_and_clamp_valid_line_counts(self):
        with isolated_app() as (app, base_dir):
            from fls_manager import models
            from fls_manager.state import DEPS_RUNNING
            from fls_manager.routes.scripts.debug import SCRIPT_DEBUG_RUNNING
            from fls_manager.routes.about.state import ABOUT_JOBS
            from fls_manager.online_scripts.constants import ONLINE_INSTALL_RUNNING

            models.save_tasks([{"id": "t1", "name": "Demo", "command": "echo ok"}])
            log_file = base_dir / "log" / "Demo-fixture.log"
            log_file.write_text("one\ntwo\nthree\n", encoding="utf-8")
            info = {"running": False, "returncode": 0, "log_file": str(log_file), "finished": True}
            for records in (SCRIPT_DEBUG_RUNNING, ABOUT_JOBS):
                records["r1"] = info.copy()
            deps_log = base_dir / "log" / "deps-install-demo-r1.log"
            deps_log.write_text("one\ntwo\nthree\n", encoding="utf-8")
            DEPS_RUNNING["r1"] = {**info, "log_file": str(deps_log)}
            online_log = base_dir / "log" / "online-script-install-r1.log"
            online_log.write_text("one\ntwo\nthree\n", encoding="utf-8")
            ONLINE_INSTALL_RUNNING["r1"] = {**info, "id": "r1", "log_file": str(online_log)}

            client = app.test_client()
            for url in (
                "/api/log/t1", "/api/logfile/Demo-fixture.log", "/api/scripts/debug-log/r1",
                "/api/deps/install-log/r1", "/api/about/job-log/r1", "/api/online-scripts/log/r1",
            ):
                for value, expected in ((None, "one\ntwo\nthree"), ("0", "three"), ("-5", "three"), ("999999", "one\ntwo\nthree")):
                    with self.subTest(url=url, value=value):
                        query = {} if value is None else {"lines": value}
                        response = client.get(url, query_string=query, headers={"X-Token": TOKEN})
                        self.assertEqual(response.status_code, 200)
                        actual = response.get_json()["log"] if response.is_json else response.get_data(as_text=True)
                        self.assertEqual(actual, expected)

    def test_task_log_page_keeps_history_table_actions_and_safe_back(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            log_dir = base_dir / "log"
            data_dir.mkdir(parents=True, exist_ok=True)
            log_dir.mkdir(parents=True, exist_ok=True)
            history_log = log_dir / "task-history.log"
            history_log.write_text("history\n", encoding="utf-8")
            (data_dir / "tasks.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "task-history",
                            "name": "历史任务 <x>",
                            "command": "task demo.py --name <x>",
                            "config_path": "conf/app.yml",
                            "enabled": True,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            (data_dir / "task_history.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "history-1",
                            "task_id": "task-history",
                            "task_name": "历史任务 <x>",
                            "command": "task demo.py --name <x>",
                            "status": "failed",
                            "start_at": "2026-07-04 01:00:00",
                            "duration_seconds": 3,
                            "return_code": 2,
                            "source": "manual",
                            "message": "exit <bad>",
                            "log_file": str(history_log),
                        }
                    ]
                ),
                encoding="utf-8",
            )

            client = app.test_client()

            response = client.get(
                "/log/task-history?back=/history",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn("日志：历史任务 &lt;x&gt;", html)
            self.assertNotIn("历史任务 <x>", html)
            self.assertIn('<h2 class="section-title">最近运行历史</h2>', html)
            self.assertIn('<span class="status-badge status-error" role="status">失败</span>', html)
            self.assertIn("<td>manual</td>", html)
            self.assertIn("<td>exit &lt;bad&gt;</td>", html)
            self.assertIn(
                'href="/logfile/task-history.log?back=/log/task-history"',
                html,
            )
            self.assertIn(
                'action="/run/task-history?back=/history"',
                html,
            )
            self.assertIn(
                'action="/stop/task-history?back=/history"',
                html,
            )
            self.assertIn(
                'href="/task/config/task-history?back=/history"',
                html,
            )
            self.assertIn('<a class="btn btn-gray" href="/history">返回</a>', html)
            self.assertIn('fetch("/api/log/task-history?lines=1200"', html)
            self.assertNotIn('href="/run/task-history', html)
            self.assertNotIn('href="/stop/task-history', html)

            response = client.get(
                "/log/task-history?back=https://example.invalid/evil",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<a class="btn btn-gray" href="/tasks">返回</a>', html)
            self.assertIn(
                'action="/stop/task-history?back=/tasks"',
                html,
            )
            self.assertNotIn("example.invalid", html)

    def test_task_log_history_skips_unused_total_count(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager import models

            models.save_tasks([{
                "id": "task-history-count",
                "name": "History Count Task",
                "command": "echo ok",
            }])
            models.save_task_history([{
                "id": "history-count-1",
                "task_id": "task-history-count",
                "task_name": "History Count Task",
                "status": "success",
                "start_at": "2026-11-16 00:00:00",
                "duration_seconds": 1,
                "return_code": 0,
                "source": "manual",
                "message": "completed",
            }])
            index = models._open_current_task_history_index()
            self.assertIsNotNone(index)
            index.close()

            statements = []
            open_index = models._open_current_task_history_index

            def traced_index():
                connection = open_index()
                if connection is not None:
                    connection.set_trace_callback(statements.append)
                return connection

            with patch.object(
                models,
                "_open_current_task_history_index",
                side_effect=traced_index,
            ):
                response = app.test_client().get(
                    "/log/task-history-count",
                    headers={"X-Token": TOKEN},
                )

            self.assertEqual(response.status_code, 200)
            self.assertIn("2026-11-16 00:00:00", response.get_data(as_text=True))
            self.assertTrue(any("SELECT row_json" in sql for sql in statements))
            self.assertFalse(any("COUNT(*)" in sql for sql in statements))

    def test_history_page_filters_rows_and_escapes_history_fields(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            log_dir = base_dir / "log"
            data_dir.mkdir(parents=True, exist_ok=True)
            log_dir.mkdir(parents=True, exist_ok=True)
            alpha_log = log_dir / "alpha-history.log"
            alpha_log.write_text("alpha\n", encoding="utf-8")
            (data_dir / "task_history.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "h1",
                            "task_id": "alpha",
                            "task_name": "Alpha <x>",
                            "command": "task alpha.py --arg <x>",
                            "status": "success",
                            "start_at": "2026-07-04 02:00:00",
                            "end_at": "2026-07-04 02:00:03",
                            "duration_seconds": 3,
                            "return_code": 0,
                            "source": "manual",
                            "retry_attempt": 1,
                            "max_retries": 3,
                            "message": "done <ok>",
                            "log_file": str(alpha_log),
                        },
                        {
                            "id": "h2",
                            "task_id": "beta",
                            "task_name": "Beta",
                            "command": "task beta.py",
                            "status": "failed",
                            "source": "cron",
                            "message": "hidden",
                        },
                    ]
                ),
                encoding="utf-8",
            )

            response = app.test_client().get(
                "/history?q=Alpha%20%3Cx%3E&status=success",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<h2 class="section-title">运行历史</h2>', html)
            self.assertIn("当前匹配 <b>1</b> 条", html)
            self.assertIn('name="q" value="Alpha &lt;x&gt;"', html)
            self.assertIn('<option value="success" selected>成功</option>', html)
            self.assertIn("Alpha &lt;x&gt;", html)
            self.assertIn("task alpha.py --arg &lt;x&gt;", html)
            self.assertIn('<span class="status-badge status-success" role="status">成功</span>', html)
            self.assertIn("<td>manual</td>", html)
            self.assertIn("<td>1/3</td>", html)
            self.assertIn("<td>done &lt;ok&gt;</td>", html)
            self.assertIn(
                'href="/logfile/alpha-history.log?back=/history"',
                html,
            )
            self.assertNotIn("Alpha <x>", html)
            self.assertNotIn("done <ok>", html)
            self.assertNotIn("Beta", html)
            self.assertNotIn("hidden", html)

    def test_history_pagination_normalizes_page_and_preserves_filters(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            records = [
                {
                    "id": f"history-{index}",
                    "task_id": "batch",
                    "task_name": f"Batch {index:02d}",
                    "command": "echo batch",
                    "status": "success",
                    "message": "done",
                }
                for index in range(31)
            ]
            (data_dir / "task_history.json").write_text(
                json.dumps(records, ensure_ascii=False),
                encoding="utf-8",
            )

            client = app.test_client()
            invalid = client.get(
                "/history?page=invalid&q=Batch&status=success",
                headers={"X-Token": TOKEN},
            )
            negative = client.get(
                "/history?page=-4&q=Batch&status=success",
                headers={"X-Token": TOKEN},
            )
            oversized = client.get(
                "/history?page=999&q=Batch&status=success",
                headers={"X-Token": TOKEN},
            )

            self.assertEqual(invalid.status_code, 200)
            invalid_html = invalid.get_data(as_text=True)
            self.assertIn("第 <b>1</b> / <b>2</b> 页", invalid_html)
            self.assertIn(
                'href="/history?page=2&amp;q=Batch&amp;status=success"',
                invalid_html,
            )
            self.assertEqual(negative.status_code, 200)
            self.assertIn("第 <b>1</b> / <b>2</b> 页", negative.get_data(as_text=True))
            self.assertEqual(oversized.status_code, 200)
            oversized_html = oversized.get_data(as_text=True)
            self.assertIn("第 <b>2</b> / <b>2</b> 页", oversized_html)
            self.assertIn("Batch 00", invalid_html)
            self.assertIn("Batch 30", oversized_html)

    def test_history_export_uses_filters_exports_all_matches_and_neutralizes_formulas(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            records = [
                {
                    "task_name": "Batch task {:02d}".format(index),
                    "task_id": "task-{}".format(index),
                    "command": "task batch.py",
                    "status": "success",
                    "start_at": "2026-07-04 02:00:00",
                    "end_at": "2026-07-04 02:00:03",
                    "duration_seconds": 3,
                    "return_code": 1 if index == 0 else 0,
                    "source": "manual",
                    "retry_attempt": 0,
                    "max_retries": 0,
                    "message": "=HYPERLINK(\"https://invalid\")" if index == 34 else "done",
                }
                for index in range(35)
            ]
            records.append({
                "task_name": "Batch failed",
                "command": "task batch-failed.py",
                "status": "failed",
                "message": "excluded by status",
            })
            records.append({
                "task_name": "Other task",
                "command": "task other.py",
                "status": "failed",
                "message": "  =1+1",
            })
            (data_dir / "task_history.json").write_text(
                json.dumps(records, ensure_ascii=False),
                encoding="utf-8",
            )

            client = app.test_client()
            page = client.get(
                "/history?q=Batch&status=success",
                headers={"X-Token": TOKEN},
            )
            response = client.get(
                "/history/export?q=Batch&status=success&page=999",
                headers={"X-Token": TOKEN},
            )

            self.assertEqual(page.status_code, 200)
            self.assertIn('formaction="/history/export"', page.get_data(as_text=True))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.headers["Content-Type"].startswith("text/csv"))
            self.assertIn(
                'attachment; filename="fls-history-',
                response.headers["Content-Disposition"],
            )

            csv_text = response.get_data(as_text=True).lstrip("\ufeff")
            rows = list(csv.reader(io.StringIO(csv_text)))
            self.assertEqual(len(rows), 36)
            self.assertEqual(rows[0][0], "任务名")
            self.assertEqual(rows[1][0], "Batch task 00")
            self.assertEqual(rows[-1][0], "Batch task 34")
            self.assertEqual(rows[-1][-1], "'=HYPERLINK(\"https://invalid\")")
            self.assertNotIn("Batch failed", csv_text)
            self.assertNotIn("Other task", csv_text)

            unfiltered = client.get(
                "/history/export",
                headers={"X-Token": TOKEN},
            )
            self.assertEqual(unfiltered.status_code, 200)
            self.assertTrue(unfiltered.get_data().startswith(b"\xef\xbb\xbf"))
            unfiltered_csv = list(csv.reader(io.StringIO(
                unfiltered.get_data(as_text=True).lstrip("\ufeff")
            )))
            self.assertEqual(len(unfiltered_csv), len(records) + 1)
            self.assertEqual(unfiltered_csv[-1][0], "Other task")
            self.assertEqual(unfiltered_csv[-1][-1], "'  =1+1")

    def test_history_export_cache_hits_invalidates_and_skips_filtered_and_oversize(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            history_path = data_dir / "task_history.json"
            records = [{
                "id": "history-a",
                "task_id": "task-a",
                "task_name": "Alpha",
                "command": "echo alpha",
                "status": "success",
                "message": "done",
            }]
            history_path.write_text(json.dumps(records), encoding="utf-8")

            route_module = sys.modules["fls_manager.routes.dashboard"]
            original_query = route_module.query_task_history
            client = app.test_client()
            with patch.object(route_module, "query_task_history", wraps=original_query) as query:
                first = client.get("/history/export", headers={"X-Token": TOKEN})
                first_body = first.get_data()
                second = client.get("/history/export", headers={"X-Token": TOKEN})
                self.assertEqual(second.get_data(), first_body)
                self.assertEqual(query.call_count, 1)

                filtered_one = client.get(
                    "/history/export?q=Alpha", headers={"X-Token": TOKEN}
                )
                filtered_two = client.get(
                    "/history/export?q=Alpha", headers={"X-Token": TOKEN}
                )
                self.assertEqual(filtered_one.get_data(), filtered_two.get_data())
                self.assertEqual(query.call_count, 3)

                records.append({
                    "id": "history-b",
                    "task_id": "task-b",
                    "task_name": "Beta",
                    "status": "failed",
                    "message": "new row",
                })
                sys.modules["fls_manager.models"].save_task_history(records)
                updated = client.get("/history/export", headers={"X-Token": TOKEN})
                self.assertNotEqual(updated.get_data(), first_body)
                self.assertIn(b"Beta", updated.get_data())
                self.assertEqual(query.call_count, 4)

            records.append({"id": "history-c", "task_id": "task-c", "task_name": "Gamma"})
            sys.modules["fls_manager.models"].save_task_history(records)
            with patch.object(route_module, "_HISTORY_EXPORT_CACHE_MAX_BYTES", 1):
                with patch.object(route_module, "query_task_history", wraps=original_query) as query:
                    client.get("/history/export", headers={"X-Token": TOKEN}).get_data()
                    client.get("/history/export", headers={"X-Token": TOKEN}).get_data()
                    self.assertEqual(query.call_count, 2)

    def test_history_export_cache_coalesces_concurrent_cold_requests(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "task_history.json").write_text(
                json.dumps([{
                    "id": "history-a",
                    "task_id": "task-a",
                    "task_name": "Concurrent export",
                    "status": "success",
                }]),
                encoding="utf-8",
            )
            route_module = sys.modules["fls_manager.routes.dashboard"]
            original_query = route_module.query_task_history
            calls = []
            calls_lock = threading.Lock()
            barrier = threading.Barrier(4)

            def delayed_query(*args, **kwargs):
                with calls_lock:
                    calls.append(1)
                time.sleep(0.02)
                return original_query(*args, **kwargs)

            def fetch_export():
                barrier.wait()
                with app.test_client() as client:
                    response = client.get("/history/export", headers={"X-Token": TOKEN})
                    return response.status_code, response.get_data()

            with patch.object(route_module, "query_task_history", side_effect=delayed_query):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    responses = list(pool.map(lambda _index: fetch_export(), range(4)))

            self.assertEqual(len(calls), 1)
            self.assertTrue(all(status == 200 for status, _body in responses))
            self.assertTrue(all(body == responses[0][1] for _status, body in responses))

    def test_history_and_task_log_render_unknown_restart_result(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "tasks.json").write_text(
                json.dumps([{
                    "id": "restart-task",
                    "name": "Restart task",
                    "command": "echo restart",
                    "enabled": True,
                }]),
                encoding="utf-8",
            )
            (data_dir / "task_history.json").write_text(
                json.dumps([{
                    "id": "restart-history",
                    "task_id": "restart-task",
                    "task_name": "Restart task",
                    "command": "echo restart",
                    "status": "unknown",
                    "start_at": "2026-11-14 09:00:00",
                    "end_at": "2026-11-14 09:01:00",
                    "message": "面板重启后无法确认任务进程是否仍存活",
                }], ensure_ascii=False),
                encoding="utf-8",
            )

            client = app.test_client()
            history_response = client.get(
                "/history?status=unknown",
                headers={"X-Token": TOKEN},
            )
            log_response = client.get(
                "/log/restart-task",
                headers={"X-Token": TOKEN},
            )

            self.assertEqual(history_response.status_code, 200)
            history_html = history_response.get_data(as_text=True)
            self.assertIn('<option value="unknown" selected>结果未知</option>', history_html)
            self.assertIn('<span class="status-badge status-error" role="status">结果未知</span>', history_html)
            self.assertIn("面板重启后无法确认任务进程是否仍存活", history_html)
            self.assertIn('action="/run/restart-task?back=/history"', history_html)
            self.assertIn("重新运行", history_html)
            self.assertEqual(log_response.status_code, 200)
            log_html = log_response.get_data(as_text=True)
            self.assertIn("结果未知", log_html)
            self.assertIn('action="/run/restart-task?back=/log/restart-task"', log_html)

    def test_dashboard_keeps_abnormal_history_summary_without_recent_runs(self):
        with isolated_app() as (app, base_dir):
            data_dir = base_dir / "data"
            log_dir = base_dir / "log"
            data_dir.mkdir(parents=True, exist_ok=True)
            log_dir.mkdir(parents=True, exist_ok=True)
            success_log = log_dir / "success-history.log"
            failed_log = log_dir / "failed-history.log"
            success_log.write_text("success\n", encoding="utf-8")
            failed_log.write_text("failed\n", encoding="utf-8")
            (data_dir / "task_history.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "h1",
                            "task_id": "success",
                            "task_name": "Recent <ok>",
                            "status": "success",
                            "start_at": "2026-07-04 03:00:00",
                            "duration_seconds": 2,
                            "message": "done <ok>",
                            "log_file": str(success_log),
                        },
                        {
                            "id": "h2",
                            "task_id": "failed",
                            "task_name": "Broken <x>",
                            "status": "failed",
                            "start_at": "2026-07-04 03:01:00",
                            "duration_seconds": 5,
                            "message": "boom <bad>",
                            "log_file": str(failed_log),
                        },
                    ]
                ),
                encoding="utf-8",
            )

            response = app.test_client().get(
                "/",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertNotIn('<h2 class="section-title">最近运行</h2>', html)
            self.assertIn('<h2 class="section-title">最近异常</h2>', html)
            self.assertNotIn("Recent &lt;ok&gt;", html)
            self.assertIn("Broken &lt;x&gt;", html)
            self.assertIn('<span class="status-badge status-error" role="status">失败</span>', html)
            self.assertIn("<td>boom &lt;bad&gt;</td>", html)
            self.assertIn(
                'href="/logfile/failed-history.log?back=/"',
                html,
            )
            self.assertNotIn("Recent <ok>", html)
            self.assertNotIn("Broken <x>", html)
            self.assertNotIn("boom <bad>", html)

    def test_system_cpu_sample_is_cached_and_nonblocking(self):
        with isolated_app():
            from fls_manager.routes import dashboard

            mock_time = SimpleNamespace(
                monotonic=Mock(side_effect=[1.0, 1.2, 1.6, 1.7]),
                sleep=Mock(side_effect=AssertionError("CPU sampling must not sleep")),
            )
            with patch.object(dashboard, "time", mock_time), patch.object(
                dashboard, "read_proc_stat_cpu", side_effect=[(100, 200), (120, 250)],
            ) as read_tick:
                self.assertEqual(dashboard.get_cpu_percent(), "-")
                self.assertEqual(dashboard.get_cpu_percent(), "-")
                self.assertEqual(dashboard.get_cpu_percent(), "60.0%")
                self.assertEqual(dashboard.get_cpu_percent(), "60.0%")

            self.assertEqual(read_tick.call_count, 2)
            mock_time.sleep.assert_not_called()

    def test_system_cpu_sample_recovers_from_invalid_and_stalled_ticks(self):
        with isolated_app():
            from fls_manager.routes import dashboard

            mock_time = SimpleNamespace(monotonic=Mock(side_effect=[1.0, 1.6, 2.2, 2.8]))
            with patch.object(dashboard, "time", mock_time), patch.object(
                dashboard,
                "read_proc_stat_cpu",
                side_effect=[("malformed", 10), (100, 200), (100, 200), (120, 250)],
            ):
                self.assertEqual(dashboard.get_cpu_percent(), "-")
                self.assertEqual(dashboard.get_cpu_percent(), "-")
                self.assertEqual(dashboard.get_cpu_percent(), "-")
                self.assertEqual(dashboard.get_cpu_percent(), "60.0%")

    def test_system_cpu_sample_keeps_percentage_bounds(self):
        with isolated_app():
            from fls_manager.routes import dashboard

            mock_time = SimpleNamespace(monotonic=Mock(side_effect=[1.0, 1.6, 2.2, 2.8]))
            with patch.object(dashboard, "time", mock_time), patch.object(
                dashboard,
                "read_proc_stat_cpu",
                side_effect=[(10, 20), (5, 30), (5, 40), (20, 50)],
            ):
                self.assertEqual(dashboard.get_cpu_percent(), "-")
                self.assertEqual(dashboard.get_cpu_percent(), "100.0%")
                self.assertEqual(dashboard.get_cpu_percent(), "100.0%")
                self.assertEqual(dashboard.get_cpu_percent(), "0.0%")

    def test_system_cpu_concurrent_requests_share_one_tick_read(self):
        with isolated_app():
            from fls_manager.routes import dashboard

            results = []
            results_lock = threading.Lock()
            mock_time = SimpleNamespace(monotonic=Mock(return_value=1.0))
            read_tick = Mock(return_value=(100, 200))

            def read_sample():
                value = dashboard.get_cpu_percent()
                with results_lock:
                    results.append(value)

            with patch.object(dashboard, "time", mock_time), patch.object(
                dashboard, "read_proc_stat_cpu", read_tick,
            ):
                workers = [threading.Thread(target=read_sample) for _ in range(8)]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join(timeout=2)

            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertEqual(results, ["-"] * 8)
            read_tick.assert_called_once_with()

    def test_dashboard_system_cpu_matches_runtime_api(self):
        with isolated_app() as (app, _base_dir):
            client = app.test_client()
            with patch(
                "fls_manager.routes.dashboard.get_cpu_percent",
                side_effect=["12.0%", "13.0%"],
            ):
                page = client.get("/", headers={"X-Token": TOKEN})
                runtime = client.get("/api/dashboard/runtime", headers={"X-Token": TOKEN})

            self.assertEqual(page.status_code, 200)
            page_html = page.get_data(as_text=True)
            self.assertIn('id="flsDashboardSystemCpu">12.0%', page_html)
            self.assertIn('systemCpuEl.textContent = json.system_cpu_percent || "-"', page_html)
            self.assertEqual(runtime.status_code, 200)
            runtime_json = runtime.get_json()
            self.assertEqual(runtime_json["system_cpu_percent"], "13.0%")
            self.assertTrue(runtime_json["ok"])
            self.assertIn("panel_cpu_current", runtime_json)
            self.assertIn("panel_cpu_peak", runtime_json)

    def test_dashboard_requests_abnormal_rows_without_total(self):
        with isolated_app() as (app, _base_dir):
            with patch(
                "fls_manager.routes.dashboard.query_task_history",
                return_value=([], None),
            ) as query_history:
                response = app.test_client().get("/", headers={"X-Token": TOKEN})

            self.assertEqual(response.status_code, 200)
            query_history.assert_called_once_with(
                statuses=("failed", "timeout", "start_failed", "unknown"),
                limit=8,
                include_total=False,
            )

    def test_deps_page_renders_table_card_and_escapes_rows(self):
        with isolated_app() as (app, _base_dir):
            packages = [
                {
                    "name": '<pkg & "x">',
                    "version": "1<2",
                }
            ]

            with patch(
                "fls_manager.routes.deps.pip_cmd",
                return_value=SimpleNamespace(stdout=json.dumps(packages)),
            ):
                response = app.test_client().get(
                    "/deps",
                    headers={"X-Token": TOKEN},
                )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<h2 class="section-title">已安装依赖</h2>', html)
            self.assertIn("<th>包名</th>", html)
            self.assertIn("&lt;pkg &amp; &quot;x&quot;&gt;", html)
            self.assertIn("1&lt;2", html)
            self.assertNotIn('<pkg & "x">', html)

    def test_status_page_renders_table_card_with_runtime_table_id(self):
        with isolated_app() as (app, _base_dir):
            runtime_items = [
                {
                    "name": "<Python>",
                    "suffix": ".py <x>",
                    "command": "python",
                    "status": "available",
                    "version": "3.13",
                    "install_url": "/install/runtime/python",
                }
            ]

            with patch(
                "fls_manager.routes.status.runtime_items",
                return_value=runtime_items,
            ):
                response = app.test_client().get(
                    "/panel/status",
                    headers={"X-Token": TOKEN},
                )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<h2 class="section-title">运行器状态</h2>', html)
            self.assertIn('<table id="runtimeTable">', html)
            self.assertIn("<th>脚本类型</th>", html)
            self.assertIn("&lt;Python&gt;", html)
            self.assertIn(".py &lt;x&gt;", html)
            self.assertNotIn("<Python>", html)

    def test_about_page_renders_panel_info_and_code_cards(self):
        with isolated_app() as (app, _base_dir):
            response = app.test_client().get(
                "/about",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<h2 class="section-title">面板信息</h2>', html)
            self.assertIn("<th>项目</th>", html)
            self.assertIn("<th></th>", html)
            self.assertNotIn("<th>值</th>", html)
            self.assertIn("<td><b>项目仓库</b></td>", html)
            self.assertIn("https://github.com/liyw0205/fls", html)
            self.assertIn("<td><b>控制脚本</b></td>", html)
            self.assertIn('<div class="card-title">任务命令规则</div>', html)
            self.assertIn("使用 <b>task</b> 开头时", html)
            self.assertIn("task demo.ts<br>", html)
            self.assertIn("python3 /root/test.py", html)
            self.assertIn('<div class="card-title">Cron 说明</div>', html)
            self.assertIn("*/10 * * * *  每 10 分钟<br>", html)
            self.assertIn('<div class="card-title">进程查看示例</div>', html)
            self.assertIn("ps -eo pid,ppid,comm,args | grep fls", html)

    def test_online_scripts_page_renders_header_card_and_actions(self):
        with isolated_app() as (app, base_dir):
            cache_file = base_dir / "data" / "online_scripts_cache.json"
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text("[]", encoding="utf-8")

            response = app.test_client().get(
                "/online-scripts",
                headers={"X-Token": TOKEN},
            )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('<div class="card-title">在线脚本</div>', html)
            self.assertIn("默认读取本地缓存", html)
            self.assertIn("task_cron.var", html)
            self.assertIn('style="min-width:0;flex:1 1 360px;"', html)
            self.assertIn('<div class="fls-source-code">', html)
            self.assertIn('<div class="action-row">', html)
            self.assertIn('action="/online-scripts/refresh"', html)
            self.assertIn('id="onlineRefreshBtn"', html)
            self.assertIn('href="/online-scripts/source"', html)
            self.assertIn('href="/config"', html)
            self.assertIn('<h2 class="section-title">脚本列表，本地缓存</h2>', html)

    def test_online_script_doc_error_renders_escaped_message_card(self):
        with isolated_app() as (app, base_dir):
            cache_file = base_dir / "data" / "online_scripts_cache.json"
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(
                json.dumps(
                    [
                        {
                            "id": "demo",
                            "name": "Demo",
                            "type": "raw",
                            "link": "https://example.invalid/demo.py",
                            "doc_link": "https://example.invalid/<doc>.md",
                        }
                    ]
                ),
                encoding="utf-8",
            )

            with patch(
                "fls_manager.routes.online_scripts.docs.requests.get",
                side_effect=RuntimeError('<bad & "x">'),
            ):
                response = app.test_client().get(
                    "/online-scripts/doc/demo?mode=render",
                    headers={"X-Token": TOKEN},
                )

            html = response.get_data(as_text=True)

            self.assertEqual(response.status_code, 200)
            self.assertIn('style="color:#dc2626;font-weight:800;"', html)
            self.assertIn("文档加载失败：&lt;bad &amp; &quot;x&quot;&gt;", html)
            self.assertNotIn("<bad", html)

    def test_api_proxy_test_saved_missing_returns_404_json_without_network(self):
        with isolated_app() as (app, _base_dir):
            with patch(
                "fls_manager.routes.proxy.api.test_proxy_object"
            ) as test_proxy_object:
                response = app.test_client().get(
                    "/api/proxy/test/missing-proxy",
                    headers={"X-Token": TOKEN},
                )

            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.content_type, "application/json")
            self.assertEqual(
                response.get_json(),
                {
                    "ok": False,
                    "name": "",
                    "error": "代理不存在",
                },
            )
            test_proxy_object.assert_not_called()

    def test_api_proxy_quality_saved_missing_returns_404_json_without_network(self):
        with isolated_app() as (app, _base_dir):
            with patch(
                "fls_manager.routes.proxy.api.quality_proxy_object"
            ) as quality_proxy_object:
                response = app.test_client().get(
                    "/api/proxy/quality/missing-proxy?urls=https://example.invalid",
                    headers={"X-Token": TOKEN},
                )

            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.content_type, "application/json")
            self.assertEqual(
                response.get_json(),
                {
                    "ok": False,
                    "name": "",
                    "error": "代理不存在",
                },
            )
            quality_proxy_object.assert_not_called()

    def test_online_install_log_api_returns_stable_polling_fields(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.online_scripts.constants import (
                ONLINE_INSTALL_LOCK, ONLINE_INSTALL_RUNNING, persist_online_install,
            )

            ONLINE_INSTALL_RUNNING["install-1"] = {
                "id": "install-1",
                "script_id": "demo",
                "script_name": "Demo",
                "log_file": str(_base_dir / "log" / "online-script-install-demo-install-1.log"),
                "running": 1,
                "status": "安装中",
                "returncode": None,
                "error": "",
                "process": object(),
            }
            with ONLINE_INSTALL_LOCK:
                ONLINE_INSTALL_LOCK.claim("install-1")
                persist_online_install(ONLINE_INSTALL_RUNNING["install-1"])
            log_path = Path(ONLINE_INSTALL_RUNNING["install-1"]["log_file"])
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text("fixture output\n", encoding="utf-8")

            with patch(
                "fls_manager.routes.online_scripts.logs.tail_file",
                return_value="clone complete\ninstalling dependencies",
            ) as tail_file:
                response = app.test_client().get(
                    "/api/online-scripts/log/install-1?lines=1600",
                    headers={"X-Token": TOKEN},
                )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content_type, "application/json")
            self.assertEqual(
                response.get_json(),
                {
                    "ok": True,
                    "install_id": "install-1",
                    "install_error": "",
                    "state_url": "/api/online-scripts/log/install-1?state_only=1",
                    "running": True,
                    "status": "安装中",
                    "phase": "running",
                    "returncode": None,
                    "error": "",
                    "log_file": str(log_path),
                    "log": "clone complete\ninstalling dependencies",
                    "download_progress": {
                        "state": "unknown",
                        "kind": "unknown",
                        "downloaded_bytes": None,
                        "total_bytes": None,
                        "percent": None,
                        "updated_at": "",
                    },
                    "retry_parent_id": "",
                    "retry_child_id": "",
                    "retry_relation_error": "",
                },
            )
            tail_file.assert_called_once_with(str(log_path), 1600)

    def test_online_install_log_api_missing_returns_stable_polling_fields(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.online_scripts.constants import ONLINE_INSTALL_RUNNING

            self.assertNotIn("missing-install", ONLINE_INSTALL_RUNNING)

            with patch(
                "fls_manager.routes.online_scripts.logs.tail_file"
            ) as tail_file:
                response = app.test_client().get(
                    "/api/online-scripts/log/missing-install?lines=invalid",
                    headers={"X-Token": TOKEN},
                )

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.content_type, "application/json")
            self.assertEqual(
                response.get_json(),
                {
                    "ok": False,
                    "msg": "lines 必须为整数",
                    "running": False,
                    "status": "参数错误",
                    "returncode": None,
                    "error": "",
                    "log_file": "",
                    "log": "",
                },
            )
            tail_file.assert_not_called()
            self.assertNotIn("missing-install", ONLINE_INSTALL_RUNNING)

            response = app.test_client().get(
                "/api/online-scripts/log/missing-install",
                headers={"X-Token": TOKEN},
            )
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.get_json()["status"], "记录不存在")

    def test_online_install_log_api_invalid_lines_returns_json_error(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.online_scripts.constants import ONLINE_INSTALL_RUNNING

            info = {
                "id": "install-1",
                "script_id": "demo",
                "script_name": "Demo",
                "log_file": "/tmp/online-script-install-demo.log",
                "running": True,
                "status": "安装中",
                "returncode": None,
                "error": "",
                "process": object(),
            }
            ONLINE_INSTALL_RUNNING["install-1"] = info.copy()

            with patch(
                "fls_manager.routes.online_scripts.logs.tail_file"
            ) as tail_file:
                response = app.test_client().get(
                    "/api/online-scripts/log/install-1?lines=invalid",
                    headers={"X-Token": TOKEN},
                )

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.content_type, "application/json")
            self.assertEqual(
                response.get_json(),
                {
                    "ok": False,
                    "msg": "lines 必须为整数",
                    "running": False,
                    "status": "参数错误",
                    "returncode": None,
                    "error": "",
                    "log_file": "",
                    "log": "",
                },
            )
            tail_file.assert_not_called()
            self.assertEqual(ONLINE_INSTALL_RUNNING["install-1"], info)

    def test_online_install_registers_running_record_and_redirects_without_starting_thread(self):
        with isolated_app() as (app, base_dir):
            from fls_manager.online_scripts.constants import ONLINE_INSTALL_RUNNING

            item = {
                "id": "demo",
                "name": "Demo script",
                "type": "raw",
                "link": "https://example.invalid/demo.sh",
                "link_name": "demo.sh",
                "install": "",
            }
            target = base_dir / "scripts" / "demo.sh"

            with patch(
                "fls_manager.routes.online_scripts.install.get_online_script",
                return_value=item,
            ):
                with patch(
                    "fls_manager.routes.online_scripts.install.online_script_target",
                    return_value=target,
                ):
                    with patch(
                        "fls_manager.routes.online_scripts.install.start_install_thread"
                    ) as start_install_thread:
                        response = app.test_client().post(
                            "/online-scripts/install/demo",
                            data={"proxy_id": "", "force": "1"},
                            headers={"X-Token": TOKEN},
                        )

            self.assertEqual(response.status_code, 302)
            location = urlsplit(response.headers["Location"])
            self.assertEqual(location.path.rsplit("/", 1)[0], "/online-scripts/log")
            self.assertEqual(parse_qs(location.query), {"back": ["/online-scripts"]})

            install_id = location.path.rsplit("/", 1)[1]
            self.assertRegex(install_id, r"^[0-9a-f]{32}$")
            self.assertIn(install_id, ONLINE_INSTALL_RUNNING)
            info = ONLINE_INSTALL_RUNNING[install_id]
            self.assertEqual(info["script_id"], "demo")
            self.assertEqual(info["script_name"], "Demo script")
            self.assertTrue(info["running"])
            self.assertEqual(info["status"], "准备中")
            self.assertIsNone(info["returncode"])
            self.assertEqual(info["error"], "")
            self.assertIsNone(info["process"])
            self.assertTrue(info["log_file"].startswith(str(base_dir / "log")))

            start_install_thread.assert_called_once()
            self.assertEqual(
                start_install_thread.call_args.kwargs,
                {
                    "install_id": install_id,
                    "item": item,
                    "proxy_id": "",
                    "import_task": False,
                    "force": True,
                    "enable_task": False,
                    "selected_task_indexes": [],
                },
            )

    def test_online_install_worker_success_sets_completed_state_without_real_command(self):
        with isolated_app() as (_app, base_dir):
            from fls_manager.online_scripts.constants import ONLINE_INSTALL_RUNNING
            from fls_manager.online_scripts.install import install_worker

            install_id = "install-success"
            ONLINE_INSTALL_RUNNING[install_id] = {
                "id": install_id,
                "script_id": "demo",
                "script_name": "Demo script",
                "log_file": str(base_dir / "install.log"),
                "running": True,
                "status": "准备中",
                "returncode": None,
                "error": "",
                "process": None,
            }
            item = {
                "id": "demo",
                "name": "Demo script",
                "type": "raw",
                "link": "https://example.invalid/demo.sh",
                "link_name": "demo.sh",
                "install": "echo install",
                "task_cron": [{"name": "Demo task", "command": "task demo.sh"}],
            }

            with patch("fls_manager.online_scripts.install.append_log"):
                with patch(
                    "fls_manager.online_scripts.install.download_online_script_logged",
                    return_value=base_dir / "scripts" / "demo.sh",
                ) as download:
                    with patch(
                        "fls_manager.online_scripts.install.run_logged_command"
                    ) as run_command:
                        with patch(
                            "fls_manager.online_scripts.install.import_task_if_needed"
                        ) as import_tasks:
                            install_worker(
                                install_id,
                                item,
                                import_task=True,
                                enable_task=True,
                                selected_task_indexes=["1"],
                            )

            info = ONLINE_INSTALL_RUNNING[install_id]
            self.assertFalse(info["running"])
            self.assertEqual(info["status"], "已完成")
            self.assertEqual(info["returncode"], 0)
            self.assertEqual(info["error"], "")
            self.assertIsNone(info["process"])
            download.assert_called_once()
            import_tasks.assert_called_once()
            run_command.assert_called_once()
            self.assertEqual(run_command.call_args.args[0], ["sh", "-lc", "echo install"])

    def test_online_install_worker_failure_sets_failed_state_and_skips_command(self):
        with isolated_app() as (_app, base_dir):
            from fls_manager.online_scripts.constants import ONLINE_INSTALL_RUNNING
            from fls_manager.online_scripts.install import install_worker

            install_id = "install-failure"
            ONLINE_INSTALL_RUNNING[install_id] = {
                "id": install_id,
                "script_id": "demo",
                "script_name": "Demo script",
                "log_file": str(base_dir / "install.log"),
                "running": True,
                "status": "准备中",
                "returncode": None,
                "error": "",
                "process": None,
            }
            item = {
                "id": "demo",
                "name": "Demo script",
                "type": "raw",
                "link": "https://example.invalid/demo.sh",
                "link_name": "demo.sh",
                "install": "echo should-not-run",
            }

            with patch("fls_manager.online_scripts.install.append_log"):
                with patch(
                    "fls_manager.online_scripts.install.download_online_script_logged",
                    side_effect=RuntimeError("mock download failure"),
                ) as download:
                    with patch(
                        "fls_manager.online_scripts.install.run_logged_command"
                    ) as run_command:
                        install_worker(install_id, item)

            info = ONLINE_INSTALL_RUNNING[install_id]
            self.assertFalse(info["running"])
            self.assertEqual(info["status"], "失败")
            self.assertIsNone(info["returncode"])
            self.assertEqual(info["error"], "mock download failure")
            self.assertIsNone(info["process"])
            download.assert_called_once()
            run_command.assert_not_called()

    def test_online_install_worker_stop_sets_stopped_state_and_clears_stop_request(self):
        with isolated_app() as (_app, base_dir):
            from fls_manager.online_scripts.constants import (
                ONLINE_INSTALL_RUNNING,
                ONLINE_INSTALL_STOPPING,
            )
            from fls_manager.online_scripts.install import install_worker

            install_id = "install-stop"
            ONLINE_INSTALL_RUNNING[install_id] = {
                "id": install_id,
                "script_id": "demo",
                "script_name": "Demo script",
                "log_file": str(base_dir / "install.log"),
                "running": True,
                "status": "准备中",
                "returncode": None,
                "error": "",
                "process": None,
            }
            ONLINE_INSTALL_STOPPING.add(install_id)
            item = {
                "id": "demo",
                "name": "Demo script",
                "type": "raw",
                "link": "https://example.invalid/demo.sh",
                "link_name": "demo.sh",
                "install": "echo should-not-run",
            }

            with patch("fls_manager.online_scripts.install.append_log"):
                with patch(
                    "fls_manager.online_scripts.install.download_online_script_logged",
                    return_value=base_dir / "scripts" / "demo.sh",
                ) as download:
                    with patch(
                        "fls_manager.online_scripts.install.run_logged_command"
                    ) as run_command:
                        install_worker(install_id, item)

            info = ONLINE_INSTALL_RUNNING[install_id]
            self.assertFalse(info["running"])
            self.assertEqual(info["status"], "已停止")
            self.assertIsNone(info["returncode"])
            self.assertEqual(info["error"], "安装已停止")
            self.assertIsNone(info["process"])
            self.assertNotIn(install_id, ONLINE_INSTALL_STOPPING)
            download.assert_not_called()
            run_command.assert_not_called()

    def test_online_install_worker_timeout_is_terminal_and_persisted(self):
        with isolated_app() as (_app, base_dir):
            from fls_manager.online_scripts.constants import (
                ONLINE_INSTALL_JOBS_FILE,
                ONLINE_INSTALL_RUNNING,
            )
            from fls_manager.online_scripts.install import install_worker, InstallTimeout

            install_id = "install-timeout"
            ONLINE_INSTALL_RUNNING[install_id] = {
                "id": install_id,
                "script_id": "demo",
                "script_name": "Demo script",
                "log_file": str(base_dir / "install.log"),
                "running": True,
                "status": "准备中",
                "returncode": None,
                "error": "",
                "process": None,
            }
            item = {
                "id": "demo",
                "name": "Demo script",
                "type": "raw",
                "link": "https://example.invalid/demo.sh",
                "link_name": "demo.sh",
                "install": "echo should-not-run",
            }

            with patch("fls_manager.online_scripts.install.append_log"):
                with patch(
                    "fls_manager.online_scripts.install.download_online_script_logged",
                    side_effect=InstallTimeout("安装命令超时，超过 1 秒"),
                ):
                    install_worker(install_id, item)

            info = ONLINE_INSTALL_RUNNING[install_id]
            self.assertFalse(info["running"])
            self.assertEqual(info["status"], "超时")
            self.assertIsNone(info["returncode"])
            self.assertIn("超过 1 秒", info["error"])
            persisted = json.loads(ONLINE_INSTALL_JOBS_FILE.read_text(encoding="utf-8"))
            self.assertEqual(persisted[install_id]["status"], "超时")

    def test_online_install_restart_unknown_and_stop_api_have_distinct_results(self):
        with isolated_app() as (app, base_dir):
            from fls_manager.online_scripts.constants import (
                ONLINE_INSTALL_JOBS_FILE,
                ONLINE_INSTALL_RUNNING,
            )

            snapshot = {
                "id": "restart-install",
                "script_id": "demo",
                "script_name": "Demo",
                "log_file": str(base_dir / "log" / "restart-install.log"),
                "running": True,
                "status": "运行中",
                "start_time": 1,
                "returncode": None,
                "error": "",
                "updated_at": "2026-11-14 04:00:00",
            }
            ONLINE_INSTALL_JOBS_FILE.write_text(
                json.dumps({"restart-install": snapshot}, ensure_ascii=False),
                encoding="utf-8",
            )
            (base_dir / "log").mkdir(parents=True, exist_ok=True)
            (base_dir / "log" / "restart-install.log").write_text("restart fixture\n", encoding="utf-8")
            ONLINE_INSTALL_RUNNING.clear()
            client = app.test_client()

            response = client.get(
                "/api/online-scripts/log/restart-install?lines=20",
                headers={"X-Token": TOKEN},
            )
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            payload = response.get_json()
            self.assertFalse(payload["running"])
            self.assertEqual(payload["status"], "结果未知")
            self.assertIn("面板重启后无法确认", payload["error"])

            response = client.post(
                "/api/online-scripts/install-stop/restart-install",
                headers={"X-Token": TOKEN},
            )
            self.assertEqual(response.status_code, 409)
            self.assertIn("结果未知", response.get_json()["msg"])
            self.assertEqual(response.get_json()["install_id"], "restart-install")
            self.assertEqual(response.get_json()["status"], "结果未知")
            self.assertEqual(response.get_json()["state_url"], "/api/online-scripts/log/restart-install?state_only=1")

            response = client.get(
                "/api/online-scripts/log/does-not-exist",
                headers={"X-Token": TOKEN},
            )
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.get_json()["status"], "记录不存在")

    def test_online_install_duplicate_start_is_rejected_while_active(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.online_scripts.constants import (
                ONLINE_INSTALL_LOCK, ONLINE_INSTALL_RUNNING, persist_online_install,
            )

            ONLINE_INSTALL_RUNNING["active-install"] = {
                "id": "active-install",
                "script_id": "demo",
                "running": True,
            }
            with ONLINE_INSTALL_LOCK:
                ONLINE_INSTALL_LOCK.claim("active-install")
                persist_online_install(ONLINE_INSTALL_RUNNING["active-install"])
            item = {
                "id": "demo",
                "name": "Demo script",
                "type": "raw",
                "link": "https://example.invalid/demo.sh",
                "link_name": "demo.sh",
            }
            with patch(
                "fls_manager.routes.online_scripts.install.get_online_script",
                return_value=item,
            ), patch(
                "fls_manager.routes.online_scripts.install.start_install_thread"
            ) as start_install_thread:
                response = app.test_client().post(
                    "/online-scripts/install/demo",
                    data={"force": "1"},
                    headers={"X-Token": TOKEN},
                )

            self.assertEqual(response.status_code, 302)
            self.assertEqual(
                parse_qs(urlsplit(response.headers["Location"]).query),
                {"msg": ["该脚本正在安装中"]},
            )
            start_install_thread.assert_not_called()

    def test_online_install_stop_api_returns_success_for_active_job(self):
        with isolated_app() as (app, base_dir):
            from fls_manager.online_scripts.constants import (
                ONLINE_INSTALL_LOCK, ONLINE_INSTALL_RUNNING, persist_online_install,
            )

            ONLINE_INSTALL_RUNNING["stop-api-install"] = {
                "id": "stop-api-install",
                "script_id": "demo",
                "script_name": "Demo",
                "log_file": str(base_dir / "install.log"),
                "running": True,
                "status": "运行中",
                "returncode": None,
                "error": "",
                "process": None,
            }
            with ONLINE_INSTALL_LOCK:
                ONLINE_INSTALL_LOCK.claim("stop-api-install")
                persist_online_install(ONLINE_INSTALL_RUNNING["stop-api-install"])
            with patch("fls_manager.online_scripts.install.append_log"):
                with patch(
                    "fls_manager.online_scripts.install.terminate_install_process"
                ):
                    response = app.test_client().post(
                        "/api/online-scripts/install-stop/stop-api-install",
                        headers={"X-Token": TOKEN},
                    )

            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.get_json()["ok"])
            self.assertEqual(response.get_json()["install_id"], "stop-api-install")
            self.assertEqual(response.get_json()["status"], "停止中")
            self.assertTrue(response.get_json()["running"])
            self.assertEqual(response.get_json()["state_url"], "/api/online-scripts/log/stop-api-install?state_only=1")
            self.assertEqual(
                ONLINE_INSTALL_RUNNING["stop-api-install"]["status"], "停止中"
            )

    def test_about_job_log_invalid_lines_returns_json_error(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.routes.about.state import ABOUT_JOBS

            info = {
                "id": "job-1",
                "running": True,
                "status": "运行中",
                "updated_at": "2026-07-14 11:00:00",
                "log_file": "/tmp/about-job.log",
            }
            ABOUT_JOBS["job-1"] = info.copy()

            with patch("fls_manager.routes.about.jobs.tail_file") as tail_file:
                response = app.test_client().get(
                    "/api/about/job-log/job-1?lines=invalid",
                    headers={"X-Token": TOKEN},
                )

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.content_type, "application/json")
            self.assertEqual(
                response.get_json(),
                {
                    "ok": False,
                    "msg": "lines 必须为整数",
                    "running": False,
                    "status": "参数错误",
                    "updated_at": "-",
                    "log": "",
                },
            )
            tail_file.assert_not_called()
            self.assertEqual(ABOUT_JOBS["job-1"], info)

    def test_deps_install_log_invalid_lines_returns_json_error(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager.state import DEPS_RUNNING

            info = {
                "package": "demo",
                "log_file": "/tmp/deps-install-demo.log",
                "finished": False,
                "returncode": None,
                "process": object(),
            }
            DEPS_RUNNING["install-1"] = info.copy()

            with patch(
                "fls_manager.routes.deps.is_deps_install_running"
            ) as is_deps_install_running:
                with patch("fls_manager.routes.deps.tail_file") as tail_file:
                    response = app.test_client().get(
                        "/api/deps/install-log/install-1?lines=invalid",
                        headers={"X-Token": TOKEN},
                    )

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.content_type, "application/json")
            self.assertEqual(
                response.get_json(),
                {
                    "ok": False,
                    "msg": "lines 必须为整数",
                    "running": False,
                    "log": "",
                },
            )
            is_deps_install_running.assert_not_called()
            tail_file.assert_not_called()
            self.assertEqual(DEPS_RUNNING["install-1"], info)


if __name__ == "__main__":
    unittest.main()
