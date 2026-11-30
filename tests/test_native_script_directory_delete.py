import json
import os
import subprocess
import unittest
from contextlib import ExitStack
from pathlib import PureWindowsPath
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class NativeScriptDirectoryDeletePreviewTests(unittest.TestCase):
    headers = {"X-Token": TOKEN}
    url = "/api/scripts/directory-delete/preview"

    def preview(self, app, path="private"):
        return app.test_client().get(self.url, query_string={"path": path}, headers=self.headers)

    def tree(self, root):
        target = root / "scripts/private"
        target.mkdir()
        (target / "nested").mkdir()
        (target / "empty").mkdir()
        (target / "one.py").write_bytes(b"one")
        (target / "nested/two.py").write_bytes(b"two!")
        return target

    def test_windows_metadata_uses_birthtime_consistently_for_path_and_descriptor(self):
        with isolated_app() as (_app, _root):
            from fls_manager import script_directory_delete as service

            common = dict(st_dev=7, st_ino=11, st_mode=0o100644, st_size=3,
                          st_mtime_ns=20, st_birthtime_ns=10)
            path_info = SimpleNamespace(**common, st_ctime_ns=10)
            fd_info = SimpleNamespace(**common, st_ctime_ns=30)
            with patch.object(service.os, "name", "nt"):
                by_path, by_fd = service._metadata(path_info), service._metadata(fd_info)
            self.assertEqual(by_path, by_fd)
            replacement = SimpleNamespace(**{**common, "st_ino": 12}, st_ctime_ns=10)
            with patch.object(service.os, "name", "nt"):
                self.assertNotEqual(service._metadata(replacement), by_path)

    def test_windows_filename_inferred_execute_bits_are_not_object_permission_changes(self):
        with isolated_app() as (_app, _root):
            from fls_manager import script_directory_delete as service

            common = dict(st_dev=7, st_ino=11, st_size=3, st_mtime_ns=20,
                          st_birthtime_ns=10, st_ctime_ns=10)
            path_info = SimpleNamespace(**common, st_mode=0o100777)
            fd_info = SimpleNamespace(**common, st_mode=0o100666)
            readonly = SimpleNamespace(**common, st_mode=0o100444)
            with patch.object(service.os, "name", "nt"):
                self.assertEqual(service._metadata(path_info), service._metadata(fd_info))
                self.assertNotEqual(service._metadata(readonly), service._metadata(fd_info))

    def test_windows_drive_relative_rooted_history_is_invalid_even_without_an_absolute_drive(self):
        with isolated_app() as (_app, _root):
            from fls_manager import script_directory_delete as service

            with patch.object(service, "Path", PureWindowsPath):
                with self.assertRaises(service.ScriptDirectoryDeleteError) as error:
                    service._overlaps("private", "/private/one.py")
            self.assertEqual((error.exception.code, error.exception.status), ("history_unavailable", 503))

    @unittest.skipUnless(os.name == "nt", "Windows filename inferred permissions")
    def test_windows_executable_extensions_and_readonly_files_preview_without_false_conflicts(self):
        with isolated_app() as (app, root):
            target = root / "scripts/private"
            target.mkdir()
            for suffix in (".exe", ".bat", ".cmd", ".com"):
                (target / ("file" + suffix)).write_bytes(b"x")
            readonly = target / "readonly.cmd"
            readonly.write_bytes(b"y")
            readonly.chmod(0o444)
            try:
                response = self.preview(app)
                self.assertEqual(response.status_code, 200, response.json)
                self.assertEqual(response.json["preview"]["file_count"], 5)
                self.assertEqual(self.preview(app).json, response.json)
            finally:
                readonly.chmod(0o666)

    def test_authenticated_complete_scope_is_bounded_and_does_not_expose_private_data(self):
        with isolated_app() as (app, root):
            from fls_manager.models import save_tasks

            self.tree(root)
            save_tasks([{"id": "linked", "name": "Linked", "command": "task private/nested/two.py",
                         "config_path": "private/one.py", "env": {"SECRET": "private credential"}}])
            self.assertEqual(app.test_client().get(self.url).status_code, 401)
            result = self.preview(app)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            preview = result.json["preview"]
            self.assertEqual(set(preview), {"path", "kind", "revision", "total_entries", "file_count",
                                           "directory_count", "size_bytes", "references"})
            self.assertEqual((preview["path"], preview["kind"], preview["total_entries"], preview["file_count"],
                              preview["directory_count"], preview["size_bytes"]), ("private", "directory", 5, 2, 3, 7))
            self.assertRegex(preview["revision"], r"^[a-f0-9]{64}$")
            self.assertEqual(preview["references"], [{"task_id": "linked", "task_name": "Linked",
                                                      "fields": ["command", "config_path"]}])
            for private in ("credential", "SECRET", "task private", "nested/two.py", "sha256", str(root)):
                self.assertNotIn(private, result.get_data(as_text=True))

    def test_preview_is_stable_and_readonly_with_separate_deletion_capability(self):
        with isolated_app() as (app, root):
            self.tree(root)
            before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
            with patch("fls_manager.models.mutate_tasks", side_effect=AssertionError("preview saved tasks")), \
                    patch("fls_manager.scheduler.reload_scheduler", side_effect=AssertionError("preview reloaded")), \
                    patch("fls_manager.directory_jobs.start_directory_job", side_effect=AssertionError("preview started worker")):
                first = self.preview(app)
                second = self.preview(app)
            self.assertEqual(first.status_code, 200, first.json)
            self.assertEqual(first.json, second.json)
            self.assertTrue(all((root / path).read_bytes() == raw for path, raw in before.items()))
            self.assertFalse((root / "data/script_directory_delete_jobs").exists())
            self.assertFalse((root / "data/script_directory_delete_requests").exists())
            self.assertEqual(app.test_client().get("/api/scripts/directory-delete/capabilities",
                                                   headers=self.headers).status_code, 200)
            self.assertEqual(app.test_client().post("/api/scripts/directory-delete", json={},
                                                   headers=self.headers).status_code, 400)

    def test_empty_directory_and_revision_changes_for_nested_content_names_and_task_references(self):
        with isolated_app() as (app, root):
            from fls_manager.models import save_tasks

            target = root / "scripts/private"
            target.mkdir()
            first = self.preview(app)
            self.assertEqual(first.status_code, 200, first.json)
            self.assertEqual(first.json["preview"]["total_entries"], 1)
            revisions = [first.json["preview"]["revision"]]
            file = target / "child.py"
            file.write_bytes(b"alpha")
            revisions.append(self.preview(app).json["preview"]["revision"])
            before = file.stat()
            file.write_bytes(b"bravo")
            os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
            revisions.append(self.preview(app).json["preview"]["revision"])
            file.rename(target / "renamed.py")
            revisions.append(self.preview(app).json["preview"]["revision"])
            save_tasks([{"id": "linked", "name": "Linked", "command": "task private/renamed.py"}])
            revisions.append(self.preview(app).json["preview"]["revision"])
            save_tasks([{"id": "linked", "name": "Linked", "command": "task private/renamed.py --changed"}])
            revisions.append(self.preview(app).json["preview"]["revision"])
            self.assertEqual(len(set(revisions)), len(revisions))

    def test_bare_child_command_and_nested_config_references_are_included(self):
        with isolated_app() as (app, root):
            from fls_manager.models import save_tasks

            self.tree(root)
            save_tasks([{"id": "bare", "name": "Bare", "command": "python two.py"},
                        {"id": "config", "name": "Config", "command": "echo done",
                         "config_path": str(root / "scripts/private/nested/two.py")},
                        {"id": "other", "name": "Other", "command": "python elsewhere/unrelated.py"}])
            result = self.preview(app)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["preview"]["references"], [
                {"task_id": "bare", "task_name": "Bare", "fields": ["command"]},
                {"task_id": "config", "task_name": "Config", "fields": ["config_path"]}])

    def test_invalid_roots_traversal_missing_and_regular_file_are_rejected(self):
        with isolated_app() as (app, root):
            self.tree(root)
            for path in ("", "/", ".", "..", "../outside", "private/../other", "C:\\outside", "private\x00"):
                with self.subTest(path=path):
                    result = self.preview(app, path)
                    self.assertEqual(result.status_code, 400, result.json)
                    self.assertEqual(result.json["code"], "invalid_path")
            self.assertEqual(self.preview(app, "missing").status_code, 404)
            result = self.preview(app, "private/one.py")
            self.assertEqual(result.status_code, 400, result.json)
            self.assertEqual(result.json["code"], "not_directory")

    def test_links_and_special_children_never_form_a_confirmable_scope(self):
        with isolated_app() as (app, root):
            target = self.tree(root)
            external = root / "outside"
            external.mkdir()
            (external / "private.txt").write_text("outside secret", encoding="utf-8")
            link = target / "link"
            try:
                link.symlink_to(external, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symbolic links unavailable")
            result = self.preview(app)
            self.assertEqual(result.status_code, 409, result.json)
            self.assertEqual(result.json["code"], "unsafe_entry")
            self.assertNotIn("outside secret", result.get_data(as_text=True))
            self.assertEqual(self.preview(app, "private/link").status_code, 400)
            link.unlink()
            if hasattr(os, "mkfifo"):
                os.mkfifo(target / "pipe")
                result = self.preview(app)
                self.assertEqual(result.status_code, 409, result.json)
                self.assertEqual(result.json["code"], "unsafe_entry")

    def test_running_task_pending_rename_and_debug_interruption_block_preview(self):
        with isolated_app() as (app, root):
            from fls_manager.models import save_tasks

            self.tree(root)
            save_tasks([{"id": "linked", "name": "Linked", "command": "task private/one.py"}])
            with patch("fls_manager.task_runner.is_running", return_value=True):
                result = self.preview(app)
            self.assertEqual(result.status_code, 409, result.json)
            self.assertEqual(result.json["code"], "script_busy")
            with patch("fls_manager.script_rename.pending_script_rename", return_value={"id": "a" * 32}):
                result = self.preview(app)
            self.assertEqual(result.status_code, 409, result.json)
            self.assertEqual(result.json["code"], "recovery_required")
            (root / "data/script_debug_runs.json").write_text(json.dumps([
                {"id": "a", "rel": "private/nested/two.py", "status": "unknown", "active": False},
            ]), encoding="utf-8")
            result = self.preview(app)
            self.assertEqual(result.status_code, 409, result.json)
            self.assertEqual(result.json["code"], "script_busy")

    def test_known_native_jobs_block_only_intersecting_unfinished_paths_without_writing_history(self):
        for name in ("script_pull_jobs", "script_repo_pull_jobs", "script_import_jobs"):
            with self.subTest(history=name), isolated_app() as (app, root):
                self.tree(root)
                history = root / "data" / (name + ".json")
                row = {"id": "a" * 32, "request_id": "a" * 32, "path": "private/new.py", "status": "pending"}
                for status in ("pending", "unknown"):
                    history.write_text(json.dumps([{**row, "status": status}]), encoding="utf-8")
                    original = history.read_bytes()
                    result = self.preview(app)
                    self.assertEqual(result.status_code, 409, result.json)
                    self.assertEqual(result.json["code"], "script_job_conflict")
                    self.assertEqual(history.read_bytes(), original)
                for updates in ({"status": "complete"}, {"path": "elsewhere/new.py"}):
                    history.write_text(json.dumps([{**row, **updates}]), encoding="utf-8")
                    result = self.preview(app)
                    self.assertEqual(result.status_code, 200, result.json)

    def test_corrupt_related_history_cannot_silently_allow_deletion_preview(self):
        with isolated_app() as (app, root):
            self.tree(root)
            path = root / "data/script_pull_jobs.json"
            for raw in (b"not json", b"{}", b'[{"path":"private","path":"elsewhere"}]'):
                with self.subTest(raw=raw):
                    path.write_bytes(raw)
                    result = self.preview(app)
                    self.assertEqual(result.status_code, 503, result.json)
                    self.assertEqual(result.json["code"], "history_unavailable")
                    self.assertEqual(path.read_bytes(), raw)

    def test_legacy_task_preview_never_normalizes_or_creates_task_storage(self):
        with isolated_app() as (app, root):
            from fls_manager import models

            self.tree(root)
            raw = b'[{"id":"legacy","name":"Legacy","command":"python private/one.py"}]'
            models.TASK_FILE.write_bytes(raw)
            before = {path: path.read_bytes() for path in (root / "data").rglob("*.json")}
            first = self.preview(app)
            self.assertEqual(first.status_code, 200, first.json)
            self.assertEqual(first.json["preview"]["references"], [
                {"task_id": "legacy", "task_name": "Legacy", "fields": ["command"]}])
            self.assertEqual({path: path.read_bytes() for path in (root / "data").rglob("*.json")}, before)
            self.assertEqual(self.preview(app).json, first.json)
            models.TASK_FILE.unlink()
            self.assertEqual(self.preview(app).status_code, 200)
            self.assertFalse(models.TASK_FILE.exists())

    def test_invalid_debug_rows_and_duplicate_fields_cannot_disappear_from_preview(self):
        with isolated_app() as (app, root):
            from fls_manager.paths import SCRIPT_DEBUG_RUNS_FILE

            self.tree(root)
            for raw in (b"not json", b"[null]", b'[{}]',
                        b'[{"id":"broken","rel":"private/one.py","status":"invalid"}]',
                        b'[{"id":"a","rel":"private","rel":"other","status":"unknown"}]'):
                with self.subTest(raw=raw):
                    SCRIPT_DEBUG_RUNS_FILE.write_bytes(raw)
                    response = self.preview(app)
                    self.assertEqual(response.status_code, 503, response.json)
                    self.assertEqual(response.json["code"], "history_unavailable")
                    self.assertEqual(SCRIPT_DEBUG_RUNS_FILE.read_bytes(), raw)

    def test_rename_guard_history_is_bounded_and_duplicate_fields_are_rejected(self):
        with isolated_app() as (app, root):
            from fls_manager.paths import SCRIPT_RENAME_FILE

            self.tree(root)
            raw = b'[{"status":"prepared","source":"private","source":"elsewhere","destination":"other"}]'
            SCRIPT_RENAME_FILE.write_bytes(raw)
            result = self.preview(app)
            self.assertEqual(result.status_code, 503, result.json)
            self.assertEqual(SCRIPT_RENAME_FILE.read_bytes(), raw)
            SCRIPT_RENAME_FILE.write_bytes(b"[]")
            with patch("fls_manager.script_directory_delete.MAX_HISTORY_BYTES", 1):
                result = self.preview(app)
            self.assertEqual(result.status_code, 503, result.json)
            self.assertEqual(SCRIPT_RENAME_FILE.read_bytes(), b"[]")
            for row in ({"status": "prepared", "source": "private", "destination": "other"},
                        {"id": "a" * 32, "status": "prepared", "source": "/private", "destination": "other"}):
                with self.subTest(row=row):
                    raw = json.dumps([row]).encode("utf-8")
                    SCRIPT_RENAME_FILE.write_bytes(raw)
                    result = self.preview(app)
                    self.assertEqual(result.status_code, 503, result.json)
                    self.assertEqual(SCRIPT_RENAME_FILE.read_bytes(), raw)
            SCRIPT_RENAME_FILE.write_text(json.dumps([{"id": "a" * 32, "status": "prepared",
                                                       "source": "private", "destination": "other"}]), encoding="utf-8")
            result = self.preview(app)
            self.assertEqual(result.status_code, 409, result.json)
            self.assertEqual(result.json["code"], "recovery_required")

    def test_scope_and_reference_limits_reject_instead_of_returning_truncated_confirmation(self):
        cases = [("MAX_ENTRIES", 4), ("MAX_DEPTH", 0), ("MAX_BYTES", 6),
                 ("MAX_PATH_BYTES", 10), ("MAX_RELATIVE_BYTES", 20), ("MAX_SCAN_SECONDS", -1),
                 ("MAX_TASKS", 0), ("MAX_TASK_TEXT_BYTES", 5), ("MAX_REFERENCES", 0)]
        for constant, limit in cases:
            with self.subTest(limit=constant), isolated_app() as (app, root):
                from fls_manager.models import save_tasks

                self.tree(root)
                save_tasks([{"id": "linked", "name": "Linked", "command": "python private/one.py"}])
                with patch("fls_manager.script_directory_delete." + constant, limit):
                    response = self.preview(app)
                self.assertEqual(response.status_code, 413, response.json)
                self.assertNotIn("preview", response.json)
                self.assertIn(response.json["code"], ("scope_too_large", "too_many_references"))
                self.assertTrue((root / "scripts/private/one.py").exists())

    def test_exact_scope_limits_succeed_and_ancestors_count_towards_depth_limit(self):
        with isolated_app() as (app, root):
            from fls_manager import script_directory_delete as service
            from fls_manager.models import save_tasks

            target = self.tree(root)
            paths = [path.relative_to(root / "scripts").as_posix() for path in [target, *target.rglob("*")]]
            command = "python private/one.py"
            save_tasks([{"id": "linked", "name": "Linked", "command": command}])
            with patch.multiple(service, MAX_ENTRIES=5, MAX_DEPTH=2, MAX_BYTES=7,
                                MAX_PATH_BYTES=sum(len(path.encode("utf-8")) for path in paths),
                                MAX_RELATIVE_BYTES=max(len(path.encode("utf-8")) for path in paths),
                                MAX_TASKS=1, MAX_TASK_TEXT_BYTES=len(command.encode("utf-8")), MAX_REFERENCES=1):
                result = self.preview(app)
            self.assertEqual(result.status_code, 200, result.json)
            with patch.object(service, "MAX_DEPTH", 0):
                result = self.preview(app, "private/empty")
            self.assertEqual(result.status_code, 413, result.json)

    def test_reference_added_between_scans_invalidates_preview(self):
        with isolated_app() as (app, root):
            from fls_manager import script_directory_delete as service
            from fls_manager.models import save_tasks

            self.tree(root)
            original = service._capture
            calls = 0

            def capture_then_add_reference(*args):
                nonlocal calls
                result = original(*args)
                calls += 1
                if calls == 2:
                    save_tasks([{"id": "new", "command": "python private/one.py"}])
                return result

            with patch.object(service, "_capture", side_effect=capture_then_add_reference):
                result = self.preview(app)
            self.assertEqual(calls, 2)
            self.assertEqual(result.status_code, 409, result.json)
            self.assertEqual(result.json["code"], "snapshot_conflict")

    def test_malformed_active_history_paths_cannot_hide_conflicting_work(self):
        for path in ("other/../private/one.py", "/private/one.py", "C:/private/one.py", "private//one.py"):
            with self.subTest(path=path), isolated_app() as (app, root):
                self.tree(root)
                history = root / "data/script_pull_jobs.json"
                raw = json.dumps([{"path": path, "status": "pending"}]).encode("utf-8")
                history.write_bytes(raw)
                result = self.preview(app)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertEqual(result.json["code"], "history_unavailable")
                self.assertEqual(history.read_bytes(), raw)

    def test_scan_changes_never_produce_a_confirmable_snapshot(self):
        for change in ("add", "remove", "replace", "content", "ancestor"):
            with self.subTest(change=change), isolated_app() as (app, root):
                from fls_manager import script_directory_delete as service

                target = self.tree(root)
                original = service._references

                def change_between_scans(*args):
                    result = original(*args)
                    child = target / "one.py"
                    if change == "add":
                        (target / "new.py").write_bytes(b"new")
                    elif change == "remove":
                        child.unlink()
                    elif change == "replace":
                        child.rename(target / "old.py")
                        child.write_bytes(b"one")
                    elif change == "content":
                        before = child.stat()
                        child.write_bytes(b"two")
                        os.utime(child, ns=(before.st_atime_ns, before.st_mtime_ns))
                    else:
                        (root / "scripts").rename(root / "scripts-original")
                        replacement = root / "scripts/private"
                        replacement.mkdir(parents=True)
                        (replacement / "replacement.py").write_bytes(b"keep replacement")
                    return result

                with patch.object(service, "_references", side_effect=change_between_scans):
                    response = self.preview(app)
                self.assertEqual(response.status_code, 409, response.json)
                self.assertEqual(response.json["code"], "snapshot_conflict")
                self.assertNotIn("preview", response.json)

    def test_changes_during_file_read_and_ancestor_pinning_are_detected(self):
        if os.name == "nt":
            self.skipTest("Windows rejects writes and ancestor moves while preview handles are open")
        for change in ("file", "ancestor"):
            with self.subTest(change=change), isolated_app() as (app, root):
                from fls_manager import script_directory_delete as service

                target = self.tree(root)
                original = os.read
                changed = False

                def read_and_change(fd, size):
                    nonlocal changed
                    result = original(fd, size)
                    if not changed:
                        changed = True
                        if change == "file":
                            (target / "nested/two.py").write_bytes(b"edit")
                        else:
                            (root / "scripts").rename(root / "scripts-original")
                            (root / "scripts/private").mkdir(parents=True)
                    return result

                with patch.object(service.os, "read", side_effect=read_and_change):
                    response = self.preview(app)
                self.assertTrue(changed)
                self.assertEqual(response.status_code, 409, response.json)
                self.assertEqual(response.json["code"], "snapshot_conflict")

    def test_malformed_queries_are_rejected_before_scanning_and_native_session_can_read(self):
        with isolated_app() as (app, root):
            from fls_manager.native_sessions import create_native_session

            self.tree(root)
            with patch("fls_manager.script_directory_delete._capture", side_effect=AssertionError("invalid scan")):
                for query in ([], [("path", "private"), ("path", "private")],
                              [("path", "private"), ("delete", "true")]):
                    with self.subTest(query=query):
                        response = app.test_client().get(self.url, query_string=query, headers=self.headers)
                        self.assertEqual(response.status_code, 400, response.json)
            with app.app_context():
                session_id, _csrf, _ = create_native_session(TOKEN, remember=True, verified=True)
            client = app.test_client()
            client.set_cookie("fls_native_session", session_id)
            self.assertEqual(client.get(self.url, query_string={"path": "private"}).status_code, 200)
            wrong = {**self.headers, "X-FLS-Installation": "f" * 32}
            self.assertEqual(client.get(self.url, query_string={"path": "private"}, headers=wrong).status_code, 409)

    def test_storage_busy_keeps_original_retry_response_before_or_during_preview(self):
        with isolated_app() as (app, root):
            from tests.test_native_storage_busy import NativeStorageBusyTests
            from fls_manager.data_access import PanelStorageBusy

            self.tree(root)
            busy = NativeStorageBusyTests()
            restoring = busy.restore_after_auth(app)
            with restoring():
                busy.assert_busy(self.preview(app))
            with patch("fls_manager.routes.scripts.native_directory_delete.directory_delete_preview",
                       side_effect=PanelStorageBusy()):
                busy.assert_busy(self.preview(app))

    def test_invalid_task_rows_never_get_normalized_dropped_or_written(self):
        for rows in ([None], [{}], [{"id": "same"}, {"id": "same"}], [{"id": "task", "command": []}]):
            with self.subTest(rows=rows), isolated_app() as (app, root):
                from fls_manager.models import TASK_FILE

                self.tree(root)
                raw = json.dumps(rows).encode("utf-8")
                TASK_FILE.write_bytes(raw)
                response = self.preview(app)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(response.json["code"], "history_unavailable")
                self.assertEqual(TASK_FILE.read_bytes(), raw)

    def test_linked_or_oversized_history_is_never_read_as_empty(self):
        for change in ("symlink", "hardlink", "oversized", "directory"):
            with self.subTest(change=change), isolated_app() as (app, root):
                self.tree(root)
                history = root / "data/script_pull_jobs.json"
                external = root / "external.json"
                external.write_bytes(b"[]")
                with ExitStack() as stack:
                    if change == "symlink":
                        try:
                            history.symlink_to(external)
                        except (OSError, NotImplementedError):
                            self.skipTest("symbolic links unavailable")
                    elif change == "hardlink":
                        try:
                            os.link(external, history)
                        except (OSError, AttributeError):
                            self.skipTest("hard links unavailable")
                    elif change == "directory":
                        history.mkdir()
                    else:
                        history.write_bytes(b"[]")
                        stack.enter_context(patch("fls_manager.script_directory_delete.MAX_HISTORY_BYTES", 1))
                    response = self.preview(app)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(response.json["code"], "history_unavailable")
                self.assertEqual(external.read_bytes(), b"[]")

    def test_content_changed_with_restored_mtime_requires_a_second_content_check(self):
        with isolated_app() as (app, root):
            from fls_manager import script_directory_delete as service

            target = self.tree(root)
            original_references, original_metadata = service._references, service._metadata

            def replace_content(*args):
                result = original_references(*args)
                child = target / "one.py"
                before = child.stat()
                child.write_bytes(b"two")
                os.utime(child, ns=(before.st_atime_ns, before.st_mtime_ns))
                return result

            def birthtime_metadata(info):
                values = original_metadata(info)
                values[-1] = 0  # Some filesystems expose creation time as st_ctime.
                return values

            with patch.object(service, "_references", side_effect=replace_content), \
                    patch.object(service, "_metadata", side_effect=birthtime_metadata):
                response = self.preview(app)
            self.assertEqual(response.status_code, 409, response.json)
            self.assertEqual(response.json["code"], "snapshot_conflict")

    def test_history_removed_or_parent_replaced_after_open_is_not_treated_as_absent(self):
        for change in ("remove", "parent"):
            with self.subTest(change=change), isolated_app() as (app, root):
                from fls_manager import script_directory_delete as service

                self.tree(root)
                history = root / "data/script_pull_jobs.json"
                history.write_bytes(b"[]")
                original = service.open_receipt

                def opened_then_replaced(path):
                    fd = original(path)
                    if path == history:
                        if change == "remove":
                            history.unlink()
                        else:
                            history.parent.rename(root / "data-original")
                            history.parent.mkdir()
                            history.write_bytes(b"[]")
                    return fd

                with patch.object(service, "open_receipt", side_effect=opened_then_replaced):
                    response = self.preview(app)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(response.json["code"], "history_unavailable")

    @unittest.skipUnless(os.name == "nt", "Windows handle sharing")
    def test_windows_handles_pin_ancestors_and_block_writes_while_hashing(self):
        with isolated_app() as (app, root):
            from fls_manager import script_directory_delete as service

            target = self.tree(root)
            with service._open_checked(root / "scripts", directory=True):
                with self.assertRaises(PermissionError):
                    (root / "scripts").rename(root / "scripts-original")
            child = target / "one.py"
            with service._open_checked(child, directory=False):
                with self.assertRaises(PermissionError):
                    child.write_bytes(b"two")
            self.assertEqual(child.read_bytes(), b"one")
            self.assertEqual(self.preview(app).status_code, 200)

    @unittest.skipUnless(os.name == "nt", "Windows junction")
    def test_windows_junctions_are_rejected_without_following_targets(self):
        with isolated_app() as (app, root):
            target = self.tree(root)
            external = root / "external"
            external.mkdir()
            (external / "keep.py").write_bytes(b"outside secret")
            link = target / "junction"
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(external)],
                                    capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            response = self.preview(app)
            self.assertEqual(response.status_code, 409, response.json)
            self.assertEqual(response.json["code"], "unsafe_entry")
            self.assertEqual((external / "keep.py").read_bytes(), b"outside secret")
            link.rmdir()


if __name__ == "__main__":
    unittest.main()
