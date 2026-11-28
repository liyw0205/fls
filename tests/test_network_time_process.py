import sys
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from tests.test_notify_action_recovery import isolated_app


class NetworkTimeProcessTests(unittest.TestCase):
    def factory(self, code, *args):
        from fls_manager.directory_process import DirectoryProcess

        self.processes = []

        def create(command, **options):
            self.assertIn("fetch_network_utc_time", command[-1])
            process = DirectoryProcess([sys.executable, "-c", code, *args], **options)
            self.processes.append(process)
            return process
        return create

    def test_supervisor_accepts_only_a_bounded_aware_sample(self):
        with isolated_app():
            from fls_manager.network_time import fetch_network_utc_time_supervised

            for output in ("2026-11-29T02:00:00+02:00", "2026-11-29T00:00:00", "private-detail", "x" * 129):
                with self.subTest(output_length=len(output)):
                    with patch("fls_manager.directory_process.DirectoryProcess", side_effect=self.factory("print(" + repr(output) + ")")):
                        if output.endswith("+02:00"):
                            self.assertEqual(fetch_network_utc_time_supervised(), datetime(2026, 11, 29, tzinfo=timezone.utc))
                        else:
                            with self.assertRaisesRegex(RuntimeError, "^network time unavailable$"):
                                fetch_network_utc_time_supervised()
                    self.assertIsNotNone(self.processes[0]._process.poll())

    def test_deadline_stops_a_real_blocked_command_and_releases_restore_guard(self):
        with isolated_app() as (_app, root):
            from fls_manager.network_time import fetch_network_utc_time_supervised
            from fls_manager.backup_lease import release_process_lease, try_process_lease

            marker = root / "sample-started"
            code = "import pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text('waiting'); time.sleep(60)"
            started = time.monotonic()
            with patch("fls_manager.directory_process.DirectoryProcess", side_effect=self.factory(code, str(marker))):
                with self.assertRaisesRegex(RuntimeError, "^network time unavailable$"):
                    fetch_network_utc_time_supervised(timeout=3)
            self.assertTrue(marker.exists(), "the harmless sample process must actually enter its blocking phase")
            self.assertLess(time.monotonic() - started, 12)
            self.assertIsNotNone(self.processes[0]._process.poll())
            lease = try_process_lease(root / ".backup_native_restore.lock")
            self.assertIsNotNone(lease)
            release_process_lease(lease)
