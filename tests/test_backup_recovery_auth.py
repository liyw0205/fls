import copy
import json
import os
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN
from tests.test_notify_action_recovery import isolated_app


class InterruptedCommit(BaseException):
    pass


class BackupRecoveryAuthorizationTests(unittest.TestCase):
    restore_id = "a" * 32

    def login(self, app):
        from fls_manager.config import save_config
        save_config({"admin_token": TOKEN})
        os.environ.pop("FLS_TOKEN", None)
        client = app.test_client()
        response = client.post("/api/auth/session", json={"token": TOKEN})
        self.assertEqual(response.status_code, 200, response.json)
        cookie = client.get_cookie("fls_native_session").value
        headers = {"Cookie": "fls_native_session=" + cookie, "X-CSRF-Token": response.json["csrf_token"]}
        return client, headers, cookie

    def owner(self, app, base, headers):
        from fls_manager import backup_recovery_auth as grants
        with app.test_request_context("/api/backup/native/restores", method="POST", headers=headers):
            return grants.capture_owner(base)

    def stage(self, base):
        from fls_manager.routes.backup import restore
        archived = base / "archive-data"
        archived.mkdir()
        (archived / "config.json").write_bytes(b'{"theme":"dark"}')
        return restore._stage_restore_directory(archived, restore.DATA_DIR)

    def commit(self, app, base, entry, owner, *, after_issue=None):
        from fls_manager import backup_commit, backup_recovery_auth as grants
        from fls_manager.routes.backup import restore

        def authorize(row):
            result = grants.issue_grant(base, row, owner, key=app.secret_key)
            if after_issue is not None:
                after_issue(result)

        with app.app_context():
            restore._commit_restore_directories([entry], preserve_runtime_identity=True,
                request_id=self.restore_id, before_move=authorize)
        return backup_commit.read(base, self.restore_id)

    def freeze(self, app, base, entry, owner):
        def interrupt(_):
            raise InterruptedCommit()
        with self.assertRaises(InterruptedCommit):
            self.commit(app, base, entry, owner, after_issue=interrupt)

    def test_capture_contains_digests_only_and_checks_native_csrf(self):
        with isolated_app() as (app, base):
            from fls_manager import native_sessions
            _, headers, cookie = self.login(app)
            owner = self.owner(app, base, headers)
            encoded = json.dumps(owner)
            for secret in (TOKEN, cookie, headers["X-CSRF-Token"]):
                self.assertNotIn(secret, encoded)
            with app.app_context():
                self.assertTrue(native_sessions.recovery_identity_valid(owner["session"]))
            for csrf in (None, "wrong-csrf"):
                changed = dict(headers)
                if csrf is None:
                    changed.pop("X-CSRF-Token")
                else:
                    changed["X-CSRF-Token"] = csrf
                with self.subTest(csrf=csrf), self.assertRaises(ValueError):
                    self.owner(app, base, changed)
            self.assertIsNone(self.owner(app, base, {}))
            self.assertIsNone(self.owner(app, base, dict(headers, **{"X-Token": TOKEN})))
            self.assertEqual(self.owner(app, base, dict(headers, **{"X-Token": "wrong-token"})), owner)

    def test_revoked_or_unverified_native_cookie_cannot_fall_back_to_unsigned_restore(self):
        for state in ("revoked", "unverified", "expired", "credentials"):
            with self.subTest(state=state), isolated_app() as (app, base):
                from fls_manager import native_sessions
                from fls_manager.config import save_config
                _, headers, cookie = self.login(app)
                if state == "revoked":
                    native_sessions.delete_native_session(cookie)
                elif state == "credentials":
                    save_config({"admin_token": "changed-token"})
                else:
                    with native_sessions._database() as connection:
                        connection.execute("UPDATE native_sessions SET " + (
                            "verified=0" if state == "unverified" else "expires_at=1"))
                with self.assertRaises(ValueError):
                    self.owner(app, base, headers)

    def test_journal_and_grant_exist_before_first_move_and_survive_data_publication(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_commit, backup_recovery_auth as grants
            _, headers, _ = self.login(app)
            owner = self.owner(app, base, headers)
            entry = self.stage(base)
            rename = backup_commit._rename
            observed = []

            def move(source, target, identity):
                if not observed:
                    row = backup_commit.read(base, self.restore_id)
                    self.assertEqual(row["state"], "prepared")
                    grant = grants.read_grant(base, self.restore_id, key=app.secret_key)
                    self.assertEqual(grant["journal_digest"], grants.transaction_digest(row))
                    self.assertEqual(grant["session_hash"], owner["session"]["session_hash"])
                    self.assertEqual(json.loads((base / "data/config.json").read_bytes())["admin_token"], TOKEN)
                observed.append((source, target))
                return rename(source, target, identity)

            with patch.object(backup_commit, "_rename", side_effect=move):
                transaction = self.commit(app, base, entry, owner)
            self.assertTrue(observed)
            self.assertEqual(transaction["state"], "committed")
            self.assertEqual(json.loads((base / "data/config.json").read_bytes())["theme"], "dark")
            grant = grants.read_grant(base, self.restore_id, key=app.secret_key)
            self.assertLessEqual(grant["expires_at"], owner["session"]["expires_at"])
            self.assertLessEqual(grant["expires_at"] - grant["issued_at"], 3600)
            self.assertEqual(grant["journal_digest"], grants.transaction_digest(transaction))

    def test_identity_changes_before_commit_have_no_grant_or_directory_moves(self):
        changes = ("revoked", "expired", "unverified", "csrf", "fingerprint", "credentials", "totp", "installation")
        for change in changes:
            with self.subTest(change=change), isolated_app() as (app, base):
                from fls_manager import backup_commit, native_sessions
                from fls_manager.config import save_config
                from fls_manager.routes.backup import restore
                _, headers, cookie = self.login(app)
                owner = self.owner(app, base, headers)
                entry = self.stage(base)
                if change == "revoked":
                    native_sessions.delete_native_session(cookie)
                elif change in ("credentials", "totp"):
                    save_config({"admin_token": "new-token"} if change == "credentials" else {"totp_secret": "new-secret"})
                elif change == "installation":
                    path = base / ".fls-installation.json"
                    path.replace(base / "saved-installation.json")
                    path.write_bytes((base / "saved-installation.json").read_bytes())
                else:
                    with native_sessions._database() as connection:
                        connection.execute("UPDATE native_sessions SET " + {
                            "expired": "expires_at=1", "unverified": "verified=0",
                            "csrf": "csrf_token='different'", "fingerprint": "token_fingerprint='different'",
                        }[change])
                before = (base / "data/config.json").read_bytes()
                with patch.object(backup_commit, "_rename", wraps=backup_commit._rename) as rename:
                    with self.assertRaises(restore.BackupRestoreWriteError) as raised:
                        self.commit(app, base, entry, owner)
                self.assertTrue(raised.exception.live_state_unchanged)
                self.assertEqual(rename.call_count, 0)
                self.assertEqual((base / "data/config.json").read_bytes(), before)
                self.assertFalse((base / ".backup_recovery_grants" / (self.restore_id + ".json")).exists())

    def test_publication_failure_and_capacity_preserve_original_data(self):
        for failure in ("write", "capacity", "busy", "nonprivate"):
            with self.subTest(failure=failure), isolated_app() as (app, base):
                from fls_manager import backup_commit, backup_recovery_auth as grants
                from fls_manager.backup_lease import release_process_lease, try_process_lease
                from fls_manager.routes.backup import restore
                _, headers, _ = self.login(app)
                owner = self.owner(app, base, headers)
                entry = self.stage(base)
                directory = base / grants.DIRECTORY
                lease = None
                if failure in ("capacity", "nonprivate"):
                    directory.mkdir(mode=0o700)
                    (directory / ("b" * 32 + ".json")).write_bytes(b"{}")
                    (directory / ("b" * 32 + ".json")).chmod(0o600)
                if failure == "nonprivate":
                    if os.name == "nt":
                        continue
                    directory.chmod(0o755)
                if failure == "busy":
                    lease = try_process_lease(base / ".backup_recovery_grants.lock")
                    self.assertIsNotNone(lease)
                before = (base / "data/config.json").read_bytes()
                try:
                    with (patch.object(grants, "publish_receipt", wraps=grants.publish_receipt,
                              side_effect=OSError("disk fault") if failure == "write" else None) as publish,
                          patch.object(grants, "MAX_GRANTS", 1 if failure == "capacity" else 4096),
                          patch.object(backup_commit, "_rename", wraps=backup_commit._rename) as rename):
                        with self.assertRaises(restore.BackupRestoreWriteError) as raised:
                            self.commit(app, base, entry, owner)
                    self.assertTrue(raised.exception.live_state_unchanged)
                    self.assertEqual(publish.call_count, 1 if failure == "write" else 0)
                    self.assertEqual(rename.call_count, 0)
                    self.assertEqual((base / "data/config.json").read_bytes(), before)
                    self.assertFalse(list(directory.glob("*.tmp")))
                finally:
                    release_process_lease(lease)

    @unittest.skipIf(os.name == "nt", "Windows prevents replacement of this open lock")
    def test_replaced_publication_lock_never_moves_directories(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_commit, backup_recovery_auth as grants
            from fls_manager.routes.backup import restore
            _, headers, _ = self.login(app)
            owner = self.owner(app, base, headers)
            entry = self.stage(base)
            acquire = grants.try_process_lease

            def replaced(path):
                fd = acquire(path)
                path.replace(base / "saved-grant-lock")
                path.write_bytes(b"")
                path.chmod(0o600)
                return fd

            with patch.object(grants, "try_process_lease", side_effect=replaced), patch.object(
                    backup_commit, "_rename", wraps=backup_commit._rename) as rename:
                with self.assertRaises(restore.BackupRestoreWriteError) as raised:
                    self.commit(app, base, entry, owner)
            self.assertTrue(raised.exception.live_state_unchanged)
            self.assertEqual(rename.call_count, 0)

    def test_grant_is_immutable_cannot_change_session_or_renew_expiry(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_commit, backup_recovery_auth as grants
            from fls_manager.data_access import directory_access
            _, headers, _ = self.login(app)
            owner = self.owner(app, base, headers)
            _, other_headers, _ = self.login(app)
            other = self.owner(app, base, other_headers)
            entry = self.stage(base)
            self.freeze(app, base, entry, owner)
            path = base / grants.DIRECTORY / (self.restore_id + ".json")
            before = path.read_bytes()
            transaction = backup_commit.read(base, self.restore_id)
            with app.app_context(), directory_access(exclusive=True, recovery=True):
                previous = grants.read_grant(base, self.restore_id, key=app.secret_key)
                self.assertEqual(grants.issue_grant(base, transaction, owner, key=app.secret_key), previous)
                with self.assertRaises(ValueError):
                    grants.issue_grant(base, transaction, other, key=app.secret_key)
                with patch.object(grants.time, "time", return_value=previous["expires_at"] + 1):
                    with self.assertRaises(ValueError):
                        grants.issue_grant(base, transaction, owner, key=app.secret_key)
            self.assertEqual(path.read_bytes(), before)

    @unittest.skipIf(os.name == "nt", "POSIX permission verification")
    def test_permissions_changed_during_grant_open_are_rechecked(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_recovery_auth as grants
            _, headers, _ = self.login(app)
            self.freeze(app, base, self.stage(base), self.owner(app, base, headers))
            open_receipt = grants.open_receipt

            def change_mode(path):
                fd = open_receipt(path)
                path.chmod(0o644)
                return fd

            with patch.object(grants, "open_receipt", side_effect=change_mode):
                with self.assertRaises(ValueError):
                    grants.read_grant(base, self.restore_id, key=app.secret_key)

    def test_failure_after_atomic_grant_publication_still_moves_no_directory(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_commit, backup_recovery_auth as grants
            from fls_manager.routes.backup import restore
            _, headers, _ = self.login(app)
            owner = self.owner(app, base, headers)
            entry = self.stage(base)
            before = (base / "data/config.json").read_bytes()
            publish = grants.publish_receipt

            def fail_after(source, target):
                publish(source, target)
                raise OSError("grant publication acknowledgement lost")

            with patch.object(grants, "publish_receipt", side_effect=fail_after), patch.object(
                    backup_commit, "_rename", wraps=backup_commit._rename) as rename:
                with self.assertRaises(restore.BackupRestoreWriteError) as raised:
                    self.commit(app, base, entry, owner)
            self.assertTrue(raised.exception.live_state_unchanged)
            self.assertEqual(rename.call_count, 0)
            self.assertEqual((base / "data/config.json").read_bytes(), before)
            self.assertEqual(backup_commit.read(base, self.restore_id)["state"], "rolled_back")
            grants.read_grant(base, self.restore_id, key=app.secret_key)

    def test_tampered_grant_and_replaced_storage_are_rejected_without_writes(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_recovery_auth as grants
            _, headers, _ = self.login(app)
            owner = self.owner(app, base, headers)
            self.freeze(app, base, self.stage(base), owner)
            path = base / grants.DIRECTORY / (self.restore_id + ".json")
            before = path.read_bytes()
            row = json.loads(before)
            malformed = [b"{", b"[]", b"x" * (grants.MAX_GRANT_BYTES + 1),
                json.dumps(dict(row, version=True)).encode(), json.dumps(dict(row, extra=1)).encode(),
                json.dumps(dict(row, signature="f" * 64)).encode(),
                json.dumps(dict(row, restore_id="b" * 32)).encode(),
                before[:-1] + b',"version":1}']
            for raw in malformed:
                with self.subTest(raw_length=len(raw)):
                    path.write_bytes(raw)
                    with self.assertRaises((ValueError, RuntimeError)):
                        grants.read_grant(base, self.restore_id, key=app.secret_key)
                    self.assertEqual(path.read_bytes(), raw)
            path.write_bytes(before)
            with self.assertRaises(ValueError):
                grants.read_grant(base, self.restore_id, key="wrong-key")
            if os.name != "nt":
                path.chmod(0o644)
                with self.assertRaises(ValueError):
                    grants.read_grant(base, self.restore_id, key=app.secret_key)
                path.chmod(0o600)
            path.parent.replace(base / "saved-grants")
            path.parent.mkdir(mode=0o700)
            path.write_bytes(before)
            path.chmod(0o600)
            with self.assertRaises(RuntimeError):
                grants.read_grant(base, self.restore_id, key=app.secret_key)

    @unittest.skipUnless(hasattr(os, "link"), "hard link API unavailable")
    def test_linked_grant_is_rejected(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_recovery_auth as grants
            _, headers, _ = self.login(app)
            self.freeze(app, base, self.stage(base), self.owner(app, base, headers))
            path = base / grants.DIRECTORY / (self.restore_id + ".json")
            os.link(path, base / "grant-link")
            with self.assertRaises(ValueError):
                grants.read_grant(base, self.restore_id, key=app.secret_key)

    def test_replaced_installation_is_rejected(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_recovery_auth as grants
            _, headers, _ = self.login(app)
            self.freeze(app, base, self.stage(base), self.owner(app, base, headers))
            installation = base / ".fls-installation.json"
            installation.replace(base / "original-installation.json")
            installation.write_bytes((base / "original-installation.json").read_bytes())
            with self.assertRaises(RuntimeError):
                grants.read_grant(base, self.restore_id, key=app.secret_key)

    def test_real_process_exit_before_and_after_first_rename_retains_signed_grant(self):
        for checkpoint in ("before", "after"):
            with self.subTest(checkpoint=checkpoint), isolated_app() as (app, base):
                from fls_manager import backup_commit, backup_recovery_auth as grants
                _, headers, _ = self.login(app)
                owner = self.owner(app, base, headers)
                entry = self.stage(base)
                before = (base / "data/config.json").read_bytes()
                script = (
                    "import os\nfrom pathlib import Path\n"
                    "from unittest.mock import patch\n"
                    "from fls_manager.app import create_app\n"
                    "from fls_manager import backup_commit as commit, backup_recovery_auth as grants\n"
                    "from fls_manager.routes.backup import restore\n"
                    "with patch('fls_manager.app.dispatch_frontend_open_event'): app=create_app()\n"
                    f"base=Path({str(base)!r})\nowner={owner!r}\n"
                    f"entry={{'target':base/'data','workspace':base/{entry['workspace'].name!r},"
                    "'staged':base/" + repr(entry["workspace"].name) + "/'replacement'}\n"
                    "rename=commit._rename\n"
                    "def crash(source,target,identity):\n"
                    f" if {checkpoint!r}=='after': rename(source,target,identity)\n"
                    " os._exit(73)\n"
                    "commit._rename=crash\n"
                    "with app.app_context():\n"
                    " restore._commit_restore_directories([entry],preserve_runtime_identity=True,"
                    f"request_id={self.restore_id!r},before_move=lambda row:"
                    "grants.issue_grant(base,row,owner,key=app.secret_key))\n"
                )
                result = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 73, result.stderr.decode(errors="replace"))
                transaction = backup_commit.read(base, self.restore_id)
                self.assertEqual(transaction["state"], "prepared")
                self.assertEqual((base / "data").exists(), checkpoint == "before")
                grant = grants.read_grant(base, self.restore_id, key=app.secret_key)
                self.assertEqual(grant["journal_digest"], grants.transaction_digest(transaction))
                path = base / grants.DIRECTORY / (self.restore_id + ".json")
                grant_before = path.read_bytes()
                self.assertEqual(backup_commit.recover(base, self.restore_id), "not_applied")
                self.assertEqual((base / "data/config.json").read_bytes(), before)
                self.assertEqual(path.read_bytes(), grant_before)
                backup_commit.finish(base, self.restore_id)

    def test_transaction_digest_binds_every_immutable_object_but_not_rollback_state(self):
        with isolated_app() as (app, base):
            from fls_manager import backup_commit, backup_recovery_auth as grants
            _, headers, _ = self.login(app)
            self.freeze(app, base, self.stage(base), self.owner(app, base, headers))
            row = backup_commit.read(base, self.restore_id)
            digest = grants.transaction_digest(row)
            self.assertEqual(digest, grants.transaction_digest(dict(row, state="rolled_back", outcome="not_applied")))
            for field in ("original", "replacement", "workspace_identity", "identities", "workspace"):
                changed = copy.deepcopy(row)
                value = changed["entries"][0][field]
                if field == "workspace":
                    changed["entries"][0][field] += "x"
                elif field == "identities":
                    changed["entries"][0][field] = {}
                else:
                    value["inode"] += 1
                with self.subTest(field=field):
                    self.assertNotEqual(digest, grants.transaction_digest(changed))

    def test_real_http_worker_revalidates_logout_during_staging(self):
        from tests.test_native_backup_restore_receipts import NativeBackupRestoreReceiptTests
        for revoke in (False, True):
            with self.subTest(revoke=revoke), isolated_app() as (app, base):
                from flask import has_request_context
                from fls_manager import backup_recovery_auth as grants
                from fls_manager.routes.backup import native_api as api, restore
                fixture = NativeBackupRestoreReceiptTests()
                body = fixture.preflight(app)
                client, headers, cookie = self.login(app)
                headers.pop("Cookie")
                headers["X-FLS-Installation"] = app.config["NATIVE_INSTALLATION"]["installation_id"]
                body.update(restore_items=["data"], confirm_data_impact=True)
                entered, release = threading.Event(), threading.Event()
                stage, issue = restore._stage_restore_directory, grants.issue_grant
                before = (base / "data/config.json").read_bytes()
                issued = []

                def gated(*args):
                    result = stage(*args)
                    entered.set()
                    if not release.wait(10):
                        raise RuntimeError("staging gate timed out")
                    return result

                def checked(*args, **kwargs):
                    self.assertFalse(has_request_context())
                    result = issue(*args, **kwargs)
                    issued.append(result)
                    return result

                with patch.object(restore, "_stage_restore_directory", side_effect=gated), patch.object(
                        grants, "issue_grant", side_effect=checked):
                    try:
                        response = client.post("/api/backup/native/restores", json=body, headers=headers)
                        self.assertEqual(response.status_code, 202, response.json)
                        self.assertTrue(entered.wait(5))
                        if revoke:
                            self.assertEqual(client.post("/api/auth/logout", json={}, headers=headers).status_code, 200)
                    finally:
                        release.set()
                        fixture.join_workers()
                record = api._read_native_restore(self.restore_id)
                self.assertEqual(record["state"], "failed" if revoke else "restored", record)
                self.assertEqual(record["live_state_unchanged"], revoke)
                self.assertEqual(len(issued), 0 if revoke else 1)
                if revoke:
                    self.assertEqual((base / "data/config.json").read_bytes(), before)
                else:
                    raw = (base / grants.DIRECTORY / (self.restore_id + ".json")).read_text()
                    self.assertNotIn(cookie, raw)
                    self.assertNotIn(headers["X-CSRF-Token"], raw)
                    self.assertNotIn(TOKEN, raw)


if __name__ == "__main__":
    unittest.main()
