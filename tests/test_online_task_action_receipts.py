import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class OnlineTaskActionReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    operation_id = "b" * 32
    refresh_id = "c" * 32
    endpoint = "/api/online-scripts/task-action-requests/" + request_id

    def binding(self, action):
        return (self.request_id if action in ("import_tasks", "task_link") else self.operation_id,
                self.refresh_id if action == "refresh_task_link" else None)

    def test_all_outcomes_freeze_bindings_and_do_not_store_task_inputs(self):
        with isolated_app() as (app, root):
            from fls_manager import online_task_actions as actions
            index = 1
            for action in actions.ACTIONS:
                for outcome in actions._OUTCOMES[action]:
                    with self.subTest(action=action, outcome=outcome):
                        request_id = f"{index:032x}"
                        index += 1
                        operation, refresh = self.binding(action)
                        if action in ("import_tasks", "task_link"):
                            operation = request_id
                        data = {"task": "private-command", "proxy": "private-credential"}
                        context, created = actions.prepare(request_id, action, operation, refresh, data, app.secret_key)
                        self.assertTrue(created)
                        self.assertEqual(actions.original_result(request_id, app.secret_key)["state"], "unknown")
                        actions.finish(context, *outcome)
                        path = root / ".online_task_actions" / (request_id + ".json")
                        before = path.read_bytes()
                        self.assertNotIn(b"private", before)
                        self.assertNotIn(app.secret_key.encode(), before)
                        receipt = actions.original_result(request_id, app.secret_key)
                        self.assertEqual(set(receipt), {"request_id", "kind", "action", "state", "status",
                            "operation_request_id", "refresh_request_id", "publication", "scheduler", "code"})
                        self.assertEqual(tuple(receipt[k] for k in ("status", "publication", "scheduler", "code")), outcome)
                        self.assertFalse(actions.prepare(request_id, action, operation, refresh, data, app.secret_key)[1])
                        with self.assertRaises(actions.TaskActionError):
                            actions.finish(context, "unknown", "unknown", "unknown", "operation_unavailable")
                        self.assertEqual(path.read_bytes(), before)

    def test_original_and_capability_gets_never_take_writer_or_read_current_state(self):
        with isolated_app() as (app, root):
            from fls_manager import online_task_actions as actions
            from fls_manager.routes.online_scripts import install_select, task_link
            client, headers = app.test_client(), {"X-Token": TOKEN}
            self.assertEqual(client.get(self.endpoint).status_code, 401)
            with patch.object(actions, "_locked", side_effect=AssertionError("writer")), \
                    patch.object(install_select, "get_online_task_import_request", side_effect=AssertionError("import")), \
                    patch.object(task_link, "_task_link_status_record", side_effect=AssertionError("current cache")):
                self.assertEqual(client.get(self.endpoint, headers=headers).status_code, 404)
                caps = client.get("/api/online-scripts/task-action-capabilities", headers=headers)
            self.assertEqual(caps.json["capabilities"], {"version": 1, "original_results": True,
                "actions": list(actions.ACTIONS), "max_records": 4096, "max_record_bytes": 16384, "automatic_expiry": False})
            self.assertFalse((root / ".online_task_actions").exists())
            self.assertFalse((root / ".online_task_actions.lock").exists())
            context, _ = actions.prepare(self.request_id, "import_tasks", self.request_id, None, {}, app.secret_key)
            actions.finish(context, "imported", "published", "applied", "tasks_imported")
            with actions._locked():
                result = client.get(self.endpoint, headers=headers)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            for path in (self.endpoint + "?repair=1", "/api/online-scripts/task-action-capabilities?fresh=1"):
                self.assertEqual(client.get(path, headers=headers).status_code, 400)

    def test_thread_and_process_claims_are_unique(self):
        with isolated_app() as (app, _):
            from fls_manager import online_task_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                claims = list(pool.map(lambda _: actions.prepare(self.request_id, "import_tasks",
                    self.request_id, None, {}, app.secret_key)[1], range(4)))
            self.assertEqual(claims.count(True), 1)
            code = ("import os\nfrom fls_manager.online_task_actions import prepare\n"
                    "print(int(prepare('b'*32,'task_link','b'*32,None,{},os.environ['FLS_SECRET_KEY'])[1]))\n")
            children = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True) for _ in range(2)]
            try:
                outputs = [child.communicate(timeout=20) for child in children]
                for child, (_, errors) in zip(children, outputs):
                    self.assertEqual(child.returncode, 0, errors)
                self.assertEqual(sorted(out.strip() for out, _ in outputs), ["0", "1"])
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=5)

    def test_changed_intent_and_impossible_bindings_are_rejected(self):
        with isolated_app() as (app, _):
            from fls_manager import online_task_actions as actions
            actions.prepare(self.request_id, "import_confirm", self.operation_id, None, {"selection": 1}, app.secret_key)
            for action, operation, refresh, data in (
                ("import_confirm", self.operation_id, None, {"selection": 2}),
                ("import_reload", self.operation_id, None, {"selection": 1}),
                ("import_confirm", self.refresh_id, None, {"selection": 1}),
            ):
                with self.subTest(action=action), self.assertRaises(actions.TaskActionError) as raised:
                    actions.prepare(self.request_id, action, operation, refresh, data, app.secret_key)
                self.assertEqual(raised.exception.status, 409)
            for action, operation, refresh in (("import_tasks", self.operation_id, None),
                ("task_link", self.request_id, self.refresh_id), ("refresh_task_link", self.request_id, self.refresh_id),
                ("refresh_task_link", self.operation_id, None), ("import_archive", self.request_id, None)):
                with self.subTest(action=action), self.assertRaises(actions.TaskActionError):
                    actions.prepare("d" * 32 if operation != self.request_id else self.request_id,
                        action, operation, refresh, {}, app.secret_key)

    def test_failed_terminal_publish_and_capacity_preserve_prepared(self):
        with isolated_app() as (app, root):
            from fls_manager import online_task_actions as actions
            context, _ = actions.prepare(self.request_id, "import_tasks", self.request_id, None, {}, app.secret_key)
            path = root / ".online_task_actions" / (self.request_id + ".json")
            before = path.read_bytes()
            with patch.object(actions, "publish_receipt", side_effect=OSError("publish failed")):
                with self.assertRaises(actions.TaskActionError):
                    actions.finish(context, "imported", "published", "applied", "tasks_imported")
            self.assertEqual(path.read_bytes(), before)
            with patch.object(actions, "MAX_RECORDS", 1):
                self.assertFalse(actions.prepare(self.request_id, "import_tasks", self.request_id, None, {}, app.secret_key)[1])
                with self.assertRaises(actions.TaskActionError) as raised:
                    actions.prepare(self.operation_id, "task_link", self.operation_id, None, {}, app.secret_key)
                self.assertEqual(raised.exception.code, "task_action_receipts_full")

    def test_reservation_protects_legacy_id_but_accepts_explicit_new_action(self):
        with isolated_app() as (app, root):
            from fls_manager import online_task_actions as actions
            context, _ = actions.prepare(self.request_id, "refresh_task_link", self.operation_id, self.refresh_id, {}, app.secret_key)
            marker = root / ".online_task_actions" / ("operation-" + self.operation_id + ".json")
            before = marker.read_bytes()
            with self.assertRaises(actions.TaskActionError):
                actions.guard_legacy_submission(self.operation_id)
            actions.finish(context, "failed", "not_merged", "not_applicable", "task_source_unavailable")
            self.assertTrue(actions.prepare("d" * 32, "refresh_task_link", self.operation_id, self.refresh_id, {}, app.secret_key)[1])
            self.assertEqual(marker.read_bytes(), before)
            marker.write_bytes(b"{broken")
            with self.assertRaises(actions.TaskActionError):
                actions.prepare("e" * 32, "refresh_task_link", self.operation_id, self.refresh_id, {}, app.secret_key)
            self.assertEqual(marker.read_bytes(), b"{broken")

    def test_corrupt_original_never_overwrites_or_infers_result(self):
        for mode in ("signature", "duplicate", "oversize", "binding", "outcome"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import online_task_actions as actions
                context, _ = actions.prepare(self.request_id, "import_tasks", self.request_id, None, {}, app.secret_key)
                path = root / ".online_task_actions" / (self.request_id + ".json")
                row = json.loads(path.read_bytes())
                row.pop("signature")
                if mode == "signature":
                    raw = actions._encoded({**row, "signature": "0" * 64})
                elif mode == "duplicate":
                    raw = b'{"version":1,' + path.read_bytes()[1:]
                elif mode == "oversize":
                    raw = b" " * (actions.MAX_RECORD_BYTES + 1)
                else:
                    row["operation_request_id" if mode == "binding" else "status"] = self.operation_id if mode == "binding" else "imported"
                    raw = actions._encoded({**row, "signature": actions._signature(row, app.secret_key, b"receipt")})
                path.write_bytes(raw)
                result = app.test_client().get(self.endpoint, headers={"X-Token": TOKEN})
                self.assertEqual(result.status_code, 503, result.json)
                with self.assertRaises(actions.TaskActionError):
                    actions.finish(context, "imported", "published", "applied", "tasks_imported")
                self.assertEqual(path.read_bytes(), raw)

    def test_linked_receipts_are_rejected(self):
        for mode in ("symbolic", "hard"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                if mode == "hard" and not hasattr(os, "link"):
                    self.skipTest("host does not support hard links")
                from fls_manager import online_task_actions as actions
                actions.prepare(self.request_id, "task_link", self.request_id, None, {}, app.secret_key)
                path = root / ".online_task_actions" / (self.request_id + ".json")
                target = root / "linked-receipt.json"
                path.rename(target)
                try:
                    path.symlink_to(target) if mode == "symbolic" else os.link(target, path)
                except OSError as exc:
                    self.skipTest(str(exc))
                self.assertEqual(app.test_client().get(self.endpoint, headers={"X-Token": TOKEN}).status_code, 503)
