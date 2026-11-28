import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app, sample_task


class NativeInstallationIdentityTests(unittest.TestCase):
    def test_identity_is_stable_across_wsgi_workers_and_get_is_readonly(self):
        with isolated_app() as (app, root):
            from fls_manager import app as app_module, installation_identity

            client = app.test_client()
            self.assertEqual(client.get('/api/about/native/installation').status_code, 401)
            headers = {'X-Token': TOKEN}
            marker = root / '.fls-installation.json'
            before = (marker.read_bytes(), marker.stat().st_mtime_ns)
            with patch.object(installation_identity, 'initialize_installation', side_effect=AssertionError('GET initialized identity')):
                first = client.get('/api/about/native/installation', headers=headers)
                second = client.get('/api/about/native/installation', headers=headers)
            self.assertEqual(first.status_code, 200, first.json)
            self.assertEqual(first.json, second.json)
            self.assertEqual(first.headers['Cache-Control'], 'no-store')
            identity = first.json['installation']
            self.assertEqual(identity['status'], 'ready')
            self.assertRegex(identity['installation_id'], r'^[a-f0-9]{32}$')
            self.assertEqual((marker.read_bytes(), marker.stat().st_mtime_ns), before)
            another = app_module.create_app()
            self.assertNotEqual(app.config['NATIVE_MAINTENANCE_RUNTIME']['worker_id'], another.config['NATIVE_MAINTENANCE_RUNTIME']['worker_id'])
            self.assertEqual(another.test_client().get('/api/about/native/installation', headers=headers).json, first.json)
            info = client.get('/api/about/native/info', headers=headers).json
            self.assertEqual(info['installation'], identity)
            self.assertEqual(info['instance']['status'], 'unmanaged')
            for private in (str(root), 'device', 'inode', 'base'):
                self.assertNotIn(private, first.get_data(as_text=True))

    def test_missing_or_corrupt_marker_never_repaired_by_get_or_guard(self):
        with isolated_app() as (app, root):
            from fls_manager import installation_identity, models

            models.save_tasks([sample_task('a')])
            client = app.test_client()
            identity = client.get('/api/about/native/installation', headers={'X-Token': TOKEN}).json['installation']['installation_id']
            marker = root / '.fls-installation.json'
            original = marker.read_bytes()
            for raw in (None, b'{}', b'{"version":1,"version":1}', b'x' * 4097):
                with self.subTest(raw=None if raw is None else len(raw)):
                    if raw is None:
                        marker.unlink()
                    else:
                        marker.write_bytes(raw)
                    with patch.object(installation_identity, 'initialize_installation', side_effect=AssertionError('GET repaired identity')):
                        result = client.get('/api/about/native/installation', headers={'X-Token': TOKEN})
                        blocked = client.post('/api/task/action/pin/a', json={'request_id': 'a' * 32, 'pinned': True},
                                              headers={'X-Token': TOKEN, 'X-FLS-Installation': identity})
                    self.assertEqual(result.status_code, 503)
                    self.assertEqual(result.json['installation'], {'status': 'unavailable', 'installation_id': None})
                    self.assertEqual(blocked.status_code, 503)
                    self.assertFalse(models.get_task('a').get('pinned'))
                    self.assertEqual(marker.read_bytes() if marker.exists() else None, raw)
                    marker.write_bytes(original)

    def test_installation_header_guards_reads_and_writes_without_affecting_legacy_clients(self):
        with isolated_app() as (app, _):
            from fls_manager import models
            from fls_manager.routes import api

            models.save_tasks([sample_task('a')])
            client = app.test_client()
            headers = {'X-Token': TOKEN}
            identity = client.get('/api/about/native/installation', headers=headers).json['installation']['installation_id']
            with patch.object(api, 'run_task_now', side_effect=AssertionError('wrong installation dispatched')):
                for value, status in [('b' * 32, 409), ('../invalid', 400), ('', 400)]:
                    with self.subTest(value=value):
                        guarded = dict(headers, **{'X-FLS-Installation': value})
                        self.assertEqual(client.get('/api/tasks', headers=guarded).status_code, status)
                        response = client.post('/api/task/action/run/a', json={'request_id': 'c' * 32}, headers=guarded)
                        self.assertEqual(response.status_code, status)
                        self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(client.get('/api/tasks', headers=headers).status_code, 200)
            self.assertEqual(client.get('/api/tasks', headers=dict(headers, **{'X-FLS-Installation': identity})).status_code, 200)
            self.assertEqual(client.get('/api/tasks', headers={'X-FLS-Installation': 'b' * 32}).status_code, 401)

    def test_copied_root_gets_a_new_identity_and_failed_startup_does_not_invent_one(self):
        with isolated_app() as (app, root):
            from fls_manager import installation_identity

            original = app.config['NATIVE_INSTALLATION']
            with tempfile.TemporaryDirectory() as copied:
                target = Path(copied)
                (target / '.fls-installation.json').write_bytes((root / '.fls-installation.json').read_bytes())
                copied_identity = installation_identity.initialize_installation(target)
                self.assertNotEqual(copied_identity['installation_id'], original['installation_id'])
                self.assertEqual(installation_identity.initialize_installation(target), copied_identity)
            (root / '.fls-installation.json').write_bytes(b'invalid-preserve')
            self.assertIsNone(installation_identity.initialize_installation(root))
            self.assertEqual((root / '.fls-installation.json').read_bytes(), b'invalid-preserve')

    def test_real_independent_process_keeps_installation_identity(self):
        with isolated_app() as (app, root):
            expected = app.config['NATIVE_INSTALLATION']['installation_id']
            script = ('from fls_manager.installation_identity import initialize_installation\n'
                      'import json\nprint(json.dumps(initialize_installation()))\n')
            result = subprocess.run([sys.executable, '-c', script], env=dict(os.environ, FLS_BASE_DIR=str(root)),
                                    capture_output=True, text=True, timeout=30, check=True)
            self.assertEqual(json.loads(result.stdout.strip())['installation_id'], expected)

    def test_concurrent_first_startups_publish_one_identity(self):
        with isolated_app() as (_, root):
            (root / '.fls-installation.json').unlink()
            script = ('from fls_manager.installation_identity import initialize_installation\n'
                      'import json\nprint(json.dumps(initialize_installation()))\n')
            workers = []
            try:
                for _ in range(4):
                    workers.append(subprocess.Popen([sys.executable, '-c', script],
                        env=dict(os.environ, FLS_BASE_DIR=str(root)), stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, text=True))
                identities = []
                for worker in workers:
                    output, error = worker.communicate(timeout=30)
                    self.assertEqual(worker.returncode, 0, error)
                    identities.append(json.loads(output.strip())['installation_id'])
                self.assertEqual(len(set(identities)), 1)
                self.assertEqual(json.loads((root / '.fls-installation.json').read_bytes())['installation_id'], identities[0])
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                    worker.communicate(timeout=10)

    @unittest.skipUnless(hasattr(os, 'link'), 'hardlinks unavailable in this Python build')
    def test_linked_markers_and_startup_lock_are_rejected_without_changing_targets(self):
        with isolated_app() as (app, root):
            from fls_manager import installation_identity

            marker = root / '.fls-installation.json'
            original = marker.read_bytes()
            other = root / 'untouched-identity.json'
            other.write_bytes(original)
            marker.unlink()
            os.link(other, marker)
            response = app.test_client().get('/api/about/native/installation', headers={'X-Token': TOKEN})
            self.assertEqual(response.status_code, 503)
            self.assertIsNone(installation_identity.initialize_installation(root))
            self.assertEqual(other.read_bytes(), original)
            marker.unlink()
            marker.write_bytes(original)
            lock = root / '.fls-installation.lock'
            lock.unlink()
            os.link(other, lock)
            self.assertIsNone(installation_identity.initialize_installation(root))
            self.assertEqual(other.read_bytes(), original)

    @unittest.skipIf(os.name == 'nt', 'POSIX symlink fixture')
    def test_symlink_marker_is_unavailable_and_not_repaired(self):
        with isolated_app() as (app, root):
            from fls_manager import installation_identity

            marker = root / '.fls-installation.json'
            other = root / 'untouched.json'
            other.write_bytes(marker.read_bytes())
            before = other.read_bytes()
            marker.unlink()
            marker.symlink_to(other)
            self.assertEqual(app.test_client().get('/api/about/native/installation', headers={'X-Token': TOKEN}).status_code, 503)
            self.assertIsNone(installation_identity.initialize_installation(root))
            self.assertTrue(marker.is_symlink())
            self.assertEqual(other.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
