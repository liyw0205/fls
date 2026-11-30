import json
import subprocess
import sys
import tarfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app


class NativeBackupActionReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    job_id = "b" * 32
    prefix = "/api/backup/native"

    def headers(self, app):
        return {"X-Token": TOKEN, "X-FLS-Installation": app.config["NATIVE_INSTALLATION"]["installation_id"]}

    def original(self, app):
        response = app.test_client().get(self.prefix + "/action-requests/" + self.request_id, headers=self.headers(app))
        self.assertEqual(response.status_code, 200, response.json)
        return response.json["receipt"]

    def live_cancel_job(self, backup):
        info = {"id": self.job_id, "items": ["data"], "type_text": "仅数据",
            "running": True, "status": "正在压缩", "filename": "", "size": 0,
            "size_text": "-", "error": "", "created_at": "2026-11-30 10:00:00",
            "updated_at": "2026-11-30 10:00:00"}
        event = threading.Event()
        backup.BACKUP_JOBS[self.job_id] = info
        backup.BACKUP_CANCEL_EVENTS[self.job_id] = event
        backup.persist_backup_job(info)
        return info, event

    def test_missing_original_get_is_readonly_and_authenticated(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            url = self.prefix + "/action-requests/" + self.request_id
            self.assertEqual(client.get(url).status_code, 401)
            response = client.get(url, headers=self.headers(app))
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json, {"ok": False, "code": "backup_receipt_missing"})
            self.assertFalse((root / ".backup_action_requests").exists())
            self.assertFalse((root / ".backup_action_requests.lock").exists())

    def test_create_original_is_submission_only_and_ignores_changed_jobs(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api, _common as backup
            body = {"request_id": self.request_id, "items": ["data"], "record_result": True}
            with patch.object(backup, "start_backup_job", return_value=self.request_id) as start:
                response = app.test_client().post(self.prefix + "/jobs", json=body, headers=self.headers(app))
            self.assertEqual(response.status_code, 200, response.json)
            start.assert_called_once_with(["data"], job_id=self.request_id)
            original = self.original(app)
            self.assertEqual(original, {"request_id": self.request_id, "kind": "backup", "action": "create",
                "state": "recorded", "status": "accepted", "job_id": self.request_id, "code": "backup_submitted"})
            path = root / ".backup_action_requests" / (self.request_id + ".json")
            before = path.read_bytes()
            with patch.object(api, "_read_jobs", side_effect=AssertionError("original read current jobs")), \
                    patch.object(api, "submit_backup_creation", side_effect=AssertionError("replayed create")):
                self.assertEqual(self.original(app), original)
                replay = app.test_client().post(self.prefix + "/jobs", json=body, headers=self.headers(app))
            self.assertEqual(replay.status_code, 200, replay.json)
            self.assertEqual(replay.json["receipt"], original)
            self.assertEqual(path.read_bytes(), before)

    def test_reservation_failure_for_each_action_has_zero_business_effects(self):
        for action in ("create", "delete", "cancel"):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                from fls_manager.routes.backup import native_api as api
                body = {"request_id": self.request_id, "record_result": True}
                endpoint = self.prefix + "/jobs"
                if action == "create":
                    body["items"] = ["data"]
                elif action == "delete":
                    endpoint = self.prefix + "/files/delete"
                    body.update(filename="fixture.tar.gz", version="f" * 64)
                else:
                    endpoint += "/" + self.job_id + "/cancel"
                with patch.object(actions, "_write", side_effect=OSError("fixture")), \
                        patch.object(api, "submit_backup_creation", side_effect=AssertionError("created before reservation")), \
                        patch.object(api, "submit_backup_cancellation", side_effect=AssertionError("cancelled before reservation")), \
                        patch.object(api, "_delete_backup_file", side_effect=AssertionError("deleted before reservation")):
                    response = app.test_client().post(endpoint, json=body, headers=self.headers(app))
                self.assertEqual(response.status_code, 503, response.json)
                self.assertFalse((root / ".backup_action_requests" / (self.request_id + ".json")).exists())

    def test_delete_terminal_save_failure_stays_unknown_and_never_repeats(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.routes.backup import _common as backup
            path = backup.backup_dir() / "fixture.tar.gz"
            path.write_bytes(b"fixture")
            body = {"request_id": self.request_id, "record_result": True, "filename": path.name,
                    "version": backup.backup_file_version(path.stat())}
            with patch.object(actions, "finish", side_effect=actions.BackupActionError()):
                response = app.test_client().post(self.prefix + "/files/delete", json=body, headers=self.headers(app))
            self.assertEqual(response.status_code, 503, response.json)
            self.assertFalse(path.exists())
            self.assertEqual(self.original(app)["status"], "unknown")
            path.write_bytes(b"replacement")
            replay = app.test_client().post(self.prefix + "/files/delete", json=body, headers=self.headers(app))
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(path.read_bytes(), b"replacement")

    def test_delete_direct_evidence_survives_legacy_receipt_save_failure(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import _common as backup, native_api as api
            path = backup.backup_dir() / "fixture.tar.gz"
            path.write_bytes(b"fixture")
            body = {"request_id": self.request_id, "record_result": True, "filename": path.name,
                    "version": backup.backup_file_version(path.stat())}
            real_write = api.write_json

            def fail_deleted(target, row):
                if row.get("state") == "deleted":
                    raise OSError("fixture")
                return real_write(target, row)

            with patch.object(api, "write_json", side_effect=fail_deleted):
                response = app.test_client().post(self.prefix + "/files/delete", json=body, headers=self.headers(app))
            self.assertEqual(response.status_code, 503, response.json)
            self.assertFalse(path.exists())
            self.assertEqual(self.original(app)["status"], "completed")

    def test_create_acceptance_is_recorded_before_legacy_final_receipt(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import _common as backup, actions
            body = {"request_id": self.request_id, "record_result": True, "items": ["data"]}
            real_write = actions.write_json

            def fail_final(path, row):
                if row.get("state") == "submitted":
                    raise OSError("fixture")
                return real_write(path, row)

            with patch.object(backup, "start_backup_job", return_value=self.request_id) as start, \
                    patch.object(actions, "write_json", side_effect=fail_final):
                response = app.test_client().post(self.prefix + "/jobs", json=body, headers=self.headers(app))
            self.assertEqual(response.status_code, 503, response.json)
            start.assert_called_once()
            self.assertEqual(self.original(app)["status"], "accepted")

    def test_create_terminal_failure_never_restarts_a_launched_job(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions
            from fls_manager.routes.backup import _common as backup
            body = {"request_id": self.request_id, "record_result": True, "items": ["data"]}
            with patch.object(backup, "start_backup_job", return_value=self.request_id) as start, \
                    patch.object(backup_actions, "finish", side_effect=backup_actions.BackupActionError()):
                response = app.test_client().post(self.prefix + "/jobs", json=body, headers=self.headers(app))
            self.assertEqual(response.status_code, 503, response.json)
            start.assert_called_once()
            self.assertEqual(self.original(app)["status"], "unknown")
            with patch.object(backup, "start_backup_job", side_effect=AssertionError("started duplicate")):
                self.assertEqual(app.test_client().post(self.prefix + "/jobs", json=body, headers=self.headers(app)).status_code, 200)

    def test_legacy_create_or_delete_cannot_backfill_a_new_original_result(self):
        for kind in ("create", "delete"):
            with self.subTest(kind=kind), isolated_app() as (app, root):
                from fls_manager.routes.backup import _common as backup, native_api as api
                request = {"request_id": self.request_id, "record_result": True}
                if kind == "create":
                    path = root / "data/backup_requests" / (self.request_id + ".json")
                    row = {"request_id": self.request_id, "state": "submitted", "items": ["data"]}
                    endpoint = self.prefix + "/jobs"
                    request["items"] = ["data"]
                else:
                    path = api._delete_receipt_path(self.request_id)
                    row = {"request_id": self.request_id, "kind": "delete", "filename": "fixture.tar.gz", "file_version": "f" * 64, "state": "deleted"}
                    endpoint = self.prefix + "/files/delete"
                    request.update(filename=row["filename"], version=row["file_version"])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(row), encoding="ascii")
                with patch.object(api, "submit_backup_creation", side_effect=AssertionError("replayed old create")), \
                        patch.object(backup, "backup_entry_unlink", side_effect=AssertionError("replayed old delete")):
                    response = app.test_client().post(endpoint, json=request, headers=self.headers(app))
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(self.original(app)["code"], "legacy_result_unavailable")

    def test_parallel_duplicate_create_invokes_executor_once(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import _common as backup
            barrier = threading.Barrier(3)
            body = {"request_id": self.request_id, "items": ["data"], "record_result": True}
            headers = self.headers(app)

            def submit(_):
                barrier.wait(timeout=5)
                return app.test_client().post(self.prefix + "/jobs", json=body, headers=headers)

            with patch.object(backup, "start_backup_job", return_value=self.request_id) as start, ThreadPoolExecutor(max_workers=3) as pool:
                responses = list(pool.map(submit, range(3)))
            self.assertEqual([item.status_code for item in responses], [200, 200, 200])
            start.assert_called_once()
            self.assertEqual(self.original(app)["status"], "accepted")

    def test_strict_flag_protocol_never_silently_downgrades(self):
        mutations = ({"record_result": False}, {"record_result": 1}, {"extra": True},
                     {"request_id": "bad"}, {"items": [[]]}, {"confirm_retry": True})
        for mutation in mutations:
            with self.subTest(mutation=mutation), isolated_app() as (app, root):
                from fls_manager.routes.backup import _common as backup
                body = {"request_id": self.request_id, "items": ["data"], "record_result": True, **mutation}
                with patch.object(backup, "start_backup_job", side_effect=AssertionError("invalid created")):
                    response = app.test_client().post(self.prefix + "/jobs", json=body, headers=self.headers(app))
                self.assertEqual(response.status_code, 400, response.json)
                self.assertFalse((root / ".backup_action_requests").exists())

    def test_capability_identity_query_and_restore_gates_have_zero_action_effects(self):
        with isolated_app() as (app, root):
            from fls_manager.backup_lease import try_process_lease, release_process_lease
            client = app.test_client()
            url = self.prefix + "/action-capabilities"
            self.assertEqual(client.get(url).status_code, 401)
            response = client.get(url, headers=self.headers(app))
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["capabilities"]["actions"], ["create", "delete", "cancel"])
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(client.get(url + "?observe=1", headers=self.headers(app)).status_code, 400)
            self.assertEqual(client.get(url, headers={**self.headers(app), "X-FLS-Installation": "f" * 32}).status_code, 409)
            lease = try_process_lease(root / ".backup_native_restore.lock")
            self.assertIsNotNone(lease)
            try:
                self.assertEqual(client.get(url, headers=self.headers(app)).status_code, 503)
                response = client.post(self.prefix + "/jobs", json={"request_id": self.request_id, "items": ["data"], "record_result": True}, headers=self.headers(app))
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(response.headers["Retry-After"], "1")
            finally:
                release_process_lease(lease)
            self.assertFalse((root / ".backup_action_requests").exists())

    def test_delete_replay_does_not_delete_a_same_name_replacement(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import _common as backup
            directory = root / "data" / "backups"
            directory.mkdir(exist_ok=True)
            path = directory / "fls_backup_fixture.tar.gz"
            path.write_bytes(b"fixture archive")
            body = {"request_id": self.request_id, "filename": path.name,
                    "version": backup.backup_file_version(path.stat()), "record_result": True}
            response = app.test_client().post(self.prefix + "/files/delete", json=body, headers=self.headers(app))
            self.assertEqual(response.status_code, 200, response.json)
            self.assertFalse(path.exists())
            original = self.original(app)
            self.assertEqual((original["status"], original["code"]), ("completed", "deleted"))
            path.write_bytes(b"replacement archive")
            with patch.object(backup, "backup_entry_unlink", side_effect=AssertionError("duplicate deleted replacement")):
                replay = app.test_client().post(self.prefix + "/files/delete", json=body, headers=self.headers(app))
            self.assertEqual(replay.status_code, 200, replay.json)
            self.assertEqual(replay.json["receipt"], original)
            self.assertEqual(path.read_bytes(), b"replacement archive")
            raw = (root / ".backup_action_requests" / (self.request_id + ".json")).read_bytes()
            self.assertNotIn(path.name.encode(), raw)
            self.assertNotIn(body["version"].encode(), raw)

    def test_worker_exit_after_unlink_never_deletes_a_replacement_on_recovery(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import _common as backup
            path = backup.backup_dir() / "fixture.tar.gz"
            path.write_bytes(b"original")
            body = {"request_id": self.request_id, "record_result": True, "filename": path.name,
                    "version": backup.backup_file_version(path.stat())}
            code = (
                "import json, os, sys\n"
                "from unittest.mock import patch\n"
                "from fls_manager.app import create_app\n"
                "from fls_manager import backup_actions\n"
                "app = create_app()\n"
                "with patch.object(backup_actions, 'finish', side_effect=lambda *args: os._exit(17)):\n"
                " app.test_client().post('/api/backup/native/files/delete', json=json.loads(sys.argv[1]),"
                " headers={'X-Token':'bulk-workflow-token',"
                "'X-FLS-Installation':app.config['NATIVE_INSTALLATION']['installation_id']})\n"
            )
            worker = subprocess.run([sys.executable, "-c", code, json.dumps(body)],
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(worker.returncode, 17, worker.stderr)
            self.assertFalse(path.exists())
            original = self.original(app)
            self.assertEqual((original["status"], original["code"]), ("unknown", "interrupted"))
            path.write_bytes(b"replacement")
            with patch.object(backup, "backup_entry_unlink", side_effect=AssertionError("recovery unlinked replacement")):
                replay = app.test_client().post(self.prefix + "/files/delete", json=body, headers=self.headers(app))
            self.assertEqual(replay.status_code, 200, replay.json)
            self.assertEqual(replay.json["receipt"], original)
            self.assertEqual(path.read_bytes(), b"replacement")

    def test_delete_rejection_and_direct_failure_are_frozen_without_retry(self):
        for mode in ("missing", "stale", "unlink_denied"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager.routes.backup import _common as backup
                path = backup.backup_dir() / "fixture.tar.gz"
                path.write_bytes(b"original")
                body = {"request_id": self.request_id, "record_result": True, "filename": path.name,
                        "version": backup.backup_file_version(path.stat())}
                if mode == "missing":
                    path.unlink()
                elif mode == "stale":
                    body["version"] = "0" * 64
                with patch.object(backup, "backup_entry_unlink", side_effect=PermissionError("fixture")) as unlink:
                    response = app.test_client().post(self.prefix + "/files/delete", json=body, headers=self.headers(app))
                status, outcome, code = {"missing": (404, "rejected", "not_found"),
                    "stale": (409, "rejected", "stale_file"), "unlink_denied": (500, "failed", "not_deleted")}[mode]
                self.assertEqual(response.status_code, status, response.json)
                self.assertEqual(unlink.call_count, int(mode == "unlink_denied"))
                original = self.original(app)
                self.assertEqual((original["status"], original["code"]), (outcome, code))
                with patch.object(backup, "backup_entry_unlink", side_effect=AssertionError("retried frozen delete")):
                    replay = app.test_client().post(self.prefix + "/files/delete", json=body, headers=self.headers(app))
                self.assertEqual(replay.json["receipt"], original)

    def test_cancel_has_its_own_identity_and_does_not_claim_job_stopped(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api, _common as backup
            info, event = self.live_cancel_job(backup)
            body = {"request_id": self.request_id, "record_result": True}
            url = self.prefix + "/jobs/" + self.job_id + "/cancel"
            with patch.object(event, "set", wraps=event.set) as signal:
                response = app.test_client().post(url, json=body, headers=self.headers(app))
            signal.assert_called_once_with()
            self.assertEqual(response.status_code, 200, response.json)
            self.assertTrue(event.is_set())
            self.assertTrue(info["running"])
            self.assertEqual(info["status"], "正在取消")
            original = self.original(app)
            self.assertEqual((original["action"], original["job_id"], original["status"], original["code"]),
                             ("cancel", self.job_id, "accepted", "cancel_requested"))
            path = root / ".backup_action_requests" / (self.request_id + ".json")
            before = path.read_bytes()
            info.update(running=False, status="已完成")
            backup.persist_backup_job(info)
            backup.BACKUP_JOBS.clear()
            backup.BACKUP_CANCEL_EVENTS.clear()
            with patch.object(api, "submit_backup_cancellation", side_effect=AssertionError("cancel replayed")), \
                    patch.object(api, "_read_jobs", side_effect=AssertionError("original read current jobs")):
                replay = app.test_client().post(url, json=body, headers=self.headers(app))
                self.assertEqual(self.original(app), original)
            self.assertEqual(replay.json["receipt"], original)
            self.assertEqual(path.read_bytes(), before)

    def test_old_cancellation_acceptance_cannot_be_a_new_original_result(self):
        for mode in ("cancelled", "finished_after_cancel", "signal_already_set"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager.routes.backup import _common as backup
                info, event = self.live_cancel_job(backup)
                if mode == "cancelled":
                    info.update(running=False, status="已取消")
                elif mode == "finished_after_cancel":
                    info.update(running=False, status="已完成", cancel_requested=True)
                else:
                    info.update(cancel_requested=True)
                    event.set()
                backup.persist_backup_job(info)
                with patch.object(event, "set", side_effect=AssertionError("repeated old cancellation")):
                    response = app.test_client().post(self.prefix + "/jobs/" + self.job_id + "/cancel",
                        json={"request_id": self.request_id, "record_result": True}, headers=self.headers(app))
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual((self.original(app)["status"], self.original(app)["code"]),
                                 ("unknown", "legacy_result_unavailable"))

    def test_cancel_terminal_save_failure_does_not_signal_twice(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.routes.backup import _common as backup
            _, event = self.live_cancel_job(backup)
            url = self.prefix + "/jobs/" + self.job_id + "/cancel"
            body = {"request_id": self.request_id, "record_result": True}
            with patch.object(event, "set", wraps=event.set) as signal, \
                    patch.object(actions, "finish", side_effect=actions.BackupActionError()):
                response = app.test_client().post(url, json=body, headers=self.headers(app))
            self.assertEqual(response.status_code, 503, response.json)
            signal.assert_called_once_with()
            self.assertTrue(event.is_set())
            self.assertEqual(self.original(app)["status"], "unknown")
            with patch.object(event, "set", side_effect=AssertionError("signalled twice")):
                replay = app.test_client().post(url, json=body, headers=self.headers(app))
            self.assertEqual(replay.status_code, 200, replay.json)
            self.assertEqual(replay.json["receipt"]["status"], "unknown")

    def test_cancel_intent_failure_does_not_signal_or_claim_acceptance(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import _common as backup
            _, event = self.live_cancel_job(backup)
            with patch.object(backup, "persist_backup_job", side_effect=OSError("fixture")), \
                    patch.object(event, "set", side_effect=AssertionError("unsaved cancellation")):
                response = app.test_client().post(self.prefix + "/jobs/" + self.job_id + "/cancel",
                    json={"request_id": self.request_id, "record_result": True}, headers=self.headers(app))
            self.assertEqual(response.status_code, 500, response.json)
            self.assertFalse(event.is_set())
            self.assertEqual(self.original(app)["status"], "unknown")

    def test_session_csrf_installation_and_invalid_original_queries(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            login = client.post("/api/auth/session", json={"token": TOKEN, "remember": False})
            self.assertEqual(login.status_code, 200, login.json)
            headers = {"X-CSRF-Token": login.json["csrf_token"],
                       "X-FLS-Installation": self.headers(app)["X-FLS-Installation"]}
            body = {"request_id": self.request_id, "record_result": True}
            url = self.prefix + "/jobs/" + self.job_id + "/cancel"
            self.assertEqual(client.post(url, json=body).status_code, 400)
            self.assertEqual(client.post(url, json=body, headers={**headers, "X-CSRF-Token": "wrong"}).status_code, 400)
            self.assertEqual(client.post(url, json=body, headers={"X-CSRF-Token": headers["X-CSRF-Token"]}).status_code, 400)
            self.assertEqual(client.post(url, json=body, headers={**headers, "X-FLS-Installation": "f" * 32}).status_code, 409)
            self.assertFalse((root / ".backup_action_requests").exists())
            response = client.post(url, json=body, headers=headers)
            self.assertEqual(response.status_code, 404, response.json)
            self.assertEqual(response.json["receipt"]["code"], "not_found")
            original = self.prefix + "/action-requests/" + self.request_id
            self.assertEqual(client.get(original, headers=headers).status_code, 200)
            self.assertEqual(client.get(original + "?observe=1", headers=headers).status_code, 400)
            self.assertEqual(client.get(self.prefix + "/action-requests/bad", headers=headers).status_code, 400)

    def test_changed_action_input_and_capacity_reject_without_business_effects(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.routes.backup import _common as backup
            body = {"request_id": self.request_id, "items": ["data", "scripts"], "record_result": True}
            with patch.object(backup, "start_backup_job", return_value=self.request_id) as start:
                first = app.test_client().post(self.prefix + "/jobs", json=body, headers=self.headers(app))
                self.assertEqual(first.status_code, 200, first.json)
                reordered = app.test_client().post(self.prefix + "/jobs", json={**body, "items": ["scripts", "data"]}, headers=self.headers(app))
                self.assertEqual(reordered.json["receipt"], first.json["receipt"])
                changed = app.test_client().post(self.prefix + "/jobs", json={**body, "items": ["scripts"]}, headers=self.headers(app))
                self.assertEqual(changed.status_code, 409, changed.json)
                switched = app.test_client().post(self.prefix + "/jobs/" + self.job_id + "/cancel",
                    json={"request_id": self.request_id, "record_result": True}, headers=self.headers(app))
                self.assertEqual(switched.status_code, 409, switched.json)
                with patch.object(actions, "MAX_RECORDS", 1):
                    full = app.test_client().post(self.prefix + "/jobs", json={**body, "request_id": "c" * 32}, headers=self.headers(app))
                self.assertEqual(full.status_code, 503, full.json)
                self.assertEqual(full.json["code"], "backup_receipts_full")
            start.assert_called_once()
            self.assertEqual(self.original(app), first.json["receipt"])

    def test_real_archive_completion_and_pruned_jobs_do_not_change_submission(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import _common as backup
            script = root / "scripts/example.py"
            script.write_text("print('fixture')", encoding="ascii")
            body = {"request_id": self.request_id, "items": ["scripts"], "record_result": True}
            with patch.object(backup, "write_dependencies_file"), \
                    patch.object(threading.Thread, "start", autospec=True, side_effect=lambda thread: thread.run()) as start:
                response = app.test_client().post(self.prefix + "/jobs", json=body, headers=self.headers(app))
            self.assertEqual(response.status_code, 200, response.json)
            start.assert_called_once()
            info = backup.get_backup_job(self.request_id)
            self.assertEqual(info["status"], "已完成", info.get("error"))
            with tarfile.open(backup.BACKUP_DIR / info["filename"]) as archive:
                self.assertEqual(archive.extractfile("scripts/example.py").read(), script.read_bytes())
            original = self.original(app)
            self.assertEqual((original["status"], original["code"]), ("accepted", "backup_submitted"))
            backup.BACKUP_JOBS.clear()
            backup.BACKUP_JOBS_FILE.write_text("{}", encoding="ascii")
            with patch.object(backup, "start_backup_job", side_effect=AssertionError("recreated pruned archive")):
                replay = app.test_client().post(self.prefix + "/jobs", json=body, headers=self.headers(app))
            self.assertEqual(replay.status_code, 200, replay.json)
            self.assertEqual(replay.json["receipt"], original)
