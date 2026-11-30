import json
import os
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN
from tests.test_notify_action_recovery import isolated_app
from tests import test_native_backup_api as backup_fixtures
from tests import test_native_backup_directory_recovery as directory_fixtures


class NativeBackupRestoreReceiptTests(unittest.TestCase):
    request_id = 'a' * 32
    preflight_id = 'b' * 32
    action_id = 'c' * 32
    prefix = '/api/backup/native'
    prepare_directory = directory_fixtures.NativeBackupDirectoryRecoveryTests.prepare

    def headers(self, app):
        return {'X-Token': TOKEN, 'X-FLS-Installation': app.config['NATIVE_INSTALLATION']['installation_id']}

    def body(self, **extra):
        return dict(request_id=self.request_id, preflight_id=self.preflight_id,
            archive_sha256='d' * 64, restore_items=['scripts'], restore_dependencies=False,
            confirm_data_impact=False, record_result=True, **extra)

    def preflight(self, app):
        fixture = backup_fixtures.NativeBackupApiTests()
        response = fixture.submit_preflight(app.test_client(), self.preflight_id)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json['preflight']['status'], 'ready')
        self.join_workers('backup-preflight-')
        body = self.body()
        body['archive_sha256'] = response.json['preflight']['archive_sha256']
        return body

    def join_workers(self, prefix='backup-native-restore-'):
        for worker in threading.enumerate():
            if worker.name.startswith(prefix):
                worker.join(10)
                self.assertFalse(worker.is_alive(), 'fixture worker did not release its lease')

    def seed(self, api, **extra):
        row = dict(version=1, request_id=self.request_id, preflight_id=self.preflight_id,
            archive_sha256='d' * 64, archive_size_bytes=12, filename='private-fixture.tar.gz',
            restore_items=['scripts'], restore_dependencies=False, state='unknown', live_state_unchanged=False,
            scheduler_state='not_required', scheduler_operation_id='', scheduler_error='',
            dependency_state='not_requested', dependency_operation_id='', dependency_error='',
            dependency_output='', error='', created_at=1, updated_at=2)
        row.update(extra)
        api._write_native_restore(row)
        return row

    def post(self, app, action='submit', body=None, *, headers=None, client=None):
        path = '/restores' if action == 'submit' else '/restores/' + self.request_id + '/' + {
            'resolve': 'resolve', 'recover_directories': 'recover-directories'}[action]
        body = body if body is not None else (self.body() if action == 'submit' else {
            'request_id': self.action_id, 'record_result': True, 'confirm': True,
            **({'outcome': 'not_applied'} if action == 'resolve' else {})})
        return (client or app.test_client()).post(self.prefix + path, json=body,
            headers=self.headers(app) if headers is None else headers)

    def original(self, app, request_id=None, *, expected=200):
        response = app.test_client().get(self.prefix + '/restore-action-requests/' + (request_id or self.request_id),
            headers=self.headers(app))
        self.assertEqual(response.status_code, expected, response.json)
        return response.json.get('receipt')

    def test_capabilities_and_original_queries_are_authenticated_strict_and_readonly(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            path = self.prefix + '/restore-action-capabilities'
            self.assertEqual(client.get(path).status_code, 401)
            response = client.get(path, headers=self.headers(app))
            self.assertEqual(response.json['capabilities'], {'version': 1, 'original_results': True,
                'actions': ['submit', 'resolve', 'recover_directories'], 'max_records': 4096,
                'max_record_bytes': 16384, 'automatic_expiry': False})
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            for path in (path + '?observe=1', self.prefix + '/restore-action-requests/invalid',
                    self.prefix + '/restore-action-requests/' + self.request_id + '?observe=1'):
                self.assertEqual(client.get(path, headers=self.headers(app)).status_code, 400)
            self.original(app, expected=404)
            self.assertFalse((root / '.backup_action_requests').exists())
            self.assertFalse((root / '.backup_action_requests.lock').exists())

    def test_real_submit_acceptance_survives_current_record_removal_and_cannot_reexecute(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            body = self.preflight(app)
            try:
                response = self.post(app, body=body)
                self.assertEqual(response.status_code, 202, response.json)
            finally:
                self.join_workers()
            original = self.original(app)
            self.assertEqual(original, dict(request_id=self.request_id, kind='backup_restore', action='submit',
                state='recorded', status='accepted', restore_id=self.request_id, code='restore_submitted'))
            self.assertEqual(api._read_native_restore(self.request_id)['state'], 'restored')
            self.assertEqual((root / 'scripts/example.py').read_bytes(), b"print('ok')\n")
            (root / 'scripts/example.py').write_bytes(b'private-later-edit')
            api._native_restore_path(self.request_id).unlink()
            path = root / '.backup_action_requests' / (self.request_id + '.json')
            before = path.read_bytes()
            with (patch.object(api, '_read_native_restore', side_effect=AssertionError('read mutable restore')),
                    patch.object(api, '_create_native_restore', side_effect=AssertionError('repeat restore'))):
                self.assertEqual(self.original(app), original)
                replay = self.post(app, body=body)
            self.assertEqual(replay.status_code, 200, replay.json)
            self.assertEqual(replay.json['receipt'], original)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual((root / 'scripts/example.py').read_bytes(), b'private-later-edit')

    def test_reservation_failure_prevents_every_r1_executor(self):
        for action in ('submit', 'resolve', 'recover_directories'):
            for mode in ('disk', 'capacity'):
                with self.subTest(action=action, mode=mode), isolated_app() as (app, root):
                    from fls_manager import backup_actions as actions
                    from fls_manager.routes.backup import native_api as api
                    failure = patch.object(actions, '_write', side_effect=OSError('fixture')) if mode == 'disk' else patch.object(actions, 'MAX_RECORDS', 0)
                    with (failure,
                            patch.object(api, '_create_native_restore', side_effect=AssertionError('started before intent')),
                            patch.object(api, '_resolve_native_restore', side_effect=AssertionError('resolved before intent')),
                            patch.object(api, '_recover_native_directories', side_effect=AssertionError('recovered before intent'))):
                        response = self.post(app, action)
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertFalse(api.RESTORE_ACTIVE)
                    self.assertFalse(api.RESTORE_DIR.exists())

    def test_start_failure_and_unavailable_preflight_have_direct_rejected_results(self):
        for mode in ('missing', 'start'):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                body = self.preflight(app) if mode == 'start' else self.body()
                with patch.object(api.threading.Thread, 'start', side_effect=RuntimeError('fixture start failed')):
                    response = self.post(app, body=body)
                self.assertEqual(response.status_code, 503 if mode == 'start' else 404, response.json)
                original = self.original(app)
                self.assertEqual((original['status'], original['code']),
                    ('failed', 'restore_start_failed') if mode == 'start' else ('rejected', 'preflight_not_found'))
                self.assertFalse(api.RESTORE_ACTIVE)
                self.assertFalse(api.PREFLIGHT_RETAINED_FOR_RESTORE)

    def test_legacy_submit_never_claims_old_acceptance(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            self.seed(api)
            before = api._native_restore_path(self.request_id).read_bytes()
            with patch.object(api.threading.Thread, 'start', side_effect=AssertionError('legacy restart')):
                response = self.post(app)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['receipt']['code'], 'legacy_result_unavailable')
            self.assertEqual(api._native_restore_path(self.request_id).read_bytes(), before)

    def test_operator_resolution_only_proves_this_declaration_was_saved(self):
        for outcome in ('restored', 'not_applied'):
            with self.subTest(outcome=outcome), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                self.seed(api)
                before = (root / 'scripts').stat().st_ino
                body = {'request_id': self.action_id, 'record_result': True, 'outcome': outcome, 'confirm': True}
                response = self.post(app, 'resolve', body)
                self.assertEqual(response.status_code, 200, response.json)
                original = self.original(app, self.action_id)
                self.assertEqual((original['status'], original['code']), ('completed', 'operator_confirmed_' + outcome))
                self.assertEqual(api._read_native_restore(self.request_id)['operator_resolution'], outcome)
                api._native_restore_path(self.request_id).unlink()
                with patch.object(api, '_write_native_restore', side_effect=AssertionError('duplicate resolution')):
                    replay = self.post(app, 'resolve', body)
                    self.assertEqual(self.original(app, self.action_id), original)
                self.assertEqual(replay.json['receipt'], original)
                self.assertEqual((root / 'scripts').stat().st_ino, before)

    def test_real_directory_recovery_distinguishes_rollback_from_old_terminal_cleanup(self):
        for mode in ('prepared', 'committed', 'rolled_back'):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import backup_commit
                entry = self.prepare_directory(root, committed=mode == 'committed')
                if mode == 'rolled_back':
                    self.assertEqual(backup_commit.recover(root, self.request_id), 'not_applied')
                response = self.post(app, 'recover_directories')
                self.assertEqual(response.status_code, 200, response.json)
                original = self.original(app, self.action_id)
                self.assertEqual((original['status'], original['code']), ('completed', {
                    'prepared': 'directories_rolled_back', 'committed': 'directory_cleanup_restored',
                    'rolled_back': 'directory_cleanup_not_applied'}[mode]))
                self.assertEqual((root / 'data/config.json').read_bytes(), b'new-config' if mode == 'committed' else b'original-config')
                self.assertEqual((root / 'data/secret_key.txt').read_bytes(), b'original-key')
                self.assertFalse(entry['workspace'].exists())
                self.assertIsNone(backup_commit.read(root, self.request_id))
                with (patch.object(backup_commit, 'recover', side_effect=AssertionError('replayed recovery')),
                        patch.object(backup_commit, 'finish', side_effect=AssertionError('replayed cleanup'))):
                    self.assertEqual(self.post(app, 'recover_directories').json['receipt'], original)

    def test_absent_directory_transaction_does_not_infer_success_or_run_startup_reconcile(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            self.seed(api, state='restored')
            before = api._native_restore_path(self.request_id).read_bytes()
            app.config['RESTORE_STARTUP_RECONCILIATION_PENDING'] = True
            with patch('fls_manager.app.reconcile_startup_state', side_effect=AssertionError('inferred startup effect')):
                response = self.post(app, 'recover_directories')
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['receipt']['code'], 'legacy_result_unavailable')
            self.assertEqual(api._native_restore_path(self.request_id).read_bytes(), before)

    def test_finished_result_save_failure_preserves_effect_but_never_replays(self):
        for action in ('submit', 'resolve', 'recover_directories'):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions, backup_commit
                from fls_manager.routes.backup import native_api as api
                body = self.preflight(app) if action == 'submit' else None
                if action == 'resolve':
                    self.seed(api)
                elif action == 'recover_directories':
                    self.prepare_directory(root)
                write = actions._write

                def fail_finished(row, key):
                    if row['version'] == 3 and row['state'] == 'finished':
                        raise OSError('fixture signed save failed after effect')
                    return write(row, key)

                try:
                    with patch.object(actions, '_write', side_effect=fail_finished):
                        response = self.post(app, action, body)
                    self.assertEqual(response.status_code, 503, response.json)
                finally:
                    self.join_workers()
                if action == 'submit':
                    self.assertEqual((root / 'scripts/example.py').read_bytes(), b"print('ok')\n")
                elif action == 'resolve':
                    self.assertEqual(api._read_native_restore(self.request_id)['operator_resolution'], 'not_applied')
                else:
                    self.assertEqual((root / 'data/config.json').read_bytes(), b'original-config')
                    self.assertIsNone(backup_commit.read(root, self.request_id))
                request_id = self.request_id if action == 'submit' else self.action_id
                original = self.original(app, request_id)
                self.assertEqual((original['state'], original['status'], original['code']), ('unknown', 'unknown', 'interrupted'))
                with (patch.object(api, '_create_native_restore', side_effect=AssertionError('repeat submit')),
                        patch.object(api, '_resolve_native_restore', side_effect=AssertionError('repeat declaration')),
                        patch.object(api, '_recover_native_directories', side_effect=AssertionError('repeat directory effect'))):
                    self.assertEqual(self.post(app, action, body).json['receipt'], original)

    def test_original_get_is_independent_even_with_pending_directory_transaction(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions, backup_commit
            from fls_manager.routes.backup import native_api as api
            context, _ = actions.prepare_restore(self.action_id, 'recover_directories', {}, app.secret_key, restore_id=self.request_id)
            self.prepare_directory(root)
            journal = root / backup_commit.JOURNAL_NAME / (self.request_id + '.json')
            before = journal.read_bytes()
            with (patch.object(api, '_read_native_restore', side_effect=AssertionError('read current')),
                    patch.object(backup_commit, 'recover', side_effect=AssertionError('GET recovered')),
                    patch.object(backup_commit, 'finish', side_effect=AssertionError('GET cleaned'))):
                for _ in range(2):
                    self.assertEqual(self.original(app, self.action_id), actions.public_receipt(context.row))
            self.assertEqual(journal.read_bytes(), before)
            self.assertFalse((root / 'data').exists())
            self.assertEqual(self.post(app, 'recover_directories', {'request_id': 'e' * 32,
                'record_result': True, 'confirm': True}).status_code, 200)

    def test_bad_marker_ids_confirmation_auth_and_installation_precede_admission(self):
        for action in ('submit', 'resolve', 'recover_directories'):
            with self.subTest(action=action), isolated_app() as (app, root):
                base = self.body() if action == 'submit' else {'request_id': self.action_id, 'confirm': True,
                    'record_result': True, **({'outcome': 'not_applied'} if action == 'resolve' else {})}
                for change in ({'record_result': False}, {'record_result': 1}, {'record_result': 'true'},
                        {'request_id': 'invalid'}, {'extra': True}):
                    self.assertEqual(self.post(app, action, {**base, **change}).status_code, 400)
                self.assertEqual(self.post(app, action, base, headers={}).status_code, 400)
                self.assertEqual(self.post(app, action, base, headers={'X-Token': TOKEN}).status_code, 400)
                self.assertEqual(self.post(app, action, base, headers={**self.headers(app), 'X-FLS-Installation': 'f' * 32}).status_code, 409)
                self.assertFalse((root / '.backup_action_requests').exists())

    def test_session_csrf_and_original_query_installation_are_enforced(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            login = client.post('/api/auth/session', json={'token': TOKEN, 'remember': False})
            self.assertEqual(login.status_code, 200)
            headers = {'X-CSRF-Token': login.json['csrf_token'], 'X-FLS-Installation': self.headers(app)['X-FLS-Installation']}
            self.assertEqual(self.post(app, headers={}, client=client).status_code, 400)
            self.assertFalse((root / '.backup_action_requests').exists())
            response = self.post(app, headers=headers, client=client)
            self.assertEqual(response.status_code, 404, response.json)
            path = self.prefix + '/restore-action-requests/' + self.request_id
            self.assertEqual(client.get(path, headers={'X-FLS-Installation': 'f' * 32}).status_code, 409)

    def prepare_script_transaction(self, root):
        from fls_manager import backup_commit
        from fls_manager.routes.backup import native_api as api, restore

        self.seed(api, state='committing')
        (root / 'scripts/original.py').write_bytes(b'original\n')
        source = root / 'archive/scripts'
        source.mkdir(parents=True)
        (source / 'replacement.py').write_bytes(b'replacement\n')
        entry = restore._stage_restore_directory(source, restore.SCRIPT_DIR)
        rename = backup_commit._rename

        def interrupt(source, destination, identity):
            rename(source, destination, identity)
            raise KeyboardInterrupt('interrupted script directory move')

        with patch.object(backup_commit, '_rename', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                restore._commit_restore_directories([entry], preserve_runtime_identity=True,
                    request_id=self.request_id)
        return entry

    def test_cookie_auth_can_query_and_explicitly_recover_prepared_scripts_without_environment_token(self):
        with isolated_app() as (app, root), patch.dict(os.environ, FLS_TOKEN=''):
            from fls_manager import backup_actions, backup_commit, native_sessions
            from fls_manager.config import save_config

            save_config({'admin_token': TOKEN})
            client = app.test_client()
            login = client.post('/api/auth/session', json={'token': TOKEN})
            self.assertEqual(login.status_code, 200, login.json)
            headers = {'X-CSRF-Token': login.json['csrf_token'],
                'X-FLS-Installation': self.headers(app)['X-FLS-Installation']}
            context, _ = backup_actions.prepare_restore('d' * 32, 'recover_directories', {},
                app.secret_key, restore_id=self.request_id)
            entry = self.prepare_script_transaction(root)
            journal = root / backup_commit.JOURNAL_NAME / (self.request_id + '.json')
            before = journal.read_bytes(), native_sessions.NATIVE_SESSION_FILE.read_bytes()
            with (patch.object(backup_commit, 'recover', side_effect=AssertionError('GET recovered')),
                    patch.object(backup_commit, 'finish', side_effect=AssertionError('GET cleaned'))):
                for path in ('/restore-action-capabilities', '/restores/' + self.request_id,
                        '/restore-action-requests/' + 'd' * 32):
                    response = client.get(self.prefix + path, headers=headers)
                    self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json['receipt'], backup_actions.public_receipt(context.row))
            self.assertEqual((journal.read_bytes(), native_sessions.NATIVE_SESSION_FILE.read_bytes()), before)
            for path, bad, expected in (
                    ('/restores/' + self.request_id + '/recover-directories', {'X-CSRF-Token': 'wrong'}, 400),
                    ('/restores/' + self.request_id + '/recover-directories', {'X-FLS-Installation': 'f' * 32}, 409)):
                response = client.post(self.prefix + path, json={'request_id': self.action_id,
                    'record_result': True, 'confirm': True}, headers={**headers, **bad})
                self.assertEqual(response.status_code, expected, response.json)
            for method, path, body in (('get', '/api/status', None),
                    ('post', '/api/auth/logout', None),
                    ('post', '/api/auth/session', {'token': TOKEN})):
                response = getattr(client, method)(path, json=body, headers=headers)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertNotIn('Set-Cookie', response.headers)
            self.assertEqual((journal.read_bytes(), native_sessions.NATIVE_SESSION_FILE.read_bytes()), before)
            response = self.post(app, 'recover_directories', client=client, headers=headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['receipt']['code'], 'directories_rolled_back')
            self.assertEqual((root / 'scripts/original.py').read_bytes(), b'original\n')
            self.assertFalse(entry['workspace'].exists())
            self.assertFalse(journal.exists())
            self.assertEqual(native_sessions.NATIVE_SESSION_FILE.read_bytes(), before[1])

    def test_prepared_data_or_damaged_journal_cannot_open_session_database(self):
        for mode in ('data', 'corrupt'):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import backup_commit, native_sessions
                client = app.test_client()
                self.assertEqual(client.post('/api/auth/session', json={'token': TOKEN}).status_code, 200)
                if mode == 'data':
                    self.prepare_directory(root)
                else:
                    self.prepare_script_transaction(root)
                journal = root / backup_commit.JOURNAL_NAME / (self.request_id + '.json')
                if mode == 'corrupt':
                    journal.write_bytes(b'{')
                before = journal.read_bytes()
                with patch.object(native_sessions, '_connect', side_effect=AssertionError('opened unsafe sessions')):
                    response = client.get(self.prefix + '/restore-action-capabilities')
                self.assertEqual(response.status_code, 503, response.json)
                self.assertNotIn('Set-Cookie', response.headers)
                self.assertEqual(journal.read_bytes(), before)

    def test_authentication_read_opt_in_does_not_leak_to_nested_business_access(self):
        with isolated_app() as (_, root):
            from fls_manager import storage
            from fls_manager.config import load_auth_config, load_config
            from fls_manager.data_access import directory_access, PanelStorageBusy
            self.prepare_script_transaction(root)
            with directory_access(allow_pending_scripts=True):
                self.assertIn('security_verify_enabled', load_auth_config())
                with self.assertRaises(PanelStorageBusy):
                    load_config()
                with self.assertRaises(PanelStorageBusy):
                    storage.write_json(root / 'data/background.json', {})
                with self.assertRaises(PanelStorageBusy):
                    with directory_access(exclusive=True, recovery=True):
                        self.fail('upgraded authentication reader')
            for flags in ({'write': True}, {'exclusive': True}):
                with self.assertRaises(ValueError):
                    with directory_access(allow_pending_scripts=True, **flags):
                        self.fail('writable authentication opt-in')
            self.assertFalse((root / 'data/background.json').exists())

    def test_pending_script_auth_keeps_verification_and_session_expiry_checks(self):
        for mode in ('unverified', 'expired', 'rotated'):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import native_sessions
                from fls_manager.config import save_config
                client = app.test_client()
                self.assertEqual(client.post('/api/auth/session', json={'token': TOKEN}).status_code, 200)
                if mode == 'rotated':
                    save_config({'security_verify_enabled': True})
                else:
                    with native_sessions._database() as connection:
                        connection.execute('UPDATE native_sessions SET ' + (
                            'verified=0' if mode == 'unverified' else 'expires_at=0'))
                self.prepare_script_transaction(root)
                before = native_sessions.NATIVE_SESSION_FILE.read_bytes()
                response = client.get(self.prefix + '/restore-action-capabilities')
                self.assertEqual(response.status_code, 401, response.json)
                self.assertNotIn('Set-Cookie', response.headers)
                self.assertEqual(native_sessions.NATIVE_SESSION_FILE.read_bytes(), before)

    def test_concurrent_submit_reserves_only_one_actual_start(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            body = self.preflight(app)
            original = api._run_native_restore
            entered, release = threading.Event(), threading.Event()
            starts = []

            def gated(*args):
                starts.append(1)
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('fixture worker gate timed out')
                return original(*args)

            with patch.object(api, '_run_native_restore', side_effect=gated):
                try:
                    with ThreadPoolExecutor(max_workers=3) as pool:
                        replies = list(pool.map(lambda _: self.post(app, body=body), range(3)))
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(len(starts), 1)
                    self.assertEqual(sorted(response.status_code for response in replies), [200, 200, 202])
                    self.assertEqual(self.original(app)['code'], 'restore_submitted')
                finally:
                    release.set()
                    self.join_workers()

    def test_live_process_lease_rejects_all_three_actions_without_relabeling_old_results(self):
        for action in ('submit', 'resolve', 'recover_directories'):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                if action != 'submit':
                    self.seed(api)
                lease = api._try_process_lease(api.RESTORE_PROCESS_LOCK_PATH)
                self.assertIsNotNone(lease)
                try:
                    response = self.post(app, action)
                    self.assertEqual(response.status_code, 409, response.json)
                finally:
                    api._release_process_lease(lease)
                original = self.original(app, self.request_id if action == 'submit' else self.action_id)
                self.assertEqual((original['status'], original['code']), ('rejected',
                    'restore_busy' if action == 'submit' else 'restore_still_active'))
                self.assertEqual(self.post(app, action).json['receipt'], original)

    def test_real_process_exit_after_worker_start_leaves_unknown_and_never_restarts(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            body = self.preflight(app)
            original_script = root / 'scripts/original.py'
            original_script.write_bytes(b'original-script')
            archive = api._preflight_archive_path(self.preflight_id)
            before_archive = archive.read_bytes()
            script = (
                "import os,sys,json,threading\nfrom unittest.mock import patch\n"
                "from fls_manager.app import create_app\n"
                "from fls_manager import backup_actions as actions\n"
                "from fls_manager.routes.backup import native_api as api\n"
                "app=create_app()\n"
                "headers={'X-Token':'bulk-workflow-token','X-FLS-Installation':app.config['NATIVE_INSTALLATION']['installation_id']}\n"
                "with patch.object(api,'_run_native_restore',side_effect=lambda *args: threading.Event().wait(60)),"
                "patch.object(actions,'finish',side_effect=lambda *args: os._exit(29)):\n"
                " app.test_client().post('/api/backup/native/restores',json=json.loads(sys.argv[1]),headers=headers)\n"
                "raise AssertionError('fixture did not reach actual start boundary')\n")
            worker = subprocess.run([sys.executable, '-c', script, json.dumps(body)],
                capture_output=True, text=True, timeout=15)
            self.assertEqual(worker.returncode, 29, worker.stderr)
            path = root / '.backup_action_requests' / (self.request_id + '.json')
            before = path.read_bytes(), api._native_restore_path(self.request_id).read_bytes()
            original = self.original(app)
            self.assertEqual((original['state'], original['status'], original['code']), ('unknown', 'unknown', 'interrupted'))
            query_script = (
                "import sys,json\nfrom unittest.mock import patch\n"
                "from fls_manager.app import create_app\n"
                "from fls_manager.routes.backup import native_api as api\n"
                "app=create_app()\n"
                "headers={'X-Token':'bulk-workflow-token','X-FLS-Installation':app.config['NATIVE_INSTALLATION']['installation_id']}\n"
                "with patch.object(api,'_create_native_restore',side_effect=AssertionError('repeat restore')),"
                "patch.object(api,'_read_native_restore',side_effect=AssertionError('query current restore')):\n"
                " client=app.test_client()\n"
                " response=client.get('/api/backup/native/restore-action-requests/'+'a'*32,headers=headers)\n"
                " assert response.status_code==200,response.json\n"
                " original=response.json['receipt']\n"
                " response=client.post('/api/backup/native/restores',json=json.loads(sys.argv[1]),headers=headers)\n"
                " assert response.status_code==200,response.json\n"
                " assert response.json['receipt']==original\n"
                "print(json.dumps(original))\n")
            query = subprocess.run([sys.executable, '-c', query_script, json.dumps(body)],
                capture_output=True, text=True, timeout=15)
            self.assertEqual(query.returncode, 0, query.stderr)
            self.assertEqual(json.loads(query.stdout.splitlines()[-1]), original)
            self.assertEqual((path.read_bytes(), api._native_restore_path(self.request_id).read_bytes()), before)
            self.assertEqual(archive.read_bytes(), before_archive)
            self.assertEqual(original_script.read_bytes(), b'original-script')
            self.assertFalse((root / 'scripts/example.py').exists())

    def test_actual_mutable_save_failure_retains_unknown_and_prior_bytes(self):
        for action in ('resolve', 'recover_directories'):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_commit
                from fls_manager.routes.backup import native_api as api
                if action == 'resolve':
                    self.seed(api)
                else:
                    self.prepare_directory(root)
                path = api._native_restore_path(self.request_id)
                before = path.read_bytes()
                with patch.object(api, '_write_native_restore', side_effect=OSError('fixture mutable save failure')):
                    response = self.post(app, action)
                self.assertEqual(response.status_code, 503, response.json)
                original = self.original(app, self.action_id)
                self.assertEqual((original['state'], original['status'], original['code']), ('unknown', 'unknown', 'interrupted'))
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.post(app, action).json['receipt'], original)
                if action == 'recover_directories':
                    self.assertEqual(backup_commit.read(root, self.request_id)['state'], 'rolled_back')
                    response = self.post(app, action, {'confirm': True, 'record_result': True, 'request_id': 'e' * 32})
                    self.assertEqual(response.status_code, 200, response.json)
                    self.assertEqual(response.json['receipt']['code'], 'directory_cleanup_not_applied')

    def test_result_save_failure_while_real_worker_is_running_keeps_archive_and_lease(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.routes.backup import native_api as api
            body = self.preflight(app)
            worker, write = api._run_native_restore, actions._write
            entered, release = threading.Event(), threading.Event()

            def gated(*args):
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('fixture worker gate timed out')
                return worker(*args)

            def fail_finished(row, key):
                if row['version'] == 3 and row['state'] == 'finished':
                    raise OSError('fixture signed result unavailable')
                return write(row, key)

            with patch.object(api, '_run_native_restore', side_effect=gated), patch.object(actions, '_write', side_effect=fail_finished):
                try:
                    response = self.post(app, body=body)
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertTrue(entered.wait(5))
                    self.assertIn(self.request_id, api.RESTORE_ACTIVE)
                    self.assertIn(self.preflight_id, api.PREFLIGHT_RETAINED_FOR_RESTORE)
                    self.assertTrue(api._preflight_archive_path(self.preflight_id).is_file())
                    lease = api._try_process_lease(api.RESTORE_PROCESS_LOCK_PATH)
                    try:
                        self.assertIsNone(lease, 'running worker lost its process lease')
                    finally:
                        api._release_process_lease(lease)
                    self.assertEqual(self.original(app)['status'], 'unknown')
                finally:
                    release.set()
                    self.join_workers()
            self.assertEqual(api._read_native_restore(self.request_id)['state'], 'restored')
            self.assertEqual((root / 'scripts/example.py').read_bytes(), b"print('ok')\n")

    def test_finish_or_startup_failure_cannot_infer_completion_from_later_directory_state(self):
        for phase in ('finish', 'startup'):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager import backup_commit
                self.prepare_directory(root)
                if phase == 'startup':
                    app.config['RESTORE_STARTUP_RECONCILIATION_PENDING'] = True
                failure = patch.object(backup_commit, 'finish', side_effect=OSError('fixture cleanup failed')) if phase == 'finish' else patch(
                    'fls_manager.app.reconcile_startup_state', side_effect=OSError('fixture reconcile failed'))
                with failure:
                    response = self.post(app, 'recover_directories')
                self.assertEqual(response.status_code, 503, response.json)
                original = self.original(app, self.action_id)
                self.assertEqual(original['code'], 'interrupted')
                self.assertEqual((root / 'data/config.json').read_bytes(), b'original-config')
                with patch.object(backup_commit, 'recover', side_effect=AssertionError('replayed unknown effect')):
                    self.assertEqual(self.post(app, 'recover_directories').json['receipt'], original)
                if phase == 'finish':
                    self.assertEqual(backup_commit.read(root, self.request_id)['state'], 'rolled_back')
                else:
                    self.assertIsNone(backup_commit.read(root, self.request_id))
