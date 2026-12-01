import threading
import unittest
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN
from tests.test_notify_action_recovery import isolated_app
from tests import test_native_directory_maintenance as directory_fixtures
from tests import test_native_dependency_maintenance as dependency_fixtures


class NativeBackupMaintenanceReceiptTests(unittest.TestCase):
    request_id = 'a' * 32
    restore_id = 'b' * 32
    event_id = 'd' * 32
    prefix = '/api/backup/native'

    def headers(self, app):
        return {'X-Token': TOKEN, 'X-FLS-Installation': app.config['NATIVE_INSTALLATION']['installation_id']}

    def directory(self, app, root, *, committed=False):
        helper = directory_fixtures.NativeDirectoryMaintenanceTests()
        helper.request_id = self.restore_id
        entry = helper.prepare(root, committed=committed)
        receipt = helper.damage_receipt()
        path = self.prefix + '/directory-maintenance/' + self.restore_id
        row = app.test_client().get(path, headers=self.headers(app)).json['directory']
        return path, row, entry, receipt

    def ack(self):
        from fls_manager.routes.backup import restore
        restore.BACKUP_RESTORE_REQUESTS_DIR.mkdir(exist_ok=True)
        restore._write_restore_archive_maintenance_state(dict(version=1, event_id=self.event_id,
            required=False, fingerprint='e' * 64, target_digest='f' * 64, kind='repair', acknowledged=False))
        return self.prefix + '/restore-maintenance/' + self.event_id + '/ack'

    def post(self, app, path, *, version=None, request_id=None, client=None, headers=None, **extra):
        body = dict(request_id=request_id or self.request_id, record_result=True)
        if version is not None:
            body.update(confirm=True, version=version)
        return (client or app.test_client()).post(path, json={**body, **extra},
            headers=self.headers(app) if headers is None else headers)

    def original(self, app, *, request_id=None, expected=200):
        response = app.test_client().get(self.prefix + '/maintenance-action-requests/' + (request_id or self.request_id),
            headers=self.headers(app))
        self.assertEqual(response.status_code, expected, response.json)
        return response.json.get('receipt')

    def join_cleanup(self):
        for worker in threading.enumerate():
            if worker.name.startswith('backup-native-orphan-deps-'):
                worker.join(15)
                self.assertFalse(worker.is_alive(), 'cleanup worker retained its lease')

    def test_capabilities_auth_and_original_get_do_not_consult_current_or_perform_maintenance(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.routes.backup import native_api as api, restore
            client = app.test_client()
            path = self.prefix + '/maintenance-action-capabilities'
            self.assertEqual(client.get(path).status_code, 401)
            response = client.get(path, headers=self.headers(app))
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['capabilities'], dict(version=1, original_results=True,
                actions=['cleanup_dependencies', 'recover_directories', 'finalize_directories', 'acknowledge_archive'],
                max_records=4096, max_record_bytes=16384, automatic_expiry=False))
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.original(app, expected=404)
            self.assertFalse((root / '.backup_action_requests').exists())
            for invalid in (path + '?observe=1', self.prefix + '/maintenance-action-requests/invalid',
                    self.prefix + '/maintenance-action-requests/' + self.request_id + '?observe=1'):
                self.assertEqual(client.get(invalid, headers=self.headers(app)).status_code, 400)
            context, _ = actions.prepare_maintenance(self.request_id, 'recover_directories', {}, app.secret_key,
                restore_id=self.restore_id)
            actions.finish(context, 'completed', 'directories_rolled_back')
            private = root / '.backup_action_requests' / (self.request_id + '.json')
            before = private.read_bytes()
            with (patch.object(api, '_directory_maintenance_payload', side_effect=AssertionError('read current directory')),
                    patch.object(api, '_dependency_maintenance_payload', side_effect=AssertionError('read current dependency')),
                    patch.object(restore, '_ack_restore_archive_maintenance', side_effect=AssertionError('GET acknowledged'))):
                self.assertEqual(self.original(app)['code'], 'directories_rolled_back')
            self.assertEqual(private.read_bytes(), before)

    def test_real_rollback_and_finalization_keep_original_results_and_raw_snapshot(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_commit
            from fls_manager.routes.backup import native_api as api, directory_evidence
            path, row, entry, receipt = self.directory(app, root)
            response = self.post(app, path + '/recover', version=row['version'])
            self.assertEqual(response.status_code, 200, response.json)
            original = self.original(app)
            self.assertEqual((original['status'], original['code']), ('completed', 'directories_rolled_back'))
            self.assertEqual((root / 'data/config.json').read_bytes(), b'original-config')
            self.assertEqual(receipt.read_bytes(), b'{')
            self.assertTrue(entry['workspace'].exists())
            self.assertTrue(backup_commit.recovery_required(root, self.restore_id))
            with patch.object(backup_commit, 'recover', side_effect=AssertionError('replayed rollback')):
                self.assertEqual(self.post(app, path + '/recover', version=row['version']).json['receipt'], original)
            current = app.test_client().get(path, headers=self.headers(app)).json['directory']
            check = self.post(app, path + '/recover', version=current['version'], request_id='c' * 32)
            self.assertEqual(check.status_code, 200, check.json)
            self.assertEqual(check.json['receipt']['code'], 'legacy_result_unavailable')
            finalized = self.post(app, path + '/finalize', version=current['version'], request_id='e' * 32)
            self.assertEqual(finalized.status_code, 200, finalized.json)
            self.assertEqual(finalized.json['receipt']['code'], 'directory_evidence_finalized')
            archived = directory_evidence._paths(root, self.restore_id)
            self.assertEqual((archived / 'restore.json').read_bytes(), b'{')
            archived_intent = (archived / 'intent.json').read_bytes()
            self.assertFalse(receipt.exists())
            self.assertFalse(backup_commit.recovery_required(root, self.restore_id))
            final = app.test_client().get(path, headers=self.headers(app)).json['directory']
            old = self.post(app, path + '/finalize', version=final['version'], request_id='f' * 32)
            self.assertEqual(old.status_code, 200, old.json)
            self.assertEqual(old.json['receipt']['code'], 'legacy_result_unavailable')
            self.assertEqual((archived / 'intent.json').read_bytes(), archived_intent)
            self.assertEqual(self.original(app), original)
            # Removal of mutable evidence must not remove the independent result.
            (archived / 'intent.json').write_bytes(b'{broken')
            self.assertEqual(self.original(app), original)

    def test_terminal_directory_verification_is_not_a_new_rollback(self):
        with isolated_app() as (app, root):
            path, row, _, _ = self.directory(app, root, committed=True)
            response = self.post(app, path + '/recover', version=row['version'])
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(self.original(app)['code'], 'legacy_result_unavailable')
            self.assertEqual((root / 'data/config.json').read_bytes(), b'new-config')

    def test_effect_then_result_save_failure_stays_unknown_without_replay(self):
        for action in ('recover', 'ack'):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions, backup_commit
                from fls_manager.routes.backup import restore
                if action == 'recover':
                    path, row, _, _ = self.directory(app, root)
                    path += '/recover'
                    version = row['version']
                else:
                    path, version = self.ack(), None
                with patch.object(actions, 'finish', side_effect=OSError('fixture result full')):
                    response = self.post(app, path, version=version)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(self.original(app)['code'], 'interrupted')
                if action == 'recover':
                    self.assertEqual(backup_commit.read(root, self.restore_id)['state'], 'rolled_back')
                else:
                    self.assertTrue(restore._read_restore_archive_maintenance_state()['acknowledged'])
                with (patch.object(backup_commit, 'recover', side_effect=AssertionError('repeat effect')),
                        patch.object(restore, '_ack_restore_archive_maintenance', side_effect=AssertionError('repeat ack'))):
                    replay = self.post(app, path, version=version)
                self.assertEqual(replay.json['receipt']['code'], 'interrupted')

    def test_real_archive_ack_requires_this_request_to_write_and_is_independently_readable(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import restore
            path = self.ack()
            response = self.post(app, path)
            self.assertEqual(response.status_code, 200, response.json)
            original = self.original(app)
            self.assertEqual(original['code'], 'archive_maintenance_acknowledged')
            self.assertEqual(original['event_id'], self.event_id)
            self.assertIsNone(original['restore_id'])
            self.assertTrue(restore._read_restore_archive_maintenance_state()['acknowledged'])
            self.assertEqual(self.post(app, path).json['receipt'], original)
            already = self.post(app, path, request_id='c' * 32)
            self.assertEqual(already.json['receipt']['code'], 'legacy_result_unavailable')
            restore._restore_archive_maintenance_path().unlink()
            self.assertEqual(self.original(app), original)
            missing = self.post(app, path, request_id='e' * 32)
            self.assertEqual(missing.json['receipt']['code'], 'legacy_result_unavailable')
            legacy = app.test_client().post(path, json={}, headers={'X-Token': TOKEN})
            self.assertEqual(legacy.status_code, 200, legacy.json)
            self.assertNotIn('receipt', legacy.json)

    def test_real_dependency_cleanup_acceptance_survives_worker_completion_and_current_damage(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api, dependency_maintenance
            fixture = dependency_fixtures.DependencyMaintenanceTests()
            helper, client, headers, _, workspace, _ = fixture.idle_orphan(app, root)
            headers.update(self.headers(app))
            path = fixture.item(helper)
            current = client.get(path, headers=headers).json['dependency']
            with patch.object(api, '_cleanup_dependency_resources', wraps=api._cleanup_dependency_resources) as clean:
                response = self.post(app, path + '/cleanup', version=current['version'])
                self.assertEqual(response.status_code, 202, response.json)
                original = self.original(app)
                self.assertEqual((original['status'], original['code']), ('accepted', 'dependency_maintenance_requested'))
                self.join_cleanup()
                final = fixture.wait_finalized(helper, client, path, headers)
                self.assertEqual(clean.call_count, 1)
                self.assertEqual(self.post(app, path + '/cleanup', version=current['version']).json['receipt'], original)
                self.assertEqual(clean.call_count, 1)
            self.assertFalse(workspace.exists())
            helper.assert_available(api)
            intent = dependency_maintenance.read(root, helper.request_id, helper.operation_id)
            self.assertEqual(intent['status'], 'resources_cleaned')
            already = self.post(app, path + '/cleanup', version=final['version'], request_id='e' * 32)
            self.assertEqual(already.json['receipt']['code'], 'legacy_result_unavailable')
            self.assertEqual(dependency_maintenance.read(root, helper.request_id, helper.operation_id), intent)
            api._native_restore_path(helper.request_id).write_bytes(b'{new-corrupt')
            self.assertEqual(self.original(app), original)

    def test_reservation_failure_precedes_all_four_effects(self):
        for action in ('recover_directories', 'finalize_directories', 'cleanup_dependencies', 'acknowledge_archive'):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                from fls_manager.routes.backup import native_api as api, restore
                if action == 'acknowledge_archive':
                    path, version = self.ack(), None
                elif action == 'cleanup_dependencies':
                    fixture = dependency_fixtures.DependencyMaintenanceTests()
                    helper, client, headers, _, _, _ = fixture.idle_orphan(app, root)
                    path = fixture.item(helper)
                    version = client.get(path, headers=headers).json['dependency']['version']
                    path += '/cleanup'
                else:
                    path, row, _, _ = self.directory(app, root)
                    version = row['version']
                    path += '/recover' if action == 'recover_directories' else '/finalize'
                with (patch.object(actions, '_write', side_effect=OSError('fixture full')),
                        patch.object(api, '_recover_orphan_directory', side_effect=AssertionError('unreserved recover')),
                        patch.object(api, '_finalize_orphan_directory', side_effect=AssertionError('unreserved finalize')),
                        patch.object(api, '_cleanup_orphan_dependency', side_effect=AssertionError('unreserved cleanup')),
                        patch.object(restore, '_ack_restore_archive_maintenance', side_effect=AssertionError('unreserved ack'))):
                    response = self.post(app, path, version=version)
                self.assertEqual(response.status_code, 503, response.json)
                self.original(app, expected=404)

    def test_cookie_csrf_installation_strict_flag_capacity_and_stale_confirmation(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            from fls_manager.routes.backup import restore
            path = self.ack()
            client = app.test_client()
            login = client.post('/api/auth/session', json={'token': TOKEN, 'remember': False})
            self.assertEqual(login.status_code, 200, login.json)
            headers = {'X-CSRF-Token': login.json['csrf_token'],
                'X-FLS-Installation': self.headers(app)['X-FLS-Installation']}
            for invalid, status in (({}, 400), ({'X-Token': TOKEN}, 400),
                    ({**headers, 'X-CSRF-Token': 'invalid'}, 400),
                    ({**headers, 'X-FLS-Installation': 'f' * 32}, 409)):
                response = self.post(app, path, client=client, headers=invalid)
                self.assertEqual(response.status_code, status, response.json)
                self.assertFalse((root / '.backup_action_requests').exists())
            for extra in ({'record_result': False}, {'record_result': 1}, {'request_id': self.event_id}, {'extra': True}):
                response = self.post(app, path, **extra)
                self.assertEqual(response.status_code, 400, response.json)
            with patch.object(actions, 'MAX_RECORDS', 0), patch.object(
                    restore, '_ack_restore_archive_maintenance', side_effect=AssertionError('capacity bypass')):
                response = self.post(app, path, client=client, headers=headers)
            self.assertEqual(response.status_code, 503, response.json)
            accepted = self.post(app, path, client=client, headers=headers, request_id='e' * 32)
            self.assertEqual(accepted.status_code, 200, accepted.json)
            self.assertEqual(accepted.json['receipt']['code'], 'archive_maintenance_acknowledged')
            path, row, entry, receipt = self.directory(app, root)
            stale = self.post(app, path + '/recover', version='f' * 64)
            self.assertEqual(stale.status_code, 409, stale.json)
            self.assertEqual(self.original(app)['code'], 'directory_evidence_changed')
            self.assertTrue(entry['workspace'].exists())
            self.assertEqual(receipt.read_bytes(), b'{')

    def test_dependency_resume_finalizes_original_snapshot_without_claiming_new_cleanup(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api, dependency_maintenance as maintenance
            fixture = dependency_fixtures.DependencyMaintenanceTests()
            helper, client, headers, _, workspace, _ = fixture.idle_orphan(app, root)
            path = fixture.item(helper)
            current = client.get(path, headers=headers).json['dependency']
            with patch.object(maintenance, 'finalize', side_effect=OSError('fixture archive full')):
                response = self.post(app, path + '/cleanup', version=current['version'])
                self.assertEqual(response.status_code, 202, response.json)
                helper.wait_for(lambda: helper.request_id not in api.RESTORE_DEPENDENCY_CLEANING
                    and api._dependency_owner_kind(helper.request_id, helper.operation_id) == 'cleanup_owner',
                    'cleanup did not yield to explicit archival retry')
            self.assertFalse(workspace.exists())
            before = maintenance.read(root, helper.request_id, helper.operation_id)
            self.assertEqual(before['status'], 'resources_cleaned')
            current = client.get(path, headers=headers).json['dependency']
            with patch.object(api, '_cleanup_dependency_resources', side_effect=AssertionError('archival repeated cleanup')):
                resumed = self.post(app, path + '/cleanup', version=current['version'], request_id='e' * 32)
            self.assertEqual(resumed.status_code, 200, resumed.json)
            self.assertEqual(resumed.json['receipt']['code'], 'dependency_evidence_finalized')
            self.assertEqual(maintenance.read(root, helper.request_id, helper.operation_id), before)
            self.assertEqual(self.original(app)['code'], 'dependency_maintenance_requested')
            archived = root / maintenance.DIRECTORY_NAME / (helper.request_id + '-' + helper.operation_id) / 'restore.json'
            self.assertEqual(archived.read_bytes(), b'{damaged original')
            helper.assert_available(api)

    def test_peer_owner_consumes_one_intent_and_original_acceptance_never_changes(self):
        with isolated_app() as (app, root):
            from tests import test_backup_dependency_cleanup_workers as cleanup_fixtures
            from fls_manager.routes.backup import native_api as api
            helper = cleanup_fixtures.BackupDependencyCleanupWorkerTests()
            client, headers, _ = helper.prepare(app)
            fixture = dependency_fixtures.DependencyMaintenanceTests()
            path = fixture.item(helper)
            with helper.owner(root) as owner:
                api._native_restore_path(helper.request_id).write_bytes(b'{damaged peer original')
                current = client.get(path, headers=headers).json['dependency']
                response = self.post(app, path + '/cleanup', version=current['version'])
                self.assertEqual(response.status_code, 202, response.json)
                original = self.original(app)
                self.assertEqual(original['code'], 'dependency_maintenance_requested')
                private = root / '.backup_action_requests' / (self.request_id + '.json')
                raw = private.read_bytes()
                fixture.wait_finalized(helper, client, path, headers)
                self.assertIsNone(owner.poll())
                helper.assert_available(api)
                self.assertEqual(self.original(app), original)
                self.assertEqual(self.post(app, path + '/cleanup', version=current['version']).json['receipt'], original)
                self.assertEqual(private.read_bytes(), raw)
                self.assertEqual((root / 'install-count').read_bytes().count(b'installation'), 1)
                self.assertEqual((root / 'cleanup-count').read_bytes(), b'attempt\nattempt\n')

    def test_unresolved_data_authentication_remains_fail_closed_without_reserving_an_action(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            login = client.post('/api/auth/session', json={'token': TOKEN, 'remember': False})
            self.assertEqual(login.status_code, 200, login.json)
            headers = {'X-CSRF-Token': login.json['csrf_token'],
                'X-FLS-Installation': self.headers(app)['X-FLS-Installation']}
            path, row, _, _ = self.directory(app, root)
            response = self.post(app, path + '/recover', version=row['version'], client=client, headers=headers)
            self.assertEqual(response.status_code, 503, response.json)
            self.assertEqual(response.json['code'], 'panel_storage_busy')
            self.assertFalse((root / '.backup_action_requests').exists())

    def test_directory_finalization_continuation_preserves_the_first_intent_and_raw_evidence(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_commit
            from fls_manager.routes.backup import directory_evidence
            path, row, _, _ = self.directory(app, root, committed=True)
            with patch.object(backup_commit, '_rename', side_effect=OSError('fixture archive interrupted')):
                response = self.post(app, path + '/finalize', version=row['version'])
            self.assertEqual(response.status_code, 503, response.json)
            self.assertEqual(self.original(app)['code'], 'interrupted')
            archive = directory_evidence._paths(root, self.restore_id)
            before = (archive / 'intent.json').read_bytes()
            response = self.post(app, path + '/finalize', version=row['version'], request_id='e' * 32)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['receipt']['code'], 'directory_evidence_finalized')
            self.assertEqual((archive / 'intent.json').read_bytes(), before)
            self.assertEqual((archive / 'restore.json').read_bytes(), b'{')
            self.assertEqual(self.original(app)['code'], 'interrupted')

    def test_ack_durability_error_is_unknown_even_if_current_state_already_changed(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import restore
            path = self.ack()
            write = restore._write_restore_archive_maintenance_state

            def fail_after_write(state):
                write(state)
                raise OSError('fixture ack acknowledgement lost')

            with patch.object(restore, '_write_restore_archive_maintenance_state', side_effect=fail_after_write):
                response = self.post(app, path)
            self.assertEqual(response.status_code, 503, response.json)
            self.assertTrue(restore._read_restore_archive_maintenance_state()['acknowledged'])
            self.assertEqual(self.original(app)['code'], 'interrupted')
            with patch.object(restore, '_ack_restore_archive_maintenance', side_effect=AssertionError('replayed ack')):
                self.assertEqual(self.post(app, path).json['receipt']['code'], 'interrupted')
