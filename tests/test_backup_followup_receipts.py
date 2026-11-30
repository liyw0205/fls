import importlib
import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_bulk_workflows import isolated_app


class BackupFollowupReceiptTests(unittest.TestCase):
    request_id = 'a' * 32
    restore_id = 'b' * 32
    operation_id = 'c' * 32

    def prepare(self, actions, app, action='reload_scheduler', **extra):
        return actions.prepare_followup(self.request_id, action, {'confirm_retry': False}, app.secret_key,
            restore_id=extra.get('restore_id', self.restore_id),
            operation_id=extra.get('operation_id', self.operation_id if action == 'cleanup_dependencies' else self.request_id))

    def test_exact_private_schema_frozen_result_and_independent_new_process_query(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            context, created = self.prepare(actions, app)
            self.assertTrue(created)
            expected = dict(request_id=self.request_id, kind='backup_followup', action='reload_scheduler',
                state='unknown', status='unknown', restore_id=self.restore_id,
                operation_id=self.request_id, code='interrupted')
            self.assertEqual(actions.followup_original_result(self.request_id, app.secret_key), expected)
            actions.finish(context, 'completed', 'scheduler_reloaded')
            expected.update(state='recorded', status='completed', code='scheduler_reloaded')
            path = root / '.backup_action_requests' / (self.request_id + '.json')
            before = path.read_bytes()
            self.assertNotIn(b'confirm_retry', before)
            importlib.reload(actions)
            replay, created = self.prepare(actions, app)
            self.assertFalse(created)
            self.assertEqual(actions.public_receipt(replay.row), expected)
            with self.assertRaises(actions.BackupActionError):
                actions.finish(replay, 'failed', 'scheduler_reload_failed')
            result = subprocess.run([sys.executable, '-c',
                "import json; from fls_manager.backup_actions import followup_original_result; "
                "print(json.dumps(followup_original_result('a'*32, 'bulk-workflow-secret')))"],
                capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), expected)
            self.assertEqual(path.read_bytes(), before)

    def test_direct_outcomes_are_action_specific_and_do_not_claim_installation_success(self):
        cases = [
            ('reload_scheduler', 'completed', 'scheduler_reloaded'),
            ('reload_scheduler', 'failed', 'scheduler_reload_failed'),
            ('reload_scheduler', 'rejected', 'scheduler_not_required'),
            ('install_dependencies', 'accepted', 'dependency_submitted'),
            ('install_dependencies', 'failed', 'dependency_start_failed'),
            ('install_dependencies', 'rejected', 'dependency_archive_unavailable'),
            ('cleanup_dependencies', 'accepted', 'dependency_cleanup_requested'),
            ('cleanup_dependencies', 'completed', 'dependency_resources_cleaned'),
            ('cleanup_dependencies', 'rejected', 'dependency_busy'),
        ]
        cases += [(action, 'unknown', 'legacy_result_unavailable') for action in
            ('reload_scheduler', 'install_dependencies', 'cleanup_dependencies')]
        for action, status, code in cases:
            with self.subTest(case=(action, status, code)), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                context, _ = self.prepare(actions, app, action)
                for invalid in (('completed', 'deleted'), ('completed', 'dependency_submitted'),
                        ('accepted', 'scheduler_reloaded')):
                    with self.assertRaises(actions.BackupActionError):
                        actions.finish(context, *invalid)
                actions.finish(context, status, code)
                receipt = actions.followup_original_result(self.request_id, app.secret_key)
                self.assertEqual((receipt['status'], receipt['code']), (status, code))

    def test_both_targets_and_retry_input_are_bound_and_legacy_cleanup_target_is_allowed(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            self.prepare(actions, app, 'cleanup_dependencies', operation_id=self.restore_id)
            for changed in (
                    lambda: self.prepare(actions, app, 'cleanup_dependencies'),
                    lambda: self.prepare(actions, app, 'cleanup_dependencies', restore_id='d' * 32,
                        operation_id=self.restore_id),
                    lambda: actions.prepare_followup(self.request_id, 'cleanup_dependencies',
                        {'confirm_retry': True}, app.secret_key, restore_id=self.restore_id, operation_id=self.restore_id)):
                with self.assertRaises(actions.BackupActionError) as conflict:
                    changed()
                self.assertEqual(conflict.exception.status, 409)
        for action, restore_id, operation_id in (
                ('reload_scheduler', self.restore_id, self.operation_id),
                ('install_dependencies', self.request_id, self.request_id),
                ('cleanup_dependencies', self.restore_id, self.request_id),
                ('cleanup_dependencies', 'invalid', self.operation_id),
                ('submit', self.restore_id, self.request_id)):
            with self.subTest(action=action, restore_id=restore_id), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                with self.assertRaises(actions.BackupActionError) as invalid:
                    self.prepare(actions, app, action, restore_id=restore_id, operation_id=operation_id)
                self.assertEqual(invalid.exception.status, 400)

    def test_strict_schema_signing_domains_and_old_protocols_cannot_be_exchanged(self):
        changes = ({'version': True}, {'operation_id': self.operation_id}, {'restore_id': self.request_id},
            {'job_id': None}, {'private': 'fixture'}, {'action': 'submit'},
            {'state': 'finished', 'status': 'completed', 'code': 'dependency_resources_cleaned'})
        for change in changes:
            with self.subTest(change=change), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                context, _ = self.prepare(actions, app)
                row = {**context.row, **change}
                raw = actions._encoded({**row, 'signature': actions._signature(row, app.secret_key, b'followup-receipt')})
                path = root / '.backup_action_requests' / (self.request_id + '.json')
                path.write_bytes(raw)
                with self.assertRaises(actions.BackupActionError):
                    actions.followup_original_result(self.request_id, app.secret_key)
                self.assertEqual(path.read_bytes(), raw)
        for domain in (b'receipt', b'preflight-receipt', b'restore-receipt'):
            with self.subTest(domain=domain), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                context, _ = self.prepare(actions, app)
                path = root / '.backup_action_requests' / (self.request_id + '.json')
                raw = actions._encoded({**context.row, 'signature': actions._signature(context.row, app.secret_key, domain)})
                path.write_bytes(raw)
                with self.assertRaises(actions.BackupActionError):
                    actions.followup_original_result(self.request_id, app.secret_key)
                self.assertEqual(path.read_bytes(), raw)

    def test_shared_capacity_and_reservation_failure_never_overwrite_other_protocols(self):
        for version in (1, 2, 3):
            with self.subTest(version=version), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                if version == 1:
                    actions.prepare(self.request_id, 'create', {}, app.secret_key, job_id=self.request_id)
                elif version == 2:
                    actions.prepare_preflight(self.request_id, 'upload', {}, app.secret_key, preflight_id=self.request_id)
                else:
                    actions.prepare_restore(self.request_id, 'submit', {}, app.secret_key, restore_id=self.request_id)
                with self.assertRaises(actions.BackupActionError) as conflict:
                    self.prepare(actions, app)
                self.assertEqual(conflict.exception.status, 409)
                with self.assertRaises(actions.BackupActionError) as missing:
                    actions.followup_original_result(self.request_id, app.secret_key)
                self.assertEqual(missing.exception.status, 404)
                with patch.object(actions, 'MAX_RECORDS', 1), self.assertRaises(actions.BackupActionError) as full:
                    actions.prepare_followup(self.operation_id, 'reload_scheduler', {}, app.secret_key,
                        restore_id=self.restore_id, operation_id=self.operation_id)
                self.assertEqual(full.exception.code, 'backup_receipts_full')
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            with patch.object(actions, '_write', side_effect=OSError('fixture full')), self.assertRaises(actions.BackupActionError):
                self.prepare(actions, app)
            self.assertFalse((root / '.backup_action_requests' / (self.request_id + '.json')).exists())

    def test_thread_and_subprocess_reservations_execute_once(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                claims = list(pool.map(lambda _: self.prepare(actions, app)[1], range(4)))
            self.assertEqual(sum(claims), 1)
            command = [sys.executable, '-c',
                "from fls_manager.backup_actions import prepare_followup; "
                "print(int(prepare_followup('c'*32,'reload_scheduler',{},'bulk-workflow-secret',"
                "restore_id='b'*32,operation_id='c'*32)[1]))"]
            workers = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
            try:
                claims = []
                for worker in workers:
                    output, error = worker.communicate(timeout=15)
                    self.assertEqual(worker.returncode, 0, error)
                    claims.append(int(output.strip()))
                self.assertEqual(sum(claims), 1)
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                    worker.communicate(timeout=10)
