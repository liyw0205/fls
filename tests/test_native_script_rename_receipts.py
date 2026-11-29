import json
import os
import subprocess
import sys
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class NativeScriptRenameReceiptTests(unittest.TestCase):
    headers = {"X-Token": TOKEN}
    operation_id = "a" * 32

    def prepare(self, app, root, *, directory=False):
        from fls_manager.models import save_tasks

        target = root / "scripts/private.py"
        if directory:
            target.mkdir()
            (target / "child.py").write_text("private content", encoding="utf-8")
        else:
            target.write_text("private content", encoding="utf-8")
        source = "private.py/child.py" if directory else "private.py"
        destination = "renamed.py/child.py" if directory else "renamed.py"
        save_tasks([{"id": "linked", "name": "Linked", "command": "task " + source,
                     "config_path": source}])
        preview = app.test_client().get("/api/scripts/rename/preview", query_string={
            "path": "private.py", "new_name": "renamed.py",
        }, headers=self.headers)
        self.assertEqual(preview.status_code, 200, preview.json)
        return {"path": "private.py", "new_name": "renamed.py", "operation_id": self.operation_id,
                "revision": preview.json["preview"]["revision"], "references": [{"task_id": "linked",
                    "command": "task " + destination, "config_path": destination}],
                "request_id": self.operation_id, "record_result": True}

    def path(self, root, request_id=None):
        return root / "data/script_rename_requests" / ((request_id or self.operation_id) + ".json")

    def query(self, app, request_id=None):
        with ExitStack() as stack:
            for target in ("fls_manager.routes.scripts.native_files._rename_operation_payload",
                           "fls_manager.script_rename.get_script_rename", "fls_manager.models.load_tasks",
                           "fls_manager.script_rename.resume_script_rename",
                           "fls_manager.script_rename_actions._write", "fls_manager.script_rename_actions._flush_result",
                           "fls_manager.script_rename.script_file_target", "fls_manager.scheduler.reload_scheduler"):
                stack.enter_context(patch(target, side_effect=AssertionError("query touched live rename state")))
            return app.test_client().get("/api/script-rename-actions/requests/" +
                                         (request_id or self.operation_id), headers=self.headers)

    def expected(self, action="rename", *, request_id=None, state="recorded", saved=True,
                 reload_status="succeeded", code="renamed"):
        return {"ok": True, "receipt": {"request_id": request_id or self.operation_id,
                "kind": "script_rename", "operation_id": self.operation_id, "action": action,
                "state": state, "saved": saved, "reload_status": reload_status, "code": code}}

    def recover(self, app, action, request_id):
        return app.test_client().post("/api/scripts/rename/" + self.operation_id + "/recovery",
            json={"action": action, "request_id": request_id, "record_result": True}, headers=self.headers)

    def test_capability_and_missing_original_query_are_authenticated_readonly(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            url = "/api/script-rename-actions/capabilities"
            self.assertEqual(client.get(url).status_code, 401)
            result = client.get(url, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json, {"ok": True, "script_rename_receipts": 1})
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertEqual(self.query(app).status_code, 404)
            self.assertFalse(self.path(root).parent.exists())

    def test_file_and_directory_original_results_survive_current_target_and_task_replacement(self):
        for directory in (False, True):
            with self.subTest(directory=directory), isolated_app() as (app, root):
                from fls_manager.models import save_tasks

                body = self.prepare(app, root, directory=directory)
                with patch("fls_manager.scheduler.reload_scheduler"):
                    result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                self.assertEqual(result.status_code, 200, result.json)
                self.assertEqual(result.json["receipt"], self.expected()["receipt"])
                raw = self.path(root).read_bytes()
                for private in (b"private.py", b"renamed.py", b"private content", b"task ", b"revision"):
                    self.assertNotIn(private, raw)
                save_tasks([])
                (root / "scripts/private.py").write_text("later unrelated", encoding="utf-8")
                self.assertEqual(self.query(app).json, self.expected())
                with patch("fls_manager.routes.scripts.native_files._rename_script",
                           side_effect=AssertionError("replayed rename")):
                    result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                self.assertEqual(result.status_code, 200, result.json)
                self.assertEqual(result.json["receipt"], self.expected()["receipt"])
                self.assertEqual(self.path(root).read_bytes(), raw)

    def test_scheduler_failure_preserves_saved_result_and_explicit_reload_never_moves_or_saves_tasks(self):
        with isolated_app() as (app, root):
            body = self.prepare(app, root)
            with patch("fls_manager.scheduler.reload_scheduler", side_effect=RuntimeError("private error")):
                result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
            self.assertEqual(result.status_code, 503, result.json)
            expected = self.expected(reload_status="failed", code="reload_failed")
            self.assertEqual(self.query(app).json, expected)
            raw = self.path(root).read_bytes()
            with patch("fls_manager.script_rename._move_no_replace", side_effect=AssertionError("reload moved files")), \
                    patch("fls_manager.models.mutate_tasks", side_effect=AssertionError("reload saved tasks")), \
                    patch("fls_manager.scheduler.reload_scheduler") as reload:
                result = self.recover(app, "reload", "b" * 32)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(reload.call_count, 1)
            self.assertEqual(self.query(app, "b" * 32).json,
                             self.expected("reload", request_id="b" * 32, code="reloaded"))
            self.assertEqual(self.query(app).json, expected)
            self.assertEqual(self.path(root).read_bytes(), raw)

    def test_interruption_and_explicit_resume_or_rollback_have_separate_immutable_results(self):
        for action in ("resume", "rollback"):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import script_rename

                body = self.prepare(app, root)
                original = script_rename.save_script_rename

                def stop_after_move(record):
                    original(record)
                    if record["status"] == "moved":
                        raise SystemExit("fixture interrupted")

                with patch.object(script_rename, "save_script_rename", side_effect=stop_after_move):
                    with self.assertRaises(SystemExit):
                        app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                raw = self.path(root).read_bytes()
                unknown = self.expected(state="unknown", saved=None, reload_status="unknown", code="interrupted")
                self.assertEqual(self.query(app).json, unknown)
                with patch("fls_manager.scheduler.reload_scheduler"):
                    result = self.recover(app, action, "b" * 32)
                self.assertEqual(result.status_code, 200, result.json)
                self.assertEqual(self.query(app, "b" * 32).json, self.expected(action, request_id="b" * 32,
                    code="resumed" if action == "resume" else "rolled_back"))
                self.assertEqual(self.query(app).json, unknown)
                self.assertEqual(self.path(root).read_bytes(), raw)
                self.assertEqual((root / "scripts/private.py").exists(), action == "rollback")
                self.assertEqual((root / "scripts/renamed.py").exists(), action == "resume")

    def test_prewrite_rejection_is_original_and_does_not_become_success_when_conflict_disappears(self):
        with isolated_app() as (app, root):
            body = self.prepare(app, root)
            target = root / "scripts/renamed.py"
            target.write_text("winner", encoding="utf-8")
            result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
            self.assertEqual(result.status_code, 409, result.json)
            expected = self.expected(saved=False, reload_status="not_attempted", code="rename_conflict")
            self.assertEqual(self.query(app).json, expected)
            raw = self.path(root).read_bytes()
            target.unlink()
            result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
            self.assertEqual(result.status_code, 409, result.json)
            self.assertTrue((root / "scripts/private.py").exists())
            self.assertFalse(target.exists())
            self.assertEqual(self.path(root).read_bytes(), raw)

    def test_same_request_with_other_intent_or_action_is_rejected_without_mutation(self):
        with isolated_app() as (app, root):
            body = self.prepare(app, root)
            with patch("fls_manager.scheduler.reload_scheduler"):
                result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.json)
            raw = self.path(root).read_bytes()
            result = app.test_client().post("/api/scripts/rename", json={**body, "new_name": "other.py"},
                                            headers=self.headers)
            self.assertEqual(result.status_code, 409, result.json)
            result = self.recover(app, "rollback", self.operation_id)
            self.assertEqual(result.status_code, 409, result.json)
            self.assertEqual(self.path(root).read_bytes(), raw)
            self.assertEqual(self.query(app).json, self.expected())

    def test_receipt_write_failure_before_and_after_mutation_never_infers_from_live_state(self):
        for fail_at in (1, 2):
            with self.subTest(fail_at=fail_at), isolated_app() as (app, root):
                from fls_manager import script_rename_actions as actions

                body = self.prepare(app, root)
                original = actions._write
                calls = 0

                def fail_write(row, key):
                    nonlocal calls
                    calls += 1
                    if calls == fail_at:
                        raise OSError("fixture disk unavailable")
                    return original(row, key)

                with patch.object(actions, "_write", side_effect=fail_write), \
                        patch("fls_manager.scheduler.reload_scheduler"):
                    result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertEqual((root / "scripts/renamed.py").exists(), fail_at == 2)
                if fail_at == 1:
                    self.assertEqual(self.query(app).status_code, 404)
                else:
                    raw = self.path(root).read_bytes()
                    self.assertEqual(self.query(app).json, self.expected(state="unknown", saved=None,
                        reload_status="unknown", code="interrupted"))
                    with patch("fls_manager.routes.scripts.native_files._rename_script",
                               side_effect=AssertionError("unknown replayed")):
                        result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                    self.assertEqual(result.status_code, 503, result.json)
                    self.assertEqual(self.path(root).read_bytes(), raw)

    def test_publication_flush_failure_keeps_unknown_even_when_legacy_record_is_terminal(self):
        for path_kind in ("tasks", "journal", "directory"):
            with self.subTest(path_kind=path_kind), isolated_app() as (app, root):
                from fls_manager import script_rename_actions as actions

                body = self.prepare(app, root)
                original_open = actions.os.open
                original_sync = actions.backup_commit._sync_directory

                def fail_open(path, *args, **kwargs):
                    target = root / "data" / ("tasks.json" if path_kind == "tasks" else "script_renames.json")
                    if os.fspath(path) == os.fspath(target):
                        raise OSError("fixture checkpoint flush unavailable")
                    return original_open(path, *args, **kwargs)

                def fail_directory(path):
                    if path_kind == "directory" and path == root / "scripts":
                        raise OSError("fixture directory flush unavailable")
                    return original_sync(path)

                with patch.object(actions.os, "open", side_effect=fail_open), \
                        patch.object(actions.backup_commit, "_sync_directory", side_effect=fail_directory), \
                        patch("fls_manager.scheduler.reload_scheduler"):
                    result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertTrue((root / "scripts/renamed.py").exists())
                self.assertEqual(self.query(app).json, self.expected(state="unknown", saved=None,
                    reload_status="unknown", code="interrupted"))

    def test_legacy_success_cannot_be_promoted_to_an_original_receipt(self):
        with isolated_app() as (app, root):
            body = self.prepare(app, root)
            legacy = {k: v for k, v in body.items() if k not in ("request_id", "record_result")}
            with patch("fls_manager.scheduler.reload_scheduler"):
                result = app.test_client().post("/api/scripts/rename", json=legacy, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(self.query(app).status_code, 404)
            with patch("fls_manager.script_rename._move_no_replace", side_effect=AssertionError("legacy replay moved")):
                result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
            self.assertEqual(result.status_code, 503, result.json)
            self.assertEqual(self.query(app).json, self.expected(state="unknown", saved=None,
                reload_status="unknown", code="interrupted"))

    def test_explicit_reload_rejects_changed_files_tasks_missing_direction_or_finished_operations(self):
        for changed in ("file", "task", "direction", "finished"):
            with self.subTest(changed=changed), isolated_app() as (app, root):
                from fls_manager import models, script_rename

                body = self.prepare(app, root)
                with patch("fls_manager.scheduler.reload_scheduler", side_effect=RuntimeError("fixture failure")):
                    app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                original = self.path(root).read_bytes()
                if changed == "file":
                    target = root / "scripts/renamed.py"
                    target.rename(target.with_suffix(".old"))
                    target.write_text("replacement", encoding="utf-8")
                elif changed == "task":
                    tasks = models.load_tasks()
                    tasks[0]["command"] = "echo changed"
                    models.save_tasks(tasks)
                else:
                    record = script_rename.get_script_rename(self.operation_id)
                    record.pop("rollback") if changed == "direction" else record.update(status="succeeded")
                    script_rename.save_script_rename(record)
                with patch("fls_manager.scheduler.reload_scheduler", side_effect=AssertionError("rejected reload ran")):
                    result = self.recover(app, "reload", "b" * 32)
                self.assertEqual(result.status_code, 409, result.json)
                code = "rename_conflict" if changed in ("file", "task") else (
                    "reload_unavailable" if changed == "direction" else "operation_finished")
                self.assertEqual(self.query(app, "b" * 32).json, self.expected("reload", request_id="b" * 32,
                    saved=False, reload_status="not_attempted", code=code))
                self.assertEqual(self.path(root).read_bytes(), original)

    def test_interrupted_rollback_can_reload_its_saved_direction_without_forward_mutations(self):
        with isolated_app() as (app, root):
            from fls_manager import script_rename

            body = self.prepare(app, root)
            original = script_rename.save_script_rename

            def stop(record):
                original(record)
                if record["status"] == "moved":
                    raise SystemExit("fixture interrupted")

            with patch.object(script_rename, "save_script_rename", side_effect=stop):
                with self.assertRaises(SystemExit):
                    app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
            with patch("fls_manager.scheduler.reload_scheduler", side_effect=RuntimeError("fixture failure")):
                result = self.recover(app, "rollback", "b" * 32)
            self.assertEqual(result.status_code, 503, result.json)
            before = {name: self.path(root, name * 32).read_bytes() for name in ("a", "b")}
            with patch("fls_manager.scheduler.reload_scheduler"), \
                    patch.object(script_rename, "_move_no_replace", side_effect=AssertionError("reload moved")), \
                    patch("fls_manager.models.mutate_tasks", side_effect=AssertionError("reload saved tasks")):
                result = self.recover(app, "reload", "c" * 32)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertTrue((root / "scripts/private.py").exists())
            self.assertFalse((root / "scripts/renamed.py").exists())
            for name, raw in before.items():
                self.assertEqual(self.path(root, name * 32).read_bytes(), raw)

    def test_corrupt_signature_schema_duplicates_and_oversize_fail_closed_without_replay(self):
        with isolated_app() as (app, root):
            from fls_manager import script_rename_actions as actions

            body = self.prepare(app, root)
            with patch("fls_manager.scheduler.reload_scheduler"):
                app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
            path = self.path(root)
            raw = path.read_bytes()
            row = json.loads(raw)
            for field, value in (("version", True), ("action", []), ("action", "invalid"),
                                 ("operation_id", "b" * 32), ("saved", 1), ("saved", False),
                                 ("state", "prepared"), ("reload_status", "failed"), ("code", "reloaded"),
                                 ("http_status", True), ("http_status", 503), ("updated_at", "invalid"),
                                 ("path", "private.py"), ("intent", "invalid"), ("signature", "0" * 64)):
                with self.subTest(field=field, value=value):
                    damaged = {**row, field: value}
                    if field != "signature":
                        damaged["signature"] = actions._signature({k: v for k, v in damaged.items() if k != "signature"},
                                                                 app.secret_key, b"receipt")
                    altered = json.dumps(damaged).encode("utf-8")
                    path.write_bytes(altered)
                    self.assertEqual(self.query(app).status_code, 503)
                    with patch("fls_manager.routes.scripts.native_files._rename_script",
                               side_effect=AssertionError("corrupt replayed")):
                        result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                    self.assertEqual(result.status_code, 503, result.json)
                    self.assertEqual(path.read_bytes(), altered)
            for altered in (raw[:-1] + b',"state":"completed"}', raw + b" " * (16 * 1024)):
                path.write_bytes(altered)
                self.assertEqual(self.query(app).status_code, 503)
                self.assertEqual(path.read_bytes(), altered)

    def test_linked_receipt_is_never_read_or_replaced(self):
        for kind in ("symlink", "hardlink"):
            with self.subTest(kind=kind), isolated_app() as (app, root):
                body = self.prepare(app, root)
                with patch("fls_manager.scheduler.reload_scheduler"):
                    app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                path = self.path(root)
                original = path.with_suffix(".original")
                path.rename(original)
                raw = original.read_bytes()
                if kind == "symlink":
                    path.symlink_to(original)
                else:
                    link = getattr(os, "link", None)
                    if not callable(link):
                        self.skipTest("host does not support hardlinks")
                    try:
                        link(original, path)
                    except (OSError, NotImplementedError):
                        self.skipTest("host does not support hardlinks")
                self.assertEqual(self.query(app).status_code, 503)
                result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertEqual(original.read_bytes(), raw)

    def test_invalid_identity_csrf_duplicate_fields_and_request_types_do_not_dispatch(self):
        with isolated_app() as (app, root):
            from fls_manager.native_sessions import create_native_session

            body = self.prepare(app, root)
            client = app.test_client()
            cases = [{**body, "request_id": "bad"}, {**body, "request_id": "b" * 32},
                     {**body, "record_result": False}, {**body, "operation_id": []}]
            for bad in cases:
                self.assertEqual(client.post("/api/scripts/rename", json=bad, headers=self.headers).status_code, 400)
            for action in (None, [], {}, "invalid"):
                self.assertEqual(self.recover(app, action, "b" * 32).status_code, 400)
            duplicate = json.dumps(body)[:-1] + ',"record_result":true}'
            self.assertEqual(client.post("/api/scripts/rename", data=duplicate, content_type="application/json",
                                         headers=self.headers).status_code, 400)
            with app.app_context():
                session, csrf, _ = create_native_session(TOKEN, remember=True, verified=True)
            client.set_cookie("fls_native_session", session)
            self.assertEqual(client.post("/api/scripts/rename", json=body,
                                         headers={"X-CSRF-Token": "invalid"}).status_code, 400)
            self.assertFalse(self.path(root).parent.exists())
            with patch("fls_manager.scheduler.reload_scheduler"):
                self.assertEqual(client.post("/api/scripts/rename", json=body,
                                             headers={"X-CSRF-Token": csrf}).status_code, 200)
            raw = self.path(root).read_bytes()
            wrong = {**self.headers, "X-FLS-Installation": "f" * 32}
            self.assertEqual(client.get("/api/script-rename-actions/requests/" + self.operation_id,
                                        headers=wrong).status_code, 409)
            self.assertEqual(client.post("/api/scripts/rename", json=body, headers=wrong).status_code, 409)
            self.assertEqual(client.get("/api/script-rename-actions/requests/" + self.operation_id + "?resume=1",
                                        headers=self.headers).status_code, 400)
            self.assertEqual(self.path(root).read_bytes(), raw)

    def test_restore_gate_precedes_query_and_all_rename_actions(self):
        with isolated_app() as (app, root):
            from tests.test_native_storage_busy import NativeStorageBusyTests

            busy = NativeStorageBusyTests()
            restoring = busy.restore_after_auth(app)
            body = self.prepare(app, root)
            with patch("fls_manager.scheduler.reload_scheduler"):
                app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
            raw = self.path(root).read_bytes()
            with restoring():
                busy.assert_busy(self.query(app))
                busy.assert_busy(app.test_client().post("/api/scripts/rename", json=body, headers=self.headers))
                for action in ("resume", "rollback", "reload"):
                    busy.assert_busy(self.recover(app, action, "b" * 32))
            self.assertEqual(self.path(root).read_bytes(), raw)

    def test_running_revision_and_reference_guards_prevent_mutation_with_original_rejections(self):
        for reason in ("running", "revision", "references"):
            with self.subTest(reason=reason), isolated_app() as (app, root):
                body = self.prepare(app, root)
                if reason == "revision":
                    body["revision"] = "b" * 64
                elif reason == "references":
                    body["references"] = []
                with patch("fls_manager.task_runner.is_running", return_value=reason == "running"):
                    result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
                code = {"running": "rename_conflict", "revision": "rename_revision_conflict",
                        "references": "invalid_references"}[reason]
                self.assertEqual(self.query(app).json, self.expected(saved=False,
                    reload_status="not_attempted", code=code))
                self.assertTrue((root / "scripts/private.py").exists())
                self.assertFalse((root / "scripts/renamed.py").exists())

    def test_concurrent_workers_dispatch_once_and_original_survives_process_recreation(self):
        with isolated_app() as (app, root):
            body = self.prepare(app, root)
            script = r'''
import json
import sys
from unittest.mock import patch
from fls_manager.app import create_app
from fls_manager.paths import BASE_DIR
from fls_manager.routes.scripts import native_files
original = native_files._rename_script
def mutate(*args, **kwargs):
    with (BASE_DIR / 'rename-mutations').open('a', encoding='utf-8') as stream:
        stream.write('mutation\n')
    return original(*args, **kwargs)
with patch('fls_manager.app.dispatch_frontend_open_event'):
    app = create_app()
with patch.object(native_files, '_rename_script', side_effect=mutate), patch('fls_manager.scheduler.reload_scheduler'):
    result = app.test_client().post('/api/scripts/rename', json=json.loads(sys.argv[1]), headers={'X-Token': sys.argv[2]})
assert result.status_code == 200, (result.status_code, result.json)
assert result.json['receipt']['saved'] is True
'''
            workers = [subprocess.Popen([sys.executable, "-c", script, json.dumps(body), TOKEN],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
            try:
                for worker in workers:
                    output, error = worker.communicate(timeout=60)
                    self.assertEqual(worker.returncode, 0, output + error)
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                        worker.communicate(timeout=10)
            self.assertEqual((root / "rename-mutations").read_text(encoding="utf-8"), "mutation\n")
            self.assertEqual(self.query(app).json, self.expected())

    def test_unreferenced_rename_can_complete_without_creating_a_missing_task_file(self):
        with isolated_app() as (app, root):
            body = self.prepare(app, root)
            (root / "data/tasks.json").unlink()
            preview = app.test_client().get("/api/scripts/rename/preview", query_string={
                "path": "private.py", "new_name": "renamed.py",
            }, headers=self.headers).json["preview"]
            body.update(references=[], revision=preview["revision"])
            with patch("fls_manager.scheduler.reload_scheduler"):
                result = app.test_client().post("/api/scripts/rename", json=body, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertFalse((root / "data/tasks.json").exists())
            self.assertEqual(self.query(app).json, self.expected())


if __name__ == "__main__":
    unittest.main()
