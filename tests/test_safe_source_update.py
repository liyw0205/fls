import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_ui_route_components import isolated_app
from tests.test_backup_dependency_process import process_exited


class SafeSourceUpdateTests(unittest.TestCase):
    def git(self, root, *args):
        return subprocess.check_output(
            ["git", "-C", str(root), *args], stderr=subprocess.DEVNULL, text=True,
        ).strip()

    def repository(self, root):
        self.git(root, "init", "-q", "--initial-branch=fixture")
        self.git(root, "config", "user.email", "fixture@example.invalid")
        self.git(root, "config", "user.name", "Fixture")
        (root / "source.txt").write_text("before", encoding="utf-8")
        (root / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        self.git(root, "add", "source.txt", ".gitignore")
        self.git(root, "commit", "-q", "-m", "Before")
        before = self.git(root, "rev-parse", "HEAD")
        (root / "source.txt").write_text("after", encoding="utf-8")
        self.git(root, "commit", "-qam", "After")
        after = self.git(root, "rev-parse", "HEAD")
        self.git(root, "checkout", "-q", "--detach", before)
        # A local remote exercises fetch without any network or user repository.
        self.git(root, "remote", "add", "origin", str(root))
        return before, after

    def test_switch_preserves_user_files_receipts_and_disables_checkout_hooks(self):
        with isolated_app() as (_, root):
            from fls_manager import source_update as source

            before, after = self.repository(root)
            preserved = {
                ".native-receipt": b"unknown operation evidence",
                "user.txt": b"user work",
                "ignored.txt": b"ignored user work",
                "data/user-state": b"saved panel state",
            }
            for name, content in preserved.items():
                (root / name).write_bytes(content)
            hooks = root / "custom-hooks"
            hooks.mkdir()
            marker = root / "hook-ran"
            hook = hooks / "post-checkout"
            hook.write_text(f'#!/bin/sh\ntouch "{marker}"\n', encoding="utf-8")
            hook.chmod(0o700)
            self.git(root, "config", "core.hooksPath", str(hooks))
            config_before = (root / ".git/config").read_bytes()
            stages = []
            result = source.update_source(after[:12], expected_head=before, progress=stages.append)
            self.assertEqual(result, {"before": before, "after": after, "runtime_applied": False})
            self.assertEqual(self.git(root, "rev-parse", "HEAD"), after)
            self.assertEqual((root / "source.txt").read_text(encoding="utf-8"), "after")
            self.assertFalse(marker.exists())
            self.assertEqual((root / ".git/config").read_bytes(), config_before)
            for name, content in preserved.items():
                self.assertEqual((root / name).read_bytes(), content)
            self.assertEqual(stages, ["checking", "fetching", "checking", "switching", "verified"])

    def test_dirty_staged_and_hidden_tracked_changes_are_rejected_before_fetch(self):
        for mode in ("worktree", "staged", "assume-unchanged", "skip-worktree"):
            with self.subTest(mode=mode), isolated_app() as (_, root):
                from fls_manager import source_update as source

                before, after = self.repository(root)
                if mode in ("assume-unchanged", "skip-worktree"):
                    self.git(root, "update-index", "--" + mode, "source.txt")
                (root / "source.txt").write_text("local changes", encoding="utf-8")
                if mode == "staged":
                    self.git(root, "add", "source.txt")
                index = (root / ".git/index").read_bytes()
                stages = []
                with self.assertRaises(source.SourceUpdateError) as caught:
                    source.update_source(after, expected_head=before, progress=stages.append)
                self.assertIn(caught.exception.code, ("source_dirty", "source_index_flags"))
                self.assertNotIn("fetching", stages)
                self.assertEqual((root / "source.txt").read_text(encoding="utf-8"), "local changes")
                self.assertEqual((root / ".git/index").read_bytes(), index)
                self.assertEqual(self.git(root, "rev-parse", "HEAD"), before)

    def test_untracked_and_ignored_collisions_never_overwrite_local_content(self):
        for name in ("evidence.json", "ignored.txt"):
            with self.subTest(name=name), isolated_app() as (_, root):
                from fls_manager import source_update as source

                before, after = self.repository(root)
                self.git(root, "checkout", "-q", "--detach", after)
                (root / name).write_text("target version", encoding="utf-8")
                self.git(root, "add", "-f", name)
                self.git(root, "commit", "-q", "-m", "Conflicting target")
                target = self.git(root, "rev-parse", "HEAD")
                self.git(root, "checkout", "-q", "--detach", before)
                (root / name).write_text("preserve this evidence", encoding="utf-8")
                with self.assertRaises(source.SourceUpdateError) as caught:
                    source.update_source(target, expected_head=before)
                self.assertEqual(caught.exception.code, "source_checkout_failed")
                self.assertEqual(self.git(root, "rev-parse", "HEAD"), before)
                self.assertEqual((root / name).read_text(encoding="utf-8"), "preserve this evidence")

    def test_expected_head_and_target_validation_prevent_unintended_switches(self):
        with isolated_app() as (_, root):
            from fls_manager import source_update as source

            before, after = self.repository(root)
            for target, expected, code in (
                ("--help", before, "invalid_source_target"),
                (after, after, "source_changed"),
                ("f" * 40, before, "source_target_missing"),
            ):
                with self.subTest(code=code), self.assertRaises(source.SourceUpdateError) as caught:
                    source.update_source(target, expected_head=expected)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.git(root, "rev-parse", "HEAD"), before)

    def test_refresh_preserves_dirty_files_and_only_updates_local_remote_refs(self):
        with isolated_app() as (_, root):
            from fls_manager import source_update as source

            before, after = self.repository(root)
            (root / "source.txt").write_text("local work", encoding="utf-8")
            index = (root / ".git/index").read_bytes()
            source.refresh_source()
            self.assertEqual(self.git(root, "rev-parse", "HEAD"), before)
            self.assertEqual(self.git(root, "rev-parse", "refs/remotes/origin/fixture"), after)
            self.assertEqual((root / "source.txt").read_text(encoding="utf-8"), "local work")
            self.assertEqual((root / ".git/index").read_bytes(), index)

    def test_environment_overrides_cannot_redirect_operations(self):
        with isolated_app() as (_, root):
            from fls_manager import source_update as source

            before, after = self.repository(root)
            with patch.dict(os.environ, {"GIT_DIR": str(root / "wrong"), "GIT_WORK_TREE": str(root / "other")}):
                source.update_source(after, expected_head=before)
            self.assertEqual(self.git(root, "rev-parse", "HEAD"), after)

    def test_target_can_remove_supervisor_source_without_losing_post_checkout_verification(self):
        with isolated_app() as (_, root):
            from fls_manager import directory_process, source_update as source

            self.repository(root)
            package = root / "fls_manager"
            package.mkdir()
            modules = Path(directory_process.__file__).parent
            for name in ("directory_process.py", "backup_lease.py", "process_tree.py"):
                shutil.copyfile(modules / name, package / name)
            self.git(root, "add", "fls_manager")
            self.git(root, "commit", "-q", "-m", "Include supervisor")
            before = self.git(root, "rev-parse", "HEAD")
            self.git(root, "rm", "-q", "fls_manager/directory_process.py")
            self.git(root, "commit", "-q", "-m", "Older layout without supervisor")
            after = self.git(root, "rev-parse", "HEAD")
            self.git(root, "checkout", "-q", "--detach", before)
            with patch.object(directory_process, "__file__", str(package / "directory_process.py")):
                result = source.update_source(after, expected_head=before)
            self.assertEqual(result["after"], after)
            self.assertFalse((package / "directory_process.py").exists())

    def test_concurrent_operations_and_restore_are_rejected(self):
        with isolated_app() as (_, root):
            from fls_manager import source_update as source
            from fls_manager.backup_lease import release_process_lease, try_process_lease

            self.repository(root)
            with source.SourceOperation(root):
                with self.assertRaises(source.SourceUpdateError) as caught:
                    with source.SourceOperation(root):
                        self.fail("concurrent source operation was admitted")
                self.assertEqual(caught.exception.code, "source_busy")
                lease = try_process_lease(root / ".backup_native_restore.lock")
                self.assertIsNone(lease)
                release_process_lease(lease)
            lease = try_process_lease(root / ".backup_native_restore.lock")
            try:
                self.assertIsNotNone(lease)
                with self.assertRaises(source.SourceUpdateError) as caught:
                    source.refresh_source()
                self.assertEqual(caught.exception.code, "source_restore_busy")
            finally:
                release_process_lease(lease)

    def test_external_changes_during_fetch_are_rechecked_before_checkout(self):
        for change in ("head", "worktree"):
            with self.subTest(change=change), isolated_app() as (_, root):
                from fls_manager import source_update as source

                before, after = self.repository(root)

                def changed_during_fetch(operation):
                    if change == "head":
                        self.git(root, "checkout", "-q", "--detach", after)
                    else:
                        (root / "source.txt").write_text("work created during fetch", encoding="utf-8")

                stages = []
                with patch.object(source.SourceOperation, "fetch", changed_during_fetch):
                    with self.assertRaises(source.SourceUpdateError) as caught:
                        source.update_source(after, expected_head=before, progress=stages.append)
                self.assertEqual(caught.exception.code, "source_changed" if change == "head" else "source_dirty")
                self.assertNotIn("switching", stages)
                if change == "worktree":
                    self.assertEqual((root / "source.txt").read_text(encoding="utf-8"), "work created during fetch")

    def test_output_and_deadline_failures_stop_command_and_release_admission(self):
        for mode in ("output", "timeout"):
            with self.subTest(mode=mode), isolated_app() as (_, root):
                from fls_manager import source_update as source

                self.repository(root)
                clock, stopped = [0], []

                class Process:
                    def __init__(self, command, **options):
                        if mode == "output":
                            options["stderr"].write(b"x" * (source.OUTPUT_LIMIT + 1))
                            options["stderr"].flush()

                    def start(self, timeout):
                        pass

                    def wait(self, timeout):
                        clock[0] = 20
                        raise subprocess.TimeoutExpired("fixture", timeout)

                    def stop(self):
                        stopped.append(True)

                with source.SourceOperation(root) as operation:
                    with patch.object(source, "DirectoryProcess", Process), patch.object(source.time, "monotonic", side_effect=lambda: clock[0]):
                        with self.assertRaises(source.SourceUpdateError) as caught:
                            operation.run_git(["rev-parse", "HEAD"])
                        self.assertEqual(caught.exception.code, "source_read_failed")
                        self.assertEqual(stopped, [True])
                with source.SourceOperation(root):
                    pass

    def test_remote_failure_is_bounded_safe_and_preserves_user_files(self):
        with isolated_app() as (_, root):
            from fls_manager import source_update as source

            before, after = self.repository(root)
            self.git(root, "remote", "set-url", "origin", "disabled://private-user:private-password@invalid.example/repo")
            with self.assertRaises(source.SourceUpdateError) as caught:
                source.update_source(after, expected_head=before)
            self.assertEqual(caught.exception.code, "source_fetch_failed")
            self.assertNotIn("private", str(caught.exception))
            self.assertNotIn(str(root), str(caught.exception))
            self.assertEqual(self.git(root, "rev-parse", "HEAD"), before)
            with source.SourceOperation(root):
                pass

    def test_old_late_start_cannot_borrow_a_new_operations_gate(self):
        with isolated_app() as (_, root), tempfile.TemporaryDirectory() as directory:
            from fls_manager import source_update as source
            from fls_manager.directory_process import DirectoryProcess

            self.repository(root)
            marker = root / "late-command-ran"
            with source.SourceOperation(root) as old:
                process = DirectoryProcess(
                    [sys.executable, "-c", f"from pathlib import Path;Path({str(marker)!r}).touch()"],
                    workspace=directory, cwd=root, env=os.environ.copy(),
                    lease_path=root / ".backup_native_restore.lock", job_lease_path=old.gate_path,
                    admission_lease_paths=[old.active_path],
                )
            try:
                with source.SourceOperation(root):
                    with self.assertRaises(RuntimeError):
                        process.start()
                    self.assertFalse(marker.exists())
            finally:
                process.stop()
                process.stderr.close()

    def test_independent_supervisor_keeps_global_admission_until_command_tree_exits(self):
        with isolated_app() as (_, root), tempfile.TemporaryDirectory() as directory:
            from fls_manager import source_update as source
            from fls_manager.directory_process import DirectoryProcess

            self.repository(root)
            with source.SourceOperation(root) as owner:
                process = DirectoryProcess(
                    [sys.executable, "-c", "import time;time.sleep(60)"],
                    workspace=directory, cwd=root, env=os.environ.copy(),
                    lease_path=root / ".backup_native_restore.lock", job_lease_path=owner.gate_path,
                    admission_lease_paths=[owner.active_path],
                )
                process.start()
            try:
                with self.assertRaises(source.SourceUpdateError) as caught:
                    with source.SourceOperation(root):
                        self.fail("owner exit released independent command guard")
                self.assertEqual(caught.exception.code, "source_busy")
            finally:
                process.stop()
                process.stderr.close()
            with source.SourceOperation(root):
                pass

    def test_owner_process_death_stops_command_before_releasing_source_admission(self):
        with isolated_app() as (_, root), tempfile.TemporaryFile() as errors:
            from fls_manager import source_update as source

            self.repository(root)
            marker = root / "command-owner.json"
            command = (
                "import json,os,pathlib,time; "
                f"pathlib.Path({str(marker)!r}).write_text(json.dumps([os.getpid()])); "
                "time.sleep(60)"
            )
            script = (
                "import os,pathlib,subprocess,sys,tempfile\n"
                "from fls_manager.source_update import SourceOperation\n"
                "from fls_manager.directory_process import DirectoryProcess\n"
                "root=pathlib.Path(sys.argv[1])\n"
                "with tempfile.TemporaryDirectory() as workspace, SourceOperation(root) as owner:\n"
                " process=DirectoryProcess([sys.executable,'-c',sys.argv[2]],workspace=workspace,"
                "cwd=root,env=os.environ.copy(),lease_path=root/'.backup_native_restore.lock',"
                "job_lease_path=owner.gate_path,admission_lease_paths=[owner.active_path],"
                "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
                " process.start()\n"
                " sys.stdin.buffer.read(1)\n"
                " process.stop()\n"
            )
            owner = subprocess.Popen(
                [sys.executable, "-u", "-c", script, str(root), command],
                cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=errors,
            )
            try:
                deadline = time.monotonic() + 10
                while not marker.exists() and owner.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists())
                with self.assertRaises(source.SourceUpdateError) as caught:
                    with source.SourceOperation(root):
                        self.fail("live owner did not hold admission")
                self.assertEqual(caught.exception.code, "source_busy")
                owner.kill()
                owner.wait(timeout=10)
                pids = json.loads(marker.read_text(encoding="utf-8"))
                deadline = time.monotonic() + 10
                while not all(process_exited(pid) for pid in pids) and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(all(process_exited(pid) for pid in pids))
                while True:
                    try:
                        with source.SourceOperation(root):
                            break
                    except source.SourceUpdateError as error:
                        if error.code != "source_busy" or time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)
            finally:
                if owner.poll() is None:
                    owner.kill()
                owner.wait(timeout=10)
                owner.stdin.close()

    def test_web_worker_switches_source_and_requests_explicit_restart(self):
        with isolated_app() as (_, root):
            from fls_manager.routes.about import helpers

            before, after = self.repository(root)
            info = {"id": "a" * 32, "log_file": str(root / "log/about-update.log")}
            helpers.ABOUT_JOBS[info["id"]] = info
            helpers.update_version_worker(info["id"], after)
            self.assertEqual(info["returncode"], 0)
            self.assertEqual(self.git(root, "rev-parse", "HEAD"), after)
            self.assertIn("重启", Path(info["log_file"]).read_text(encoding="utf-8"))

    def test_web_worker_preserves_dirty_user_source_and_recovery_receipt(self):
        with isolated_app() as (_, root):
            from fls_manager.routes.about import helpers

            before, after = self.repository(root)
            (root / "source.txt").write_text("user source changes", encoding="utf-8")
            receipt = root / ".native-receipt"
            receipt.write_bytes(b"unknown operation evidence")
            info = {"id": "a" * 32, "log_file": str(root / "log/about-update.log")}
            helpers.ABOUT_JOBS[info["id"]] = info
            helpers.update_version_worker(info["id"], after)
            self.assertEqual(info["returncode"], 1)
            self.assertIn("本地修改", info["error"])
            self.assertEqual((root / "source.txt").read_text(encoding="utf-8"), "user source changes")
            self.assertEqual(receipt.read_bytes(), b"unknown operation evidence")
            self.assertEqual(self.git(root, "rev-parse", "HEAD"), before)


if __name__ == "__main__":
    unittest.main()
