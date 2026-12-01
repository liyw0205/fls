import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_bulk_workflows import isolated_app


class BackupMaintenanceReceiptTests(unittest.TestCase):
    request_id = 'a' * 32
    restore_id = 'b' * 32
    operation_id = 'c' * 32
    event_id = 'd' * 32

    def prepare(self, actions, app, action='recover_directories', **extra):
        targets = dict(restore_id=None if action == 'acknowledge_archive' else self.restore_id,
            operation_id=self.operation_id if action == 'cleanup_dependencies' else None,
            event_id=self.event_id if action == 'acknowledge_archive' else None)
        return actions.prepare_maintenance(self.request_id, action,
            extra.pop('data', {'confirm': True, 'version': 'e' * 64}), app.secret_key, **{**targets, **extra})

    def test_exact_schema_frozen_original_and_independent_process_query(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            context, created = self.prepare(actions, app)
            self.assertTrue(created)
            expected = dict(request_id=self.request_id, kind='backup_maintenance', action='recover_directories',
                state='unknown', status='unknown', restore_id=self.restore_id, operation_id=None,
                event_id=None, code='interrupted')
            self.assertEqual(actions.maintenance_original_result(self.request_id, app.secret_key), expected)
            actions.finish(context, 'completed', 'directories_rolled_back')
            expected.update(state='recorded', status='completed', code='directories_rolled_back')
            path = root / '.backup_action_requests' / (self.request_id + '.json')
            before = path.read_bytes()
            self.assertNotIn(b'confirm', before)
            replay, created = self.prepare(actions, app)
            self.assertFalse(created)
            with self.assertRaises(actions.BackupActionError):
                actions.finish(replay, 'completed', 'directories_rolled_back')
            result = subprocess.run([sys.executable, '-c',
                "import json; from fls_manager.backup_actions import maintenance_original_result; "
                "print(json.dumps(maintenance_original_result('a'*32, 'bulk-workflow-secret')))"],
                capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), expected)
            self.assertEqual(path.read_bytes(), before)

    def test_outcomes_are_specific_to_effect_and_action(self):
        cases = [('recover_directories', 'completed', 'directories_rolled_back'),
            ('finalize_directories', 'completed', 'directory_evidence_finalized'),
            ('cleanup_dependencies', 'accepted', 'dependency_maintenance_requested'),
            ('cleanup_dependencies', 'completed', 'dependency_evidence_finalized'),
            ('acknowledge_archive', 'completed', 'archive_maintenance_acknowledged')]
        cases += [(action, 'unknown', 'legacy_result_unavailable') for action in
            ('recover_directories', 'finalize_directories', 'cleanup_dependencies', 'acknowledge_archive')]
        for action, status, code in cases:
            with self.subTest(action=action, code=code), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                context, _ = self.prepare(actions, app, action)
                for invalid in (('completed', 'dependency_resources_cleaned'), ('completed', 'scheduler_reloaded'),
                        ('accepted', 'directories_rolled_back')):
                    with self.assertRaises(actions.BackupActionError):
                        actions.finish(context, *invalid)
                actions.finish(context, status, code)
                self.assertEqual(actions.maintenance_original_result(self.request_id, app.secret_key)['code'], code)

    def test_target_shape_and_all_confirmation_inputs_are_bound(self):
        changes = ({'restore_id': self.request_id}, {'operation_id': self.operation_id},
            {'event_id': self.event_id}, {'restore_id': None})
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            self.prepare(actions, app)
            for changed in changes:
                with self.subTest(changed=changed), self.assertRaises(actions.BackupActionError) as invalid:
                    self.prepare(actions, app, **changed)
                self.assertEqual(invalid.exception.status, 400)
            for changed in ({'restore_id': self.event_id}, {'data': {'confirm': True, 'version': 'f' * 64}}):
                with self.subTest(changed=changed), self.assertRaises(actions.BackupActionError) as conflict:
                    self.prepare(actions, app, **changed)
                self.assertEqual(conflict.exception.status, 409)
        for action, targets in (('cleanup_dependencies', {'operation_id': None}),
                ('cleanup_dependencies', {'operation_id': self.request_id}),
                ('acknowledge_archive', {'event_id': self.request_id}),
                ('acknowledge_archive', {'restore_id': self.restore_id})):
            with self.subTest(action=action, targets=targets), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                with self.assertRaises(actions.BackupActionError) as invalid:
                    self.prepare(actions, app, action, **targets)
                self.assertEqual(invalid.exception.status, 400)

    def test_schema_signing_domain_and_old_protocols_cannot_be_substituted(self):
        for changed in ({'version': True}, {'operation_id': self.operation_id}, {'event_id': self.event_id},
                {'private': 'fixture'}, {'action': 'submit'}):
            with self.subTest(changed=changed), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                context, _ = self.prepare(actions, app)
                row = {**context.row, **changed}
                raw = actions._encoded({**row, 'signature': actions._signature(row, app.secret_key, b'maintenance-receipt')})
                path = root / '.backup_action_requests' / (self.request_id + '.json')
                path.write_bytes(raw)
                with self.assertRaises(actions.BackupActionError):
                    actions.maintenance_original_result(self.request_id, app.secret_key)
                self.assertEqual(path.read_bytes(), raw)
        for domain in (b'receipt', b'preflight-receipt', b'restore-receipt', b'followup-receipt'):
            with self.subTest(domain=domain), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                context, _ = self.prepare(actions, app)
                row = context.row
                path = root / '.backup_action_requests' / (self.request_id + '.json')
                path.write_bytes(actions._encoded({**row, 'signature': actions._signature(row, app.secret_key, domain)}))
                with self.assertRaises(actions.BackupActionError):
                    actions.maintenance_original_result(self.request_id, app.secret_key)

    def test_reservation_is_shared_bounded_and_single_winner(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                claims = list(pool.map(lambda _: self.prepare(actions, app)[1], range(4)))
            self.assertEqual(sum(claims), 1)
            for reader in (actions.original_result, actions.preflight_original_result,
                    actions.restore_original_result, actions.followup_original_result):
                with self.assertRaises(actions.BackupActionError) as missing:
                    reader(self.request_id, app.secret_key)
                self.assertEqual(missing.exception.status, 404)
            with patch.object(actions, 'MAX_RECORDS', 1), self.assertRaises(actions.BackupActionError) as full:
                actions.prepare_maintenance(self.operation_id, 'recover_directories', {}, app.secret_key,
                    restore_id=self.restore_id)
            self.assertEqual(full.exception.code, 'backup_receipts_full')
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            with patch.object(actions, '_write', side_effect=OSError('fixture full')), self.assertRaises(actions.BackupActionError):
                self.prepare(actions, app)
            self.assertFalse((root / '.backup_action_requests' / (self.request_id + '.json')).exists())
