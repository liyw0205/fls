import io
import json
import subprocess
import sys
import tarfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from werkzeug.datastructures import MultiDict

from tests.test_bulk_workflows import TOKEN, isolated_app


class NativeBackupPreflightReceiptTests(unittest.TestCase):
    request_id = 'a' * 32
    cancel_id = 'b' * 32
    prefix = '/api/backup/native'

    def headers(self, app):
        return {'X-Token': TOKEN, 'X-FLS-Installation': app.config['NATIVE_INSTALLATION']['installation_id']}

    def archive(self, suffix='.tar.gz'):
        output = io.BytesIO()
        members = {'fls/data/config.json': b'{"fixture":true}', 'fls/scripts/fixture.py': b'raise AssertionError("never execute")\n'}
        if suffix == '.zip':
            with zipfile.ZipFile(output, 'w') as bundle:
                for name, content in members.items():
                    bundle.writestr(name, content)
        else:
            with tarfile.open(fileobj=output, mode='w:gz') as bundle:
                for name, content in members.items():
                    row = tarfile.TarInfo(name)
                    row.size = len(content)
                    bundle.addfile(row, io.BytesIO(content))
        return output.getvalue()

    def upload(self, app, content, *, suffix='.tar.gz', extra=None, headers=None, client=None, preflight_id=None):
        return (client or app.test_client()).post(self.prefix + '/preflights', data={
            'preflight_id': preflight_id or self.request_id, 'record_result': 'true',
            'file': (io.BytesIO(content), 'fixture' + suffix), **(extra or {}),
        }, headers=self.headers(app) if headers is None else headers, content_type='multipart/form-data')

    def cancel(self, app, **body):
        return app.test_client().post(self.prefix + '/preflights/' + self.request_id + '/cancel',
            json={'request_id': self.cancel_id, 'record_result': True, **body}, headers=self.headers(app))

    def original(self, app, request_id=None):
        response = app.test_client().get(self.prefix + '/preflight-action-requests/' + (request_id or self.request_id),
            headers=self.headers(app))
        self.assertEqual(response.status_code, 200, response.json)
        return response.json['receipt']

    def wait_terminal(self, api):
        deadline = time.monotonic() + 5
        while api.PREFLIGHT_ACTIVE and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(api.PREFLIGHT_ACTIVE, 'fixture checker did not exit')
        for worker in threading.enumerate():
            if worker.name.startswith('backup-preflight-'):
                worker.join(5)
                self.assertFalse(worker.is_alive(), 'fixture preflight lease did not exit')

    def test_capabilities_are_distinct_and_original_missing_is_readonly(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            url = self.prefix + '/preflight-action-capabilities'
            self.assertEqual(client.get(url).status_code, 401)
            response = client.get(url, headers=self.headers(app))
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['capabilities'], {'version': 1, 'original_results': True,
                'actions': ['upload', 'cancel'], 'max_records': 4096, 'max_record_bytes': 16384,
                'automatic_expiry': False})
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(client.get(url + '?observe=1', headers=self.headers(app)).status_code, 400)
            self.assertEqual(client.get(self.prefix + '/action-capabilities', headers=self.headers(app)).json[
                'capabilities']['actions'], ['create', 'delete', 'cancel'])
            missing = client.get(self.prefix + '/preflight-action-requests/' + self.request_id, headers=self.headers(app))
            self.assertEqual(missing.status_code, 404, missing.json)
            self.assertFalse((root / '.backup_action_requests').exists())
            self.assertFalse((root / '.backup_action_requests.lock').exists())

    def test_real_upload_acceptance_does_not_become_current_result(self):
        for suffix in ('.tar.gz', '.zip'):
            with self.subTest(suffix=suffix), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                content = self.archive(suffix)
                response = self.upload(app, content, suffix=suffix)
                self.assertEqual(response.status_code, 202, response.json)
                self.wait_terminal(api)
                original = self.original(app)
                self.assertEqual(original, {'request_id': self.request_id, 'kind': 'backup_preflight',
                    'action': 'upload', 'state': 'recorded', 'status': 'accepted',
                    'preflight_id': self.request_id, 'code': 'preflight_submitted'})
                current = app.test_client().get(self.prefix + '/preflights/' + self.request_id, headers=self.headers(app))
                self.assertEqual(current.json['preflight']['status'], 'ready')
                staged = api._preflight_archive_path(self.request_id)
                self.assertEqual(staged.read_bytes(), content)
                before = (root / '.backup_action_requests' / (self.request_id + '.json')).read_bytes()
                staged.unlink()
                (api.PREFLIGHT_DIR / (self.request_id + '.json')).unlink()
                with (patch.object(api, '_read_preflight_record', side_effect=AssertionError('read current')),
                        patch.object(api, '_expire_preflight_records', side_effect=AssertionError('expiry replay'))):
                    self.assertEqual(self.original(app), original)
                    replay = self.upload(app, content, suffix=suffix)
                self.assertEqual(replay.status_code, 200, replay.json)
                self.assertEqual(replay.json['receipt'], original)
                self.assertEqual((root / '.backup_action_requests' / (self.request_id + '.json')).read_bytes(), before)

    def test_reservation_failure_precedes_expiry_staging_and_signal(self):
        for action in ('upload', 'cancel'):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                from fls_manager.routes.backup import native_api as api
                with (patch.object(actions, '_write', side_effect=OSError('fixture')),
                        patch.object(api, '_expire_preflight_records', side_effect=AssertionError('expired before intent')),
                        patch.object(api, '_read_preflight_record', side_effect=AssertionError('read before intent')),
                        patch.object(api, '_write_preflight_record', side_effect=AssertionError('staged before intent'))):
                    response = self.upload(app, self.archive()) if action == 'upload' else self.cancel(app)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertFalse(api.PREFLIGHT_ARCHIVE_DIR.exists())

    def test_terminal_publication_and_liveness_are_one_observable_transition(self):
        for outcome in ('ready', 'failed', 'cancelled', 'start_failed'):
            with self.subTest(outcome=outcome), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                real_lock = api.PREFLIGHT_LOCK
                real_write = api._write_preflight_record
                real_inspect = api._inspect_preflight_archive
                local = threading.local()
                inspected, inspect_release = threading.Event(), threading.Event()
                published, publish_release = threading.Event(), threading.Event()

                class PublicationGate:
                    def __enter__(self):
                        return real_lock.__enter__()

                    def __exit__(self, *args):
                        result = real_lock.__exit__(*args)
                        if getattr(local, 'terminal_written', False):
                            local.terminal_written = False
                            published.set()
                            if not publish_release.wait(5):
                                raise RuntimeError('fixture terminal publication gate timed out')
                        return result

                def write(request_id, record):
                    real_write(request_id, record)
                    if record['state'] in ('ready', 'failed', 'cancelled'):
                        local.terminal_written = True

                def inspect(archive, suffix, work_dir, event):
                    inspected.set()
                    if not inspect_release.wait(5):
                        raise RuntimeError('fixture inspection gate timed out')
                    if outcome == 'failed':
                        raise api.PreflightStorageError('fixture storage exhausted')
                    return real_inspect(archive, suffix, work_dir, event)

                def start_failed(*args, **kwargs):
                    raise RuntimeError('fixture worker could not start')

                with (patch.object(api, 'PREFLIGHT_LOCK', PublicationGate()),
                        patch.object(api, '_write_preflight_record', side_effect=write),
                        patch.object(api, '_inspect_preflight_archive', side_effect=inspect),
                        patch.object(api, 'start_directory_job',
                            side_effect=start_failed if outcome == 'start_failed' else api.start_directory_job),
                        ThreadPoolExecutor(max_workers=1) as pool):
                    submitted = pool.submit(self.upload, app, self.archive())
                    try:
                        if outcome != 'start_failed':
                            self.assertEqual(submitted.result(5).status_code, 202)
                            self.assertTrue(inspected.wait(5))
                            if outcome == 'cancelled':
                                self.assertEqual(self.cancel(app).status_code, 202)
                            inspect_release.set()
                        self.assertTrue(published.wait(5))
                        record_path = api.PREFLIGHT_DIR / (self.request_id + '.json')
                        before = record_path.read_bytes()
                        archive_path = api._preflight_archive_path(self.request_id)
                        staged = archive_path.read_bytes() if archive_path.exists() else None
                        for _ in range(2):
                            response = app.test_client().get(self.prefix + '/preflights/' + self.request_id,
                                headers=self.headers(app))
                            self.assertEqual(response.status_code, 200, response.json)
                            row = response.json['preflight']
                            self.assertEqual(row['status'], 'failed' if outcome == 'start_failed' else outcome)
                            self.assertFalse(row['active'], row)
                            self.assertFalse(row['cancel_allowed'], row)
                            self.assertNotIn(self.request_id, api.PREFLIGHT_ACTIVE)
                            self.assertNotIn(self.request_id, api.PREFLIGHT_CANCEL_EVENTS)
                            self.assertEqual(record_path.read_bytes(), before)
                            self.assertEqual(archive_path.read_bytes() if archive_path.exists() else None, staged)
                    finally:
                        inspect_release.set()
                        publish_release.set()
                        response = submitted.result(5)
                        self.assertEqual(response.status_code, 503 if outcome == 'start_failed' else 202)
                        self.wait_terminal(api)

    def test_real_cancel_signal_is_independent_and_never_repeated(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            entered, release = threading.Event(), threading.Event()
            real_inspect = api._inspect_preflight_archive

            def inspect(archive, suffix, work_dir, event):
                entered.set()
                self.assertTrue(release.wait(5))
                return real_inspect(archive, suffix, work_dir, event)

            try:
                with patch.object(api, '_inspect_preflight_archive', side_effect=inspect):
                    self.assertEqual(self.upload(app, self.archive()).status_code, 202)
                    self.assertTrue(entered.wait(5))
                    event = api.PREFLIGHT_CANCEL_EVENTS[self.request_id]
                    with patch.object(event, 'set', wraps=event.set) as signal:
                        response = self.cancel(app)
                        self.assertEqual(response.status_code, 202, response.json)
                        original = self.original(app, self.cancel_id)
                        self.assertEqual((original['action'], original['status'], original['code']),
                            ('cancel', 'accepted', 'cancel_requested'))
                        replay = self.cancel(app)
                        self.assertEqual(replay.status_code, 200, replay.json)
                        self.assertEqual(replay.json['receipt'], original)
                        self.assertEqual(signal.call_count, 1)
            finally:
                release.set()
                self.wait_terminal(api)

    def test_lost_terminal_save_keeps_original_unknown_without_restarting(self):
        for action in ('upload', 'cancel'):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import backup_actions as actions
                from fls_manager.routes.backup import native_api as api
                content = self.archive()
                if action == 'cancel':
                    api.PREFLIGHT_ACTIVE.add(self.request_id)
                    event = threading.Event()
                    api.PREFLIGHT_CANCEL_EVENTS[self.request_id] = event
                    record = {'state': 'checking'}
                    read_patch = patch.object(api, '_read_preflight_record', return_value=record)
                else:
                    read_patch = patch.object(api, '_inspect_preflight_archive', wraps=api._inspect_preflight_archive)
                try:
                    with read_patch, patch.object(actions, 'finish', side_effect=actions.BackupActionError()):
                        response = self.upload(app, content) if action == 'upload' else self.cancel(app)
                    self.assertEqual(response.status_code, 503, response.json)
                    if action == 'upload':
                        self.wait_terminal(api)
                        self.assertTrue(api._preflight_archive_path(self.request_id).exists())
                    else:
                        self.assertTrue(event.is_set())
                    result_id = self.request_id if action == 'upload' else self.cancel_id
                    self.assertEqual(self.original(app, result_id)['status'], 'unknown')
                    with patch.object(api, '_read_preflight_record', side_effect=AssertionError('replayed current')):
                        replay = self.upload(app, content) if action == 'upload' else self.cancel(app)
                    self.assertEqual(replay.status_code, 200, replay.json)
                    self.assertEqual(replay.json['receipt']['status'], 'unknown')
                finally:
                    api.PREFLIGHT_ACTIVE.discard(self.request_id)
                    api.PREFLIGHT_CANCEL_EVENTS.pop(self.request_id, None)

    def test_bad_archive_and_start_failure_cannot_rewrite_original_acceptance(self):
        for mode in ('bad_archive', 'start_failed'):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                content = b'not an archive' if mode == 'bad_archive' else self.archive()
                target = patch.object(threading.Thread, 'start', side_effect=RuntimeError('fixture')) if mode == 'start_failed' else patch.object(
                    api, '_inspect_preflight_archive', wraps=api._inspect_preflight_archive)
                with target:
                    response = self.upload(app, content)
                    self.wait_terminal(api)
                self.assertEqual(response.status_code, 503 if mode == 'start_failed' else 202, response.json)
                original = self.original(app)
                self.assertEqual((original['status'], original['code']),
                    ('unknown', 'interrupted') if mode == 'start_failed' else ('accepted', 'preflight_submitted'))
                current = app.test_client().get(self.prefix + '/preflights/' + self.request_id, headers=self.headers(app))
                self.assertEqual(current.json['preflight']['status'], 'failed')
                with patch.object(api, 'start_directory_job', side_effect=AssertionError('restarted frozen upload')):
                    self.assertEqual(self.upload(app, content).json['receipt'], original)

    def test_cancel_rejections_and_existing_signal_never_become_new_acceptance(self):
        for mode in ('missing', 'ready', 'already_signalled'):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                event = threading.Event()
                if mode == 'already_signalled':
                    event.set()
                    api.PREFLIGHT_ACTIVE.add(self.request_id)
                    api.PREFLIGHT_CANCEL_EVENTS[self.request_id] = event
                record = None if mode == 'missing' else {'state': 'checking' if mode == 'already_signalled' else 'ready'}
                try:
                    with (patch.object(api, '_read_preflight_record', return_value=record),
                            patch.object(event, 'set', side_effect=AssertionError('repeated old signal'))):
                        response = self.cancel(app)
                    expected = {'missing': (404, 'rejected', 'not_found'), 'ready': (409, 'rejected', 'not_cancellable'),
                        'already_signalled': (200, 'unknown', 'legacy_result_unavailable')}[mode]
                    self.assertEqual(response.status_code, expected[0], response.json)
                    original = self.original(app, self.cancel_id)
                    self.assertEqual((original['status'], original['code']), expected[1:])
                    with patch.object(api, '_read_preflight_record', side_effect=AssertionError('read changed state')):
                        self.assertEqual(self.cancel(app).json['receipt'], original)
                finally:
                    api.PREFLIGHT_ACTIVE.discard(self.request_id)
                    api.PREFLIGHT_CANCEL_EVENTS.pop(self.request_id, None)

    def test_strict_multipart_and_json_flags_never_fall_back_to_legacy(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            client = app.test_client()
            content = self.archive()
            with patch.object(api, '_create_preflight', side_effect=AssertionError('invalid flag admitted')):
                for extra in ({'record_result': 'false'}, {'record_result': 'True'}, {'record_result': ''},
                        {'record_result': ['true', 'true']}, {'preflight_id': [self.request_id, self.request_id]}, {'extra': 'value'}):
                    with self.subTest(extra=extra):
                        self.assertEqual(self.upload(app, content, extra=extra).status_code, 400)
                data = MultiDict([('preflight_id', self.request_id), ('record_result', 'true'),
                    ('file', (io.BytesIO(content), 'fixture.tar.gz')), ('file', (io.BytesIO(content), 'other.tar.gz'))])
                response = client.post(self.prefix + '/preflights', data=data, headers=self.headers(app))
                self.assertEqual(response.status_code, 400, response.json)
                self.assertEqual(self.upload(app, content, headers={'X-Token': TOKEN}).status_code, 400)
                for body in ({'record_result': False}, {'record_result': 'true'},
                        {'request_id': self.request_id}, {'request_id': 'bad'}, {'extra': True}):
                    with self.subTest(body=body):
                        self.assertEqual(self.cancel(app, **body).status_code, 400)
                response = client.post(self.prefix + '/preflights/' + self.request_id + '/cancel',
                    json={'request_id': self.cancel_id}, headers=self.headers(app))
                self.assertEqual(response.status_code, 400, response.json)
            self.assertFalse((root / '.backup_action_requests').exists())
            self.assertFalse(api.PREFLIGHT_ARCHIVE_DIR.exists())

    def test_session_csrf_installation_and_queries_precede_reservation(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            login = client.post('/api/auth/session', json={'token': TOKEN, 'remember': False})
            self.assertEqual(login.status_code, 200, login.json)
            headers = {'X-CSRF-Token': login.json['csrf_token'],
                'X-FLS-Installation': self.headers(app)['X-FLS-Installation']}
            for extra, status in [({}, 400), ({'X-CSRF-Token': 'wrong'}, 400),
                    ({'X-CSRF-Token': headers['X-CSRF-Token']}, 400),
                    ({**headers, 'X-FLS-Installation': 'f' * 32}, 409)]:
                with self.subTest(headers=extra):
                    response = self.upload(app, self.archive(), headers=extra, client=client)
                    self.assertEqual(response.status_code, status, response.json)
            original_url = self.prefix + '/preflight-action-requests/'
            self.assertEqual(client.get(original_url + 'bad', headers=headers).status_code, 400)
            self.assertEqual(client.get(original_url + self.request_id + '?write=1', headers=headers).status_code, 400)
            self.assertFalse((root / '.backup_action_requests').exists())
            accepted = self.upload(app, self.archive(), headers=headers, client=client)
            from fls_manager.routes.backup import native_api as api
            self.wait_terminal(api)
            self.assertEqual(accepted.status_code, 202, accepted.json)

    def test_capacity_and_execution_busy_are_frozen_original_rejections(self):
        for mode in ('capacity', 'busy'):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager.routes.backup import native_api as api
                content = self.archive()
                entered, release = threading.Event(), threading.Event()
                real_inspect = api._inspect_preflight_archive

                def inspect(*args):
                    entered.set()
                    self.assertTrue(release.wait(5))
                    return real_inspect(*args)

                try:
                    if mode == 'capacity':
                        for preflight_id in ('c' * 32, 'd' * 32):
                            self.assertEqual(self.upload(app, content, preflight_id=preflight_id).status_code, 202)
                            self.wait_terminal(api)
                        response = self.upload(app, content)
                    else:
                        with patch.object(api, '_inspect_preflight_archive', side_effect=inspect):
                            self.assertEqual(self.upload(app, content, preflight_id='c' * 32).status_code, 202)
                            self.assertTrue(entered.wait(5))
                            response = self.upload(app, content)
                    self.assertEqual(response.status_code, 429, response.json)
                    original = self.original(app)
                    self.assertEqual((original['status'], original['code']), ('rejected', mode))
                    release.set()
                    self.wait_terminal(api)
                    with patch.object(api, '_expire_preflight_records', side_effect=AssertionError('replayed rejection expired')):
                        self.assertEqual(self.upload(app, content).json['receipt'], original)
                finally:
                    release.set()
                    self.wait_terminal(api)

    def test_legacy_preflight_cannot_backfill_new_upload_acceptance(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            content = self.archive()
            response = app.test_client().post(self.prefix + '/preflights', data={
                'preflight_id': self.request_id, 'file': (io.BytesIO(content), 'fixture.tar.gz')}, headers=self.headers(app))
            self.assertEqual(response.status_code, 202, response.json)
            self.wait_terminal(api)
            record_path = api._preflight_record_path(self.request_id)
            before = record_path.read_bytes()
            with (patch.object(api, '_expire_preflight_records', side_effect=AssertionError('legacy expiry')),
                    patch.object(api, 'start_directory_job', side_effect=AssertionError('legacy restart'))):
                response = self.upload(app, content)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual((self.original(app)['status'], self.original(app)['code']),
                ('unknown', 'legacy_result_unavailable'))
            self.assertEqual(record_path.read_bytes(), before)

    def test_parallel_same_upload_starts_one_checker_and_conflicting_content_is_rejected(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            content = self.archive()
            with patch.object(api, '_inspect_preflight_archive', wraps=api._inspect_preflight_archive) as checker:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    responses = list(pool.map(lambda _: self.upload(app, content), range(4)))
                self.wait_terminal(api)
            self.assertEqual(sorted(response.status_code for response in responses), [200, 200, 200, 202])
            self.assertEqual(checker.call_count, 1)
            conflict = self.upload(app, content + b'changed')
            self.assertEqual(conflict.status_code, 409, conflict.json)
            self.assertEqual(self.original(app)['status'], 'accepted')

    def test_fresh_process_replays_after_history_pruning_without_writes_or_checker(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            content = self.archive()
            self.assertEqual(self.upload(app, content).status_code, 202)
            self.wait_terminal(api)
            original = self.original(app)
            api._preflight_record_path(self.request_id).unlink()
            api._preflight_archive_path(self.request_id).unlink()
            path = root / '.backup_action_requests' / (self.request_id + '.json')
            before = path.read_bytes()
            script = (
                "import io,json,sys\nfrom unittest.mock import patch\n"
                "from fls_manager.app import create_app\n"
                "from fls_manager.routes.backup import native_api as api\n"
                "from fls_manager import backup_actions as actions\n"
                "app=create_app()\nheaders={'X-Token':'bulk-workflow-token',"
                "'X-FLS-Installation':app.config['NATIVE_INSTALLATION']['installation_id']}\n"
                "with patch.object(api,'_read_preflight_record',side_effect=AssertionError('current')),"
                "patch.object(actions,'_locked',side_effect=AssertionError('GET took writer lock')):\n"
                " response=app.test_client().get('/api/backup/native/preflight-action-requests/'+'a'*32,headers=headers)\n"
                " assert response.status_code==200,response.json\n"
                " original=response.json['receipt']\n"
                "with patch.object(api,'_expire_preflight_records',side_effect=AssertionError('expiry')),"
                "patch.object(api,'start_directory_job',side_effect=AssertionError('checker')):\n"
                " response=app.test_client().post('/api/backup/native/preflights',headers=headers,data={"
                "'preflight_id':'a'*32,'record_result':'true','file':(io.BytesIO(bytes.fromhex(sys.argv[1])),'fixture.tar.gz')})\n"
                " assert response.status_code==200,response.json\n"
                " assert response.json['receipt']==original\n"
                "print(json.dumps(original))\n")
            worker = subprocess.run([sys.executable, '-c', script, content.hex()], capture_output=True, text=True, timeout=20)
            self.assertEqual(worker.returncode, 0, worker.stderr)
            self.assertEqual(json.loads(worker.stdout), original)
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(api._preflight_archive_path(self.request_id).exists())

    def test_process_exit_after_start_keeps_unknown_and_never_resubmits(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            content = self.archive()
            script = (
                "import io,os,sys\nfrom unittest.mock import patch\n"
                "from fls_manager.app import create_app\n"
                "from fls_manager import backup_actions as actions\n"
                "app=create_app()\n"
                "with patch.object(actions,'finish',side_effect=lambda *args:os._exit(19)):\n"
                " app.test_client().post('/api/backup/native/preflights',headers={'X-Token':'bulk-workflow-token',"
                "'X-FLS-Installation':app.config['NATIVE_INSTALLATION']['installation_id']},data={"
                "'preflight_id':'a'*32,'record_result':'true','file':(io.BytesIO(bytes.fromhex(sys.argv[1])),'fixture.tar.gz')})\n")
            worker = subprocess.run([sys.executable, '-c', script, content.hex()], capture_output=True, text=True, timeout=20)
            self.assertEqual(worker.returncode, 19, worker.stderr)
            self.assertEqual(api._preflight_archive_path(self.request_id).read_bytes(), content)
            original = self.original(app)
            self.assertEqual((original['state'], original['status'], original['code']), ('unknown', 'unknown', 'interrupted'))
            path = root / '.backup_action_requests' / (self.request_id + '.json')
            before = path.read_bytes()
            with (patch.object(api, '_read_preflight_record', side_effect=AssertionError('inferred current')),
                    patch.object(api, 'start_directory_job', side_effect=AssertionError('resubmitted after exit'))):
                self.assertEqual(self.upload(app, content).json['receipt'], original)
            self.assertEqual(path.read_bytes(), before)

    def test_expired_current_record_never_rewrites_or_reexecutes_original_upload(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            content = self.archive()
            self.assertEqual(self.upload(app, content).status_code, 202)
            self.wait_terminal(api)
            original = self.original(app)
            path = root / '.backup_action_requests' / (self.request_id + '.json')
            before = path.read_bytes()
            with patch.object(api.time, 'time', return_value=2_000_000_000):
                self.assertEqual(self.upload(app, content, preflight_id='c' * 32).status_code, 202)
                self.wait_terminal(api)
            current = app.test_client().get(self.prefix + '/preflights/' + self.request_id, headers=self.headers(app))
            self.assertEqual(current.json['preflight']['status'], 'expired')
            self.assertFalse(api._preflight_archive_path(self.request_id).exists())
            with patch.object(api, '_expire_preflight_records', side_effect=AssertionError('replayed expiry')):
                self.assertEqual(self.upload(app, content).json['receipt'], original)
            self.assertEqual(path.read_bytes(), before)

    def test_restore_excludes_upload_and_worker_keeps_lease_until_check_finishes(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.backup import native_api as api
            from tests.test_backup_activity_lease import BackupActivityLeaseTests
            with BackupActivityLeaseTests().holder('native'):
                response = self.upload(app, self.archive())
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(response.json['code'], 'panel_storage_busy')
                self.assertEqual(self.cancel(app).status_code, 503)
                self.assertEqual(app.test_client().get(self.prefix + '/preflight-action-requests/' + self.request_id,
                    headers=self.headers(app)).status_code, 503)
                self.assertFalse((root / '.backup_action_requests').exists())
                self.assertFalse(api.PREFLIGHT_ARCHIVE_DIR.exists())
            entered, release = threading.Event(), threading.Event()
            real_inspect = api._inspect_preflight_archive

            def inspect(*args):
                entered.set()
                self.assertTrue(release.wait(5))
                return real_inspect(*args)

            try:
                with patch.object(api, '_inspect_preflight_archive', side_effect=inspect):
                    self.assertEqual(self.upload(app, self.archive()).status_code, 202)
                    self.assertTrue(entered.wait(5))
                    self.assertIsNone(api._try_process_lease(api.RESTORE_PROCESS_LOCK_PATH))
                    self.assertEqual(self.original(app)['status'], 'accepted')
            finally:
                release.set()
                self.wait_terminal(api)
            lease = api._try_process_lease(api.RESTORE_PROCESS_LOCK_PATH)
            self.assertIsNotNone(lease)
            api._release_process_lease(lease)
