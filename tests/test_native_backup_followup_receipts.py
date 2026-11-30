import json
import sys
import threading
import unittest
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN
from tests.test_notify_action_recovery import isolated_app
from tests import test_native_backup_api as archive_fixtures
from tests import test_native_backup_restore_receipts as restore_fixtures
from tests import test_backup_dependency_cleanup_workers as cleanup_fixtures


class NativeBackupFollowupReceiptTests(unittest.TestCase):
    request_id = 'a' * 32
    restore_id = 'b' * 32
    operation_id = 'c' * 32
    preflight_id = 'd' * 32
    prefix = '/api/backup/native'

    def headers(self, app):
        return {'X-Token': TOKEN, 'X-FLS-Installation': app.config['NATIVE_INSTALLATION']['installation_id']}

    def seed(self, api, **extra):
        helper = restore_fixtures.NativeBackupRestoreReceiptTests()
        helper.request_id, helper.preflight_id = self.restore_id, self.preflight_id
        return helper.seed(api, **{'state': 'restored', 'restore_items': ['data'], 'scheduler_state': 'pending', **extra})

    def post(self, app, action='reload_scheduler', *, body=None, headers=None, client=None):
        path = {'reload_scheduler': 'scheduler-reload', 'install_dependencies': 'dependencies',
            'cleanup_dependencies': 'dependencies/cleanup'}[action]
        if body is None:
            body = {'request_id': self.request_id, 'record_result': True,
                'operation_id': self.operation_id if action == 'cleanup_dependencies' else self.request_id}
            if action != 'cleanup_dependencies':
                body['confirm_retry'] = False
        return (client or app.test_client()).post(self.prefix + '/restores/' + self.restore_id + '/' + path,
            json=body, headers=self.headers(app) if headers is None else headers)

    def original(self, app, *, expected=200):
        response = app.test_client().get(self.prefix + '/followup-action-requests/' + self.request_id,
            headers=self.headers(app))
        self.assertEqual(response.status_code, expected, response.json)
        return response.json.get('receipt')

    def prepared_dependencies(self, app, api, *, archive_format='tar.gz'):
        helper = archive_fixtures.NativeBackupApiTests()
        content = helper.archive()
        if archive_format == 'zip':
            content = helper.zip_archive({'fls/data/requirements.txt': b'fixture-package==1\n'})
        response = helper.submit_preflight(app.test_client(), self.preflight_id,
            content=content, filename='fixture.' + archive_format)
        self.assertEqual(response.status_code, 200, response.json)
        for worker in threading.enumerate():
            if worker.name.startswith('backup-preflight-'):
                worker.join(10)
                self.assertFalse(worker.is_alive())
        current = response.json['preflight']
        return self.seed(api, archive_sha256=current['archive_sha256'], archive_size_bytes=current['archive_size_bytes'],
            restore_dependencies=True, dependency_state='pending')

    def join_dependencies(self):
        for worker in threading.enumerate():
            if worker.name.startswith('backup-native-restore-deps-'):
                worker.join(15)
                self.assertFalse(worker.is_alive(), 'dependency worker kept its lease')

    def test_capabilities_and_original_get_are_strict_authenticated_and_do_not_read_current(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.routes.backup import native_api as api
            client = app.test_client()
            path = self.prefix + '/followup-action-capabilities'
            self.assertEqual(client.get(path).status_code, 401)
            response = client.get(path, headers=self.headers(app))
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['capabilities'], dict(version=1, original_results=True,
                actions=['reload_scheduler', 'install_dependencies', 'cleanup_dependencies'],
                max_records=4096, max_record_bytes=16384, automatic_expiry=False))
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            for path in (path + '?observe=1', self.prefix + '/followup-action-requests/invalid',
                    self.prefix + '/followup-action-requests/' + self.request_id + '?observe=1'):
                self.assertEqual(client.get(path, headers=self.headers(app)).status_code, 400)
            self.original(app, expected=404)
            self.assertFalse((root / '.backup_action_requests').exists())
            context, _ = actions.prepare_followup(self.request_id, 'reload_scheduler', {}, app.secret_key,
                restore_id=self.restore_id, operation_id=self.request_id)
            actions.finish(context, 'completed', 'scheduler_reloaded')
            path = root / '.backup_action_requests' / (self.request_id + '.json')
            before = path.read_bytes()
            with (patch.object(api, '_read_native_restore', side_effect=AssertionError('read mutable restore')),
                    patch.object(api, '_read_dependency_cleanup_intent', side_effect=AssertionError('read intent')),
                    patch.object(api, '_complete_dependency_cleanup', side_effect=AssertionError('GET cleaned'))):
                self.assertEqual(self.original(app)['code'], 'scheduler_reloaded')
            self.assertEqual(path.read_bytes(), before)

    def test_scheduler_direct_result_survives_current_removal_and_replay_calls_it_once(self):
        for failed in (False, True):
            with self.subTest(failed=failed), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                self.seed(api)
                with patch('fls_manager.scheduler.reload_scheduler', side_effect=RuntimeError('fixture') if failed else None) as reload:
                    response = self.post(app)
                    self.assertEqual(response.status_code, 503 if failed else 200, response.json)
                    original = self.original(app)
                    self.assertEqual((original['status'], original['code']),
                        ('failed', 'scheduler_reload_failed') if failed else ('completed', 'scheduler_reloaded'))
                    api._native_restore_path(self.restore_id).unlink()
                    self.assertEqual(self.post(app).json['receipt'], original)
                    self.assertEqual(reload.call_count, 1)

    def test_scheduler_result_and_current_save_failure_are_distinct_from_receipt_failure(self):
        for mode in ('current', 'receipt', 'failed-current'):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                from fls_manager.routes.backup import native_api as api
                self.seed(api)
                fault = patch.object(actions, 'finish', side_effect=OSError('fixture')) if mode == 'receipt' else patch.object(
                    api, '_restore_record_update', side_effect=OSError('fixture'))
                with fault, patch('fls_manager.scheduler.reload_scheduler',
                        side_effect=RuntimeError('reload failed') if mode == 'failed-current' else None) as reload:
                    response = self.post(app)
                self.assertEqual(response.status_code, 503, response.json)
                original = self.original(app)
                self.assertEqual(original['code'], 'interrupted' if mode == 'receipt' else
                    'scheduler_reload_failed' if mode == 'failed-current' else 'scheduler_reloaded')
                with patch('fls_manager.scheduler.reload_scheduler', side_effect=AssertionError('repeat reload')):
                    self.assertEqual(self.post(app).json['receipt'], original)
                self.assertEqual(reload.call_count, 1)

    def test_legacy_operation_never_becomes_proof_of_new_reload(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            self.seed(api, scheduler_operation_id=self.request_id, scheduler_state='succeeded',
                operations={self.request_id: dict(kind='scheduler', state='succeeded', error='', created_at=1, updated_at=2)})
            before = api._native_restore_path(self.restore_id).read_bytes()
            with patch('fls_manager.scheduler.reload_scheduler', side_effect=AssertionError('legacy reload')):
                response = self.post(app)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(self.original(app)['code'], 'legacy_result_unavailable')
            self.assertEqual(api._native_restore_path(self.restore_id).read_bytes(), before)

    def test_reservation_failure_precedes_every_followup_executor(self):
        for action in ('reload_scheduler', 'install_dependencies', 'cleanup_dependencies'):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                from fls_manager.routes.backup import native_api as api
                self.seed(api)
                before = api._native_restore_path(self.restore_id).read_bytes()
                with (patch.object(actions, '_write', side_effect=OSError('fixture disk full')),
                        patch.object(api, '_claim_restore_followup', side_effect=AssertionError('claimed without intent')),
                        patch.object(api, '_publish_dependency_cleanup_intent', side_effect=AssertionError('published without intent')),
                        patch.object(api, '_complete_dependency_cleanup', side_effect=AssertionError('cleaned without intent'))):
                    response = self.post(app, action)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(api._native_restore_path(self.restore_id).read_bytes(), before)

    def test_flag_and_identity_validation_and_legacy_body_remain_exact(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            self.seed(api)
            base = dict(request_id=self.request_id, operation_id=self.request_id, record_result=True, confirm_retry=False)
            for body in ({**base, 'record_result': False}, {**base, 'record_result': 1},
                    {**base, 'request_id': self.restore_id}, {**base, 'operation_id': self.operation_id},
                    {**base, 'extra': True}, {key: value for key, value in base.items() if key != 'record_result'}):
                with self.subTest(body=body):
                    self.assertEqual(self.post(app, body=body).status_code, 400)
            with patch('fls_manager.scheduler.reload_scheduler') as reload:
                response = self.post(app, body=dict(operation_id=self.request_id, confirm_retry=False))
            self.assertEqual(response.status_code, 200, response.json)
            self.assertNotIn('receipt', response.json)
            self.assertEqual(reload.call_count, 1)
            self.original(app, expected=404)

    def test_dependency_start_failure_has_direct_result_even_when_current_save_fails(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            self.prepared_dependencies(app, api)
            with (patch.object(threading.Thread, 'start', side_effect=RuntimeError('fixture no start')),
                    patch.object(api, '_restore_record_update', side_effect=OSError('fixture current save failed'))):
                response = self.post(app, 'install_dependencies')
            self.assertEqual(response.status_code, 503, response.json)
            self.assertEqual(self.original(app)['code'], 'dependency_start_failed')
            self.assertFalse(api.RESTORE_DEPENDENCY_ACTIVE)
            self.assertFalse(api.PREFLIGHT_RETAINED_FOR_RESTORE)
            helper = cleanup_fixtures.BackupDependencyCleanupWorkerTests()
            helper.assert_available(api)

    def test_native_cookie_csrf_installation_and_capacity_reject_before_claim(self):
        for action in ('reload_scheduler', 'install_dependencies', 'cleanup_dependencies'):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                from fls_manager.routes.backup import native_api as api
                self.seed(api)
                client = app.test_client()
                login = client.post('/api/auth/session', json={'token': TOKEN, 'remember': False})
                self.assertEqual(login.status_code, 200, login.json)
                headers = {'X-CSRF-Token': login.json['csrf_token'],
                    'X-FLS-Installation': self.headers(app)['X-FLS-Installation']}
                before = api._native_restore_path(self.restore_id).read_bytes()
                for rejected_headers, status in (({}, 400), ({'X-Token': TOKEN}, 400),
                        ({**headers, 'X-CSRF-Token': 'invalid'}, 400),
                        ({**headers, 'X-FLS-Installation': 'f' * 32}, 409)):
                    response = self.post(app, action, client=client, headers=rejected_headers)
                    self.assertEqual(response.status_code, status, response.json)
                    self.assertFalse((root / '.backup_action_requests').exists())
                with (patch.object(actions, 'MAX_RECORDS', 0),
                        patch.object(api, '_claim_restore_followup', side_effect=AssertionError('capacity claim')),
                        patch.object(api, '_complete_dependency_cleanup', side_effect=AssertionError('capacity cleanup'))):
                    response = self.post(app, action, client=client, headers=headers)
                    self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(api._native_restore_path(self.restore_id).read_bytes(), before)
                self.original(app, expected=404)

    def test_started_worker_keeps_ownership_when_independent_result_save_fails(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.routes.backup import native_api as api
            self.prepared_dependencies(app, api)
            entered, release = threading.Event(), threading.Event()
            real_worker = api._run_native_restore_dependencies
            real_process = api.DependencyProcess
            def blocked(*args):
                entered.set()
                if not release.wait(15):
                    raise AssertionError('fixture worker barrier expired')
                return real_worker(*args)
            def command(_args, **options):
                return real_process([sys.executable, '-c', "print('fixture dependencies',flush=True)"], **options)
            try:
                with (patch.object(api, '_run_native_restore_dependencies', side_effect=blocked),
                        patch.object(api, 'DependencyProcess', side_effect=command),
                        patch.object(actions, 'finish', side_effect=OSError('fixture receipt unavailable'))):
                    response = self.post(app, 'install_dependencies')
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertIn(self.restore_id, api.RESTORE_DEPENDENCY_ACTIVE)
                    self.assertIsNone(api._try_process_lease(api.RESTORE_PROCESS_LOCK_PATH))
                    self.assertEqual(self.original(app)['code'], 'interrupted')
                    self.assertEqual(self.post(app, 'install_dependencies').json['receipt']['code'], 'interrupted')
                    release.set()
                    self.join_dependencies()
            finally:
                release.set()
                self.join_dependencies()
            self.assertEqual(api._read_native_restore(self.restore_id)['dependency_state'], 'succeeded')
            self.assertEqual(self.original(app)['code'], 'interrupted')

    def test_real_supervised_commands_do_not_turn_acceptance_into_install_success(self):
        for archive_format, exit_code in (('tar.gz', 0), ('zip', 7)):
            with self.subTest(archive_format=archive_format), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                self.prepared_dependencies(app, api, archive_format=archive_format)
                real_process = api.DependencyProcess
                processes = []
                def command(_args, **options):
                    process = real_process([sys.executable, '-c',
                        "import sys;print('fixture dependency output',flush=True);sys.exit(" + str(exit_code) + ')'], **options)
                    processes.append(process)
                    return process
                with patch.object(api, 'DependencyProcess', side_effect=command):
                    response = self.post(app, 'install_dependencies')
                    self.join_dependencies()
                self.assertIn(response.status_code, (200, 202), response.json)
                self.assertEqual(self.original(app)['code'], 'dependency_submitted')
                current = api._read_native_restore(self.restore_id)
                self.assertEqual(current['dependency_state'], 'failed' if exit_code else 'succeeded')
                self.assertFalse(current['dependency_cleanup_pending'])
                self.assertEqual(len(processes), 1)
                self.assertTrue(processes[0].stdout.closed)
                self.assertFalse(any(api.PREFLIGHT_WORK_DIR.glob('deps-*')))
                cleanup_fixtures.BackupDependencyCleanupWorkerTests().assert_available(api)

    def test_local_cleanup_has_its_own_identity_and_does_not_prove_install_success(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            self.seed(api, dependency_operation_id=self.operation_id, dependency_state='unknown',
                dependency_cleanup_pending=True)
            response = self.post(app, 'cleanup_dependencies')
            self.assertEqual(response.status_code, 200, response.json)
            original = self.original(app)
            self.assertEqual((original['status'], original['code']), ('completed', 'dependency_resources_cleaned'))
            self.assertEqual(original['operation_id'], self.operation_id)
            self.assertEqual(original['request_id'], self.request_id)
            self.assertEqual(api._read_native_restore(self.restore_id)['dependency_state'], 'unknown')
            api._native_restore_path(self.restore_id).unlink()
            with patch.object(api, '_complete_dependency_cleanup', side_effect=AssertionError('repeat cleanup')):
                self.assertEqual(self.post(app, 'cleanup_dependencies').json['receipt'], original)

    def test_completed_cleanup_save_failure_keeps_unknown_without_repeating_deleted_workspace(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.routes.backup import native_api as api
            api._ensure_private_directory(api.PREFLIGHT_WORK_DIR)
            work_dir = api.PREFLIGHT_WORK_DIR / ('deps-' + self.restore_id[:8] + '-fixture')
            work_dir.mkdir()
            (work_dir / 'private-output').write_bytes(b'fixture')
            self.seed(api, dependency_operation_id=self.operation_id, dependency_state='unknown',
                dependency_cleanup_pending=True, dependency_workspace=api._dependency_workspace_identity(work_dir))
            with patch.object(actions, 'finish', side_effect=OSError('fixture original save unavailable')):
                response = self.post(app, 'cleanup_dependencies')
            self.assertEqual(response.status_code, 503, response.json)
            self.assertFalse(work_dir.exists())
            self.assertFalse(api._read_native_restore(self.restore_id)['dependency_cleanup_pending'])
            self.assertEqual(self.original(app)['code'], 'interrupted')
            with patch.object(api, '_complete_dependency_cleanup', side_effect=AssertionError('repeated uncertain cleanup')):
                self.assertEqual(self.post(app, 'cleanup_dependencies').json['receipt']['code'], 'interrupted')
            cleanup_fixtures.BackupDependencyCleanupWorkerTests().assert_available(api)

    def test_legacy_cleaned_state_never_proves_new_effect_and_legacy_operation_target_is_valid(self):
        for pending in (False, True):
            with self.subTest(pending=pending), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                self.seed(api, dependency_operation_id=self.restore_id, dependency_state='unknown',
                    dependency_cleanup_pending=pending)
                body = dict(request_id=self.request_id, record_result=True, operation_id=self.restore_id)
                response = self.post(app, 'cleanup_dependencies', body=body)
                self.assertEqual(response.status_code, 200, response.json)
                receipt = self.original(app)
                self.assertEqual(receipt['operation_id'], self.restore_id)
                self.assertEqual(receipt['code'], 'dependency_resources_cleaned' if pending else 'legacy_result_unavailable')

    def test_precise_claim_rejections_do_not_reload_start_or_clean(self):
        cases = [
            ('reload_scheduler', {'state': 'unknown'}, 'restore_outcome_unknown', 409),
            ('reload_scheduler', {'state': 'failed'}, 'restore_not_committed', 409),
            ('reload_scheduler', {'restore_items': ['scripts'], 'scheduler_state': 'not_required'}, 'scheduler_not_required', 409),
            ('reload_scheduler', {'scheduler_state': 'succeeded'}, 'scheduler_retry_confirmation_required', 409),
            ('install_dependencies', {}, 'dependencies_not_requested', 409),
            ('install_dependencies', {'restore_dependencies': True, 'dependency_state': 'pending'}, 'dependency_archive_unavailable', 409),
            ('cleanup_dependencies', {'dependency_operation_id': 'e' * 32}, 'operation_id_conflict', 409),
        ]
        for action, changes, code, status in cases:
            with self.subTest(action=action, code=code), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                self.seed(api, **changes)
                before = api._native_restore_path(self.restore_id).read_bytes()
                with (patch('fls_manager.scheduler.reload_scheduler', side_effect=AssertionError('rejected reload')),
                        patch.object(threading.Thread, 'start', side_effect=AssertionError('rejected start')),
                        patch.object(api, '_complete_dependency_cleanup', side_effect=AssertionError('rejected cleanup'))):
                    response = self.post(app, action)
                self.assertEqual(response.status_code, status, response.json)
                original = self.original(app)
                self.assertEqual((original['status'], original['code']), ('rejected', code))
                self.assertEqual(api._native_restore_path(self.restore_id).read_bytes(), before)
                cleanup_fixtures.BackupDependencyCleanupWorkerTests().assert_available(api)

    def test_peer_cleanup_acceptance_remains_frozen_after_actual_owner_cleans(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            self.prepared_dependencies(app, api)
            helper = cleanup_fixtures.BackupDependencyCleanupWorkerTests()
            (root / 'pause-cleanup').touch()
            with helper.owner(root):
                response = self.post(app, 'cleanup_dependencies')
                self.assertEqual(response.status_code, 202, response.json)
                original = self.original(app)
                self.assertEqual((original['status'], original['code']), ('accepted', 'dependency_cleanup_requested'))
                path = root / '.backup_action_requests' / (self.request_id + '.json')
                before = path.read_bytes()
                intent = api._dependency_cleanup_intent_path(self.restore_id).read_bytes()
                self.assertEqual(json.loads(intent)['operation_id'], self.operation_id)
                self.assertEqual(json.loads(intent)['request_id'], self.restore_id)
                self.assertEqual(self.post(app, 'cleanup_dependencies').json['receipt'], original)
                self.assertEqual(api._dependency_cleanup_intent_path(self.restore_id).read_bytes(), intent)
                (root / 'pause-cleanup').unlink()
                helper.wait_cleaned(app.test_client(), self.prefix + '/restores/' + self.restore_id, self.headers(app))
                helper.assert_available(api)
                self.assertEqual(self.original(app), original)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual((root / 'install-count').read_bytes(), b'installation\n')

    def test_uncertain_peer_intent_publication_never_republishes_on_original_lookup_or_replay(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            self.prepared_dependencies(app, api)
            helper = cleanup_fixtures.BackupDependencyCleanupWorkerTests()
            publish = api._publish_dependency_cleanup_intent
            (root / 'pause-cleanup').touch()
            with helper.owner(root):
                def lost_confirmation(*args):
                    publish(*args)
                    raise OSError('fixture intent published before confirmation was lost')
                with patch.object(api, '_publish_dependency_cleanup_intent', side_effect=lost_confirmation):
                    response = self.post(app, 'cleanup_dependencies')
                self.assertEqual(response.status_code, 503, response.json)
                original = self.original(app)
                self.assertEqual(original['code'], 'interrupted')
                before = api._dependency_cleanup_intent_path(self.restore_id).read_bytes()
                with patch.object(api, '_publish_dependency_cleanup_intent', side_effect=AssertionError('republished uncertain intent')):
                    self.assertEqual(self.post(app, 'cleanup_dependencies').json['receipt'], original)
                    self.assertEqual(self.original(app), original)
                self.assertEqual(api._dependency_cleanup_intent_path(self.restore_id).read_bytes(), before)
                (root / 'pause-cleanup').unlink()
                helper.wait_cleaned(app.test_client(), self.prefix + '/restores/' + self.restore_id, self.headers(app))
                helper.assert_available(api)
                self.assertEqual(self.original(app), original)
