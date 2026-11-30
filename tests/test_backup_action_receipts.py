import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app


class BackupActionReceiptTests(unittest.TestCase):
    request_id = "a" * 32

    def test_exact_public_schema_and_private_input_never_persist(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            context, created = actions.prepare(self.request_id, "delete", {"filename": "private-file", "path": "private-path"}, app.secret_key)
            self.assertTrue(created)
            self.assertEqual(actions.original_result(self.request_id, app.secret_key), {
                "request_id": self.request_id, "kind": "backup", "action": "delete",
                "state": "unknown", "status": "unknown", "job_id": None, "code": "interrupted"})
            actions.finish(context, "completed", "deleted")
            row = actions.original_result(self.request_id, app.secret_key)
            self.assertEqual((row["state"], row["status"], row["code"]), ("recorded", "completed", "deleted"))
            raw = (root / ".backup_action_requests" / (self.request_id + ".json")).read_bytes()
            self.assertNotIn(b"private", raw)
            self.assertNotIn(app.secret_key.encode(), raw)

    def test_all_admitted_terminal_outcomes_and_frozen_results(self):
        cases = (("create", "accepted", "backup_submitted"), ("create", "rejected", "busy"),
                 ("delete", "completed", "deleted"), ("delete", "failed", "not_deleted"),
                 ("delete", "rejected", "not_found"), ("delete", "rejected", "stale_file"),
                 ("cancel", "accepted", "cancel_requested"), ("cancel", "rejected", "not_found"),
                 ("cancel", "rejected", "not_cancellable"))
        for action, status, code in cases:
            with self.subTest(case=(action, status, code)), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                job_id = self.request_id if action == "create" else "legacy-job" if action == "cancel" else None
                context, _ = actions.prepare(self.request_id, action, {}, app.secret_key, job_id=job_id)
                stale, _ = actions.prepare(self.request_id, action, {}, app.secret_key, job_id=job_id)
                actions.finish(context, status, code)
                original = actions.original_result(self.request_id, app.secret_key)
                self.assertEqual((original["status"], original["code"]), (status, code))
                for attempt in (context, stale):
                    with self.assertRaises(actions.BackupActionError) as frozen:
                        actions.finish(attempt, status, code)
                    self.assertEqual(frozen.exception.status, 409)

    def test_duplicate_and_changed_input_never_overwrite(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            context, _ = actions.prepare(self.request_id, "delete", {"version": "one"}, app.secret_key)
            before = (root / ".backup_action_requests" / (self.request_id + ".json")).read_bytes()
            self.assertFalse(actions.prepare(self.request_id, "delete", {"version": "one"}, app.secret_key)[1])
            for action, data in (("delete", {"version": "two"}), ("cancel", {"version": "one"})):
                with self.subTest(action=action), self.assertRaises(actions.BackupActionError) as conflict:
                    actions.prepare(self.request_id, action, data, app.secret_key)
                self.assertEqual(conflict.exception.status, 409)
            self.assertEqual((root / ".backup_action_requests" / (self.request_id + ".json")).read_bytes(), before)
            self.assertEqual(context.row["status"], "unknown")

    def test_capacity_including_zero_never_evicts_originals(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            with patch.object(actions, "MAX_RECORDS", 0), self.assertRaises(actions.BackupActionError) as full:
                actions.prepare(self.request_id, "delete", {}, app.secret_key)
            self.assertEqual(full.exception.code, "backup_receipts_full")
            actions.prepare(self.request_id, "delete", {}, app.secret_key)
            with patch.object(actions, "MAX_RECORDS", 1):
                self.assertFalse(actions.prepare(self.request_id, "delete", {}, app.secret_key)[1])
                self.assertEqual(actions.original_result(self.request_id, app.secret_key)["status"], "unknown")
                with self.assertRaises(actions.BackupActionError):
                    actions.prepare("b" * 32, "delete", {}, app.secret_key)
            self.assertEqual(len(list((root / ".backup_action_requests").iterdir())), 1)

    def test_initial_and_terminal_publication_failures_keep_original_bytes(self):
        for phase in ("prepare", "finish"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                path = root / ".backup_action_requests" / (self.request_id + ".json")
                context = None
                if phase == "finish":
                    context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
                before = path.read_bytes() if path.exists() else None
                with patch.object(actions, "publish_receipt", side_effect=OSError("fixture")), self.assertRaises(actions.BackupActionError):
                    if phase == "prepare":
                        actions.prepare(self.request_id, "delete", {}, app.secret_key)
                    else:
                        actions.finish(context, "completed", "deleted")
                self.assertEqual(path.read_bytes() if path.exists() else None, before)
                self.assertEqual(list(path.parent.glob(".backup-action-*")), [])
                if context is not None:
                    self.assertEqual(context.row["state"], "prepared")

    def test_tampered_oversized_and_linked_records_are_unavailable(self):
        for mutation in ("signature", "oversize", "hardlink", "symlink"):
            with self.subTest(mutation=mutation), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                actions.prepare(self.request_id, "delete", {}, app.secret_key)
                path = root / ".backup_action_requests" / (self.request_id + ".json")
                if mutation == "signature":
                    row = json.loads(path.read_bytes())
                    row["signature"] = "0" * 64
                    path.write_text(json.dumps(row), encoding="ascii")
                elif mutation == "oversize":
                    path.write_bytes(b" " * (actions.MAX_RECORD_BYTES + 1))
                else:
                    try:
                        if mutation == "hardlink":
                            if not hasattr(os, "link"):
                                self.skipTest("platform has no hardlink API")
                            os.link(path, path.with_suffix(".alias"))
                        else:
                            path.rename(path.with_suffix(".target"))
                            path.symlink_to(path.with_suffix(".target"))
                    except OSError as exc:
                        self.skipTest("platform link permission: " + str(exc))
                with self.assertRaises(actions.BackupActionError) as invalid:
                    actions.original_result(self.request_id, app.secret_key)
                self.assertEqual(invalid.exception.status, 503)

    def test_directory_sync_failure_keeps_published_result_and_never_reclaims_id(self):
        for phase in ("prepare", "finish"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                context = None
                if phase == "finish":
                    context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
                with patch.object(actions.backup_commit, "_sync_directory", side_effect=OSError("fixture")), \
                        self.assertRaises(actions.BackupActionError):
                    if phase == "prepare":
                        actions.prepare(self.request_id, "delete", {}, app.secret_key)
                    else:
                        actions.finish(context, "completed", "deleted")
                original = actions.original_result(self.request_id, app.secret_key)
                self.assertEqual(original["status"], "unknown" if phase == "prepare" else "completed")
                self.assertFalse(actions.prepare(self.request_id, "delete", {}, app.secret_key)[1])
                self.assertEqual(list((root / ".backup_action_requests").glob(".backup-action-*")), [])

    def test_fresh_worker_get_uses_original_without_current_job_or_legacy_receipt(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            context, _ = actions.prepare(self.request_id, "create", {"items": ["scripts"]},
                                         app.secret_key, job_id=self.request_id)
            actions.finish(context, "accepted", "backup_submitted")
            path = root / ".backup_action_requests" / (self.request_id + ".json")
            before = path.read_bytes()
            code = (
                "import json\n"
                "from fls_manager.app import create_app\n"
                "app = create_app()\n"
                "response = app.test_client().get('/api/backup/native/action-requests/' + 'a'*32,"
                "headers={'X-Token':'bulk-workflow-token'})\n"
                "assert response.status_code == 200, response.json\n"
                "print(json.dumps(response.json['receipt']))\n"
            )
            worker = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
            self.assertEqual(worker.returncode, 0, worker.stderr)
            self.assertEqual(json.loads(worker.stdout), actions.original_result(self.request_id, app.secret_key))
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse((root / "data/backup_requests").exists())
            self.assertFalse((root / "data/backup_jobs.json").exists())

    def test_signed_but_contradictory_schemas_never_report_success(self):
        changes = ({"version": True}, {"request_id": "b" * 32}, {"action": "other"},
                   {"job_id": "a" * 32}, {"status": "completed", "code": "deleted"},
                   {"state": "finished", "status": "accepted", "code": "backup_submitted"},
                   {"extra": "private"}, {"state": "finished", "status": "completed", "code": "cancel_requested"})
        for change in changes:
            with self.subTest(change=change), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
                row = {**context.row, **change}
                raw = actions._encoded({**row, "signature": actions._signature(row, app.secret_key, b"receipt")})
                path = root / ".backup_action_requests" / (self.request_id + ".json")
                path.write_bytes(raw)
                with self.assertRaises(actions.BackupActionError):
                    actions.original_result(self.request_id, app.secret_key)
                self.assertEqual(path.read_bytes(), raw)

    def test_parallel_threads_and_workers_reserve_each_identity_once(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                claimed = list(pool.map(lambda _: actions.prepare(self.request_id, "delete", {}, app.secret_key)[1], range(4)))
            self.assertEqual(sum(claimed), 1)
            command = [sys.executable, "-c", (
                "from fls_manager.backup_actions import prepare\n"
                "print(int(prepare('b'*32,'delete',{},'bulk-workflow-secret')[1]))\n")]
            workers = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
            try:
                claims = []
                for worker in workers:
                    output, error = worker.communicate(timeout=10)
                    self.assertEqual(worker.returncode, 0, error)
                    claims.append(int(output.strip()))
                self.assertEqual(sum(claims), 1)
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                    worker.communicate()
            result = app.test_client().get("/api/backup/native/action-requests/" + "b" * 32, headers={"X-Token": TOKEN})
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["receipt"]["status"], "unknown")

    def test_reader_keeps_opened_checkpoint_during_atomic_terminal_publication(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.receipt_io import open_receipt
            context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
            path = root / ".backup_action_requests" / (self.request_id + ".json")
            with os.fdopen(open_receipt(path), "rb") as reader:
                before = reader.read()
                actions.finish(context, "completed", "deleted")
                reader.seek(0)
                self.assertEqual(reader.read(), before)
            self.assertNotEqual(path.read_bytes(), before)

    def test_original_get_never_takes_writer_lock_or_reads_current_backup_state(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.routes.backup import native_api as api
            context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
            actions.finish(context, "completed", "deleted")
            path = root / ".backup_action_requests" / (self.request_id + ".json")
            before = path.read_bytes()
            with patch.object(actions, "_locked", side_effect=AssertionError("GET took writer lock")), \
                    patch.object(actions, "_write", side_effect=AssertionError("GET wrote")), \
                    patch.object(api, "_read_jobs", side_effect=AssertionError("GET read jobs")), \
                    patch.object(api, "_read_delete_receipt", side_effect=AssertionError("GET read legacy result")), \
                    patch.object(api, "_native_restore_records", side_effect=AssertionError("GET read restore records")):
                result = app.test_client().get("/api/backup/native/action-requests/" + self.request_id, headers={"X-Token": TOKEN})
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(path.read_bytes(), before)
