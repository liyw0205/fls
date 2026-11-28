import json
import os
import copy
import unittest
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app, sample_task


class NativeActionReceiptTests(unittest.TestCase):
    def headers(self):
        return {'X-Token': TOKEN}

    def test_task_receipt_reads_final_checkpoint_without_running_or_reloading(self):
        with isolated_app() as (app, root):
            from fls_manager import models, task_bulk

            models.save_tasks([sample_task('a', env={'SECRET': 'never-return'})])
            client = app.test_client()
            request_id = 'a' * 32
            response = client.post('/api/task/action/pin/a', json={'request_id': request_id, 'pinned': True}, headers=self.headers())
            self.assertEqual(response.status_code, 200, response.json)
            path = root / 'data' / 'task_bulk_requests' / (request_id + '.json')
            before = path.read_bytes()
            with patch.object(task_bulk, 'execute_bulk', side_effect=AssertionError('GET executed action')), \
                    patch.object(models, 'mutate_tasks', side_effect=AssertionError('GET changed tasks')):
                observed = client.get('/api/task/requests/' + request_id, headers=self.headers())
            self.assertEqual(observed.status_code, 200, observed.json)
            self.assertEqual(observed.headers['Cache-Control'], 'no-store')
            receipt = observed.json['receipt']
            self.assertEqual(receipt['request_id'], request_id)
            self.assertEqual(receipt['kind'], 'task')
            self.assertEqual(receipt['action'], 'pin')
            self.assertEqual(receipt['state'], 'recorded')
            self.assertEqual(receipt['results'][0], {'target_id': 'a', 'status': 'succeeded'})
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn('never-return', observed.get_data(as_text=True))

    def test_interrupted_request_returns_unknown_without_inference_or_replay(self):
        with isolated_app() as (app, root):
            from fls_manager import models, task_bulk, storage

            models.save_tasks([sample_task('a')])
            request_id = 'b' * 32
            path = root / 'data' / 'task_bulk_requests' / (request_id + '.json')
            storage.write_json(path, {'request_id': request_id, 'action': 'run', 'task_ids': ['a'],
                                      'results': [{'task_id': 'a', 'status': 'unknown', 'msg': 'password=hidden path=/private'}],
                                      'created_at': 'fixture'})
            before = path.read_bytes()
            with patch.object(task_bulk, 'execute_bulk', side_effect=AssertionError('GET resumed task')), \
                    patch.object(models, 'load_tasks', side_effect=AssertionError('GET inferred outcome')):
                result = app.test_client().get('/api/task/requests/' + request_id, headers=self.headers())
            self.assertEqual(result.status_code, 200, result.json)
            receipt = result.json['receipt']
            self.assertEqual(receipt['state'], 'unknown')
            self.assertIsNone(receipt['saved'])
            self.assertEqual(receipt['results'], [{'target_id': 'a', 'status': 'unknown'}])
            self.assertEqual(path.read_bytes(), before)
            self.assertNotIn('hidden', result.get_data(as_text=True))
            self.assertNotIn('/private', result.get_data(as_text=True))

    def test_collection_save_and_delete_receipts_do_not_reveal_stored_drafts(self):
        with isolated_app() as (app, root):
            from fls_manager import collection_save, collection_delete

            client = app.test_client()
            save_id, delete_id = 'c' * 32, 'd' * 32
            saved = client.post('/api/collection/save', json={'request_id': save_id, 'name': 'private-name', 'remark': 'private-draft'}, headers=self.headers())
            self.assertEqual(saved.status_code, 200, saved.json)
            collection_id = saved.json['collection_id']
            deleted = client.post('/api/collection/delete/' + collection_id, json={'request_id': delete_id}, headers=self.headers())
            self.assertEqual(deleted.status_code, 200, deleted.json)
            before = {str(path): path.read_bytes() for path in (root / 'data').rglob('*.json')}
            with patch.object(collection_save, 'save_collection', side_effect=AssertionError('GET saved collection')), \
                    patch.object(collection_delete, 'delete_collection', side_effect=AssertionError('GET deleted collection')):
                for kind, request_id in [('collection_save', save_id), ('collection_delete', delete_id)]:
                    with self.subTest(kind=kind):
                        path = '/api/collection/requests/' + kind.removeprefix('collection_') + '/' + request_id
                        result = client.get(path, headers=self.headers())
                        self.assertEqual(result.status_code, 200, result.json)
                        receipt = result.json['receipt']
                        self.assertEqual(receipt['kind'], kind)
                        self.assertEqual(receipt['state'], 'recorded')
                        self.assertIs(receipt['saved'], True)
                        self.assertEqual(receipt['results'], [{'target_id': collection_id, 'status': 'succeeded'}])
                        self.assertNotIn('private-', result.get_data(as_text=True))
            self.assertEqual({str(path): path.read_bytes() for path in (root / 'data').rglob('*.json')}, before)

    def test_missing_invalid_or_corrupt_records_never_claim_not_executed(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            request_id = 'e' * 32
            self.assertEqual(client.get('/api/task/requests/' + request_id).status_code, 401)
            for prefix in ['/api/task/requests/', '/api/collection/requests/save/', '/api/collection/requests/delete/']:
                with self.subTest(prefix=prefix):
                    missing = client.get(prefix + request_id, headers=self.headers())
                    self.assertEqual(missing.status_code, 404)
                    self.assertNotIn('saved', missing.json)
                    self.assertEqual(client.get(prefix + 'invalid', headers=self.headers()).status_code, 400)
                    self.assertEqual(client.get(prefix + request_id + '?replay=1', headers=self.headers()).status_code, 400)
            directory = root / 'data' / 'task_bulk_requests'
            directory.mkdir(exist_ok=True)
            path = directory / (request_id + '.json')
            for raw in [b'{}', b'{"request_id":"a","request_id":"b"}', b'x' * (1024 * 1024 + 1)]:
                path.write_bytes(raw)
                result = client.get('/api/task/requests/' + request_id, headers=self.headers())
                self.assertEqual(result.status_code, 503)
                self.assertNotIn('saved', result.json)
                self.assertEqual(path.read_bytes(), raw)

    def test_collection_partial_and_failed_checkpoints_are_observed_without_current_state(self):
        with isolated_app() as (app, root):
            from fls_manager import models, storage

            request_id = 'f' * 32
            cases = [
                ('save', {'desired': {'id': 'c1'}, 'input': {}, 'before': None, 'state': 'prepared'}, 'unknown', None),
                ('save', {'desired': {'id': 'c1'}, 'input': {}, 'before': None, 'state': 'failed'}, 'recorded', False),
                ('delete', {'collection': {'id': 'c1'}, 'members': ['a'], 'members_cleared': True}, 'unknown', None),
            ]
            with patch.object(models, 'load_tasks', side_effect=AssertionError('GET read current tasks')), \
                    patch.object(models, 'load_collections', side_effect=AssertionError('GET read current collection')):
                for kind, checkpoint, state, saved in cases:
                    with self.subTest(kind=kind, state=state, saved=saved):
                        path = root / 'data' / ('collection_' + kind + '_requests') / (request_id + '.json')
                        storage.write_json(path, dict(request_id=request_id, **checkpoint))
                        before = path.read_bytes()
                        response = app.test_client().get('/api/collection/requests/' + kind + '/' + request_id, headers=self.headers())
                        self.assertEqual(response.status_code, 200, response.json)
                        self.assertEqual(response.json['receipt']['state'], state)
                        self.assertIs(response.json['receipt']['saved'], saved)
                        self.assertEqual(path.read_bytes(), before)

    def test_inconsistent_final_task_checkpoint_is_unavailable(self):
        with isolated_app() as (app, root):
            from fls_manager import models, storage

            models.save_tasks([sample_task('a')])
            client = app.test_client()
            request_id = 'a' * 32
            self.assertEqual(client.post('/api/task/action/pin/a', json={'request_id': request_id, 'pinned': True}, headers=self.headers()).status_code, 200)
            path = root / 'data' / 'task_bulk_requests' / (request_id + '.json')
            valid = json.loads(path.read_bytes())
            for field, value in [('request_id', 'b' * 32), ('action', 'run'), ('results', []), ('saved', 'yes')]:
                row = copy.deepcopy(valid)
                row['payload'][field] = value
                storage.write_json(path, row)
                response = client.get('/api/task/requests/' + request_id, headers=self.headers())
                self.assertEqual(response.status_code, 503, response.json)
                self.assertNotIn('saved', response.json)

    def test_receipts_remain_unchanged_during_real_restore_exclusion(self):
        with isolated_app() as (app, root):
            from tests.test_native_storage_busy import NativeStorageBusyTests
            from fls_manager import models

            models.save_tasks([sample_task('a')])
            request_id = 'a' * 32
            client = app.test_client()
            restoring = NativeStorageBusyTests().restore_after_auth(app)
            client.post('/api/task/action/pin/a', json={'request_id': request_id, 'pinned': True}, headers=self.headers())
            path = root / 'data' / 'task_bulk_requests' / (request_id + '.json')
            before = path.read_bytes()
            for prefix in ['/api/task/requests/', '/api/collection/requests/save/', '/api/collection/requests/delete/']:
                with restoring():
                    response = client.get(prefix + request_id, headers=self.headers())
                NativeStorageBusyTests().assert_busy(response)
                self.assertEqual(path.read_bytes(), before)
            self.assertEqual(client.get('/api/task/requests/' + request_id, headers=self.headers()).status_code, 200)

    @unittest.skipUnless(hasattr(os, 'link'), 'hardlinks unavailable in this Python build')
    def test_hardlinked_receipt_is_unavailable_without_reading_other_data(self):
        with isolated_app() as (app, root):
            request_id = 'a' * 32
            directory = root / 'data' / 'task_bulk_requests'
            directory.mkdir(exist_ok=True)
            target = root / 'private.json'
            target.write_bytes(b'{"private":"never-return"}')
            os.link(target, directory / (request_id + '.json'))
            response = app.test_client().get('/api/task/requests/' + request_id, headers=self.headers())
            self.assertEqual(response.status_code, 503)
            self.assertNotIn('never-return', response.get_data(as_text=True))
            self.assertEqual(target.read_bytes(), b'{"private":"never-return"}')

    @unittest.skipIf(os.name == 'nt', 'POSIX symlink fixture')
    def test_symlinked_receipt_or_parent_is_unavailable(self):
        with isolated_app() as (app, root):
            request_id = 'a' * 32
            directory = root / 'data' / 'task_bulk_requests'
            directory.mkdir(exist_ok=True)
            target = root / 'private.json'
            target.write_bytes(b'{"private":"never-return"}')
            path = directory / (request_id + '.json')
            path.symlink_to(target)
            client = app.test_client()
            self.assertEqual(client.get('/api/task/requests/' + request_id, headers=self.headers()).status_code, 503)
            path.unlink()
            directory.rmdir()
            directory.symlink_to(root, target_is_directory=True)
            self.assertEqual(client.get('/api/task/requests/' + request_id, headers=self.headers()).status_code, 503)


if __name__ == '__main__':
    unittest.main()
