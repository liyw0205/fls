import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


WORKER = r'''
import json
import sys
import time
from pathlib import Path
from fls_manager.app import create_app
from fls_manager import script_directory_delete_transaction as transaction

root, mode, token = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
save = transaction._save
def interrupt(row, key, **changes):
    if mode == "root" and changes.get("phase") == "ready" or mode == "delete" and changes.get("cursor") == 1:
        (root / "paused").write_text("ready")
        time.sleep(60)
    return save(row, key, **changes)
transaction._save = interrupt
app = create_app()
client = app.test_client()
preview = client.get("/api/scripts/directory-delete/preview?path=private", headers={"X-Token": token})
if preview.status_code != 200:
    raise RuntimeError("preview failed")
response = client.post("/api/scripts/directory-delete", json={"request_id": "a" * 32,
    "path": "private", "revision": preview.json["preview"]["revision"], "confirm_references": False},
    headers={"X-Token": token})
if response.status_code != 202:
    raise RuntimeError("admission failed")
time.sleep(60)
'''


class NativeDirectoryDeleteJobTests(unittest.TestCase):
    headers = {"X-Token": TOKEN}
    url = "/api/scripts/directory-delete"
    request_id = "a" * 32

    def test_inactive_identity_does_not_precede_transferred_workspace_release(self):
        with isolated_app() as (app, root):
            from fls_manager.directory_jobs import DirectoryJobOwner
            from fls_manager.script_workspace import script_workspace

            self.tree(root)
            preview = self.preview(app)
            retired, release = threading.Event(), threading.Event()
            close = DirectoryJobOwner.close

            def pause_after_retirement(owner):
                close(owner)
                retired.set()
                if not release.wait(5):
                    raise AssertionError("retirement release missing")

            with patch.object(DirectoryJobOwner, "close", pause_after_retirement):
                try:
                    self.assertEqual(self.submit(app, preview).status_code, 202)
                    self.assertTrue(retired.wait(3))
                    self.assertFalse(self.wait(app)["active"])
                    with script_workspace(exclusive=True):
                        pass
                finally:
                    release.set()

    @unittest.skipIf(os.name == "nt", "POSIX unlinked stat observation")
    def test_readonly_probe_accepts_retirement_between_path_lookup_and_stat(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_jobs as jobs
            gate = jobs.DELETE_IDENTITIES.lease_path(self.request_id)
            gate.write_bytes(b"00")
            lstat = Path.lstat
            probe = jobs.try_process_lease
            opened = []

            def track_probe(*args, **kwargs):
                fd = probe(*args, **kwargs)
                opened.append(fd)
                return fd

            def retired_stat(path, *args, **kwargs):
                if path == gate and opened:
                    gate.unlink()
                    return os.fstat(opened[0])
                return lstat(path, *args, **kwargs)

            with patch.object(jobs, "try_process_lease", side_effect=track_probe), \
                    patch.object(Path, "lstat", retired_stat):
                self.assertFalse(jobs._active(self.request_id))
            self.assertFalse(gate.exists())

    def test_capability_is_readonly_authenticated_and_rejects_query_parameters(self):
        with isolated_app() as (app, root):
            self.tree(root)
            client = app.test_client()
            before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
            with patch("fls_manager.script_directory_delete_jobs.start_delete", side_effect=AssertionError("started")), \
                    patch("fls_manager.script_directory_delete.capture_directory_delete_scope", side_effect=AssertionError("scan")):
                response = client.get(self.url + "/capabilities", headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json, {"ok": True, "directory_delete": 1})
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(client.get(self.url + "/capabilities").status_code, 401)
            self.assertEqual(client.get(self.url + "/capabilities?extra=1", headers=self.headers).status_code, 400)
            self.assertTrue(all((root / path).read_bytes() == raw for path, raw in before.items()))
            self.assertFalse((root / ".script_directory_delete_jobs").exists())
            self.assertFalse((root / ".script_directory_delete_requests").exists())

    def tree(self, root):
        target = root / "scripts/private"
        target.mkdir()
        (target / "nested").mkdir()
        (target / "one.py").write_bytes(b"private first")
        (target / "nested/two.py").write_bytes(b"private second")
        return target

    def preview(self, app):
        response = app.test_client().get(self.url + "/preview", query_string={"path": "private"}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json["preview"]

    def submit(self, app, preview, **changes):
        return app.test_client().post(self.url, json={"request_id": self.request_id, "path": "private",
            "revision": preview["revision"], "confirm_references": False, **changes}, headers=self.headers)

    def wait(self, app, job_id=None):
        job_id = job_id or self.request_id
        deadline = time.monotonic() + 10
        while True:
            response = app.test_client().get(self.url + "/jobs/" + job_id, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            if not response.json["job"]["active"]:
                return response.json["job"]
            if time.monotonic() > deadline:
                self.fail("directory deletion worker did not finish")
            time.sleep(0.01)

    def test_full_http_flow_deletes_only_confirmed_tree_and_original_get_is_independent(self):
        with isolated_app() as (app, root):
            from fls_manager import script_directory_delete_records as records

            self.tree(root)
            (root / "scripts/unrelated.py").write_bytes(b"keep")
            preview = self.preview(app)
            result = self.submit(app, preview)
            self.assertEqual(result.status_code, 202, result.json)
            job = self.wait(app)
            self.assertEqual((job["status"], job["deleted"], job["total"]), ("completed", 4, 4))
            self.assertFalse((root / "scripts/private").exists())
            self.assertEqual((root / "scripts/unrelated.py").read_bytes(), b"keep")
            receipt_path = records._path("receipt", self.request_id)
            original = receipt_path.read_bytes()
            replacement = root / "scripts/private"
            replacement.mkdir()
            (replacement / "new.py").write_bytes(b"new")
            with patch("fls_manager.script_directory_delete_transaction.verify_remaining", side_effect=AssertionError("live scan")), \
                    patch("fls_manager.models.load_tasks", side_effect=AssertionError("tasks read")), \
                    patch("fls_manager.directory_jobs.DirectoryJobLock.probe", side_effect=AssertionError("retiring probe")):
                result = app.test_client().get(self.url + "/requests/" + self.request_id, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["receipt"]["status"], "completed")
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            for private in ("private", "one.py", "contents", "revision", str(root)):
                self.assertNotIn(private, result.get_data(as_text=True))
            self.assertEqual(receipt_path.read_bytes(), original)
            with patch("fls_manager.script_directory_delete_jobs._launch", side_effect=AssertionError("replayed")):
                repeated = self.submit(app, preview)
            self.assertEqual(repeated.status_code, 200, repeated.json)
            self.assertEqual((replacement / "new.py").read_bytes(), b"new")

    def test_busy_writers_and_changed_revision_are_refused_before_any_job_or_receipt(self):
        with isolated_app() as (app, root):
            from fls_manager.script_workspace import script_workspace

            target = self.tree(root)
            preview = self.preview(app)
            with script_workspace():
                response = self.submit(app, preview)
            self.assertEqual(response.status_code, 503, response.json)
            self.assertEqual(response.headers["Retry-After"], "1")
            self.assertFalse((root / ".script_directory_delete_requests").exists())
            (target / "one.py").write_bytes(b"modified")
            response = self.submit(app, preview)
            self.assertEqual(response.status_code, 409, response.json)
            self.assertEqual(response.json["code"], "delete_revision_conflict")
            self.assertFalse((root / ".script_directory_delete_requests").exists())

    def test_references_require_confirmation_and_tasks_are_never_rewritten(self):
        with isolated_app() as (app, root):
            from fls_manager.models import save_tasks

            self.tree(root)
            save_tasks([{"id": "linked", "name": "Linked", "command": "python private/one.py"}])
            before = (root / "data/tasks.json").read_bytes()
            preview = self.preview(app)
            response = self.submit(app, preview)
            self.assertEqual(response.status_code, 409, response.json)
            self.assertEqual(response.json["code"], "references_confirmation_required")
            response = self.submit(app, preview, confirm_references=True)
            self.assertEqual(response.status_code, 202, response.json)
            self.assertEqual(self.wait(app)["status"], "completed")
            self.assertEqual((root / "data/tasks.json").read_bytes(), before)

    def test_partial_result_continues_only_with_new_id_and_does_not_change_old_receipt(self):
        with isolated_app() as (app, root):
            from fls_manager import script_directory_delete_jobs as jobs
            from fls_manager import script_directory_delete_records as records
            from fls_manager import script_directory_delete_transaction as transaction

            self.tree(root)
            preview = self.preview(app)
            delete_next = transaction.delete_next
            calls = []

            def interrupt(*args):
                if calls:
                    raise transaction.DirectoryDeleteTransactionError("attempt_limit")
                calls.append(True)
                return delete_next(*args)

            with patch.object(transaction, "delete_next", interrupt):
                response = self.submit(app, preview)
                self.assertEqual(response.status_code, 202, response.json)
                stopped = self.wait(app)
            self.assertEqual((stopped["status"], stopped["deleted"]), ("partial", 1))
            original = records._path("receipt", self.request_id).read_bytes()
            response = app.test_client().get(self.url + "/jobs/" + self.request_id + "/remaining-preview", headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            continuation = {"request_id": "b" * 32, "revision": response.json["preview"]["revision"],
                            "confirm_references": False}
            response = app.test_client().post(self.url + "/jobs/" + self.request_id + "/continue",
                                               json=continuation, headers=self.headers)
            self.assertEqual(response.status_code, 202, response.json)
            self.assertEqual(self.wait(app)["status"], "completed")
            self.assertEqual(records._path("receipt", self.request_id).read_bytes(), original)
            previous = app.test_client().get(self.url + "/requests/" + self.request_id, headers=self.headers)
            self.assertEqual((previous.json["receipt"]["status"], previous.json["receipt"]["deleted"]), ("partial", 1))

    def test_worker_holds_exclusive_workspace_after_response_until_owner_cleanup(self):
        with isolated_app() as (app, root):
            from fls_manager import script_directory_delete_jobs as jobs
            from fls_manager.script_workspace import script_workspace
            from fls_manager.data_access import PanelStorageBusy

            self.tree(root)
            preview = self.preview(app)
            started, release = threading.Event(), threading.Event()
            execute = jobs._execute

            def paused(*args):
                started.set()
                if not release.wait(5):
                    raise AssertionError("worker release missing")
                return execute(*args)

            with patch.object(jobs, "_execute", paused):
                try:
                    response = self.submit(app, preview)
                    self.assertEqual(response.status_code, 202, response.json)
                    self.assertTrue(started.wait(3))
                    self.assertTrue(app.test_client().get(self.url + "/jobs/" + self.request_id,
                                                         headers=self.headers).json["job"]["active"])
                    with self.assertRaises(PanelStorageBusy):
                        with script_workspace():
                            self.fail("active deletion lost workspace")
                    original = app.test_client().get(self.url + "/requests/" + self.request_id, headers=self.headers)
                    self.assertEqual(original.json["receipt"]["status"], "unknown")
                finally:
                    release.set()
                self.assertEqual(self.wait(app)["status"], "completed")

    def test_task_reference_changes_between_batches_stop_before_next_delete(self):
        with isolated_app() as (app, root):
            from fls_manager import script_directory_delete_jobs as jobs
            from fls_manager import script_directory_delete_transaction as transaction
            from fls_manager.models import save_tasks

            self.tree(root)
            preview = self.preview(app)
            delete_next = transaction.delete_next
            calls = []

            def add_reference(*args):
                result = delete_next(*args)
                if not calls:
                    calls.append(True)
                    save_tasks([{"id": "new-link", "name": "New", "command": "python private/nested/two.py"}])
                return result

            with patch.object(jobs, "BATCH_SIZE", 1), patch.object(transaction, "delete_next", add_reference):
                response = self.submit(app, preview)
                self.assertEqual(response.status_code, 202, response.json)
                stopped = self.wait(app)
            self.assertEqual((stopped["status"], stopped["deleted"], stopped["code"]),
                             ("partial", 1, "reference_conflict"))
            self.assertTrue((root / ".script_directory_delete_jobs" / self.request_id / "tree/nested/two.py").is_file())

    def test_invalid_json_fields_ids_and_lost_result_never_launch_or_expose_records(self):
        with isolated_app() as (app, root):
            self.tree(root)
            preview = self.preview(app)
            self.assertEqual(app.test_client().get(self.url + "/requests/" + self.request_id).status_code, 401)
            self.assertEqual(app.test_client().post(self.url, json={}).status_code, 400)
            for changes in ({"unexpected": True}, {"request_id": "../outside"}, {"confirm_references": "yes"},
                            {"revision": "wrong"}):
                with self.subTest(changes=changes):
                    response = self.submit(app, preview, **changes)
                    self.assertEqual(response.status_code, 400, response.json)
            missing = app.test_client().get(self.url + "/requests/" + self.request_id, headers=self.headers)
            self.assertEqual(missing.status_code, 404, missing.json)
            self.assertFalse((root / ".script_directory_delete_requests").exists())
            self.assertTrue((root / "scripts/private/one.py").is_file())

    def test_duplicate_fields_csrf_installation_and_query_validation_precede_deletion(self):
        with isolated_app() as (app, root):
            from fls_manager.native_sessions import create_native_session

            self.tree(root)
            preview = self.preview(app)
            body = {"request_id": self.request_id, "path": "private", "revision": preview["revision"],
                    "confirm_references": False}
            duplicate = json.dumps(body)[:-1] + ',"path":"private"}'
            client = app.test_client()
            self.assertEqual(client.post(self.url, data=duplicate, content_type="application/json",
                                         headers=self.headers).status_code, 400)
            self.assertEqual(client.post(self.url, data=b" " * (16 * 1024 + 1), content_type="application/json",
                                         headers=self.headers).status_code, 413)
            self.assertEqual(client.post(self.url + "?resume=1", json=body, headers=self.headers).status_code, 400)
            with app.app_context():
                session, csrf, _ = create_native_session(TOKEN, remember=True, verified=True)
            client.set_cookie("fls_native_session", session)
            self.assertEqual(client.post(self.url, json=body, headers={"X-CSRF-Token": "invalid"}).status_code, 400)
            self.assertEqual(client.post(self.url, json=body, headers={"X-CSRF-Token": csrf,
                                         "X-FLS-Installation": "f" * 32}).status_code, 409)
            self.assertFalse((root / ".script_directory_delete_requests").exists())
            self.assertEqual(client.post(self.url, json=body, headers={"X-CSRF-Token": csrf}).status_code, 202)
            self.assertEqual(self.wait(app)["status"], "completed")
            self.assertEqual(client.get(self.url + "/requests/" + self.request_id + "?resume=1",
                                        headers=self.headers).status_code, 400)

    def test_thread_start_failure_releases_exclusive_lease_and_records_no_deletion(self):
        with isolated_app() as (app, root):
            from fls_manager.script_workspace import script_workspace

            self.tree(root)
            preview = self.preview(app)
            with patch("fls_manager.directory_jobs.threading.Thread.start", side_effect=RuntimeError("start failure")):
                response = self.submit(app, preview)
            self.assertEqual(response.status_code, 503, response.json)
            original = app.test_client().get(self.url + "/requests/" + self.request_id, headers=self.headers)
            self.assertEqual((original.json["receipt"]["deleted"], original.json["receipt"]["code"]), (0, "start_failed"))
            with script_workspace():
                self.assertTrue((root / "scripts/private/one.py").is_file())
            self.assertFalse(self.wait(app)["active"])

    def test_process_death_keeps_original_unknown_and_new_attempt_revalidates_remaining_identity(self):
        for mode in ("root", "delete"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import script_directory_delete_records as records

                self.tree(root)
                child = subprocess.Popen([sys.executable, "-c", WORKER, str(root), mode, TOKEN],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=os.environ.copy())
                try:
                    deadline = time.monotonic() + 15
                    while not (root / "paused").exists():
                        if child.poll() is not None or time.monotonic() > deadline:
                            self.fail("child did not reach deletion interruption point")
                        time.sleep(0.01)
                    live = app.test_client().get(self.url + "/jobs/" + self.request_id, headers=self.headers)
                    self.assertTrue(live.json["job"]["active"])
                    if mode == "root":
                        scope = records.read_scope(self.request_id, app.secret_key)
                        with patch("fls_manager.script_directory_delete_jobs._launch", side_effect=AssertionError("replayed")):
                            repeated = self.submit(app, {"revision": scope["revision"]})
                        self.assertEqual(repeated.status_code, 200, repeated.json)
                    child.kill()
                    child.wait(timeout=5)

                    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
                    job = self.wait(app)
                    self.assertEqual(job["status"], "unknown")
                    self.assertEqual(job["deleted"], 0)
                    original_path = records._path("receipt", self.request_id)
                    original = original_path.read_bytes()
                    response = app.test_client().get(self.url + "/requests/" + self.request_id, headers=self.headers)
                    self.assertEqual(response.json["receipt"]["status"], "unknown")
                    self.assertEqual(before, {path: path.read_bytes() for path in root.rglob("*") if path.is_file()})
                    preview = app.test_client().get(self.url + "/jobs/" + self.request_id + "/remaining-preview",
                                                    headers=self.headers)
                    if mode == "delete":
                        self.assertEqual(preview.status_code, 409, preview.json)
                        self.assertEqual(preview.json["code"], "entry_unknown")
                    else:
                        self.assertEqual(preview.status_code, 200, preview.json)
                        response = app.test_client().post(self.url + "/jobs/" + self.request_id + "/continue",
                            json={"request_id": "b" * 32, "revision": preview.json["preview"]["revision"],
                                  "confirm_references": False}, headers=self.headers)
                        self.assertEqual(response.status_code, 202, response.json)
                        self.assertEqual(self.wait(app)["status"], "completed")
                    self.assertEqual(original_path.read_bytes(), original)
                finally:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=5)

    def test_original_and_live_gets_do_not_repair_or_retire_an_interrupted_gate(self):
        with isolated_app() as (app, root):
            from fls_manager import script_directory_delete_jobs as jobs
            from fls_manager import script_directory_delete_records as records
            from fls_manager.backup_lease import release_process_lease

            self.tree(root)
            preview = self.preview(app)
            with patch.object(jobs, "_launch") as launch:
                response = self.submit(app, preview)
                self.assertEqual(response.status_code, 202, response.json)
                release_process_lease(launch.call_args.args[3])
            gate = jobs.DELETE_IDENTITIES.lease_path(self.request_id)
            gate.write_bytes(b"01")
            before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
            for suffix in ("/requests/", "/jobs/"):
                response = app.test_client().get(self.url + suffix + self.request_id, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(before, {path: path.read_bytes() for path in root.rglob("*") if path.is_file()})
            self.assertEqual(records.read_checkpoint(self.request_id, app.secret_key)["phase"], "prepared")

    def test_empty_and_executable_readonly_files_use_the_same_complete_flow(self):
        for readonly in (False, True):
            with self.subTest(readonly=readonly), isolated_app() as (app, root):
                target = root / "scripts/private"
                target.mkdir()
                if readonly:
                    (target / "one.cmd").write_bytes(b"not executed")
                    (target / "one.cmd").chmod(0o444)
                try:
                    preview = self.preview(app)
                    response = self.submit(app, preview)
                    self.assertEqual(response.status_code, 202, response.json)
                    job = self.wait(app)
                    self.assertEqual((job["status"], job["deleted"]), ("completed", 2 if readonly else 1))
                    self.assertFalse(target.exists())
                finally:
                    for remaining in root.rglob("one.cmd"):
                        remaining.chmod(0o666)
