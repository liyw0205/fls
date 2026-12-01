import contextlib
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


@contextlib.contextmanager
def task_source():
    calls = []
    raw = json.dumps([{"name": "Remote", "command": "echo remote", "cron": ""}]).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, name="task-receipt-fixture")
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/tasks.json", calls
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)
        if worker.is_alive():
            raise AssertionError("task source fixture did not finish")


class NativeOnlineTaskReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    operation_id = "b" * 32
    refresh_id = "c" * 32
    prefix = "/api/online-scripts/"

    def headers(self, app):
        return {"X-Token": TOKEN, "X-FLS-Installation": app.config["NATIVE_INSTALLATION"]["installation_id"]}

    def item(self, task_link="https://fixture.invalid/tasks.json"):
        return {"id": "demo", "name": "Private demo", "type": "raw", "link": "https://fixture.invalid/demo.sh",
                "task_link": task_link, "task_cron": [{"name": "Daily", "command": "echo private", "cron": ""}]}

    def route(self, action):
        routes = {"import_tasks": "import-tasks/demo", "import_confirm": "import-tasks-confirm/" + self.operation_id,
                  "import_reload": "import-tasks-reload/" + self.operation_id,
                  "import_archive": "import-tasks-archive/" + self.operation_id,
                  "task_link": "task-link/demo", "refresh_task_link": "refresh-task-link/" + self.refresh_id + "/task-link/demo",
                  "task_link_confirm": "task-link-confirm/" + self.operation_id,
                  "task_link_archive": "task-link-archive/" + self.operation_id}
        return self.prefix + routes[action]

    def body(self, action, request_id=None):
        from fls_manager.online_scripts.constants import online_refresh_task_link_request_id
        body = {"request_id": request_id or self.request_id, "record_result": True}
        if action == "import_tasks":
            body.update(task_indexes=["1"], enable_task=True)
        elif action in ("task_link", "refresh_task_link"):
            body["proxy_id"] = ""
            if action == "refresh_task_link":
                body["task_link_request_id"] = online_refresh_task_link_request_id(self.refresh_id, "demo")
        elif action in ("import_archive", "task_link_archive"):
            body["acknowledge"] = "archive"
        return body

    def original(self, app, request_id=None):
        result = app.test_client().get(self.prefix + "task-action-requests/" + (request_id or self.request_id), headers=self.headers(app))
        self.assertEqual(result.status_code, 200, result.json)
        return result.json["receipt"]

    def interrupted_import(self, app, *, after=True):
        from fls_manager import models, storage
        from fls_manager.online_scripts import tasks
        real = storage._write_json_unlocked

        def write(path, data):
            if path == models.TASK_FILE:
                if after:
                    real(path, data)
                raise OSError("task publication acknowledgement lost")
            return real(path, data)

        with patch.object(storage, "_write_json_unlocked", side_effect=write), patch.object(tasks, "reload_scheduler"):
            result = app.test_client().post(self.prefix + "import-tasks/demo", headers=self.headers(app),
                json={"request_id": self.operation_id, "task_indexes": ["1"], "enable_task": True})
        self.assertEqual(result.status_code, 503, result.json)

    def pending_import(self, app):
        from fls_manager.online_scripts import tasks
        with patch.object(tasks, "reload_scheduler", side_effect=RuntimeError("fixture scheduler failure")):
            result = app.test_client().post(self.prefix + "import-tasks/demo", headers=self.headers(app),
                json={"request_id": self.operation_id, "task_indexes": ["1"], "enable_task": True})
        self.assertEqual(result.status_code, 503, result.json)

    def interrupted_link(self, app, *, after=False):
        from fls_manager.online_scripts import source
        from fls_manager.routes.online_scripts import task_link
        real = source.save_online_script_cache

        def publish(items):
            if after:
                real(items)
            raise OSError("cache publication acknowledgement lost")

        with patch.object(source, "save_online_script_cache", side_effect=publish), \
                patch.object(task_link, "fetch_task_link_tasks", return_value=[{"name": "Remote", "command": "echo remote"}]):
            result = app.test_client().post(self.prefix + "task-link/demo", headers=self.headers(app),
                json={"request_id": self.operation_id, "proxy_id": ""})
        self.assertEqual(result.status_code, 503, result.json)

    def seed(self, app, action, *, after=True, task_link_url=None):
        from fls_manager.online_scripts import constants, source
        item = self.item(task_link_url) if task_link_url else self.item()
        source.save_online_script_cache([item])
        if action == "import_confirm":
            self.interrupted_import(app, after=after)
        elif action in ("import_reload", "import_archive"):
            self.pending_import(app)
        elif action in ("task_link_confirm", "task_link_archive"):
            self.interrupted_link(app, after=after)
        elif action == "refresh_task_link":
            constants.update_online_refresh_state(id="d" * 32, request_id=self.refresh_id, proxy_id="", running=False,
                status="部分完成", cache_published=True, task_link_failures=[{
                    "script_id": "demo", "name": "Demo", "task_link": item["task_link"],
                    "error": "upstream timeout", "proxy_id": ""}])

    def assert_readonly_after_history_changes(self, app, root, receipt):
        from fls_manager import online_task_actions as actions
        from fls_manager.online_scripts import constants, source
        from fls_manager.routes.online_scripts import install_select, task_link
        path = root / ".online_task_actions" / (self.request_id + ".json")
        before = path.read_bytes()
        constants.ONLINE_TASK_IMPORT_REQUESTS_FILE.unlink(missing_ok=True)
        source.ONLINE_TASK_LINK_REQUESTS_FILE.unlink(missing_ok=True)
        constants.ONLINE_REFRESH_STATE_FILE.unlink(missing_ok=True)
        constants.ONLINE_REFRESH_HISTORY_FILE.unlink(missing_ok=True)
        source.save_online_script_cache([])
        with patch.object(actions, "_write", side_effect=AssertionError("writer")), \
                patch.object(install_select, "get_online_task_import_request", side_effect=AssertionError("history")), \
                patch.object(install_select, "reload_scheduler", side_effect=AssertionError("reload")), \
                patch.object(task_link, "_task_link_status_record", side_effect=AssertionError("current")), \
                patch.object(task_link, "fetch_task_link_tasks", side_effect=AssertionError("fetch")), \
                patch.object(task_link, "merge_task_link_tasks", side_effect=AssertionError("merge")):
            self.assertEqual(self.original(app), receipt)
        self.assertEqual(path.read_bytes(), before)

    def test_import_distinguishes_published_applied_unchanged_and_scheduler_failure(self):
        for mode in ("applied", "pending", "unchanged"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import models
                from fls_manager.online_scripts import tasks
                from fls_manager.routes.online_scripts import install_select
                self.seed(app, "import_tasks")
                if mode == "unchanged":
                    with patch.object(tasks, "reload_scheduler"):
                        old = app.test_client().post(self.prefix + "import-tasks/demo", headers=self.headers(app),
                            json={"request_id": self.operation_id, "task_indexes": ["1"], "enable_task": True})
                    self.assertEqual(old.status_code, 200)
                with patch.object(tasks, "reload_scheduler", side_effect=RuntimeError("fixture failed") if mode == "pending" else None) as reload:
                    result = app.test_client().post(self.route("import_tasks"), json=self.body("import_tasks"), headers=self.headers(app))
                    self.assertEqual(result.status_code, 503 if mode == "pending" else 409 if mode == "unchanged" else 200, result.json)
                    receipt = result.json["receipt"]
                    self.assertEqual(receipt["status"], {"applied": "imported", "pending": "scheduler_pending", "unchanged": "unchanged"}[mode])
                    self.assertEqual(receipt["scheduler"], {"applied": "applied", "pending": "failed", "unchanged": "not_attempted"}[mode])
                    self.assertEqual(len(models.load_tasks()), 1)
                    self.assertEqual(reload.call_count, 0 if mode == "unchanged" else 1)
                    with patch.object(install_select, "_submit_online_task_import", side_effect=AssertionError("replay")):
                        same = app.test_client().post(self.route("import_tasks"), json=self.body("import_tasks"), headers=self.headers(app))
                    self.assertEqual(same.json["receipt"], receipt)
                self.assert_readonly_after_history_changes(app, root, receipt)

    def test_import_confirmation_freezes_actual_publication_observation(self):
        for after in (False, True):
            with self.subTest(after=after), isolated_app() as (app, root):
                from fls_manager.routes.online_scripts import install_select
                self.seed(app, "import_confirm", after=after)
                with patch.object(install_select, "reload_scheduler", side_effect=AssertionError("reload")):
                    result = app.test_client().post(self.route("import_confirm"), json=self.body("import_confirm"), headers=self.headers(app))
                self.assertEqual(result.status_code, 200, result.json)
                receipt = result.json["receipt"]
                self.assertEqual(receipt["publication"], "published" if after else "not_published")
                self.assertEqual(receipt["scheduler"], "not_attempted")
                self.assert_readonly_after_history_changes(app, root, receipt)

    def test_reload_records_actual_application_even_when_mutable_receipt_is_lost(self):
        for fail_old in (False, True):
            with self.subTest(fail_old=fail_old), isolated_app() as (app, root):
                from fls_manager.routes.online_scripts import install_select
                self.seed(app, "import_reload")
                with contextlib.ExitStack() as stack:
                    reload = stack.enter_context(patch.object(install_select, "reload_scheduler"))
                    if fail_old:
                        stack.enter_context(patch.object(install_select, "persist_online_task_import_request", side_effect=OSError("old receipt lost")))
                    result = app.test_client().post(self.route("import_reload"), json=self.body("import_reload"), headers=self.headers(app))
                reload.assert_called_once()
                self.assertEqual(result.status_code, 503 if fail_old else 200, result.json)
                receipt = result.json["receipt"]
                self.assertEqual((receipt["status"], receipt["scheduler"]), ("applied", "applied"))
                self.assert_readonly_after_history_changes(app, root, receipt)

    def test_both_archives_freeze_and_do_not_undo_tasks_or_cache(self):
        for action in ("import_archive", "task_link_archive"):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import models
                from fls_manager.online_scripts import source
                self.seed(app, action)
                tasks = models.TASK_FILE.read_bytes() if models.TASK_FILE.exists() else None
                cache = source.ONLINE_SCRIPT_CACHE_FILE.read_bytes()
                result = app.test_client().post(self.route(action), json=self.body(action), headers=self.headers(app))
                self.assertEqual(result.status_code, 200, result.json)
                receipt = result.json["receipt"]
                self.assertEqual(receipt["status"], "archived")
                self.assertEqual(models.TASK_FILE.read_bytes() if models.TASK_FILE.exists() else None, tasks)
                self.assertEqual(source.ONLINE_SCRIPT_CACHE_FILE.read_bytes(), cache)
                again = app.test_client().post(self.route(action), json=self.body(action, "e" * 32), headers=self.headers(app))
                self.assertEqual(again.json["receipt"]["code"], "legacy_request_exists")
                self.assert_readonly_after_history_changes(app, root, receipt)

    def test_real_http_task_sources_preserve_deterministic_refresh_identity(self):
        for action in ("task_link", "refresh_task_link"):
            with self.subTest(action=action), isolated_app() as (app, root), task_source() as (url, calls):
                from fls_manager.online_scripts import constants, source
                from fls_manager.routes.online_scripts import task_link
                self.seed(app, action, task_link_url=url)
                body = self.body(action)
                result = app.test_client().post(self.route(action), json=body, headers=self.headers(app))
                self.assertEqual(result.status_code, 200, result.json)
                receipt = result.json["receipt"]
                self.assertEqual(receipt["status"], "synchronized")
                self.assertEqual(receipt["operation_request_id"], body.get("task_link_request_id", self.request_id))
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(source.load_online_script_cache()[0]["task_cron"]), 2)
                with patch.object(task_link, "_submit_task_link", side_effect=AssertionError("resubmit")):
                    same = app.test_client().post(self.route(action), json=body, headers=self.headers(app))
                self.assertEqual(same.json["receipt"], receipt)
                legacy = app.test_client().post(self.route(action), json={"request_id": receipt["operation_request_id"], "proxy_id": ""}, headers=self.headers(app))
                self.assertEqual(legacy.status_code, 409, legacy.json)
                self.assertTrue(legacy.json["original_result_required"])
                self.assert_readonly_after_history_changes(app, root, receipt)
                self.assertEqual(len(calls), 1)

    def test_task_link_confirmation_freezes_merged_and_not_merged(self):
        for after in (False, True):
            with self.subTest(after=after), isolated_app() as (app, root):
                self.seed(app, "task_link_confirm", after=after)
                result = app.test_client().post(self.route("task_link_confirm"), json=self.body("task_link_confirm"), headers=self.headers(app))
                self.assertEqual(result.status_code, 200, result.json)
                receipt = result.json["receipt"]
                self.assertEqual(receipt["publication"], "merged" if after else "not_merged")
                self.assertEqual(receipt["scheduler"], "not_applicable")
                self.assert_readonly_after_history_changes(app, root, receipt)

    def test_all_eight_actions_fail_before_dispatch_and_preserve_unknown_after_terminal_failure(self):
        for action in ("import_tasks", "import_confirm", "import_reload", "import_archive",
                       "task_link", "refresh_task_link", "task_link_confirm", "task_link_archive"):
            for terminal in (False, True):
                with self.subTest(action=action, terminal=terminal), isolated_app() as (app, _):
                    from fls_manager import online_task_actions as actions
                    from fls_manager.online_scripts import tasks
                    from fls_manager.routes.online_scripts import task_link
                    self.seed(app, action)
                    real = actions._write

                    def write(row, key, **kwargs):
                        if (row["state"] == "finished") == terminal:
                            raise OSError("fixture immutable receipt failure")
                        return real(row, key, **kwargs)

                    with patch.object(actions, "_write", side_effect=write), patch.object(tasks, "reload_scheduler") as reload, \
                            patch.object(task_link, "fetch_task_link_tasks", return_value=[{"name": "Remote", "command": "echo remote"}]) as fetch:
                        result = app.test_client().post(self.route(action), json=self.body(action), headers=self.headers(app))
                    self.assertEqual(result.status_code, 503, result.json)
                    if terminal:
                        self.assertEqual(result.json["receipt"]["state"], "unknown")
                        self.assertEqual(self.original(app)["code"], "interrupted")
                        with patch.object(task_link, "fetch_task_link_tasks", side_effect=AssertionError("replay fetch")), \
                                patch.object(tasks, "reload_scheduler", side_effect=AssertionError("replay reload")):
                            repeated = app.test_client().post(self.route(action), json=self.body(action), headers=self.headers(app))
                        self.assertEqual(repeated.json["receipt"], self.original(app))
                    else:
                        self.assertNotIn("receipt", result.json)
                        reload.assert_not_called()
                        fetch.assert_not_called()

    def test_refresh_explicit_retry_uses_new_action_and_keeps_old_failure(self):
        with isolated_app() as (app, _):
            from fls_manager.routes.online_scripts import task_link
            self.seed(app, "refresh_task_link")
            body = self.body("refresh_task_link")
            with patch.object(task_link, "fetch_task_link_tasks", side_effect=RuntimeError("source offline")) as fetch:
                failed = app.test_client().post(self.route("refresh_task_link"), json=body, headers=self.headers(app))
                repeated = app.test_client().post(self.route("refresh_task_link"), json=body, headers=self.headers(app))
            fetch.assert_called_once()
            receipt = failed.json["receipt"]
            self.assertEqual(receipt["publication"], "not_merged")
            self.assertEqual(repeated.json["receipt"], receipt)
            with patch.object(task_link, "fetch_task_link_tasks", return_value=[{"name": "Remote", "command": "echo remote"}]) as fetch:
                retried = app.test_client().post(self.route("refresh_task_link"), json=self.body("refresh_task_link", "e" * 32), headers=self.headers(app))
            self.assertEqual(retried.status_code, 200, retried.json)
            fetch.assert_called_once()
            self.assertEqual(retried.json["receipt"]["operation_request_id"], receipt["operation_request_id"])
            self.assertEqual(self.original(app), receipt)

    def test_same_import_id_has_one_http_dispatch(self):
        with isolated_app() as (app, _):
            from fls_manager.online_scripts import tasks
            self.seed(app, "import_tasks")
            with patch.object(tasks, "reload_scheduler") as reload, ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(lambda _: app.test_client().post(self.route("import_tasks"),
                    json=self.body("import_tasks"), headers=self.headers(app)), range(3)))
            self.assertTrue(all(result.status_code == 200 for result in results), [r.json for r in results])
            reload.assert_called_once()
            self.assertEqual(self.original(app)["status"], "imported")

    def test_legacy_success_and_failed_records_cannot_be_resubmitted_as_new_import(self):
        for pending in (False, True):
            with self.subTest(pending=pending), isolated_app() as (app, _):
                from fls_manager.online_scripts import tasks
                from fls_manager.routes.online_scripts import install_select
                self.seed(app, "import_tasks")
                if pending:
                    self.interrupted_import(app, after=False)
                else:
                    with patch.object(tasks, "reload_scheduler"):
                        app.test_client().post(self.prefix + "import-tasks/demo", headers=self.headers(app),
                            json={"request_id": self.operation_id, "task_indexes": ["1"], "enable_task": True})
                with patch.object(install_select, "import_task_if_needed", side_effect=AssertionError("reimport")):
                    result = app.test_client().post(self.route("import_tasks"), json=self.body("import_tasks", self.operation_id), headers=self.headers(app))
                self.assertEqual(result.json["receipt"]["code"], "legacy_request_exists")

    def test_strict_bodies_identity_and_authentication(self):
        with isolated_app() as (app, root):
            client, path = app.test_client(), self.route("import_tasks")
            self.assertEqual(client.post(path, json=self.body("import_tasks")).status_code, 400)
            self.assertEqual(client.post(path, json=self.body("import_tasks"), headers={"X-Token": "invalid"}).status_code, 400)
            self.assertEqual(client.post(path, json=self.body("import_tasks"), headers={"X-Token": TOKEN}).status_code, 400)
            headers = self.headers(app)
            for body in ({**self.body("import_tasks"), "extra": "no"},
                         {**self.body("import_tasks"), "enable_task": 1},
                         {**self.body("import_tasks"), "task_indexes": []},
                         {**self.body("import_tasks"), "task_indexes": ["1", "1"]},
                         {**self.body("import_tasks"), "record_result": False}):
                self.assertEqual(client.post(path, json=body, headers=headers).status_code, 400)
            self.assertEqual(client.post(path + "?retry=1", json=self.body("import_tasks"), headers=headers).status_code, 400)
            self.assertEqual(client.post(path, data='{"request_id":"a","request_id":"b"}', content_type="application/json", headers=headers).status_code, 400)
            self.assertEqual(client.post(path, json={**self.body("import_tasks"), "padding": " " * 16385}, headers=headers).status_code, 413)
            bad = {**self.body("refresh_task_link"), "task_link_request_id": "f" * 32}
            self.assertEqual(client.post(self.route("refresh_task_link"), json=bad, headers=headers).status_code, 409)
            self.assertFalse((root / ".online_task_actions").exists())

    def test_cookie_auth_csrf_and_installation_changes_never_dispatch(self):
        with isolated_app() as (app, root):
            from fls_manager.online_scripts import tasks
            client, path, body = app.test_client(), self.route("import_tasks"), self.body("import_tasks")
            with client.session_transaction() as session:
                session.update(csrf_token="fixture")
            self.assertEqual(client.post(path, json=body, headers={"X-CSRF-Token": "fixture"}).status_code, 401)
            with client.session_transaction() as session:
                session.update(token=TOKEN, token_expire_at=4102444800, security_verified=True)
            installation = self.headers(app)["X-FLS-Installation"]
            self.assertEqual(client.post(path, json=body, headers={"X-FLS-Installation": installation}).status_code, 400)
            self.assertEqual(client.post(path, json=body, headers={**self.headers(app), "X-FLS-Installation": "f" * 32}).status_code, 409)
            self.assertFalse((root / ".online_task_actions").exists())
            self.seed(app, "import_tasks")
            with patch.object(tasks, "reload_scheduler") as reload:
                good = client.post(path, json=body, headers={"X-CSRF-Token": "fixture", "X-FLS-Installation": installation})
            self.assertEqual(good.status_code, 200, good.json)
            reload.assert_called_once()

    def test_legacy_large_json_selection_is_not_restricted_by_new_receipt_limit(self):
        with isolated_app() as (app, root):
            body = {"request_id": self.request_id, "task_indexes": ["1"] * 6000, "enable_task": False}
            self.assertGreater(len(json.dumps(body)), 16384)
            result = app.test_client().post(self.route("import_tasks"), json=body, headers=self.headers(app))
            self.assertEqual(result.status_code, 404, result.json)
            self.assertFalse((root / ".online_task_actions").exists())

    def test_successful_import_and_link_survive_lost_legacy_completion_receipts(self):
        for action in ("import_tasks", "task_link"):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager.online_scripts import tasks
                from fls_manager.routes.online_scripts import install_select, task_link
                self.seed(app, action)
                module = install_select if action == "import_tasks" else task_link
                name = "persist_online_task_import_request" if action == "import_tasks" else "persist_task_link_request"
                real = getattr(module, name)

                def persist(row):
                    if row["state"] == "completed":
                        raise OSError("completion receipt lost")
                    return real(row)

                with patch.object(module, name, side_effect=persist), patch.object(tasks, "reload_scheduler"), \
                        patch.object(task_link, "fetch_task_link_tasks", return_value=[{"name": "Remote", "command": "echo remote"}]):
                    result = app.test_client().post(self.route(action), json=self.body(action), headers=self.headers(app))
                self.assertEqual(result.status_code, 503, result.json)
                receipt = result.json["receipt"]
                self.assertEqual(receipt["status"], "imported" if action == "import_tasks" else "synchronized")
                self.assert_readonly_after_history_changes(app, root, receipt)

    def test_ambiguous_task_and_cache_publications_remain_unknown_without_inference(self):
        for action in ("import_tasks", "task_link"):
            for after in (False, True):
                with self.subTest(action=action, after=after), isolated_app() as (app, root):
                    from fls_manager import models, storage
                    from fls_manager.online_scripts import source, tasks
                    from fls_manager.routes.online_scripts import task_link
                    self.seed(app, action)
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(patch.object(tasks, "reload_scheduler"))
                        if action == "import_tasks":
                            real = storage._write_json_unlocked

                            def publish(path, data):
                                if path == models.TASK_FILE:
                                    if after:
                                        real(path, data)
                                    raise OSError("publication ambiguous")
                                return real(path, data)

                            stack.enter_context(patch.object(storage, "_write_json_unlocked", side_effect=publish))
                        else:
                            real = source.save_online_script_cache

                            def publish(data):
                                if after:
                                    real(data)
                                raise OSError("publication ambiguous")

                            stack.enter_context(patch.object(source, "save_online_script_cache", side_effect=publish))
                            stack.enter_context(patch.object(task_link, "fetch_task_link_tasks", return_value=[{"name": "Remote", "command": "echo remote"}]))
                        result = app.test_client().post(self.route(action), json=self.body(action), headers=self.headers(app))
                    self.assertEqual(result.status_code, 503, result.json)
                    receipt = result.json["receipt"]
                    self.assertEqual((receipt["status"], receipt["publication"], receipt["scheduler"]), ("unknown", "unknown", "unknown"))
                    self.assert_readonly_after_history_changes(app, root, receipt)

    def test_legacy_submission_already_entered_cannot_claim_after_native_registration(self):
        for action in ("import_tasks", "task_link"):
            with self.subTest(action=action), isolated_app() as (app, _):
                from fls_manager import online_task_actions as actions
                from fls_manager.online_scripts import tasks
                from fls_manager.routes.online_scripts import install_select, task_link
                self.seed(app, action)
                module = install_select if action == "import_tasks" else task_link
                name = "claim_online_task_import_request" if action == "import_tasks" else "claim_task_link_request"
                real = getattr(module, name)
                entered, release = threading.Event(), threading.Event()
                results = []

                def claim(row):
                    if not actions.recorded_submission(row["request_id"]):
                        entered.set()
                        if not release.wait(10):
                            raise TimeoutError("legacy fixture was not released")
                    return real(row)

                legacy_body = {key: value for key, value in self.body(action).items() if key != "record_result"}
                with patch.object(module, name, side_effect=claim), patch.object(tasks, "reload_scheduler") as reload, \
                        patch.object(task_link, "fetch_task_link_tasks", return_value=[{"name": "Remote", "command": "echo remote"}]) as fetch:
                    worker = threading.Thread(target=lambda: results.append(app.test_client().post(self.route(action),
                        json=legacy_body, headers=self.headers(app))), name="legacy-task-claim-fixture")
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(5))
                        native = app.test_client().post(self.route(action), json=self.body(action), headers=self.headers(app))
                        self.assertEqual(native.status_code, 200, native.json)
                    finally:
                        release.set()
                        worker.join(10)
                        self.assertFalse(worker.is_alive())
                self.assertEqual(len(results), 1)
                self.assertIn(results[0].status_code, (409, 500))
                self.assertEqual(reload.call_count, 1 if action == "import_tasks" else 0)
                self.assertEqual(fetch.call_count, 1 if action == "task_link" else 0)

    def test_interrupted_refresh_registration_keeps_legacy_id_reserved(self):
        with isolated_app() as (app, root):
            from fls_manager import online_task_actions as actions
            from fls_manager.routes.online_scripts import task_link
            self.seed(app, "refresh_task_link")
            body = self.body("refresh_task_link")
            real = actions._write

            def write(row, key, *, reservation=False):
                if not reservation:
                    raise OSError("primary registration failed")
                return real(row, key, reservation=True)

            with patch.object(actions, "_write", side_effect=write), patch.object(task_link, "fetch_task_link_tasks") as fetch:
                failed = app.test_client().post(self.route("refresh_task_link"), json=body, headers=self.headers(app))
            self.assertEqual(failed.status_code, 503)
            fetch.assert_not_called()
            self.assertEqual(app.test_client().get(self.prefix + "task-action-requests/" + self.request_id, headers=self.headers(app)).status_code, 404)
            marker = root / ".online_task_actions" / ("operation-" + body["task_link_request_id"] + ".json")
            self.assertTrue(marker.exists())
            with patch.object(task_link, "fetch_task_link_tasks", side_effect=AssertionError("legacy replay")):
                blocked = app.test_client().post(self.route("refresh_task_link"), json={"request_id": body["task_link_request_id"], "proxy_id": ""}, headers=self.headers(app))
            self.assertEqual(blocked.status_code, 409, blocked.json)

    def test_legacy_reload_without_publication_evidence_does_not_claim_tasks_published(self):
        with isolated_app() as (app, _):
            from fls_manager.online_scripts import constants, source, tasks
            from fls_manager.routes.online_scripts import install_select
            self.seed(app, "import_tasks")
            constants.persist_online_task_import_request({"request_id": self.operation_id, "script_id": "demo",
                "expected_version": tasks.online_task_import_version(source.load_online_script_cache()[0]),
                "selected_task_indexes": ["1"], "enable_task": True, "state": "scheduler_pending",
                "message": "legacy missing publication evidence", "scheduler_reload_error": "", "updated_at": "old"})
            with patch.object(install_select, "reload_scheduler") as reload:
                result = app.test_client().post(self.route("import_reload"), json=self.body("import_reload"), headers=self.headers(app))
            self.assertEqual(result.status_code, 200, result.json)
            reload.assert_called_once()
            self.assertEqual(result.json["receipt"]["scheduler"], "applied")
            self.assertEqual(result.json["receipt"]["publication"], "unknown")
