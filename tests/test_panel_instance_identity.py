import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_auth_backup import isolated_fls_env, load_app


class PanelInstanceIdentityTests(unittest.TestCase):
    def test_v1_marker_upgrades_once_and_keeps_installation_identity(self):
        with isolated_fls_env() as root:
            from fls_manager import instance_identity, instance_lock
            descriptor = instance_lock.acquire_instance_lock()
            try:
                initial = instance_identity.register_instance(descriptor)
            finally:
                instance_lock.release_instance_lock(descriptor)
            marker = root / ".fls-instance.json"
            row = json.loads(marker.read_bytes())
            row["version"] = 1
            del row["boot_id"], row["started_at"]
            marker.write_text(json.dumps(row), encoding="ascii")
            descriptor = instance_lock.acquire_instance_lock()
            try:
                upgraded = instance_identity.register_instance(descriptor)
                self.assertEqual(upgraded["instance_id"], initial["instance_id"])
                self.assertNotEqual(upgraded["boot_id"], initial["boot_id"])
                stored = marker.read_bytes()
                persisted = json.loads(stored)
                self.assertEqual(persisted["version"], 2)
                self.assertEqual(persisted["boot_id"], upgraded["boot_id"])
                self.assertEqual(persisted["started_at"], upgraded["started_at"])
                self.assertEqual(instance_identity.register_instance(descriptor), upgraded)
                self.assertEqual(marker.read_bytes(), stored)
            finally:
                instance_lock.release_instance_lock(descriptor)

    def test_v2_corrupt_boot_or_timestamp_is_not_repaired_by_get_or_registration(self):
        for key, value in (("boot_id", "invalid"), ("boot_id", None), ("started_at", "invalid"),
                           ("started_at", "2026-11-29T01:00:00"), ("started_at", "x" * 65)):
            with self.subTest(key=key, value=value), isolated_fls_env() as root:
                from fls_manager import instance_identity, instance_lock
                descriptor = instance_lock.acquire_instance_lock()
                try:
                    instance_identity.register_instance(descriptor)
                    marker = root / ".fls-instance.json"
                    row = json.loads(marker.read_bytes())
                    row[key] = value
                    marker.write_text(json.dumps(row), encoding="ascii")
                    saved = marker.read_bytes()
                    self.assertEqual(instance_identity.current_instance()["status"], "unavailable")
                    self.assertEqual(marker.read_bytes(), saved)
                finally:
                    instance_lock.release_instance_lock(descriptor)
                descriptor = instance_lock.acquire_instance_lock()
                try:
                    with self.assertRaises(ValueError):
                        instance_identity.register_instance(descriptor)
                    self.assertEqual(marker.read_bytes(), saved)
                finally:
                    instance_lock.release_instance_lock(descriptor)

    def test_actual_entrypoint_registers_before_serving_and_releases_after_failure(self):
        with isolated_fls_env(token="unit-token"):
            import runpy
            from types import SimpleNamespace
            from fls_manager import app, instance_identity
            entry = runpy.run_path(str(Path(__file__).resolve().parents[1] / "fls-manager.py"))
            main = entry["main"]
            main.__globals__["_bootstrap_deps"] = lambda: None
            seen = []

            def serve(**kwargs):
                seen.append(instance_identity.current_instance())
                raise RuntimeError("fixture server stopped")

            with patch.object(app, "create_app", return_value=SimpleNamespace(config={}, run=serve)), \
                    patch.object(app, "initialize_startup_runtime"):
                with self.assertRaisesRegex(RuntimeError, "fixture server stopped"):
                    main()
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0]["status"], "managed")
            self.assertEqual(instance_identity.current_instance()["status"], "unmanaged")

    def test_wsgi_and_recreated_workers_cannot_claim_managed_startup(self):
        with isolated_fls_env(token="unit-token") as root:
            app = load_app()
            client = app.test_client()
            self.assertEqual(client.get("/api/about/native/info").status_code, 401)
            client.post("/api/auth/session", json={"token": "unit-token"})
            before = set(root.iterdir())
            first = client.get("/api/about/native/info")
            self.assertEqual(first.get_json()["instance"], {
                "status": "unmanaged", "instance_id": None, "boot_id": None, "started_at": None,
            })
            self.assertIn("no-store", first.headers["Cache-Control"])
            self.assertFalse((root / ".fls-instance.json").exists())
            self.assertEqual(before, set(root.iterdir()))
            self.assertFalse(first.get_json()["capabilities"]["panel_control"])

    def test_real_startups_share_installation_but_not_boot_and_get_does_not_write(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = (
                "import json\n"
                "from fls_manager.instance_lock import acquire_instance_lock, release_instance_lock\n"
                "from fls_manager.instance_identity import register_instance, current_instance\n"
                "fd = acquire_instance_lock()\n"
                "assert fd is not None\n"
                "try:\n"
                " register_instance(fd)\n"
                " if hasattr(__import__('os'), 'fork'):\n"
                "  import os\n"
                "  child = os.fork()\n"
                "  if child == 0: os._exit(0 if current_instance()['status'] == 'unmanaged' else 3)\n"
                "  assert os.waitpid(child, 0)[1] == 0\n"
                " from fls_manager.app import create_app\n"
                " apps = [create_app(), create_app()]\n"
                " results = []\n"
                " for app in apps:\n"
                "  client = app.test_client()\n"
                "  client.post('/api/auth/session', json={'token': 'unit-token'})\n"
                "  results.append(client.get('/api/about/native/info').get_json())\n"
                " assert results[0]['instance'] == results[1]['instance']\n"
                " assert results[0]['runtime']['worker_id'] != results[1]['runtime']['worker_id']\n"
                " print(json.dumps(results[0]['instance']), flush=True)\n"
                "finally:\n"
                " release_instance_lock(fd)\n"
                "print(json.dumps(current_instance()), flush=True)\n"
            )
            results = []
            for _ in range(2):
                run = subprocess.run(
                    [sys.executable, "-c", script],
                    env=dict(os.environ, FLS_BASE_DIR=str(root), FLS_TOKEN="unit-token",
                             FLS_SECRET_KEY="test-only", PYTHONDONTWRITEBYTECODE="1"),
                    capture_output=True, text=True, timeout=40,
                )
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                lines = [json.loads(line) for line in run.stdout.splitlines() if line.startswith('{')]
                self.assertEqual(len(lines), 2, run.stdout)
                self.assertEqual(lines[0]["status"], "managed")
                self.assertEqual(lines[1]["status"], "unmanaged")
                self.assertRegex(lines[0]["instance_id"], r"^[a-f0-9]{32}$")
                self.assertRegex(lines[0]["boot_id"], r"^[a-f0-9]{32}$")
                results.append(lines[0])
            self.assertEqual(results[0]["instance_id"], results[1]["instance_id"])
            self.assertNotEqual(results[0]["boot_id"], results[1]["boot_id"])

    def test_marker_damage_lock_release_and_get_have_no_repair_side_effects(self):
        with isolated_fls_env(token="unit-token") as root:
            from fls_manager import instance_identity, instance_lock
            fd = instance_lock.acquire_instance_lock()
            try:
                initial = instance_identity.register_instance(fd)
                marker = root / ".fls-instance.json"
                original = marker.read_bytes()
                before = marker.stat()
                self.assertEqual(instance_identity.register_instance(fd), initial)
                client = load_app().test_client()
                client.post("/api/auth/session", json={"token": "unit-token"})
                with patch.object(instance_identity, "_write_marker", side_effect=AssertionError("GET repaired marker")):
                    for _ in range(2):
                        data = client.get("/api/about/native/info").get_json()
                        self.assertEqual(data["instance"], initial)
                        self.assertNotIn(str(root), json.dumps(data["instance"]))
                self.assertEqual(marker.read_bytes(), original)
                self.assertEqual(marker.stat().st_mtime_ns, before.st_mtime_ns)
                marker.write_bytes(b"broken")
                self.assertEqual(instance_identity.current_instance()["status"], "unavailable")
                self.assertEqual(marker.read_bytes(), b"broken")
                marker.write_bytes(original)
                self.assertEqual(instance_identity.current_instance(), initial)
            finally:
                instance_lock.release_instance_lock(fd)
            self.assertEqual(instance_identity.current_instance()["status"], "unmanaged")

    def test_registration_requires_a_real_lock_and_copied_marker_is_a_new_installation(self):
        with isolated_fls_env() as root:
            from fls_manager import instance_identity, instance_lock
            fake = os.open(root / "unrelated", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                with self.assertRaises((OSError, RuntimeError, ValueError)):
                    instance_identity.register_instance(fake)
            finally:
                os.close(fake)
            fd = instance_lock.acquire_instance_lock()
            try:
                initial = instance_identity.register_instance(fd)
                marker = root / ".fls-instance.json"
                copied = marker.read_bytes()
            finally:
                instance_lock.release_instance_lock(fd)
            (root / "data" / "foreign").write_text("restored data", encoding="ascii")
            fd = instance_lock.acquire_instance_lock()
            try:
                self.assertEqual(instance_identity.register_instance(fd)["instance_id"], initial["instance_id"])
            finally:
                instance_lock.release_instance_lock(fd)
            marker.unlink()
            copied_row = json.loads(copied)
            copied_row["base"]["inode"] += 1
            marker.write_text(json.dumps(copied_row), encoding="ascii")
            fd = instance_lock.acquire_instance_lock()
            try:
                self.assertNotEqual(instance_identity.register_instance(fd)["instance_id"], initial["instance_id"])
            finally:
                instance_lock.release_instance_lock(fd)

    def test_unlocked_descriptor_cannot_register_a_startup(self):
        with isolated_fls_env() as root:
            from fls_manager import instance_identity
            fd = os.open(root / ".fls-manager.lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                with self.assertRaisesRegex(ValueError, "not held"):
                    instance_identity.register_instance(fd)
                self.assertFalse((root / ".fls-instance.json").exists())
            finally:
                os.close(fd)

    def test_another_descriptor_cannot_borrow_the_real_owners_identity(self):
        with isolated_fls_env() as root:
            from fls_manager import instance_identity, instance_lock
            owner = instance_lock.acquire_instance_lock()
            other = os.open(root / ".fls-manager.lock", os.O_RDWR)
            try:
                with self.assertRaisesRegex(ValueError, "not held by this process"):
                    instance_identity.register_instance(other)
                self.assertFalse((root / ".fls-instance.json").exists())
                self.assertEqual(instance_identity.register_instance(owner)["status"], "managed")
            finally:
                os.close(other)
                instance_lock.release_instance_lock(owner)

    def test_corrupt_oversized_duplicate_and_hardlinked_markers_fail_closed(self):
        for mode in ("corrupt", "oversized", "duplicate", "hardlink", "write_failure"):
            with self.subTest(mode=mode), isolated_fls_env() as root:
                from fls_manager import instance_identity, instance_lock
                fd = instance_lock.acquire_instance_lock()
                try:
                    marker = root / ".fls-instance.json"
                    if mode == "corrupt":
                        marker.write_bytes(b"{}")
                    elif mode == "oversized":
                        marker.write_bytes(b" " * 4097)
                    elif mode == "duplicate":
                        marker.write_bytes(b'{"version":1,"version":1}')
                    elif mode == "hardlink":
                        if not hasattr(os, "link"):
                            self.skipTest("this Python platform has no hardlink API")
                        (root / "hardlink-target").write_bytes(b"do not touch")
                        os.link(root / "hardlink-target", marker)
                    before = marker.read_bytes() if marker.exists() else None
                    with patch.object(instance_identity, "_write_marker", side_effect=OSError("fixture disk full")):
                        with self.assertRaises((OSError, RuntimeError, ValueError)):
                            instance_identity.register_instance(fd)
                    self.assertEqual(instance_identity.current_instance()["status"], "unavailable")
                    self.assertEqual(marker.read_bytes() if marker.exists() else None, before)
                finally:
                    instance_lock.release_instance_lock(fd)

    def test_real_data_commit_and_rollback_preserve_instance_and_boot(self):
        for rollback in (False, True):
            with self.subTest(rollback=rollback), isolated_fls_env() as root:
                from fls_manager import backup_commit, instance_identity, instance_lock
                fd = instance_lock.acquire_instance_lock()
                try:
                    initial = instance_identity.register_instance(fd)
                    workspace = Path(tempfile.mkdtemp(prefix=".data-restore-", dir=root))
                    staged = workspace / "replacement"
                    staged.mkdir()
                    (staged / "foreign").write_bytes(b"restored data")
                    entry = {"target": root / "data", "workspace": workspace, "staged": staged}
                    write = backup_commit._write

                    def publish(base, row):
                        if rollback and row["state"] == "committed":
                            raise OSError("injected publication failure")
                        return write(base, row)

                    with patch.object(backup_commit, "_write", side_effect=publish):
                        if rollback:
                            with self.assertRaises(backup_commit.DirectoryCommitError):
                                backup_commit.commit(root, "a" * 32, [entry], [])
                        else:
                            backup_commit.commit(root, "a" * 32, [entry], [])
                    self.assertEqual(instance_identity.current_instance(), initial)
                    backup_commit.finish(root, "a" * 32)
                    self.assertEqual(instance_identity.current_instance(), initial)
                finally:
                    instance_lock.release_instance_lock(fd)

    @unittest.skipUnless(os.name == "posix", "symlink validation needs POSIX")
    def test_symlink_is_rejected_without_touching_its_target(self):
        with isolated_fls_env() as root:
            from fls_manager import instance_identity, instance_lock
            fd = instance_lock.acquire_instance_lock()
            try:
                instance_identity.register_instance(fd)
            finally:
                instance_lock.release_instance_lock(fd)
            marker = root / ".fls-instance.json"
            target = root / "untouched"
            target.write_bytes(marker.read_bytes())
            marker.unlink()
            marker.symlink_to(target)
            before = target.read_bytes()
            fd = instance_lock.acquire_instance_lock()
            try:
                with self.assertRaises((OSError, RuntimeError, ValueError)):
                    instance_identity.register_instance(fd)
                self.assertEqual(instance_identity.current_instance()["status"], "unavailable")
                self.assertEqual(target.read_bytes(), before)
            finally:
                instance_lock.release_instance_lock(fd)
