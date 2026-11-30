import copy
import json
import os
import unittest
from unittest.mock import patch

from tests.test_ui_route_components import isolated_app


class DirectoryDeleteRecordTests(unittest.TestCase):
    job_id = "a" * 32
    key = "directory-delete-test-key"

    def scope(self, root):
        from fls_manager.script_directory_delete import capture_directory_delete_scope
        from fls_manager.script_directory_delete_records import new_scope

        target = root / "scripts/private"
        target.mkdir()
        (target / "one.py").write_bytes(b"private contents")
        preview, snapshot = capture_directory_delete_scope("private")
        return new_scope(self.job_id, preview, snapshot)

    def test_scope_is_frozen_signed_bounded_and_separate_from_original_result(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_records as records

            scope = self.scope(root)
            records.write_scope(scope, self.key)
            checkpoint = records.new_checkpoint(scope, self.job_id)
            records.write_checkpoint(checkpoint, self.key)
            receipt = records.new_receipt(scope, self.job_id, "delete", "b" * 64)
            records.write_receipt(receipt, self.key)
            self.assertEqual(records.read_scope(self.job_id, self.key), scope)
            self.assertEqual(records.read_checkpoint(self.job_id, self.key), checkpoint)
            self.assertEqual(records.read_receipt(self.job_id, self.key), receipt)
            raw = records._path("receipt", self.job_id).read_text(encoding="utf-8")
            for private in ("private", "one.py", "contents", scope["revision"], str(root)):
                self.assertNotIn(private, raw)
            for directory in (root / "data", root / "scripts"):
                self.assertFalse(any("directory_delete" in item.name for item in directory.iterdir()))
            with self.assertRaises(records.DirectoryDeleteRecordError):
                records.write_scope(scope, self.key)

    def test_original_read_never_reads_scope_checkpoint_tasks_or_live_tree(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_records as records

            scope = self.scope(root)
            receipt = records.new_receipt(scope, self.job_id, "delete", "b" * 64)
            records.write_receipt(receipt, self.key)
            with patch.object(records, "read_scope", side_effect=AssertionError("scope read")), \
                    patch.object(records, "read_checkpoint", side_effect=AssertionError("checkpoint read")), \
                    patch("fls_manager.models.load_tasks", side_effect=AssertionError("task read")):
                self.assertEqual(records.read_receipt(self.job_id, self.key), receipt)
            self.assertEqual(records.public_receipt(receipt)["status"], "unknown")

    def test_completed_or_partial_original_results_are_immutable(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_records as records

            scope = self.scope(root)
            for index, status in enumerate(("completed", "partial", "unknown"), 1):
                request_id = str(index) * 32
                receipt = records.new_receipt(scope, request_id, "continue", "b" * 64)
                records.write_receipt(receipt, self.key)
                receipt.update(state="finished", status=status,
                               deleted=scope["total"] if status == "completed" else 1,
                               code="deleted" if status == "completed" else "interrupted")
                records.write_receipt(receipt, self.key)
                before = records._path("receipt", request_id).read_bytes()
                changed = copy.deepcopy(receipt)
                changed["deleted"] = 0
                with self.assertRaises(records.DirectoryDeleteRecordError):
                    records.write_receipt(changed, self.key)
                self.assertEqual(records._path("receipt", request_id).read_bytes(), before)

    def test_signature_duplicate_fields_oversize_links_and_wrong_identity_are_rejected(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_records as records

            scope = self.scope(root)
            receipt = records.new_receipt(scope, self.job_id, "delete", "b" * 64)
            records.write_receipt(receipt, self.key)
            path = records._path("receipt", self.job_id)
            original = path.read_bytes()
            row = json.loads(original)
            row["deleted"] = 1
            path.write_text(json.dumps(row), encoding="utf-8")
            with self.assertRaises(records.DirectoryDeleteRecordError):
                records.read_receipt(self.job_id, self.key)
            path.write_bytes(original[:-1] + b',"deleted":0}')
            with self.assertRaises(records.DirectoryDeleteRecordError):
                records.read_receipt(self.job_id, self.key)
            path.write_bytes(b" " * (records.RECEIPT_LIMIT + 1))
            with self.assertRaises(records.DirectoryDeleteRecordError):
                records.read_receipt(self.job_id, self.key)
            path.unlink()
            outside = root / "outside.json"
            outside.write_bytes(original)
            try:
                path.symlink_to(outside)
            except (OSError, NotImplementedError):
                return
            with self.assertRaises(records.DirectoryDeleteRecordError):
                records.read_receipt(self.job_id, self.key)
            self.assertEqual(outside.read_bytes(), original)

    def test_scope_validates_exact_tree_identity_hash_counts_and_resource_limits(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_records as records

            scope = self.scope(root)
            candidates = []
            for field, value in (("total", 99), ("path", "../outside"), ("revision", "c" * 64)):
                candidate = copy.deepcopy(scope)
                candidate[field] = value
                candidates.append(candidate)
            candidate = copy.deepcopy(scope)
            candidate["snapshot"]["entries"][1]["path"] = "elsewhere/one.py"
            candidates.append(candidate)
            candidate = copy.deepcopy(scope)
            candidate["snapshot"]["entries"][1]["metadata"][1] = True
            candidates.append(candidate)
            candidate = copy.deepcopy(scope)
            candidate["snapshot"]["entries"].append(candidate["snapshot"]["entries"][1])
            candidates.append(candidate)
            for candidate in candidates:
                with self.subTest(candidate=candidate):
                    with self.assertRaises(records.DirectoryDeleteRecordError):
                        records.write_scope(candidate, self.key)
            with patch.object(records, "SCOPE_LIMIT", 10):
                with self.assertRaises(records.DirectoryDeleteRecordError):
                    records.write_scope(scope, self.key)
            self.assertFalse(records._path("scope", self.job_id).exists())

    def test_checkpoint_rejects_impossible_cursor_phases_and_cross_scope_binding(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_records as records

            scope = self.scope(root)
            row = records.new_checkpoint(scope, self.job_id)
            for field, value in (("cursor", True), ("cursor", -1), ("cursor", scope["total"] + 1),
                                 ("phase", "delete_everything"), ("revision", "invalid")):
                candidate = {**row, field: value}
                with self.subTest(field=field, value=value):
                    with self.assertRaises(records.DirectoryDeleteRecordError):
                        records.write_checkpoint(candidate, self.key)
            self.assertFalse(records._path("checkpoint", self.job_id).exists())

    def test_failed_publication_preserves_previous_original_and_cleans_temporary(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_records as records

            scope = self.scope(root)
            row = records.new_receipt(scope, self.job_id, "delete", "b" * 64)
            records.write_receipt(row, self.key)
            path = records._path("receipt", self.job_id)
            before = path.read_bytes()
            row.update(state="finished", status="completed", code="deleted", deleted=scope["total"])
            with patch.object(records, "publish_receipt", side_effect=OSError("disk failure")):
                with self.assertRaises(records.DirectoryDeleteRecordError):
                    records.write_receipt(row, self.key)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(path.parent.glob(".delete-record-*")), [])

    def test_missing_and_invalid_ids_do_not_create_any_record_directory(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_records as records

            for request_id, status in ((self.job_id, 404), ("../outside", 400)):
                with self.subTest(request_id=request_id):
                    with self.assertRaises(records.DirectoryDeleteRecordError) as error:
                        records.read_receipt(request_id, self.key)
                    self.assertEqual(error.exception.status, status)
            self.assertFalse((root / ".script_directory_delete_requests").exists())
            self.assertFalse((root / ".script_directory_delete_jobs").exists())

    def test_reader_accepts_valid_opened_checkpoint_replaced_before_fstat(self):
        with isolated_app() as (_app, root):
            from fls_manager import script_directory_delete_records as records

            scope = self.scope(root)
            row = records.new_checkpoint(scope, self.job_id)
            records.write_scope(scope, self.key)
            records.write_checkpoint(row, self.key)
            path = records._path("checkpoint", self.job_id)
            real_open = records.open_receipt
            swapped = []

            def open_previous(target):
                fd = real_open(target)
                if target == path and not swapped:
                    swapped.append(True)
                    updated = {**row, "phase": "root_handoff"}
                    records.write_checkpoint(updated, self.key)
                return fd

            with patch.object(records, "open_receipt", open_previous):
                previous = records.read_checkpoint(self.job_id, self.key)
            self.assertEqual(previous, row)
            self.assertEqual(records.read_checkpoint(self.job_id, self.key)["phase"], "root_handoff")
