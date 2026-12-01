import json
import os
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from tests import test_backup_recovery_auth as signing_tests
from tests.test_notify_action_recovery import isolated_app


class BackupRecoveryRequestTests(unittest.TestCase):
    restore_id = "a" * 32
    login = signing_tests.BackupRecoveryAuthorizationTests.login
    owner = signing_tests.BackupRecoveryAuthorizationTests.owner
    stage = signing_tests.BackupRecoveryAuthorizationTests.stage
    commit = signing_tests.BackupRecoveryAuthorizationTests.commit

    def prepare(self, app, base, *, hook=None):
        from fls_manager import backup_actions, backup_commit
        from fls_manager.routes.backup import native_api as api
        if hook is not None:
            @app.before_request
            def after_authorization():
                from fls_manager.backup_recovery_requests import current
                if current() is not None:
                    hook()
        client, headers, cookie = self.login(app)
        api._release_process_lease(api._try_process_lease(api.RESTORE_PROCESS_LOCK_PATH))
        owner = self.owner(app, base, headers)
        headers.pop("Cookie")
        headers["X-FLS-Installation"] = app.config["NATIVE_INSTALLATION"]["installation_id"]
        headers["X-FLS-Recovery-Restore"] = self.restore_id
        api._ensure_private_directory(api.RESTORE_DIR)
        api._write_native_restore({
            "version": 1, "request_id": self.restore_id, "preflight_id": "b" * 32,
            "archive_sha256": "c" * 64, "archive_size_bytes": 12, "filename": "full.tar.gz",
            "restore_items": ["data"], "restore_dependencies": False,
            "state": "committing", "live_state_unchanged": False,
            "scheduler_state": "pending", "scheduler_operation_id": "", "scheduler_error": "",
            "dependency_state": "not_requested", "dependency_operation_id": "",
            "dependency_error": "", "dependency_output": "", "error": "",
            "created_at": 1, "updated_at": 2,
        })
        context, _ = backup_actions.prepare_restore(self.restore_id, "submit", {}, app.secret_key,
                                                   restore_id=self.restore_id)
        backup_actions.finish(context, "accepted", "restore_submitted")
        entry = self.stage(base)
        rename = backup_commit._rename

        def interrupt(source, target, identity):
            rename(source, target, identity)
            raise signing_tests.InterruptedCommit()

        with patch.object(backup_commit, "_rename", side_effect=interrupt):
            with self.assertRaises(signing_tests.InterruptedCommit):
                self.commit(app, base, entry, owner)
        self.assertFalse((base / "data").exists())
        return client, headers, cookie, entry

    def test_real_cookie_reads_bound_installation_and_recovers_moved_data(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_commit
            client, headers, _, _ = self.prepare(app, base)
            response = client.get("/api/about/native/installation", headers=headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["installation"]["installation_id"], headers["X-FLS-Installation"])
            response = client.post(f"/api/backup/native/restores/{self.restore_id}/recover-directories",
                json={"request_id": "d" * 32, "record_result": True, "confirm": True}, headers=headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["receipt"]["code"], "directories_rolled_back")
            self.assertIsNone(backup_commit.read(base, self.restore_id))
            self.assertTrue((base / "data/config.json").exists())
            self.assertEqual(client.get("/api/about/native/installation", headers=headers).status_code, 200)

    def test_gets_read_only_the_bound_restore_and_paginate_after_selection(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_commit, native_sessions
            from fls_manager.routes.backup import native_api as api, directory_evidence
            client, headers, _, _ = self.prepare(app, base)
            unrelated = api.RESTORE_DIR / ("f" * 32 + ".json")
            unrelated.write_bytes(b"{")
            paths = [base / backup_commit.JOURNAL_NAME / (self.restore_id + ".json"),
                     api._native_restore_path(self.restore_id),
                     base / ".backup_recovery_grants" / (self.restore_id + ".json")]
            before = [path.read_bytes() for path in paths]
            reads = ["/api/backup/native/capabilities", "/api/backup/native/restore-action-capabilities",
                "/api/backup/native/maintenance-action-capabilities",
                f"/api/backup/native/restores/{self.restore_id}",
                f"/api/backup/native/restore-action-requests/{self.restore_id}",
                f"/api/backup/native/directory-maintenance/{self.restore_id}"]
            with patch.object(api, "_native_restore_records", side_effect=AssertionError("unbounded restore scan")), patch.object(
                    directory_evidence, "ids", side_effect=AssertionError("unrelated archive scan")), patch.object(
                    native_sessions, "_connect", side_effect=AssertionError("session database read during fallback")):
                for path in reads:
                    with self.subTest(path=path):
                        response = client.get(path, headers=headers)
                        self.assertEqual(response.status_code, 200, response.json)
                        if "restore" in response.json:
                            self.assertFalse(response.json["restore"]["active"])
                        if path.endswith("/restore-action-capabilities"):
                            self.assertEqual(response.json["capabilities"]["actions"],
                                             ["submit", "resolve", "recover_directories"])
                        if path.endswith("/maintenance-action-capabilities"):
                            self.assertEqual(response.json["capabilities"]["actions"],
                                             ["cleanup_dependencies", "recover_directories", "finalize_directories", "acknowledge_archive"])
                for path in ("restores", "directory-maintenance"):
                    for offset in (0, 1):
                        response = client.get(f"/api/backup/native/{path}?limit=1&offset={offset}", headers=headers)
                        self.assertEqual(response.status_code, 200, response.json)
                        self.assertEqual(response.json["total"], 1)
                        self.assertEqual([item["request_id"] for item in response.json["items"]],
                                         [self.restore_id] if offset == 0 else [])
                        self.assertFalse(response.json["has_more"])
            self.assertEqual([path.read_bytes() for path in paths], before)
            self.assertFalse((base / "data").exists())

    def test_result_url_resolves_signed_target_and_rejects_other_actions_and_protocols(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_actions as actions
            client, headers, _, _ = self.prepare(app, base)
            cases = [("restore", "recover_directories", "d", self.restore_id, True),
                     ("restore", "resolve", "e", self.restore_id, False),
                     ("restore", "submit", "f", "f" * 32, False),
                     ("maintenance", "recover_directories", "1", self.restore_id, True),
                     ("maintenance", "finalize_directories", "2", self.restore_id, True),
                     ("maintenance", "cleanup_dependencies", "3", self.restore_id, False)]
            with app.app_context():
                for kind, action, char, target, _ in cases:
                    if kind == "restore":
                        actions.prepare_restore(char * 32, action, {}, app.secret_key, restore_id=target)
                    else:
                        actions.prepare_maintenance(char * 32, action, {}, app.secret_key, restore_id=target,
                                                    operation_id="b" * 32 if action == "cleanup_dependencies" else None)
            for kind, _, char, target, allowed in cases:
                with self.subTest(kind=kind, action=char):
                    response = client.get(f"/api/backup/native/{kind}-action-requests/{char * 32}", headers=headers)
                    self.assertEqual(response.status_code, 200 if allowed else 503, response.json)
                    if allowed:
                        self.assertEqual(response.json["receipt"]["restore_id"], target)
            no_selection = {key: value for key, value in headers.items() if key != "X-FLS-Recovery-Restore"}
            self.assertEqual(client.get(f"/api/backup/native/restore-action-requests/{'d' * 32}",
                                        headers=no_selection).status_code, 200)
            self.assertEqual(client.get(f"/api/backup/native/maintenance-action-requests/{'d' * 32}",
                                        headers=headers).status_code, 503)

    def test_other_endpoints_methods_targets_and_credentials_have_no_effect(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_commit
            from fls_manager.routes.backup import native_api as api
            client, headers, _, entry = self.prepare(app, base)
            journal = base / backup_commit.JOURNAL_NAME / (self.restore_id + ".json")
            before = journal.read_bytes()
            receipts = set((base / ".backup_action_requests").iterdir())
            denied = [("GET", "/api/about/native/info"), ("GET", "/api/backup/native/files"),
                ("GET", "/api/backup/native/jobs"), ("GET", "/api/tasks"),
                ("POST", "/api/auth/session"), ("POST", "/api/auth/logout"),
                ("POST", "/api/backup/native/restores"),
                ("POST", f"/api/backup/native/restores/{self.restore_id}/resolve"),
                ("POST", f"/api/backup/native/restores/{self.restore_id}/dependencies"),
                ("GET", f"/api/backup/native/restores/{'b' * 32}"),
                ("HEAD", "/api/about/native/installation"), ("OPTIONS", "/api/about/native/installation")]
            for method, path in denied:
                with self.subTest(method=method, path=path):
                    response = client.open(path, method=method, json={"confirm": True}, headers=headers)
                    self.assertNotEqual(response.status_code, 200)
            for changed in ({"X-CSRF-Token": "wrong"}, {"X-CSRF-Token": ""},
                            {"X-FLS-Installation": "b" * 32}, {"X-FLS-Recovery-Restore": "b" * 32}):
                response = client.post(f"/api/backup/native/restores/{self.restore_id}/recover-directories",
                    json={"confirm": True, "record_result": True, "request_id": "d" * 32},
                    headers=dict(headers, **changed))
                self.assertEqual(response.status_code, 503, response.json)
            other = app.test_client()
            other.set_cookie("fls_native_session", "z" * 43)
            self.assertEqual(other.get("/api/about/native/installation", headers=headers).status_code, 503)
            self.assertEqual(client.get("/api/about/native/installation?token=invalid", headers=headers).status_code, 503)
            self.assertEqual(client.post(f"/api/backup/native/restores/{self.restore_id}/recover-directories",
                json={"confirm": True}, headers=headers).status_code, 403)
            self.assertEqual(set((base / ".backup_action_requests").iterdir()), receipts)
            self.assertEqual(journal.read_bytes(), before)
            self.assertFalse((base / "data").exists())
            self.assertTrue((entry["workspace"] / "previous").exists())
            self.assertIsNotNone(api._read_native_restore(self.restore_id))

    def test_nested_ordinary_business_reads_remain_blocked_inside_recovery_request(self):
        with isolated_app() as (app, base):
            from fls_manager import models
            from fls_manager.config import load_auth_config
            from fls_manager.data_access import PanelStorageBusy, directory_access
            from fls_manager.storage import storage_transaction
            visited = []

            def nested():
                for callback in (load_auth_config, models.load_tasks):
                    with self.assertRaises(PanelStorageBusy):
                        callback()
                for guard in (directory_access(), storage_transaction()):
                    with self.assertRaises(PanelStorageBusy), guard:
                        self.fail("ordinary access entered")
                visited.append(True)

            client, headers, _, _ = self.prepare(app, base, hook=nested)
            self.assertEqual(client.get("/api/about/native/installation", headers=headers).status_code, 200)
            self.assertEqual(visited, [True])

    def test_active_owner_and_late_identity_changes_reserve_no_action(self):
        for change in ("owner", "expiry", "grant", "journal", "workspace", "installation"):
            with self.subTest(change=change), isolated_app() as (app, base):
                from fls_manager import backup_commit, backup_recovery_requests as recovery
                from fls_manager.routes.backup import native_api as api
                grant = base / ".backup_recovery_grants" / (self.restore_id + ".json")
                clock = None

                def late_change():
                    nonlocal clock
                    if change == "expiry":
                        clock = patch.object(recovery.time, "time", return_value=json.loads(grant.read_bytes())["expires_at"])
                        clock.start()
                    elif change == "grant":
                        grant.write_bytes(b"{")
                    elif change == "journal":
                        journal = base / backup_commit.JOURNAL_NAME / (self.restore_id + ".json")
                        row = json.loads(journal.read_bytes())
                        row["entries"][0]["identities"] = {}
                        journal.write_text(json.dumps(row))
                    elif change == "workspace":
                        entry["workspace"].rename(base / "moved-workspace")
                        entry["workspace"].mkdir()
                    elif change == "installation":
                        marker = base / ".fls-installation.json"
                        marker.rename(base / "old-installation")
                        marker.write_bytes((base / "old-installation").read_bytes())

                client, headers, _, entry = self.prepare(app, base, hook=late_change)
                receipts = set((base / ".backup_action_requests").iterdir())
                lease = api._try_process_lease(api.RESTORE_PROCESS_LOCK_PATH) if change == "owner" else None
                try:
                    response = client.post(f"/api/backup/native/restores/{self.restore_id}/recover-directories",
                        json={"confirm": True, "record_result": True, "request_id": "d" * 32}, headers=headers)
                finally:
                    if clock is not None:
                        clock.stop()
                    api._release_process_lease(lease)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(set((base / ".backup_action_requests").iterdir()), receipts)
                self.assertFalse((base / "data").exists())

    @unittest.skipIf(os.name == "nt", "Windows prevents replacing an open lock")
    def test_replaced_held_leases_are_rejected_before_action_registration(self):
        for filename in (".backup_native_restore.lock", ".backup_data_io.lock"):
            with self.subTest(filename=filename), isolated_app() as (app, base):
                def replace_lock():
                    path = base / filename
                    path.rename(base / (filename + ".old"))
                    path.write_bytes(b"")
                    path.chmod(0o600)

                client, headers, _, _ = self.prepare(app, base, hook=replace_lock)
                receipts = set((base / ".backup_action_requests").iterdir())
                response = client.post(f"/api/backup/native/restores/{self.restore_id}/recover-directories",
                    json={"confirm": True, "record_result": True, "request_id": "d" * 32}, headers=headers)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(set((base / ".backup_action_requests").iterdir()), receipts)
                self.assertFalse((base / "data").exists())

    def test_orphan_receipt_recovery_uses_version_and_stable_independent_result(self):
        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt), isolated_app() as (app, base):
                from fls_manager import backup_commit
                from fls_manager.routes.backup import native_api as api
                client, headers, _, _ = self.prepare(app, base)
                original = api._native_restore_path(self.restore_id)
                if corrupt:
                    original.write_bytes(b"{")
                else:
                    original.unlink()
                url = f"/api/backup/native/directory-maintenance/{self.restore_id}"
                current = client.get(url, headers=headers)
                self.assertEqual(current.status_code, 200, current.json)
                self.assertTrue(current.json["directory"]["recover_allowed"])
                body = {"request_id": "d" * 32, "record_result": True, "confirm": True,
                        "version": current.json["directory"]["version"]}
                receipts = set((base / ".backup_action_requests").iterdir())
                for endpoint, values in (("recover", dict(body, version="f" * 64)), ("finalize", body)):
                    response = client.post(url + "/" + endpoint, json=values, headers=headers)
                    self.assertEqual(response.status_code, 409, response.json)
                    self.assertEqual(set((base / ".backup_action_requests").iterdir()), receipts)
                response = client.post(url + "/recover", json=body, headers=headers)
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json["receipt"]["code"], "directories_rolled_back")
                result = response.json["receipt"]
                self.assertEqual(backup_commit.read(base, self.restore_id)["state"], "rolled_back")
                self.assertTrue((base / "data/config.json").exists())
                for _ in range(2):
                    read = client.get(f"/api/backup/native/maintenance-action-requests/{'d' * 32}", headers=headers)
                    self.assertEqual(read.json["receipt"], result)
                current = client.get(url, headers=headers)
                body.update(request_id="e" * 32, version=current.json["directory"]["version"])
                response = client.post(url + "/finalize", json=body, headers=headers)
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json["receipt"]["code"], "directory_evidence_finalized")
                self.assertIsNone(backup_commit.read(base, self.restore_id))

    def test_normal_authentication_has_priority_after_rollback(self):
        for change in ("revoked", "expired", "unverified", "credentials"):
            with self.subTest(change=change), isolated_app() as (app, base):
                from fls_manager import backup_commit, native_sessions, backup_recovery_requests as recovery
                from fls_manager.config import save_config
                from fls_manager.data_access import directory_access
                client, headers, cookie, _ = self.prepare(app, base)
                backup_commit.recover(base, self.restore_id)
                with app.app_context(), directory_access(exclusive=True, recovery=True):
                    if change == "revoked":
                        native_sessions.delete_native_session(cookie)
                    elif change == "credentials":
                        save_config({"admin_token": "changed-token"})
                    else:
                        with native_sessions._database() as connection:
                            connection.execute("UPDATE native_sessions SET " + (
                                "expires_at=1" if change == "expired" else "verified=0"))
                with patch.object(recovery, "_establish", side_effect=AssertionError("ordinary denial bypassed")):
                    response = client.get("/api/about/native/installation", headers=headers)
                    self.assertEqual(response.status_code, 401, response.json)

    def test_result_write_failure_after_rollback_does_not_replay_the_effect(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_actions, backup_commit
            from fls_manager.routes.backup import native_api as api
            client, headers, _, _ = self.prepare(app, base)
            url = f"/api/backup/native/restores/{self.restore_id}/recover-directories"
            body = {"confirm": True, "record_result": True, "request_id": "d" * 32}
            with patch.object(backup_actions, "finish", side_effect=OSError("result acknowledgement lost")):
                response = client.post(url, json=body, headers=headers)
            self.assertEqual(response.status_code, 503, response.json)
            self.assertIsNone(backup_commit.read(base, self.restore_id))
            self.assertTrue((base / "data/config.json").exists())
            with patch.object(api, "_recover_native_directories", side_effect=AssertionError("effect replayed")):
                result = client.get(f"/api/backup/native/restore-action-requests/{'d' * 32}", headers=headers)
                self.assertEqual(result.json["receipt"]["status"], "unknown")
                self.assertEqual(client.post(url, json=body, headers=headers).json["receipt"], result.json["receipt"])

    def test_expiry_or_version_change_while_waiting_for_receipt_lock_has_no_effect(self):
        for orphan, change in ((False, "expiry"), (True, "expiry"), (True, "version")):
            with self.subTest(orphan=orphan, change=change), isolated_app() as (app, base):
                from fls_manager import backup_actions as actions, backup_recovery_requests as recovery
                from fls_manager.routes.backup import native_api as api
                client, headers, _, _ = self.prepare(app, base)
                body = {"confirm": True, "record_result": True, "request_id": "d" * 32}
                url = f"/api/backup/native/restores/{self.restore_id}/recover-directories"
                if orphan:
                    api._native_restore_path(self.restore_id).unlink()
                    url = f"/api/backup/native/directory-maintenance/{self.restore_id}"
                    body["version"] = client.get(url, headers=headers).json["directory"]["version"]
                    url += "/recover"
                grant = json.loads((base / ".backup_recovery_grants" / (self.restore_id + ".json")).read_bytes())
                locked = actions._locked

                @contextmanager
                def delayed_lock():
                    with locked():
                        if change == "expiry":
                            with patch.object(recovery.time, "time", return_value=grant["expires_at"]):
                                yield
                        else:
                            api._native_restore_path(self.restore_id).write_bytes(b"{")
                            yield

                with patch.object(actions, "_locked", delayed_lock):
                    response = client.post(url, json=body, headers=headers)
                self.assertEqual(response.status_code, 503 if change == "expiry" else 409, response.json)
                self.assertFalse((base / ".backup_action_requests" / ("d" * 32 + ".json")).exists())
                self.assertFalse((base / "data").exists())


if __name__ == "__main__":
    unittest.main()
