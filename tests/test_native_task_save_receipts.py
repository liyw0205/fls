import json
import os
import subprocess
import sys
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app, sample_task


class NativeTaskSaveReceiptTests(unittest.TestCase):
    headers = {"X-Token": TOKEN}
    request_id = "a" * 32

    def body(self, **changes):
        return {"request_id": self.request_id, "record_result": True,
                "task": {"name": "Private name", "command": "python private.py",
                         "env": {"SECRET": "private-value"}, "notify": {"mode": "none", "ids": []}}, **changes}

    def path(self, root):
        return root / "data/task_save_requests" / (self.request_id + ".json")

    def query(self, app, headers=None):
        with ExitStack() as stack:
            for target in ("fls_manager.models.load_tasks", "fls_manager.models.mutate_tasks",
                           "fls_manager.routes.tasks.pages.load_tasks", "fls_manager.routes.tasks.pages.reload_scheduler",
                           "fls_manager.task_saves.save_task", "fls_manager.scheduler.reload_scheduler"):
                stack.enter_context(patch(target, side_effect=AssertionError("GET read live state or performed save")))
            return app.test_client().get("/api/task/save-requests/" + self.request_id, headers=headers or self.headers)

    def expected(self, action="create", task_id=None, *, saved=True, reload="succeeded", state="recorded", code="saved"):
        return {"ok": True, "receipt": {"request_id": self.request_id, "kind": "task_save",
                "action": action, "task_id": task_id or self.request_id, "state": state,
                "saved": saved, "reload_status": reload, "code": code}}

    def test_create_recovers_after_task_deleted_without_live_reads_or_private_data(self):
        with isolated_app() as (app, root):
            from fls_manager import models
            with patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload:
                response = app.test_client().post("/api/tasks", json=self.body(), headers=self.headers)
            self.assertEqual(response.status_code, 201, response.json)
            reload.assert_called_once()
            self.assertEqual(models.load_tasks()[0]["env"], {"SECRET": "private-value"})
            models.save_tasks([])
            raw = self.path(root).read_bytes()
            for private in (b"Private name", b"private.py", b"SECRET", b"private-value"):
                self.assertNotIn(private, raw)
            result = self.query(app)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json, self.expected())
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertEqual(self.path(root).read_bytes(), raw)

    def test_edit_duplicate_uses_original_receipt_even_after_current_task_changes(self):
        with isolated_app() as (app, root):
            from fls_manager import models
            models.save_tasks([sample_task("daily", updated_at="revision-1")])
            body = self.body(expected_updated_at="revision-1")
            client = app.test_client()
            with patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload:
                first = client.put("/api/tasks/daily", json=body, headers=self.headers)
                self.assertEqual(first.status_code, 200, first.json)
                models.save_tasks([sample_task("daily", name="A later edit", updated_at="revision-2")])
                original = self.path(root).read_bytes()
                second = client.put("/api/tasks/daily", json=body, headers=self.headers)
            self.assertEqual(second.json, first.json)
            reload.assert_called_once()
            self.assertEqual(models.get_task("daily")["name"], "A later edit")
            self.assertEqual(self.query(app).json, self.expected("edit", "daily"))
            self.assertEqual(self.path(root).read_bytes(), original)
            changed = client.put("/api/tasks/daily", json={**body, "task": {"name": "Other"}}, headers=self.headers)
            self.assertEqual(changed.status_code, 409, changed.json)
            self.assertEqual(self.path(root).read_bytes(), original)

    def test_reload_failure_records_saved_and_does_not_retry_scheduler(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            with patch("fls_manager.routes.tasks.pages.reload_scheduler", side_effect=RuntimeError("offline")) as reload:
                first = client.post("/api/tasks", json=self.body(), headers=self.headers)
                second = client.post("/api/tasks", json=self.body(), headers=self.headers)
            self.assertEqual(first.status_code, 503, first.json)
            self.assertIs(first.json["saved"], True)
            self.assertIs(first.json["reload_required"], True)
            self.assertEqual(second.json, first.json)
            reload.assert_called_once()
            original = self.path(root).read_bytes()
            self.assertEqual(self.query(app).json, self.expected(reload="failed", code="reload_failed"))
            self.assertEqual(self.path(root).read_bytes(), original)

    def test_stale_or_missing_edit_is_recorded_without_overwriting_current_task(self):
        for task_exists, status, code in ((True, 409, "conflict"), (False, 404, "missing")):
            with self.subTest(code=code), isolated_app() as (app, root):
                from fls_manager import models
                models.save_tasks([sample_task("daily", updated_at="revision-2")] if task_exists else [])
                before = models.load_tasks()
                with patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload:
                    result = app.test_client().put("/api/tasks/daily", json=self.body(expected_updated_at="revision-1"), headers=self.headers)
                self.assertEqual(result.status_code, status, result.json)
                reload.assert_not_called()
                self.assertEqual(models.load_tasks(), before)
                self.assertEqual(self.query(app).json,
                                 self.expected("edit", "daily", saved=False, reload="not_attempted", code=code))

    def test_capabilities_and_missing_invalid_query_are_readonly_and_authenticated(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            self.assertEqual(client.get("/api/tasks/save-capabilities").status_code, 401)
            response = client.get("/api/tasks/save-capabilities", headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json, {"ok": True, "task_save_receipts": 1})
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(client.get("/api/task/save-requests/" + self.request_id, headers=self.headers).status_code, 404)
            self.assertEqual(client.get("/api/task/save-requests/invalid", headers=self.headers).status_code, 400)
            self.assertEqual(client.get("/api/task/save-requests/" + self.request_id + "?retry=1", headers=self.headers).status_code, 400)
            self.assertFalse(self.path(root).parent.exists())

    def test_interruption_before_save_or_during_reload_never_resumes_a_duplicate(self):
        for phase in ("prepared", "saved"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager import models
                with ExitStack() as stack:
                    if phase == "prepared":
                        stack.enter_context(patch("fls_manager.task_saves.models.load_tasks", side_effect=SystemExit("interrupted")))
                    else:
                        stack.enter_context(patch("fls_manager.routes.tasks.pages.reload_scheduler", side_effect=SystemExit("interrupted")))
                    with self.assertRaises(SystemExit):
                        app.test_client().post("/api/tasks", json=self.body(), headers=self.headers)
                self.assertEqual(len(models.load_tasks()), 1 if phase == "saved" else 0)
                raw = self.path(root).read_bytes()
                expected = self.expected(saved=True if phase == "saved" else None, reload="unknown", state="unknown", code="interrupted")
                self.assertEqual(self.query(app).json, expected)
                with patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload, \
                        patch("fls_manager.task_saves.models.mutate_tasks", side_effect=AssertionError("duplicate saved")):
                    duplicate = app.test_client().post("/api/tasks", json=self.body(), headers=self.headers)
                self.assertEqual(duplicate.status_code, 503)
                reload.assert_not_called()
                self.assertEqual(self.path(root).read_bytes(), raw)

    def test_receipt_publication_failure_does_not_authorize_another_save(self):
        for fail_at in (1, 2, 3):
            with self.subTest(fail_at=fail_at), isolated_app() as (app, root):
                from fls_manager import task_saves, models
                original_write = task_saves._write
                calls = 0

                def fail_write(row, key):
                    nonlocal calls
                    calls += 1
                    if calls == fail_at:
                        raise OSError("fixture disk failure")
                    return original_write(row, key)

                with patch.object(task_saves, "_write", side_effect=fail_write), \
                        patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload:
                    result = app.test_client().post("/api/tasks", json=self.body(), headers=self.headers)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertEqual(len(models.load_tasks()), 0 if fail_at == 1 else 1)
                self.assertEqual(reload.call_count, 1 if fail_at == 3 else 0)
                if fail_at == 1:
                    self.assertEqual(self.query(app).status_code, 404)
                else:
                    raw = self.path(root).read_bytes()
                    expected = self.expected(saved=True if fail_at == 3 else None, reload="unknown", state="unknown", code="interrupted")
                    self.assertEqual(self.query(app).json, expected)
                    with patch.object(task_saves.models, "mutate_tasks", side_effect=AssertionError("duplicate saved")):
                        again = app.test_client().post("/api/tasks", json=self.body(), headers=self.headers)
                    self.assertEqual(again.status_code, 503)
                    self.assertEqual(self.path(root).read_bytes(), raw)

    def test_signed_contradictions_tampering_and_bounded_reader_preserve_original_bytes(self):
        with isolated_app() as (app, root):
            from fls_manager import task_saves
            with patch("fls_manager.routes.tasks.pages.reload_scheduler"):
                self.assertEqual(app.test_client().post("/api/tasks", json=self.body(), headers=self.headers).status_code, 201)
            path = self.path(root)
            original = path.read_bytes()
            row = json.loads(original)
            for field, value in (("saved", False), ("changed", 1), ("reload_status", "unknown"),
                                 ("state", "prepared"), ("code", "invalid"), ("action", "other"),
                                 ("task_id", "wrong"), ("updated_at", "invalid"), ("version", True)):
                with self.subTest(field=field):
                    changed = {**row, field: value}
                    changed["signature"] = task_saves._signature({k: v for k, v in changed.items() if k != "signature"}, app.secret_key, b"receipt")
                    path.write_text(json.dumps(changed), encoding="utf-8")
                    raw = path.read_bytes()
                    self.assertEqual(self.query(app).status_code, 503)
                    self.assertEqual(path.read_bytes(), raw)
            for raw in (b"{}", b"null", b"\xff", original[:-1] + b',"state":"completed"}', b"x" * (16384 + 1)):
                with self.subTest(raw=raw[:30]):
                    path.write_bytes(raw)
                    self.assertEqual(self.query(app).status_code, 503)
                    self.assertEqual(path.read_bytes(), raw)
            path.write_bytes(original)
            with patch.dict(app.config, {"SECRET_KEY": "another-key"}):
                self.assertEqual(self.query(app).status_code, 503)
            with patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload:
                path.write_bytes(b"preserve-damaged")
                result = app.test_client().post("/api/tasks", json=self.body(), headers=self.headers)
            self.assertEqual(result.status_code, 503)
            reload.assert_not_called()
            self.assertEqual(path.read_bytes(), b"preserve-damaged")

    def test_identity_and_restore_exclusion_precede_query_and_mutation(self):
        with isolated_app() as (app, root):
            from tests.test_native_storage_busy import NativeStorageBusyTests
            from fls_manager import models
            busy = NativeStorageBusyTests()
            restoring = busy.restore_after_auth(app)
            with patch("fls_manager.routes.tasks.pages.reload_scheduler"):
                app.test_client().post("/api/tasks", json=self.body(), headers=self.headers)
            raw, tasks = self.path(root).read_bytes(), models.load_tasks()
            headers = dict(self.headers, **{"X-FLS-Installation": "b" * 32})
            self.assertEqual(self.query(app, headers).status_code, 409)
            self.assertEqual(app.test_client().post("/api/tasks", json=self.body(), headers=headers).status_code, 409)
            with restoring():
                busy.assert_busy(self.query(app))
                busy.assert_busy(app.test_client().post("/api/tasks", json=self.body(), headers=self.headers))
            self.assertEqual(self.path(root).read_bytes(), raw)
            self.assertEqual(models.load_tasks(), tasks)

    @unittest.skipIf(os.name == "nt", "POSIX symlink fixture")
    def test_linked_receipt_or_parent_is_not_followed_or_overwritten(self):
        with isolated_app() as (app, root):
            path = self.path(root)
            path.parent.mkdir()
            target = root / "private.json"
            target.write_bytes(b"private-original")
            path.symlink_to(target)
            client = app.test_client()
            self.assertEqual(self.query(app).status_code, 503)
            self.assertEqual(client.post("/api/tasks", json=self.body(), headers=self.headers).status_code, 503)
            self.assertEqual(target.read_bytes(), b"private-original")
            path.unlink()
            path.parent.rmdir()
            path.parent.symlink_to(root, target_is_directory=True)
            self.assertEqual(self.query(app).status_code, 503)
            self.assertEqual(client.post("/api/tasks", json=self.body(), headers=self.headers).status_code, 503)
            self.assertFalse((root / (self.request_id + ".json")).exists())

    def test_concurrent_workers_save_and_reload_exactly_once_then_query_after_restart(self):
        with isolated_app() as (app, root):
            script = r'''
import json
from pathlib import Path
from unittest.mock import patch
from fls_manager.app import create_app
from fls_manager.paths import BASE_DIR
def reload():
    with (BASE_DIR / 'reload-count').open('a', encoding='utf-8') as stream:
        stream.write('reload\n')
with patch('fls_manager.app.dispatch_frontend_open_event'):
    app = create_app()
with patch('fls_manager.routes.tasks.pages.reload_scheduler', side_effect=reload):
    result = app.test_client().post('/api/tasks', json={
        'request_id': 'a' * 32, 'record_result': True,
        'task': {'name': 'Test', 'command': 'python noop.py', 'notify': {'mode': 'none', 'ids': []}}},
        headers={'X-Token': 'bulk-workflow-token'})
print(json.dumps({'status': result.status_code, 'body': result.json}), flush=True)
'''
            workers = [subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8") for _ in range(2)]
            try:
                results = []
                for worker in workers:
                    out, err = worker.communicate(timeout=30)
                    self.assertEqual(worker.returncode, 0, err)
                    results.append(json.loads(out.splitlines()[-1]))
                self.assertEqual(results[0], results[1])
                self.assertEqual(results[0]["status"], 201)
                self.assertEqual((root / "reload-count").read_text(encoding="utf-8"), "reload\n")
                self.assertEqual(len(json.loads((root / "data/tasks.json").read_text(encoding="utf-8"))), 1)
                self.assertEqual(self.query(app).json, self.expected())
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                        worker.communicate(timeout=5)

    @unittest.skipUnless(hasattr(os, "link"), "hardlinks unavailable in this Python build")
    def test_hardlinked_receipt_is_not_read_or_replaced(self):
        with isolated_app() as (app, root):
            path = self.path(root)
            path.parent.mkdir()
            target = root / "private.json"
            target.write_bytes(b"private-original")
            os.link(target, path)
            self.assertEqual(self.query(app).status_code, 503)
            response = app.test_client().post("/api/tasks", json=self.body(), headers=self.headers)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(target.read_bytes(), b"private-original")
            self.assertEqual(path.read_bytes(), b"private-original")

    def test_unchanged_edit_still_has_independent_original_reload_result(self):
        with isolated_app() as (app, root):
            from fls_manager import models
            models.save_tasks([sample_task("daily", updated_at="revision-1")])
            body = self.body(task={}, expected_updated_at="revision-1")
            with patch("fls_manager.routes.tasks.pages.reload_scheduler") as reload:
                first = app.test_client().put("/api/tasks/daily", json=body, headers=self.headers)
                second = app.test_client().put("/api/tasks/daily", json=body, headers=self.headers)
            self.assertEqual(first.status_code, 200, first.json)
            self.assertIs(first.json["changed"], False)
            self.assertEqual(second.json, first.json)
            reload.assert_called_once()
            self.assertEqual(self.query(app).json, self.expected("edit", "daily"))

    def test_session_csrf_and_invalid_protocol_cannot_create_checkpoints(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            session = client.post("/api/auth/session", json={"token": TOKEN, "remember": False})
            self.assertEqual(session.status_code, 200, session.json)
            self.assertEqual(client.post("/api/tasks", json=self.body()).status_code, 400)
            for changes in ({"record_result": False}, {"request_id": "invalid"},
                            {"task": None}, {"extra": True}):
                with self.subTest(changes=changes):
                    self.assertEqual(client.post("/api/tasks", json=self.body(**changes),
                        headers={"X-CSRF-Token": session.json["csrf_token"]}).status_code, 400)
            self.assertFalse(self.path(root).parent.exists())


if __name__ == "__main__":
    unittest.main()
