import json
import os
import subprocess
import sys
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class NativeScriptFileReceiptTests(unittest.TestCase):
    headers = {"X-Token": TOKEN}
    request_id = "a" * 32

    def body(self, **changes):
        return {"path": "private.py", "kind": "file", "content": "private-content",
                "request_id": self.request_id, "record_result": True, **changes}

    def receipt_path(self, root):
        return root / "data/script_file_requests" / (self.request_id + ".json")

    def query(self, app, headers=None):
        with ExitStack() as stack:
            for target in ("fls_manager.routes.scripts.native_files._path_target",
                           "fls_manager.routes.scripts.native_files._delete_preview",
                           "fls_manager.routes.scripts.native_files._mutate_script_file",
                           "fls_manager.models.load_tasks", "fls_manager.script_files.script_file_snapshot"):
                stack.enter_context(patch(target, side_effect=AssertionError("query touched live files or tasks")))
            return app.test_client().get(
                "/api/script-file-actions/requests/" + self.request_id, headers=headers or self.headers,
            )

    def expected(self, action, *, state="recorded", saved=True, changed=True, code="created"):
        return {"ok": True, "receipt": {"request_id": self.request_id, "kind": "script_file",
                "action": action, "state": state, "saved": saved, "changed": changed, "code": code}}

    def test_capability_is_readonly_authenticated_and_missing_query_does_not_create_storage(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            path = "/api/script-file-actions/capabilities"
            self.assertEqual(client.get(path).status_code, 401)
            result = client.get(path, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json, {"ok": True, "script_file_receipts": 1})
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertEqual(client.get("/api/script-file-actions/requests/" + self.request_id,
                                        headers=self.headers).status_code, 404)
            self.assertFalse(self.receipt_path(root).parent.exists())

    def test_create_file_or_directory_retains_original_after_replacement_without_private_data(self):
        for kind in ("file", "directory"):
            with self.subTest(kind=kind), isolated_app() as (app, root):
                client = app.test_client()
                body = self.body(kind=kind, content="private-content" if kind == "file" else "")
                result = client.post("/api/scripts/file", json=body, headers=self.headers)
                self.assertEqual(result.status_code, 201, result.json)
                target = root / "scripts/private.py"
                target.unlink() if kind == "file" else target.rmdir()
                target.write_text("a later unrelated file", encoding="utf-8")
                raw = self.receipt_path(root).read_bytes()
                for private in (b"private.py", b"private-content", b"a later unrelated file", b"revision"):
                    self.assertNotIn(private, raw)
                self.assertEqual(self.query(app).json, self.expected("create_" + kind))
                with patch("fls_manager.routes.scripts.native_files._mutate_script_file",
                           side_effect=AssertionError("duplicate mutated files")):
                    repeat = client.post("/api/scripts/file", json=body, headers=self.headers)
                self.assertEqual(repeat.status_code, 201, repeat.json)
                self.assertEqual(repeat.json["receipt"], result.json["receipt"])
                self.assertEqual(target.read_text(encoding="utf-8"), "a later unrelated file")
                self.assertEqual(self.receipt_path(root).read_bytes(), raw)

    def test_edit_and_delete_query_original_after_current_target_changes(self):
        for action in ("edit", "delete"):
            with self.subTest(action=action), isolated_app() as (app, root):
                client = app.test_client()
                target = root / "scripts/private.py"
                target.write_text("before", encoding="utf-8")
                endpoint = "/api/scripts/file"
                if action == "edit":
                    revision = client.get(endpoint + "?path=private.py", headers=self.headers).json["file"]["revision"]
                    body = {"path": "private.py", "content": "private-content", "revision": revision}
                    mutate = client.put
                else:
                    revision = client.get("/api/scripts/delete/preview?path=private.py", headers=self.headers).json["preview"]["revision"]
                    body = {"path": "private.py", "confirm_references": False, "revision": revision}
                    mutate = client.delete
                body.update(request_id=self.request_id, record_result=True)
                result = mutate(endpoint, json=body, headers=self.headers)
                self.assertEqual(result.status_code, 200, result.json)
                target.write_text("later", encoding="utf-8")
                raw = self.receipt_path(root).read_bytes()
                self.assertEqual(self.query(app).json,
                                 self.expected(action, code="saved" if action == "edit" else "deleted"))
                with patch("fls_manager.routes.scripts.native_files._mutate_script_file",
                           side_effect=AssertionError("duplicate mutated files")):
                    repeated = mutate(endpoint, json=body, headers=self.headers)
                self.assertEqual(repeated.json["receipt"], result.json["receipt"])
                self.assertEqual(target.read_text(encoding="utf-8"), "later")
                self.assertEqual(self.receipt_path(root).read_bytes(), raw)
                changed = mutate(endpoint, json={**body, "revision": "b" * 64}, headers=self.headers)
                self.assertEqual(changed.status_code, 409, changed.json)
                self.assertEqual(self.receipt_path(root).read_bytes(), raw)

    def test_prewrite_conflict_is_recorded_and_not_reinterpreted_after_target_removed(self):
        with isolated_app() as (app, root):
            target = root / "scripts/private.py"
            target.write_text("existing", encoding="utf-8")
            client = app.test_client()
            result = client.post("/api/scripts/file", json=self.body(), headers=self.headers)
            self.assertEqual(result.status_code, 409, result.json)
            target.unlink()
            expected = self.expected("create_file", saved=False, changed=False, code="target_exists")
            self.assertEqual(self.query(app).json, expected)
            repeated = client.post("/api/scripts/file", json=self.body(), headers=self.headers)
            self.assertEqual(repeated.status_code, 409)
            self.assertFalse(target.exists())

    def test_receipt_disk_failure_before_or_after_mutation_never_guesses_from_current_file(self):
        for fail_at in (1, 2):
            with self.subTest(fail_at=fail_at), isolated_app() as (app, root):
                from fls_manager import script_file_actions as actions
                original = actions._write
                calls = 0

                def fail_write(row, key):
                    nonlocal calls
                    calls += 1
                    if calls == fail_at:
                        raise OSError("fixture disk unavailable")
                    return original(row, key)

                with patch.object(actions, "_write", side_effect=fail_write):
                    result = app.test_client().post("/api/scripts/file", json=self.body(), headers=self.headers)
                self.assertEqual(result.status_code, 503, result.json)
                target = root / "scripts/private.py"
                self.assertEqual(target.exists(), fail_at == 2)
                if fail_at == 1:
                    self.assertEqual(self.query(app).status_code, 404)
                else:
                    target.write_text("later", encoding="utf-8")
                    raw = self.receipt_path(root).read_bytes()
                    expected = self.expected("create_file", state="unknown", saved=None, changed=None, code="interrupted")
                    self.assertEqual(self.query(app).json, expected)
                    with patch("fls_manager.routes.scripts.native_files._mutate_script_file",
                               side_effect=AssertionError("unknown replayed")):
                        repeat = app.test_client().post("/api/scripts/file", json=self.body(), headers=self.headers)
                    self.assertEqual(repeat.status_code, 503)
                    self.assertEqual(self.receipt_path(root).read_bytes(), raw)

    def test_interruption_before_or_after_mutation_retains_unknown_and_never_replays(self):
        for phase in ("before", "after"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager.routes.scripts import native_files
                original = native_files._mutate_script_file

                def interrupted(data, **kwargs):
                    if phase == "after":
                        original(data, **kwargs)
                    raise SystemExit("fixture interrupted")

                with patch.object(native_files, "_mutate_script_file", side_effect=interrupted):
                    with self.assertRaises(SystemExit):
                        app.test_client().post("/api/scripts/file", json=self.body(), headers=self.headers)
                self.assertEqual((root / "scripts/private.py").exists(), phase == "after")
                raw = self.receipt_path(root).read_bytes()
                self.assertEqual(self.query(app).json,
                                 self.expected("create_file", state="unknown", saved=None, changed=None, code="interrupted"))
                with patch.object(native_files, "_mutate_script_file", side_effect=AssertionError("interrupted replayed")):
                    result = app.test_client().post("/api/scripts/file", json=self.body(), headers=self.headers)
                self.assertEqual(result.status_code, 503)
                self.assertEqual(self.receipt_path(root).read_bytes(), raw)

    def test_failure_after_publication_or_directory_flush_is_never_recorded_as_rejected(self):
        for phase in ("snapshot", "flush"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager import backup_commit
                from fls_manager.routes.scripts import native_files
                target = root / "scripts/private.py"
                target.write_text("before", encoding="utf-8")
                revision = app.test_client().get("/api/scripts/file?path=private.py", headers=self.headers).json["file"]["revision"]
                body = {"path": "private.py", "content": "private-content", "revision": revision,
                        "request_id": self.request_id, "record_result": True}
                original_snapshot = native_files.script_file_snapshot
                original_sync = backup_commit._sync_directory
                reads = 0

                def snapshot(*args, **kwargs):
                    nonlocal reads
                    reads += 1
                    if phase == "snapshot" and reads == 2:
                        raise FileNotFoundError("fixture post-write read failed")
                    return original_snapshot(*args, **kwargs)

                def sync(path):
                    if phase == "flush" and path == target.parent:
                        raise OSError("fixture directory flush failed")
                    return original_sync(path)

                with patch.object(native_files, "script_file_snapshot", side_effect=snapshot), \
                        patch.object(backup_commit, "_sync_directory", side_effect=sync):
                    result = app.test_client().put("/api/scripts/file", json=body, headers=self.headers)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertEqual(target.read_text(encoding="utf-8"), "private-content")
                self.assertEqual(self.query(app).json,
                                 self.expected("edit", state="unknown", saved=None, changed=None, code="interrupted"))

    def test_signed_schema_corruption_duplicates_oversize_and_links_fail_closed_without_writes(self):
        for corruption in ("signature", "contradiction", "extra", "duplicate", "oversize", "symlink", "hardlink"):
            with self.subTest(corruption=corruption), isolated_app() as (app, root):
                from fls_manager import script_file_actions as actions
                result = app.test_client().post("/api/scripts/file", json=self.body(), headers=self.headers)
                self.assertEqual(result.status_code, 201)
                path = self.receipt_path(root)
                raw = path.read_bytes()
                row = json.loads(raw)
                if corruption == "signature":
                    row["signature"] = "0" * 64
                    path.write_text(json.dumps(row), encoding="utf-8")
                elif corruption in ("contradiction", "extra"):
                    row.update(saved=False) if corruption == "contradiction" else row.update(path="private.py")
                    row["signature"] = actions._signature({k: v for k, v in row.items() if k != "signature"},
                                                          app.secret_key, b"receipt")
                    path.write_text(json.dumps(row), encoding="utf-8")
                elif corruption == "duplicate":
                    path.write_bytes(raw[:-1] + b',"state":"completed"}')
                elif corruption == "oversize":
                    path.write_bytes(raw + b" " * (16 * 1024))
                else:
                    original = path.with_suffix(".original")
                    path.rename(original)
                    if corruption == "symlink":
                        path.symlink_to(original)
                    else:
                        link = getattr(os, "link", None)
                        if not callable(link):
                            self.skipTest("host does not support hardlinks")
                        try:
                            link(original, path)
                        except (OSError, NotImplementedError):
                            self.skipTest("host does not support hardlinks")
                before = path.read_bytes()
                self.assertEqual(self.query(app).status_code, 503)
                with patch("fls_manager.routes.scripts.native_files._mutate_script_file",
                           side_effect=AssertionError("corrupt record replayed")):
                    repeat = app.test_client().post("/api/scripts/file", json=self.body(), headers=self.headers)
                self.assertEqual(repeat.status_code, 503)
                self.assertEqual(path.read_bytes(), before)

    def test_malformed_input_csrf_and_query_arguments_do_not_mutate_or_create_receipts(self):
        with isolated_app() as (app, root):
            from fls_manager.native_sessions import create_native_session
            client = app.test_client()
            cases = [self.body(record_result=False), self.body(request_id="bad"),
                     self.body(content=3), self.body(kind="directory", content="not empty"),
                     self.body(path=3), self.body(unexpected=True)]
            for body in cases:
                with self.subTest(body=body):
                    self.assertEqual(client.post("/api/scripts/file", json=body, headers=self.headers).status_code, 400)
            duplicate = json.dumps(self.body())[:-1] + ',"record_result":true}'
            self.assertEqual(client.post("/api/scripts/file", data=duplicate, content_type="application/json",
                                         headers=self.headers).status_code, 400)
            self.assertEqual(client.get("/api/script-file-actions/requests/invalid", headers=self.headers).status_code, 400)
            self.assertEqual(client.get("/api/script-file-actions/requests/" + self.request_id + "?retry=1",
                                        headers=self.headers).status_code, 400)
            with app.app_context():
                session_id, csrf, _ = create_native_session(TOKEN, remember=True, verified=True)
            client.set_cookie("fls_native_session", session_id)
            self.assertEqual(client.post("/api/scripts/file", json=self.body(),
                                         headers={"X-CSRF-Token": "incorrect"}).status_code, 400)
            self.assertFalse(self.receipt_path(root).parent.exists())
            self.assertFalse((root / "scripts/private.py").exists())
            accepted = client.post("/api/scripts/file", json=self.body(), headers={"X-CSRF-Token": csrf})
            self.assertEqual(accepted.status_code, 201, accepted.json)

    def test_identity_and_restore_gate_precede_both_query_and_mutation(self):
        with isolated_app() as (app, root):
            from tests.test_native_storage_busy import NativeStorageBusyTests
            busy = NativeStorageBusyTests()
            restoring = busy.restore_after_auth(app)
            client = app.test_client()
            self.assertEqual(client.post("/api/scripts/file", json=self.body(), headers=self.headers).status_code, 201)
            raw = self.receipt_path(root).read_bytes()
            headers = dict(self.headers, **{"X-FLS-Installation": "b" * 32})
            self.assertEqual(self.query(app, headers).status_code, 409)
            self.assertEqual(client.post("/api/scripts/file", json=self.body(), headers=headers).status_code, 409)
            with restoring():
                busy.assert_busy(self.query(app))
                busy.assert_busy(client.post("/api/scripts/file", json=self.body(), headers=self.headers))
            self.assertEqual(self.receipt_path(root).read_bytes(), raw)
            self.assertEqual((root / "scripts/private.py").read_text(encoding="utf-8"), "private-content")

    def test_revision_reference_and_running_guards_remain_effective_with_receipts(self):
        for reason in ("revision", "references", "running"):
            with self.subTest(reason=reason), isolated_app() as (app, root):
                from fls_manager import models
                from tests.test_bulk_workflows import sample_task
                target = root / "scripts/private.py"
                target.write_text("before", encoding="utf-8")
                models.save_tasks([sample_task("linked", command="task private.py", config_path="private.py")])
                client = app.test_client()
                preview = client.get("/api/scripts/delete/preview?path=private.py", headers=self.headers).json["preview"]
                body = {"path": "private.py", "revision": preview["revision"],
                        "confirm_references": reason != "references", "record_result": True,
                        "request_id": self.request_id}
                if reason == "revision":
                    target.write_text("later", encoding="utf-8")
                with patch("fls_manager.task_runner.is_running", return_value=reason == "running"):
                    result = client.delete("/api/scripts/file", json=body, headers=self.headers)
                self.assertEqual(result.status_code, 409, result.json)
                self.assertTrue(target.exists())
                code = {"revision": "revision_conflict", "references": "references_ack_required",
                        "running": "script_busy_or_recovery_required"}[reason]
                self.assertEqual(self.query(app).json, self.expected("delete", saved=False, changed=False, code=code))

    def test_stale_revision_equal_content_noop_preserves_original_without_publishing(self):
        with isolated_app() as (app, root):
            target = root / "scripts/private.py"
            target.write_text("private-content", encoding="utf-8")
            body = {"path": "private.py", "revision": "b" * 64, "content": "private-content",
                    "record_result": True, "request_id": self.request_id}
            with patch("fls_manager.routes.scripts.native_files.publish_script_file",
                       side_effect=AssertionError("no-op published a file")):
                result = app.test_client().put("/api/scripts/file", json=body, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.json)
            target.write_text("later", encoding="utf-8")
            self.assertEqual(self.query(app).json, self.expected("edit", changed=False, code="saved"))

    def test_signed_contradictory_field_types_and_states_are_rejected(self):
        with isolated_app() as (app, root):
            from fls_manager import script_file_actions as actions
            self.assertEqual(app.test_client().post("/api/scripts/file", json=self.body(), headers=self.headers).status_code, 201)
            path = self.receipt_path(root)
            original = path.read_bytes()
            row = json.loads(original)
            for field, value in (("version", True), ("action", "edit"), ("state", "prepared"),
                                 ("saved", False), ("changed", False), ("changed", 1),
                                 ("code", "deleted"), ("http_status", True), ("http_status", 200),
                                 ("updated_at", "invalid"), ("intent", "broken")):
                with self.subTest(field=field, value=value):
                    damaged = {**row, field: value}
                    damaged["signature"] = actions._signature({k: v for k, v in damaged.items() if k != "signature"},
                                                              app.secret_key, b"receipt")
                    raw = json.dumps(damaged).encode("utf-8")
                    path.write_bytes(raw)
                    self.assertEqual(self.query(app).status_code, 503)
                    self.assertEqual(path.read_bytes(), raw)
            path.write_bytes(original)

    def test_current_text_limit_and_invalid_paths_never_publish_files(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_files
            client = app.test_client()
            with patch.object(native_files, "SCRIPT_FILE_MAX_BYTES", 8):
                result = client.post("/api/scripts/file", json=self.body(content="123456789"), headers=self.headers)
                self.assertEqual(result.status_code, 413, result.json)
            self.assertFalse(self.receipt_path(root).exists())
            for path, request_id in (("../outside.py", "b" * 32), ("/absolute.py", "c" * 32),
                                     ("missing/private.py", "d" * 32)):
                with self.subTest(path=path):
                    result = client.post("/api/scripts/file", json=self.body(path=path, request_id=request_id), headers=self.headers)
                    self.assertIn(result.status_code, (400, 404), result.json)
                    self.assertIs(result.json["receipt"]["saved"], False)
            self.assertFalse((root / "outside.py").exists())
            self.assertFalse((root / "scripts/missing").exists())

    def test_concurrent_workers_execute_once_and_restart_only_observes_original_result(self):
        with isolated_app() as (app, root):
            script = r'''
import json
import sys
from unittest.mock import patch
from fls_manager.app import create_app
from fls_manager.paths import BASE_DIR
from fls_manager.routes.scripts import native_files
original = native_files._mutate_script_file
def mutate(*args, **kwargs):
    with (BASE_DIR / 'file-mutation-count').open('a', encoding='utf-8') as stream:
        stream.write('mutation\n')
    return original(*args, **kwargs)
with patch('fls_manager.app.dispatch_frontend_open_event'):
    app = create_app()
with patch.object(native_files, '_mutate_script_file', side_effect=mutate):
    result = app.test_client().post('/api/scripts/file', json={
        'path': 'private.py', 'kind': 'file', 'content': 'private-content',
        'request_id': 'a' * 32, 'record_result': True},
        headers={'X-Token': sys.argv[1]})
print(json.dumps({'status': result.status_code, 'body': result.json}), flush=True)
'''
            workers = [subprocess.Popen([sys.executable, "-c", script, TOKEN], stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8") for _ in range(2)]
            try:
                results = []
                for worker in workers:
                    out, err = worker.communicate(timeout=30)
                    self.assertEqual(worker.returncode, 0, err)
                    results.append(json.loads(out.splitlines()[-1]))
                self.assertEqual([row["status"] for row in results], [201, 201], results)
                self.assertEqual(results[0]["body"]["receipt"], results[1]["body"]["receipt"])
                self.assertEqual((root / "file-mutation-count").read_text(encoding="utf-8"), "mutation\n")
                (root / "scripts/private.py").unlink()
                raw = self.receipt_path(root).read_bytes()
                self.assertEqual(self.query(app).json, self.expected("create_file"))
                self.assertEqual(self.receipt_path(root).read_bytes(), raw)
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                        worker.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
