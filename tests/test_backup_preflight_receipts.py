import importlib
import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_bulk_workflows import isolated_app


class BackupPreflightReceiptTests(unittest.TestCase):
    request_id = 'a' * 32
    preflight_id = 'b' * 32

    def test_exact_target_schema_private_inputs_and_frozen_replay(self):
        for action in ('upload', 'cancel'):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                target = self.request_id if action == 'upload' else self.preflight_id
                data = {'filename': 'private.tar.gz', 'sha256': 'e' * 64, 'size': 123}
                context, created = actions.prepare_preflight(
                    self.request_id, action, data, app.secret_key, preflight_id=target,
                )
                self.assertTrue(created)
                expected = dict(request_id=self.request_id, kind='backup_preflight', action=action,
                    state='unknown', status='unknown', preflight_id=target, code='interrupted')
                self.assertEqual(actions.preflight_original_result(self.request_id, app.secret_key), expected)
                code = 'preflight_submitted' if action == 'upload' else 'cancel_requested'
                actions.finish(context, 'accepted', code)
                expected.update(state='recorded', status='accepted', code=code)
                path = root / '.backup_action_requests' / (self.request_id + '.json')
                before = path.read_bytes()
                for secret in ('private.tar.gz', 'e' * 64, app.secret_key):
                    self.assertNotIn(secret.encode(), before)
                importlib.reload(actions)
                replay, created = actions.prepare_preflight(
                    self.request_id, action, data, app.secret_key, preflight_id=target,
                )
                self.assertFalse(created)
                self.assertEqual(actions.public_receipt(replay.row), expected)
                self.assertEqual(path.read_bytes(), before)
                with self.assertRaises(actions.BackupActionError):
                    actions.finish(replay, 'unknown', 'legacy_result_unavailable')

    def test_all_outcomes_are_action_specific_and_id_bound(self):
        cases = [('upload', 'accepted', 'preflight_submitted'), ('upload', 'rejected', 'capacity'),
            ('upload', 'rejected', 'busy'), ('cancel', 'accepted', 'cancel_requested'),
            ('cancel', 'rejected', 'not_found'), ('cancel', 'rejected', 'not_cancellable')]
        for action, status, code in cases:
            with self.subTest(case=(action, status, code)), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                target = self.request_id if action == 'upload' else self.preflight_id
                context, _ = actions.prepare_preflight(
                    self.request_id, action, {}, app.secret_key, preflight_id=target,
                )
                wrong = 'cancel_requested' if action == 'upload' else 'preflight_submitted'
                with self.assertRaises(actions.BackupActionError):
                    actions.finish(context, 'accepted', wrong)
                actions.finish(context, status, code)
                result = actions.preflight_original_result(self.request_id, app.secret_key)
                self.assertEqual((result['status'], result['code']), (status, code))

    def test_schema_domains_ids_and_intents_cannot_be_exchanged(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            context, _ = actions.prepare_preflight(self.request_id, 'upload', {'digest': 'original'},
                app.secret_key, preflight_id=self.request_id)
            for action, target, data in [('upload', self.request_id, {'digest': 'changed'}),
                    ('cancel', self.preflight_id, {'digest': 'original'})]:
                with self.subTest(action=action, data=data), self.assertRaises(actions.BackupActionError) as error:
                    actions.prepare_preflight(self.request_id, action, data, app.secret_key, preflight_id=target)
                self.assertEqual(error.exception.status, 409)
            with self.assertRaises(actions.BackupActionError) as error:
                actions.prepare(self.request_id, 'create', {}, app.secret_key, job_id=self.request_id)
            self.assertEqual(error.exception.status, 409)
            with self.assertRaises(actions.BackupActionError) as error:
                actions.original_result(self.request_id, app.secret_key)
            self.assertEqual(error.exception.status, 404)
            path = root / '.backup_action_requests' / (self.request_id + '.json')
            raw = json.loads(path.read_bytes())
            row = {key: value for key, value in raw.items() if key != 'signature'}
            raw['signature'] = actions._signature(row, app.secret_key, b'receipt')
            path.write_text(json.dumps(raw), encoding='ascii')
            with self.assertRaises(actions.BackupActionError):
                actions.preflight_original_result(self.request_id, app.secret_key)

    def test_capacity_and_storage_failure_never_admit_an_effect(self):
        for mode in ('full', 'disk'):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                target = patch.object(actions, 'MAX_RECORDS', 0) if mode == 'full' else patch.object(
                    actions, '_write', side_effect=OSError('fixture'))
                with target, self.assertRaises(actions.BackupActionError):
                    actions.prepare_preflight(self.request_id, 'upload', {}, app.secret_key,
                        preflight_id=self.request_id)
                self.assertFalse((root / '.backup_action_requests' / (self.request_id + '.json')).exists())

    def test_both_protocols_share_capacity_and_conflict_in_both_directions(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            actions.prepare(self.request_id, 'create', {}, app.secret_key, job_id=self.request_id)
            with self.assertRaises(actions.BackupActionError) as conflict:
                actions.prepare_preflight(self.request_id, 'upload', {}, app.secret_key, preflight_id=self.request_id)
            self.assertEqual(conflict.exception.status, 409)
            with self.assertRaises(actions.BackupActionError) as missing:
                actions.preflight_original_result(self.request_id, app.secret_key)
            self.assertEqual(missing.exception.status, 404)
            with patch.object(actions, 'MAX_RECORDS', 1), self.assertRaises(actions.BackupActionError) as full:
                actions.prepare_preflight(self.preflight_id, 'upload', {}, app.secret_key, preflight_id=self.preflight_id)
            self.assertEqual(full.exception.code, 'backup_receipts_full')
            self.assertEqual(len(list((root / '.backup_action_requests').iterdir())), 1)

    def test_preflight_signed_schema_rejects_wrong_binding_fields_and_outcomes(self):
        changes = ({'version': True}, {'preflight_id': self.preflight_id}, {'action': 'delete'},
            {'job_id': self.request_id}, {'extra': 'private'}, {'intent': 'invalid'},
            {'state': 'finished', 'status': 'accepted', 'code': 'cancel_requested'},
            {'state': 'finished', 'status': 'completed', 'code': 'deleted'})
        for change in changes:
            with self.subTest(change=change), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                context, _ = actions.prepare_preflight(self.request_id, 'upload', {}, app.secret_key,
                    preflight_id=self.request_id)
                row = {**context.row, **change}
                raw = actions._encoded({**row, 'signature': actions._signature(row, app.secret_key, b'preflight-receipt')})
                path = root / '.backup_action_requests' / (self.request_id + '.json')
                path.write_bytes(raw)
                with self.assertRaises(actions.BackupActionError):
                    actions.preflight_original_result(self.request_id, app.secret_key)
                self.assertEqual(path.read_bytes(), raw)

    def test_failed_atomic_publication_keeps_previous_preflight_evidence(self):
        for phase in ('prepare', 'finish'):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                path = root / '.backup_action_requests' / (self.request_id + '.json')
                context = None
                if phase == 'finish':
                    context, _ = actions.prepare_preflight(self.request_id, 'upload', {}, app.secret_key,
                        preflight_id=self.request_id)
                before = path.read_bytes() if path.exists() else None
                with patch.object(actions, 'publish_receipt', side_effect=OSError('fixture')), self.assertRaises(actions.BackupActionError):
                    if phase == 'prepare':
                        actions.prepare_preflight(self.request_id, 'upload', {}, app.secret_key, preflight_id=self.request_id)
                    else:
                        actions.finish(context, 'accepted', 'preflight_submitted')
                self.assertEqual(path.read_bytes() if path.exists() else None, before)
                self.assertEqual(list(path.parent.glob('.backup-action-*')), [])
                if context is not None:
                    self.assertEqual(actions.preflight_original_result(self.request_id, app.secret_key)['status'], 'unknown')

    def test_threads_and_fresh_processes_reserve_preflight_identity_once(self):
        with isolated_app() as (app, root):
            from fls_manager import backup_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                claimed = list(pool.map(lambda _: actions.prepare_preflight(self.request_id, 'upload', {},
                    app.secret_key, preflight_id=self.request_id)[1], range(4)))
            self.assertEqual(sum(claimed), 1)
            command = [sys.executable, '-c', (
                "from fls_manager.backup_actions import prepare_preflight\n"
                "print(int(prepare_preflight('b'*32,'upload',{},'bulk-workflow-secret',preflight_id='b'*32)[1]))\n")]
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
            self.assertEqual(actions.preflight_original_result(self.preflight_id, app.secret_key)['status'], 'unknown')
