import contextlib
import json
import tarfile
import threading
import unittest
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN
from tests.test_notify_action_recovery import isolated_app
from tests import test_proxy_action_recovery as proxy_tests


class BackupRequestRecoveryTests(unittest.TestCase):
    authenticate = proxy_tests.ProxyActionRecoveryTests.authenticate
    form = proxy_tests.ProxyActionRecoveryTests.form

    def values(self, **extra):
        return dict({"request_id": "b" * 32, "items": ["scripts"]}, **extra)

    def post(self, client, data):
        return client.post("/api/backup/create", json=data, headers={"X-Token": TOKEN})

    @contextlib.contextmanager
    def inline_worker(self):
        from fls_manager.routes.backup import _common as backup
        with patch.object(backup, "write_dependencies_file"), patch.object(threading.Thread, "start", autospec=True, side_effect=lambda thread: thread.run()) as start:
            yield start

    def test_real_archive_lost_response_restart_and_pruned_job_never_duplicate(self):
        with isolated_app() as (app, base), self.inline_worker() as start:
            from fls_manager.routes.backup import _common as backup
            script = base / "scripts/example.py"
            script.write_text("print('preserved')")
            data = self.values()
            response = self.post(app.test_client(), data)
            self.assertEqual(response.status_code, 200)
            job_id = response.json["job_id"]
            info = app.test_client().get("/api/backup/job/" + job_id, headers={"X-Token": TOKEN}).json
            self.assertEqual(info["status"], "已完成")
            with tarfile.open(backup.BACKUP_DIR / info["filename"]) as archive:
                self.assertEqual(archive.extractfile("scripts/example.py").read(), script.read_bytes())
                self.assertNotIn("data/config.json", archive.getnames())
            self.assertEqual(app.test_client().get("/backup/download/" + info["filename"], headers={"X-Token": TOKEN}).status_code, 200)
            backup.BACKUP_JOBS.clear()
            self.assertEqual(self.post(app.test_client(), data).status_code, 200)
            self.assertEqual(self.post(app.test_client(), dict(data, items=["data"])).status_code, 409)
            backup.BACKUP_JOBS_FILE.write_text("{}")
            self.assertEqual(self.post(app.test_client(), data).status_code, 409)
            self.assertEqual(start.call_count, 1)
            self.assertEqual(backup.ACTIVE_BACKUP_WORKERS, 0)

    def test_invalid_selection_and_restore_conflict_have_no_job_or_receipt(self):
        for values in ({"items": []}, {"items": ["scripts", "bad"]}, {"items": "scripts"},
                       {"items": ["scripts", "scripts"]}, {"items": [{}]}, {"request_id": "../bad"},
                       {"confirm_retry": 1}, {"restore": True}):
            with self.subTest(values=values), isolated_app() as (app, base):
                from fls_manager.routes.backup import _common as backup
                data = self.values(**{key: value for key, value in values.items() if key != "restore"})
                backup.RESTORE_ACTIVE = bool(values.get("restore"))
                try:
                    with patch.object(backup, "start_backup_job") as start:
                        response = self.post(app.test_client(), data)
                        self.assertEqual(response.status_code, 409 if values.get("restore") else 400)
                        start.assert_not_called()
                    self.assertFalse(backup.BACKUP_JOBS_FILE.exists())
                    self.assertFalse((base / "data/backup_requests").exists())
                    self.assertEqual(backup.BACKUP_JOBS, {})
                finally:
                    backup.RESTORE_ACTIVE = False

    def test_legacy_form_rejects_invalid_or_duplicate_items_without_starting(self):
        with isolated_app() as (app, _):
            from fls_manager.routes.backup import api
            with patch.object(api, "start_backup_job") as start:
                for items in (["scripts", "bad"], ["scripts", "scripts"]):
                    self.assertEqual(app.test_client().post("/api/backup/create", data={"items": items}, headers={"X-Token": TOKEN}).status_code, 400)
                start.assert_not_called()

    def test_api_urlencoded_creation_requires_identity_and_replays_same_job(self):
        with isolated_app() as (app, base), self.inline_worker() as start:
            from fls_manager.routes.backup import _common as backup
            client = app.test_client()
            data = self.values(request_id="c" * 32)

            first = client.post("/api/backup/create", data=data, headers={"X-Token": TOKEN})
            self.assertEqual(first.status_code, 200)
            job_id = first.json["job_id"]
            self.assertEqual(backup.get_backup_job(job_id)["status"], "已完成")

            replay = client.post("/api/backup/create", data=data, headers={"X-Token": TOKEN})
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.json["job_id"], job_id)
            start.assert_called_once()

            missing_identity = client.post(
                "/api/backup/create", data={"items": ["scripts"]}, headers={"X-Token": TOKEN}
            )
            self.assertEqual(missing_identity.status_code, 400)
            invalid_selection = client.post(
                "/api/backup/create",
                data={"request_id": "d" * 32, "items": ["scripts", "bad"]},
                headers={"X-Token": TOKEN},
            )
            self.assertEqual(invalid_selection.status_code, 400)
            self.assertEqual(start.call_count, 1)
            self.assertFalse((base / "data/backup_requests" / ("d" * 32 + ".json")).exists())
            self.assertEqual(set(backup.BACKUP_JOBS), {job_id})

    def test_released_android_data_sync_uses_web_login_and_downloads_archive(self):
        from tests.test_auth_backup import csrf_token_from_html
        with isolated_app() as (app, base), self.inline_worker() as start:
            marker = base / "data/legacy-sync.txt"
            marker.write_bytes(b"original data")
            client = app.test_client()
            login = client.get("/login")
            response = client.post("/login", data={
                "token": TOKEN, "csrf_token": csrf_token_from_html(login.text)
            })
            self.assertEqual(response.status_code, 302)
            page = client.get("/backup")
            self.assertEqual(page.status_code, 200)
            headers = {"X-CSRF-Token": csrf_token_from_html(page.text), "Accept": "application/json"}
            path = "/api/backup/create"
            for form in ({"items": "scripts"}, {"items": ["data", "scripts"]},
                         {"items": ["data", "data"]}, {"items": "data", "request_id": ""},
                         {"items": "data", "confirm_retry": "1"}):
                with self.subTest(form=form):
                    self.assertEqual(client.post(path, data=form, headers=headers).status_code, 400)
            self.assertEqual(client.post(path, data={"items": "data"}).status_code, 400)
            self.assertEqual(client.post(path, json={"items": ["data"]}, headers=headers).status_code, 400)
            self.assertEqual(client.post(path, data={"items": "data"},
                                         headers={**headers, "X-Token": TOKEN}).status_code, 400)
            start.assert_not_called()
            created = client.post(path, data={"items": "data"}, headers=headers)
            self.assertEqual(created.status_code, 200, created.json)
            self.assertTrue(created.json["ok"])
            job_id = created.json["job_id"]
            self.assertRegex(job_id, r"^[0-9a-f]{32}$")
            job = client.get("/api/backup/job/" + job_id).json
            self.assertTrue(job["ok"])
            self.assertFalse(job["running"])
            self.assertEqual(job["status"], "已完成")
            with client.get("/backup/download/" + job["filename"]) as download:
                self.assertEqual(download.status_code, 200)
                self.assertEqual(len(download.data), job["size"])
                with tarfile.open(fileobj=BytesIO(download.data), mode="r:gz") as archive:
                    self.assertEqual(archive.extractfile("data/legacy-sync.txt").read(), marker.read_bytes())
                    self.assertFalse(any(name.startswith("scripts/") for name in archive.getnames()))
            start.assert_called_once()

    def test_native_job_keeps_the_published_archive_version_after_restart(self):
        with isolated_app() as (app, base), self.inline_worker() as start:
            from fls_manager.routes.backup import _common as backup
            client = app.test_client()
            headers = {"X-Token": TOKEN}
            prefix = "/api/backup/native"
            self.assertTrue(client.get(f"{prefix}/capabilities", headers=headers).json["job_file_version_enabled"])
            request_id = "4" * 32
            (base / "data/source.txt").write_bytes(b"sync this data")
            created = client.post(f"{prefix}/jobs", headers=headers, json={
                "request_id": request_id, "items": ["data"],
            })
            self.assertEqual(created.status_code, 200, created.json)
            backup.BACKUP_JOBS.clear()
            path = f"{prefix}/jobs/{request_id}"
            job = client.get(path, headers=headers).json["job"]
            self.assertEqual((job["status"], job["items"]), ("succeeded", ["data"]))
            self.assertRegex(job["file_version"], r"^[a-f0-9]{64}$")
            download = f"{prefix}/files/{job['filename']}/download?version={job['file_version']}"
            with client.get(download, headers=headers) as response:
                self.assertEqual(response.status_code, 200, response.status)
                with tarfile.open(fileobj=BytesIO(response.data), mode="r:gz") as archive:
                    self.assertEqual(archive.extractfile("data/source.txt").read(), b"sync this data")
            (backup.BACKUP_DIR / job["filename"]).write_bytes(b"replacement")
            self.assertEqual(client.get(path, headers=headers).json["job"]["file_version"], job["file_version"])
            self.assertEqual(client.get(download, headers=headers).status_code, 409)
            stored = json.loads(backup.BACKUP_JOBS_FILE.read_text())
            del stored[request_id]["file_version"]
            backup.BACKUP_JOBS_FILE.write_text(json.dumps(stored))
            self.assertNotIn("file_version", client.get(path, headers=headers).json["job"])
            start.assert_called_once()

    def test_bounded_history_keeps_active_unknown_and_cleanup_jobs_recoverable(self):
        with isolated_app() as (app, base):
            from fls_manager.routes.backup import _common as backup
            def job(job_id, *, running, status, updated_at, **extra):
                return {
                    "id": job_id,
                    "items": ["scripts"],
                    "type_text": "仅脚本",
                    "running": running,
                    "status": status,
                    "filename": "",
                    "size": 0,
                    "size_text": "-",
                    "error": "",
                    "created_at": "2020-01-01 00:00:00",
                    "updated_at": updated_at,
                    **extra,
                }

            protected = {
                "active": job("active", running=True, status="正在压缩", updated_at="2020-01-01 00:00:00"),
                "unknown": job("unknown", running=False, status="结果未知", updated_at="2020-01-02 00:00:00"),
                "cleanup": job(
                    "cleanup", running=False, status="失败", updated_at="2020-01-03 00:00:00",
                    staged_cleanup_pending=True, staged_cleanup_error="权限不足",
                ),
            }
            for info in protected.values():
                backup.persist_backup_job(info)
            terminal_ids = []
            for index in range(backup.BACKUP_JOB_LIMIT + 1):
                job_id = f"terminal-{index:03d}"
                terminal_ids.append(job_id)
                backup.persist_backup_job(job(
                    job_id, running=False, status="已完成", updated_at=f"2026-01-{index + 1:03d} 00:00:00"
                ))

            persisted = json.loads(backup.BACKUP_JOBS_FILE.read_text(encoding="utf-8"))
            self.assertTrue(set(protected).issubset(persisted))
            self.assertEqual(len(persisted), backup.BACKUP_JOB_LIMIT + len(protected))
            self.assertNotIn(terminal_ids[0], persisted)
            self.assertIn(terminal_ids[-1], persisted)

            backup.BACKUP_JOBS.clear()
            backup.BACKUP_CANCEL_EVENTS.clear()
            with patch.object(backup, "_remove_orphaned_backup_staging", return_value="fixture permission denied"):
                response = app.test_client().get("/api/backup/job/active", headers={"X-Token": TOKEN})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["status"], "结果未知")
            self.assertTrue(response.json["staged_cleanup_pending"])

            with patch.object(backup, "_remove_orphaned_backup_staging", return_value="fixture permission denied"):
                cleanup = app.test_client().get("/api/backup/job/cleanup", headers={"X-Token": TOKEN})
            self.assertEqual(cleanup.status_code, 200)
            self.assertTrue(cleanup.json["staged_cleanup_pending"])
            persisted = json.loads(backup.BACKUP_JOBS_FILE.read_text(encoding="utf-8"))
            self.assertIn("cleanup", persisted)
            self.assertEqual(len(persisted), backup.BACKUP_JOB_LIMIT + len(protected))

    def test_job_publication_failures_and_thread_failure_report_actual_state(self):
        for mode in ("before", "after", "thread"):
            with self.subTest(mode=mode), isolated_app() as (app, _):
                from fls_manager.routes.backup import _common as backup
                replace = Path.replace
                def publish(path, target):
                    if target == backup.BACKUP_JOBS_FILE:
                        if mode == "after":
                            replace(path, target)
                        raise OSError("fixture job write fault")
                    return replace(path, target)
                with patch.object(threading.Thread, "start", side_effect=OSError("fixture worker limit")) as start:
                    if mode == "thread":
                        response = self.post(app.test_client(), self.values())
                    else:
                        with patch.object(Path, "replace", publish):
                            response = self.post(app.test_client(), self.values())
                    self.assertEqual(response.status_code, 500 if mode == "before" else 503)
                    self.assertEqual(start.call_count, int(mode == "thread"))
                self.assertEqual(backup.ACTIVE_BACKUP_WORKERS, 0)
                if mode == "before":
                    self.assertNotIn("job_id", response.json)
                    with self.inline_worker() as start:
                        self.assertEqual(self.post(app.test_client(), self.values()).status_code, 200)
                        start.assert_called_once()
                else:
                    job_id = response.json["job_id"]
                    self.assertEqual(backup.get_backup_job(job_id)["status"], "结果未知" if mode == "after" else "启动失败")
                    with patch.object(threading.Thread, "start") as start:
                        self.assertEqual(self.post(app.test_client(), self.values()).status_code, 200)
                        start.assert_not_called()

    def test_receipt_failures_and_confirmation_keep_same_job_identity(self):
        for mode in ("prepared_before", "prepared_after", "launching_before", "launching_after", "submitted"):
            with self.subTest(mode=mode), isolated_app() as (app, _), self.inline_worker() as start:
                from fls_manager.routes.backup import actions
                write = actions.write_json
                def receipt(path, row):
                    if mode.startswith(row["state"]) or mode == "submitted" and row["state"] == "submitted":
                        if mode.endswith("after"):
                            write(path, row)
                        raise OSError("fixture receipt fault")
                    return write(path, row)
                with patch.object(actions, "write_json", side_effect=receipt):
                    response = self.post(app.test_client(), self.values())
                self.assertEqual(response.status_code, 503 if mode == "submitted" else 500)
                self.assertEqual(start.call_count, int(mode == "submitted"))
                response = self.post(app.test_client(), self.values())
                if mode == "launching_after":
                    self.assertEqual(response.status_code, 409)
                    self.assertTrue(response.json["resolved"])
                    self.assertEqual(self.post(app.test_client(), self.values(confirm_retry=True)).status_code, 409)
                    start.assert_not_called()
                    continue
                if mode in ("prepared_after", "launching_before"):
                    self.assertEqual(response.status_code, 409)
                    self.assertTrue(response.json["confirm_required"])
                    response = self.post(app.test_client(), self.values(confirm_retry=True))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(start.call_count, 1)
                self.assertEqual(response.json["job_id"], "b" * 32)

    def test_missing_history_after_lost_submission_receipt_never_restarts(self):
        with isolated_app() as (app, _), self.inline_worker() as start:
            from fls_manager.routes.backup import actions, _common as backup
            write = actions.write_json
            def receipt(path, row):
                if row["state"] == "submitted":
                    raise OSError("fixture submitted receipt lost")
                return write(path, row)
            with patch.object(actions, "write_json", side_effect=receipt):
                self.assertEqual(self.post(app.test_client(), self.values()).status_code, 503)
            backup.BACKUP_JOBS.clear()
            backup.BACKUP_JOBS_FILE.write_text("{}")
            self.assertEqual(self.post(app.test_client(), self.values(confirm_retry=True)).status_code, 409)
            start.assert_called_once()

    def test_corrupt_job_and_receipt_storage_is_preserved(self):
        for target in ("jobs", "request"):
            for raw in ("{", "null", "[]", '{"wrong":{}}'):
                with self.subTest(target=target, raw=raw), isolated_app() as (app, base):
                    from fls_manager.routes.backup import _common as backup
                    path = backup.BACKUP_JOBS_FILE if target == "jobs" else base / "data/backup_requests" / ("b" * 32 + ".json")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(raw)
                    with patch.object(threading.Thread, "start") as start:
                        self.assertEqual(self.post(app.test_client(), self.values()).status_code, 500)
                        start.assert_not_called()
                    self.assertEqual(path.read_text(), raw)
                    if target == "jobs":
                        self.assertEqual(app.test_client().get("/api/backup/job/" + "b" * 32, headers={"X-Token": TOKEN}).status_code, 500)

    def test_concurrent_replays_reserve_restore_boundary_before_worker_runs(self):
        with isolated_app() as (app, _):
            from fls_manager.routes.backup import _common as backup
            entered, release, done = threading.Event(), threading.Event(), threading.Event()
            finish = backup.end_backup_activity
            def worker(*args):
                entered.set()
                release.wait(5)
            def finished():
                finish()
                done.set()
            with patch.object(backup, "_create_backup_worker", side_effect=worker) as run, patch.object(backup, "end_backup_activity", side_effect=finished):
                try:
                    with ThreadPoolExecutor(2) as pool:
                        responses = list(pool.map(lambda _: self.post(app.test_client(), self.values()), range(2)))
                    self.assertTrue(entered.wait(2))
                    self.assertEqual([response.status_code for response in responses], [200, 200])
                    self.assertFalse(backup.try_begin_restore_activity())
                    self.assertEqual(run.call_count, 1)
                finally:
                    release.set()
                    self.assertTrue(done.wait(3))
            self.assertTrue(backup.try_begin_restore_activity())
            backup.end_restore_activity()

    def test_form_csrf_permission_and_recovery_are_executable(self):
        with isolated_app() as (app, _), self.inline_worker() as start:
            client = app.test_client()
            self.assertEqual(client.post("/api/backup/create", json=self.values()).status_code, 400)
            self.authenticate(client)
            form = self.form(client.get("/backup"), "/backup/create")
            data = dict(form["fields"], items=["scripts"])
            self.assertEqual(client.post(form["action"], data=dict(data, csrf_token="wrong")).status_code, 400)
            with patch("fls_manager.auth.query_token_enabled", return_value=False):
                self.assertEqual(client.post("/api/backup/create?token=" + TOKEN, json=self.values(), headers={"X-CSRF-Token": "proxy-csrf"}).status_code, 403)
            with client.session_transaction() as session:
                session["token_expire_at"] = 1
            self.assertEqual(client.post("/api/backup/create", json=self.values(), headers={"X-CSRF-Token": "proxy-csrf"}).status_code, 401)
            self.authenticate(client)
            from fls_manager.routes.backup import actions
            with patch.object(actions, "write_json", side_effect=OSError("disk unavailable")):
                response = client.post(form["action"], data=data)
            self.assertEqual(response.status_code, 500)
            recovery = self.form(response, "/backup/create")
            response = client.post(recovery["action"], data=recovery["fields"])
            self.assertEqual(response.status_code, 200)
            self.assertIn("查看原备份进度", response.get_data(as_text=True))
            self.assertEqual(client.post(recovery["action"], data=recovery["fields"]).status_code, 200)
            start.assert_called_once()
