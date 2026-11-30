import os
import unittest
from unittest.mock import patch

from tests.test_ui_route_components import isolated_app


class DirectoryDeleteTransactionTests(unittest.TestCase):
    job_id = "a" * 32
    key = "directory-delete-test-key"

    def prepare(self, root):
        from fls_manager.script_directory_delete import capture_directory_delete_scope
        from fls_manager import script_directory_delete_records as records

        target = root / "scripts/private"
        target.mkdir()
        (target / "nested").mkdir()
        (target / "empty").mkdir()
        (target / "one.py").write_bytes(b"first")
        (target / "nested/two.py").write_bytes(b"second")
        preview, snapshot = capture_directory_delete_scope("private")
        scope = records.new_scope(self.job_id, preview, snapshot)
        records.write_scope(scope, self.key)
        checkpoint = records.new_checkpoint(scope, self.job_id)
        records.write_checkpoint(checkpoint, self.key)
        return scope, checkpoint

    def test_nested_tree_moves_outside_scripts_and_is_deleted_in_confirmed_postorder(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_transaction as transaction
            from fls_manager.script_workspace import script_workspace

            scope, checkpoint = self.prepare(root)
            outside = root / "scripts/unrelated.py"
            outside.write_bytes(b"preserve")
            with script_workspace(exclusive=True) as lease:
                transaction.handoff_root(scope, checkpoint, self.key, lease)
                self.assertFalse((root / "scripts/private").exists())
                self.assertTrue(transaction.job_directory(scope).joinpath("tree/one.py").is_file())
                for cursor in range(scope["total"]):
                    transaction.verify_remaining(scope, checkpoint)
                    transaction.delete_next(scope, checkpoint, self.key, lease)
                    self.assertEqual(checkpoint["cursor"], cursor + 1)
            self.assertEqual(checkpoint["phase"], "complete")
            self.assertEqual(outside.read_bytes(), b"preserve")
            self.assertFalse(transaction.job_directory(scope).joinpath("tree").exists())
            self.assertFalse(transaction.job_directory(scope).joinpath("entry").exists())

    def test_atomic_move_unavailable_never_moves_original_root_or_copies_any_content(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_transaction as transaction
            from fls_manager.script_workspace import script_workspace

            scope, checkpoint = self.prepare(root)
            before = {str(path.relative_to(root / "scripts")): path.read_bytes()
                      for path in (root / "scripts").rglob("*") if path.is_file()}
            with script_workspace(exclusive=True) as lease, \
                    patch.object(transaction, "_atomic_move", side_effect=OSError("unsupported")):
                with self.assertRaises(transaction.DirectoryDeleteTransactionError) as error:
                    transaction.handoff_root(scope, checkpoint, self.key, lease)
            self.assertEqual(error.exception.code, "atomic_move_unavailable")
            self.assertEqual(checkpoint["phase"], "prepared")
            self.assertEqual(before, {str(path.relative_to(root / "scripts")): path.read_bytes()
                                     for path in (root / "scripts").rglob("*") if path.is_file()})

    def test_missing_exclusive_lease_rejects_before_moving_root(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_transaction as transaction
            from fls_manager.script_workspace import script_workspace

            scope, checkpoint = self.prepare(root)
            with script_workspace() as lease:
                with self.assertRaises(transaction.DirectoryDeleteTransactionError):
                    transaction.handoff_root(scope, checkpoint, self.key, lease)
            self.assertTrue((root / "scripts/private/one.py").is_file())

    def test_same_size_content_replacement_after_handoff_stops_without_deleting_the_changed_object(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_transaction as transaction
            from fls_manager.script_workspace import script_workspace

            scope, checkpoint = self.prepare(root)
            with script_workspace(exclusive=True) as lease:
                transaction.handoff_root(scope, checkpoint, self.key, lease)
                target = transaction.job_directory(scope) / "tree/one.py"
                before = target.stat()
                target.write_bytes(b"other")
                os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
                with self.assertRaises(transaction.DirectoryDeleteTransactionError):
                    transaction.verify_remaining(scope, checkpoint)
                self.assertEqual(target.read_bytes(), b"other")

    def test_root_recreation_and_added_private_entries_never_join_original_scope(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_transaction as transaction
            from fls_manager.script_workspace import script_workspace

            scope, checkpoint = self.prepare(root)
            with script_workspace(exclusive=True) as lease:
                transaction.handoff_root(scope, checkpoint, self.key, lease)
                replacement = root / "scripts/private"
                replacement.mkdir()
                (replacement / "new.py").write_bytes(b"new")
                with self.assertRaises(transaction.DirectoryDeleteTransactionError):
                    transaction.verify_remaining(scope, checkpoint)
                self.assertEqual((replacement / "new.py").read_bytes(), b"new")
                (replacement / "new.py").unlink()
                replacement.rmdir()
                extra = transaction.job_directory(scope) / "tree/new.py"
                extra.write_bytes(b"new private")
                with self.assertRaises(transaction.DirectoryDeleteTransactionError):
                    transaction.verify_remaining(scope, checkpoint)
                self.assertEqual(extra.read_bytes(), b"new private")

    def test_root_move_before_checkpoint_failure_is_recoverable_without_rescanning_new_paths(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_transaction as transaction
            from fls_manager import script_directory_delete_records as records
            from fls_manager.script_workspace import script_workspace

            scope, checkpoint = self.prepare(root)
            original = transaction._save

            def fail_after_move(row, key, **changes):
                if changes.get("phase") == "ready":
                    raise OSError("checkpoint unavailable")
                return original(row, key, **changes)

            with script_workspace(exclusive=True) as lease, patch.object(transaction, "_save", fail_after_move):
                with self.assertRaises(OSError):
                    transaction.handoff_root(scope, checkpoint, self.key, lease)
            checkpoint = records.read_checkpoint(self.job_id, self.key)
            self.assertEqual(checkpoint["phase"], "root_handoff")
            with script_workspace(exclusive=True) as lease:
                transaction.verify_remaining(scope, checkpoint)
                transaction.handoff_root(scope, checkpoint, self.key, lease)
                self.assertEqual(checkpoint["phase"], "ready")

    def test_missing_inflight_delete_never_infers_success_or_advances_cursor(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_transaction as transaction
            from fls_manager import script_directory_delete_records as records
            from fls_manager.script_workspace import script_workspace

            scope, checkpoint = self.prepare(root)
            original = transaction._save

            def fail_ack(row, key, **changes):
                if changes.get("cursor") == 1:
                    raise OSError("lost completion acknowledgement")
                return original(row, key, **changes)

            with script_workspace(exclusive=True) as lease:
                transaction.handoff_root(scope, checkpoint, self.key, lease)
                with patch.object(transaction, "_save", fail_ack):
                    with self.assertRaises(OSError):
                        transaction.delete_next(scope, checkpoint, self.key, lease)
            checkpoint = records.read_checkpoint(self.job_id, self.key)
            self.assertEqual((checkpoint["cursor"], checkpoint["phase"]), (0, "entry_delete"))
            with self.assertRaises(transaction.DirectoryDeleteTransactionError) as error:
                transaction.verify_remaining(scope, checkpoint)
            self.assertEqual(error.exception.code, "entry_unknown")
            self.assertEqual(records.read_checkpoint(self.job_id, self.key), checkpoint)

    def test_wrong_object_moved_to_entry_slot_is_preserved_and_not_unlinked(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_transaction as transaction
            from fls_manager.script_workspace import script_workspace

            scope, checkpoint = self.prepare(root)
            original = transaction._atomic_move
            with script_workspace(exclusive=True) as lease:
                transaction.handoff_root(scope, checkpoint, self.key, lease)
                expected = transaction.next_entry(scope, checkpoint)
                source = transaction.entry_path(scope, expected)
                alternate = source.with_name("replacement")
                alternate.write_bytes(b"replacement")

                def substitute(source_path, destination, **kwargs):
                    if destination.name == "entry":
                        original(source_path, source_path.with_name("preserved-original"), **kwargs)
                        original(alternate, source_path, **kwargs)
                    return original(source_path, destination, **kwargs)

                with patch.object(transaction, "_atomic_move", substitute):
                    with self.assertRaises(transaction.DirectoryDeleteTransactionError):
                        transaction.delete_next(scope, checkpoint, self.key, lease)
                self.assertEqual((transaction.job_directory(scope) / "entry").read_bytes(), b"replacement")
                self.assertEqual(checkpoint["cursor"], 0)

    def test_private_parent_replacement_is_rejected_and_outside_contents_are_untouched(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_transaction as transaction
            from fls_manager.script_workspace import script_workspace

            scope, checkpoint = self.prepare(root)
            with script_workspace(exclusive=True) as lease:
                transaction.handoff_root(scope, checkpoint, self.key, lease)
                directory = transaction.job_directory(scope)
                moved = directory.with_name("preserved")
                directory.rename(moved)
                outside = root / "outside"
                outside.mkdir()
                (outside / "private.txt").write_bytes(b"outside")
                try:
                    directory.symlink_to(outside, target_is_directory=True)
                except (OSError, NotImplementedError):
                    moved.rename(directory)
                    self.skipTest("symbolic links unavailable")
                try:
                    with self.assertRaises((ValueError, OSError)):
                        transaction.delete_next(scope, checkpoint, self.key, lease)
                    self.assertEqual((outside / "private.txt").read_bytes(), b"outside")
                finally:
                    directory.unlink()
                    moved.rename(directory)
