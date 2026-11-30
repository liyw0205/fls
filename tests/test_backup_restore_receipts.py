import importlib
import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_bulk_workflows import isolated_app


class BackupRestoreReceiptTests(unittest.TestCase):
    request_id = 'a' * 32
    restore_id = 'b' * 32

    def test_exact_schema_private_intent_frozen_results_and_new_process_queries(self):
        for action, code in (('submit', 'restore_submitted'), ('resolve', 'operator_confirmed_restored'),
                ('recover_directories', 'directories_rolled_back')):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                target = self.request_id if action == 'submit' else self.restore_id
                data = {'archive_sha256': 'e' * 64, 'restore_items': ['data'], 'private': 'private/fixture.tar.gz'}
                context, created = actions.prepare_restore(self.request_id, action, data, app.secret_key, restore_id=target)
                self.assertTrue(created)
                expected = dict(request_id=self.request_id, kind='backup_restore', action=action,
                    state='unknown', status='unknown', restore_id=target, code='interrupted')
                self.assertEqual(actions.restore_original_result(self.request_id, app.secret_key), expected)
                actions.finish(context, 'accepted' if action == 'submit' else 'completed', code)
                expected.update(state='recorded', status='accepted' if action == 'submit' else 'completed', code=code)
                path = root / '.backup_action_requests' / (self.request_id + '.json')
                before = path.read_bytes()
                for secret in ('private/fixture.tar.gz', 'e' * 64, app.secret_key):
                    self.assertNotIn(secret.encode(), before)
                importlib.reload(actions)
                replay, created = actions.prepare_restore(self.request_id, action, data, app.secret_key, restore_id=target)
                self.assertFalse(created)
                self.assertEqual(actions.public_receipt(replay.row), expected)
                with self.assertRaises(actions.BackupActionError):
                    actions.finish(replay, 'unknown', 'legacy_result_unavailable')
                result = subprocess.run([sys.executable, '-c',
                    "import json; from fls_manager.backup_actions import restore_original_result; "
                    "print(json.dumps(restore_original_result('a'*32, 'bulk-workflow-secret')))"],
                    capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)
                self.assertEqual(path.read_bytes(), before)

    def test_all_outcomes_remain_action_specific(self):
        cases = [('submit', 'accepted', 'restore_submitted'), ('submit', 'failed', 'restore_start_failed'),
            ('submit', 'rejected', 'preflight_not_found'), ('submit', 'rejected', 'restore_busy'),
            ('resolve', 'completed', 'operator_confirmed_restored'),
            ('resolve', 'completed', 'operator_confirmed_not_applied'),
            ('resolve', 'rejected', 'restore_already_resolved'),
            ('recover_directories', 'completed', 'directories_rolled_back'),
            ('recover_directories', 'completed', 'directory_cleanup_restored'),
            ('recover_directories', 'completed', 'directory_cleanup_not_applied'),
            ('recover_directories', 'rejected', 'restore_identity_conflict')]
        cases += [(action, 'unknown', 'legacy_result_unavailable') for action in ('submit', 'resolve', 'recover_directories')]
        for action, status, code in cases:
            with self.subTest(case=(action, status, code)), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                target = self.request_id if action == 'submit' else self.restore_id
                context, _ = actions.prepare_restore(self.request_id, action, {}, app.secret_key, restore_id=target)
                with self.assertRaises(actions.BackupActionError):
                    actions.finish(context, 'completed', 'deleted')
                actions.finish(context, status, code)
                result = actions.restore_original_result(self.request_id, app.secret_key)
                self.assertEqual((result['status'], result['code']), (status, code))

    def test_protocols_domains_identity_and_intent_cannot_be_exchanged(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            context, _ = actions.prepare_restore(self.request_id, 'submit', {'scope': ['data']}, app.secret_key,
                restore_id=self.request_id)
            for callback in (
                    lambda: actions.prepare(self.request_id, 'create', {}, app.secret_key, job_id=self.request_id),
                    lambda: actions.prepare_preflight(self.request_id, 'upload', {}, app.secret_key, preflight_id=self.request_id),
                    lambda: actions.prepare_restore(self.request_id, 'submit', {'scope': ['scripts']}, app.secret_key,
                        restore_id=self.request_id)):
                with self.assertRaises(actions.BackupActionError) as conflict:
                    callback()
                self.assertEqual(conflict.exception.status, 409)
            for query in (actions.original_result, actions.preflight_original_result):
                with self.assertRaises(actions.BackupActionError) as missing:
                    query(self.request_id, app.secret_key)
                self.assertEqual(missing.exception.status, 404)
            path = root / '.backup_action_requests' / (self.request_id + '.json')
            for domain in (b'receipt', b'preflight-receipt'):
                raw = actions._encoded({**context.row, 'signature': actions._signature(context.row, app.secret_key, domain)})
                path.write_bytes(raw)
                with self.assertRaises(actions.BackupActionError):
                    actions.restore_original_result(self.request_id, app.secret_key)
                self.assertEqual(path.read_bytes(), raw)

    def test_invalid_schema_bindings_outcomes_and_storage_fail_closed(self):
        changes = ({'version': True}, {'restore_id': self.restore_id}, {'preflight_id': self.request_id},
            {'action': 'upload'}, {'state': 'finished', 'status': 'completed', 'code': 'operator_confirmed_restored'})
        for change in changes:
            with self.subTest(change=change), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                context, _ = actions.prepare_restore(self.request_id, 'submit', {}, app.secret_key, restore_id=self.request_id)
                row = {**context.row, **change}
                raw = actions._encoded({**row, 'signature': actions._signature(row, app.secret_key, b'restore-receipt')})
                path = root / '.backup_action_requests' / (self.request_id + '.json')
                path.write_bytes(raw)
                with self.assertRaises(actions.BackupActionError):
                    actions.restore_original_result(self.request_id, app.secret_key)
                self.assertEqual(path.read_bytes(), raw)
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            for action, target in (('submit', self.restore_id), ('resolve', self.request_id),
                    ('recover_directories', self.request_id), ('cancel', self.restore_id)):
                with self.assertRaises(actions.BackupActionError) as invalid:
                    actions.prepare_restore(self.request_id, action, {}, app.secret_key, restore_id=target)
                self.assertEqual(invalid.exception.status, 400)
            for storage in (patch.object(actions, 'MAX_RECORDS', 0),
                    patch.object(actions, '_write', side_effect=OSError('fixture disk full'))):
                with storage, self.assertRaises(actions.BackupActionError):
                    actions.prepare_restore(self.request_id, 'submit', {}, app.secret_key, restore_id=self.request_id)
            self.assertFalse((root / '.backup_action_requests' / (self.request_id + '.json')).exists())

    def test_all_three_protocols_share_capacity_and_ids(self):
        for version in (1, 2):
            with self.subTest(version=version), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                if version == 1:
                    actions.prepare(self.request_id, 'create', {}, app.secret_key, job_id=self.request_id)
                else:
                    actions.prepare_preflight(self.request_id, 'upload', {}, app.secret_key, preflight_id=self.request_id)
                with self.assertRaises(actions.BackupActionError) as conflict:
                    actions.prepare_restore(self.request_id, 'submit', {}, app.secret_key, restore_id=self.request_id)
                self.assertEqual(conflict.exception.status, 409)
                with patch.object(actions, 'MAX_RECORDS', 1), self.assertRaises(actions.BackupActionError) as full:
                    actions.prepare_restore(self.restore_id, 'submit', {}, app.secret_key, restore_id=self.restore_id)
                self.assertEqual(full.exception.code, 'backup_receipts_full')

    def test_thread_and_real_worker_reservation_is_exclusive(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                claims = list(pool.map(lambda _: actions.prepare_restore(self.request_id, 'submit', {},
                    app.secret_key, restore_id=self.request_id)[1], range(4)))
            self.assertEqual(sum(claims), 1)
            command = [sys.executable, '-c',
                "from fls_manager.backup_actions import prepare_restore; "
                "print(int(prepare_restore('b'*32,'submit',{},'bulk-workflow-secret',restore_id='b'*32)[1]))"]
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
