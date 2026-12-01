import contextlib
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN
from tests.test_notify_action_recovery import isolated_app
from tests import test_native_backup_api as backup_fixtures


class NativeRestoreCompletionTests(unittest.TestCase):
    def seed(self, api, **extra):
        row = dict(version=1, request_id='2' * 32, preflight_id='1' * 32,
            archive_sha256='d' * 64, archive_size_bytes=12, filename='fixture.tar.gz',
            restore_items=['data', 'scripts'], restore_dependencies=False, state='restored',
            live_state_unchanged=False, scheduler_state='pending', scheduler_operation_id='',
            scheduler_error='', dependency_state='not_requested', dependency_operation_id='',
            dependency_error='', dependency_output='', error='', created_at=1, updated_at=2)
        row.update(extra)
        api._write_native_restore(row)
        return row

    def test_cookie_restore_remains_active_until_directory_cleanup_and_lease_release(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api

            fixture = backup_fixtures.NativeBackupApiTests()
            client = app.test_client()
            prepared = fixture.submit_preflight(client, '1' * 32)
            self.assertEqual(prepared.status_code, 200, prepared.json)
            login = client.post('/api/auth/session', json={'token': TOKEN, 'remember': False})
            self.assertEqual(login.status_code, 200, login.json)
            headers = {'X-CSRF-Token': login.json['csrf_token']}
            request_id = '2' * 32
            entered, release = threading.Event(), threading.Event()
            commit_access = api._native_restore_commit_access

            @contextlib.contextmanager
            def gated_access(*, recovery=False):
                if recovery:
                    entered.set()
                    if not release.wait(10):
                        raise AssertionError('fixture directory cleanup gate timed out')
                with commit_access(recovery=recovery):
                    yield

            with patch.object(api, '_native_restore_commit_access', gated_access):
                try:
                    submitted = client.post('/api/backup/native/restores', json={
                        'request_id': request_id, 'preflight_id': '1' * 32,
                        'archive_sha256': prepared.json['preflight']['archive_sha256'],
                        'restore_items': ['data', 'scripts'], 'restore_dependencies': False,
                        'confirm_data_impact': True,
                    }, headers=headers)
                    self.assertIn(submitted.status_code, (200, 202), submitted.json)
                    self.assertTrue(entered.wait(5), 'worker did not reach directory cleanup')
                    self.assertEqual(api._read_native_restore(request_id)['state'], 'restored')
                    self.assertTrue(api._process_lease_held(api.RESTORE_PROCESS_LOCK_PATH, shared=True))
                    path = '/api/backup/native/restores/' + request_id
                    before = api._native_restore_path(request_id).read_bytes()
                    observed = client.get(path)
                    self.assertEqual(observed.status_code, 200, observed.json)
                    with patch('fls_manager.scheduler.reload_scheduler') as reload_scheduler:
                        rejected = client.post(path + '/scheduler-reload', json={
                            'operation_id': '3' * 32, 'confirm_retry': False,
                        }, headers=headers)
                        self.assertEqual(rejected.status_code, 409, rejected.json)
                        self.assertEqual(rejected.json['code'], 'restore_busy')
                        reload_scheduler.assert_not_called()
                    self.assertEqual(api._native_restore_path(request_id).read_bytes(), before)
                    self.assertTrue(observed.json['restore']['active'], rejected.json)
                    self.assertEqual(observed.json['restore']['state'], 'committing')
                    self.assertEqual(observed.json['restore']['phase'], 'committing')
                    self.assertFalse(observed.json['restore']['committed'])
                    self.assertFalse(observed.json['restore']['directory_recovery_required'])
                finally:
                    release.set()
                    for worker in threading.enumerate():
                        if worker.name.startswith('backup-native-restore-'):
                            worker.join(10)
                            self.assertFalse(worker.is_alive(), 'restore worker kept its process lease')

            completed = client.get(path)
            self.assertEqual(completed.status_code, 200, completed.json)
            self.assertEqual(completed.json['restore']['state'], 'restored')
            self.assertFalse(completed.json['restore']['active'])
            self.assertTrue(completed.json['restore']['committed'])
            self.assertFalse(api.backup_commit.pending(root))
            with patch('fls_manager.scheduler.reload_scheduler') as reload_scheduler:
                reloaded = client.post(path + '/scheduler-reload', json={
                    'operation_id': '4' * 32, 'confirm_retry': False,
                }, headers=headers)
                self.assertEqual(reloaded.status_code, 200, reloaded.json)
                reload_scheduler.assert_called_once()

    def test_terminal_payloads_keep_existing_wire_invariants_while_owner_finishes(self):
        with isolated_app() as (app, _):
            from fls_manager.routes.backup import native_api as api

            client = app.test_client()
            headers = {'X-Token': TOKEN}
            for state, unchanged in (('restored', False), ('failed', True), ('unknown', False)):
                for owner in ('local', 'lease'):
                    with self.subTest(state=state, owner=owner):
                        row = self.seed(api, state=state, live_state_unchanged=unchanged)
                        request_id = row['request_id']
                        fd = api._try_process_lease(api.RESTORE_PROCESS_LOCK_PATH)
                        self.assertIsNotNone(fd)
                        api._mark_restore_lease(fd, request_id, 'restore')
                        if owner == 'local':
                            api.RESTORE_ACTIVE.add(request_id)
                        before = api._native_restore_path(request_id).read_bytes()
                        try:
                            observed = client.get('/api/backup/native/restores/' + request_id, headers=headers)
                            self.assertEqual(observed.status_code, 200, observed.json)
                            result = observed.json['restore']
                            phase = 'staging' if unchanged else 'committing'
                            self.assertEqual((result['state'], result['phase']), (phase, phase))
                            self.assertTrue(result['active'])
                            self.assertFalse(result['committed'])
                            self.assertFalse(result['restore_outcome_unknown'])
                            self.assertFalse(result['directory_recovery_required'])
                            history = client.get('/api/backup/native/restores', headers=headers)
                            self.assertEqual(history.json['items'], [result])
                            self.assertEqual(api._native_restore_path(request_id).read_bytes(), before)
                        finally:
                            with api.RESTORE_LOCK:
                                api.RESTORE_ACTIVE.discard(request_id)
                                api._release_process_lease(fd)
                        completed = client.get('/api/backup/native/restores/' + request_id, headers=headers)
                        self.assertEqual(completed.json['restore']['state'], state)
                        self.assertFalse(completed.json['restore']['active'])
                        self.assertEqual(completed.json['restore']['committed'], state == 'restored')
                        self.assertEqual(completed.json['restore']['restore_outcome_unknown'], state == 'unknown')
                        self.assertEqual(api._native_restore_path(request_id).read_bytes(), before)

    def test_other_process_owner_is_bound_to_exact_restore_and_kind(self):
        with isolated_app() as (app, _):
            from fls_manager.routes.backup import native_api as api

            row = self.seed(api)
            request_id = row['request_id']
            before = api._native_restore_path(request_id).read_bytes()
            for owner_id, kind in ((request_id, 'restore'), ('4' * 32, 'restore'), (request_id, 'scheduler')):
                with self.subTest(owner=owner_id, kind=kind):
                    script = (
                        'import json,sys\n'
                        'from fls_manager.routes.backup import native_api as api\n'
                        'fd=api._try_process_lease(api.RESTORE_PROCESS_LOCK_PATH)\n'
                        'assert fd is not None\n'
                        f'api._mark_restore_lease(fd,{owner_id!r},{kind!r})\n'
                        'print(json.dumps({"claimed":True}),flush=True)\n'
                        'sys.stdin.readline()\n'
                        'api._release_process_lease(fd)\n'
                    )
                    with tempfile.TemporaryFile(mode='w+b') as output:
                        process = subprocess.Popen([sys.executable, '-c', script],
                            stdin=subprocess.PIPE, stdout=output, stderr=subprocess.PIPE)
                        try:
                            deadline = time.monotonic() + 10
                            while output.seek(0, 2) == 0 and process.poll() is None and time.monotonic() < deadline:
                                time.sleep(.01)
                            output.seek(0)
                            self.assertEqual(json.loads(output.readline()), {'claimed': True})
                            self.assertIsNone(process.poll())
                            response = app.test_client().get('/api/backup/native/restores/' + request_id,
                                headers={'X-Token': TOKEN})
                            self.assertEqual(response.status_code, 200, response.json)
                            own_restore = owner_id == request_id and kind == 'restore'
                            self.assertEqual(response.json['restore']['active'], own_restore)
                            self.assertEqual(response.json['restore']['state'], 'committing' if own_restore else 'restored')
                            self.assertEqual(api._native_restore_path(request_id).read_bytes(), before)
                            _, errors = process.communicate(b'finish\n', timeout=10)
                            self.assertEqual(process.returncode, 0, errors)
                        finally:
                            if process.poll() is None:
                                process.kill()
                            process.communicate(timeout=10)
                    response = app.test_client().get('/api/backup/native/restores/' + request_id,
                        headers={'X-Token': TOKEN})
                    self.assertEqual(response.json['restore']['state'], 'restored')
                    self.assertFalse(response.json['restore']['active'])
                    self.assertEqual(api._native_restore_path(request_id).read_bytes(), before)

    def test_resolution_replaces_stale_restore_owner_before_publishing_terminal_state(self):
        for outcome in ('restored', 'not_applied'):
            with self.subTest(outcome=outcome), isolated_app() as (app, _):
                from fls_manager.routes.backup import native_api as api

                row = self.seed(api, state='unknown')
                fd = api._try_process_lease(api.RESTORE_PROCESS_LOCK_PATH)
                self.assertIsNotNone(fd)
                api._mark_restore_lease(fd, row['request_id'], 'restore')
                api._release_process_lease(fd)
                response = app.test_client().post('/api/backup/native/restores/' + row['request_id'] + '/resolve',
                    json={'outcome': outcome, 'confirm': True}, headers={'X-Token': TOKEN})
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json['restore']['state'], 'restored' if outcome == 'restored' else 'failed')
                self.assertFalse(response.json['restore']['active'])
                self.assertEqual(response.json['restore']['committed'], outcome == 'restored')
