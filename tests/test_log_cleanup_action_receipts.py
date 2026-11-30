import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app


class LogCleanupActionReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    cleanup_id = "b" * 32
    endpoint = "/api/logs/cleanup/action-requests/" + request_id
    headers = {"X-Token": TOKEN}

    def test_missing_get_is_authenticated_readonly_and_does_not_create_storage(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            self.assertEqual(client.get(self.endpoint).status_code, 401)
            response = client.get(self.endpoint, headers=self.headers)
            self.assertEqual(response.status_code, 404, response.json)
            self.assertEqual(response.json, {"ok": False, "code": "cleanup_receipt_missing"})
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            self.assertFalse((root / ".log_cleanup_requests").exists())
            self.assertFalse((root / ".log_cleanup_requests.lock").exists())

    def test_delete_counts_only_direct_evidence_and_hides_all_private_input(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup_actions as actions
            context, created = actions.prepare(self.request_id, "delete", {"private-filename": "private-path"}, app.secret_key)
            self.assertTrue(created)
            actions.bind(context, self.request_id)
            actions.initialize(context, 3)
            actions.record(context, 0, "deleted")
            receipt = actions.original_result(self.request_id, app.secret_key)
            self.assertEqual(receipt, {"request_id": self.request_id, "kind": "log_cleanup", "action": "delete",
                "state": "unknown", "status": "unknown", "cleanup_id": self.request_id, "code": "interrupted",
                "counts": dict(deleted=1, missing=0, busy=0, conflict=0, failed=0, unknown=2)})
            actions.record(context, 1, "busy")
            actions.record(context, 2, "missing")
            actions.finish(context)
            final = app.test_client().get(self.endpoint, headers=self.headers)
            self.assertEqual(final.status_code, 200, final.json)
            self.assertEqual(final.json["receipt"]["status"], "completed")
            self.assertEqual(final.json["receipt"]["code"], "delete_finished")
            raw = (root / ".log_cleanup_requests" / (self.request_id + ".json")).read_bytes()
            self.assertNotIn(b"private", raw)
            self.assertNotIn(app.secret_key.encode(), raw)
            self.assertEqual(set(final.json["receipt"]), {
                "request_id", "kind", "action", "state", "status", "cleanup_id", "code", "counts"})

    def test_reconcile_is_independent_and_never_changes_original_delete(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup_actions as actions
            original, _ = actions.prepare(self.cleanup_id, "delete", {}, app.secret_key)
            actions.bind(original, self.cleanup_id)
            actions.initialize(original, 2)
            actions.record(original, 0, "deleted")
            original_path = root / ".log_cleanup_requests" / (self.cleanup_id + ".json")
            before = original_path.read_bytes()
            context, _ = actions.prepare(self.request_id, "reconcile", {"cleanup_id": self.cleanup_id}, app.secret_key)
            actions.bind(context, self.cleanup_id)
            actions.initialize(context, 2)
            actions.record(context, 0, "skipped")
            actions.record(context, 1, "missing")
            actions.finish(context)
            receipt = actions.original_result(self.request_id, app.secret_key)
            self.assertEqual(receipt["counts"], dict(missing=1, conflict=0, unknown=0, skipped=1))
            self.assertEqual(receipt["code"], "observation_finished")
            self.assertEqual(original_path.read_bytes(), before)
            self.assertEqual(actions.original_result(self.cleanup_id, app.secret_key)["counts"]["unknown"], 1)

    def test_explicit_unknown_is_final_evidence_not_permission_to_overwrite(self):
        for action in ("delete", "reconcile"):
            with self.subTest(action=action), isolated_app() as (app, root):
                from fls_manager import log_cleanup_actions as actions
                context, _ = actions.prepare(self.request_id, action, {}, app.secret_key)
                actions.bind(context, self.request_id if action == "delete" else self.cleanup_id)
                actions.initialize(context, 1)
                actions.record(context, 0, "unknown")
                with self.assertRaises(actions.CleanupActionError):
                    actions.record(context, 0, "missing")
                actions.finish(context)
                receipt = actions.original_result(self.request_id, app.secret_key)
                self.assertEqual((receipt["state"], receipt["status"]), ("recorded", "unknown"))
                self.assertEqual(receipt["counts"]["unknown"], 1)
                self.assertEqual(receipt["code"], "deletion_unknown" if action == "delete" else "observation_unknown")

    def test_final_result_duplicate_input_and_changed_input_are_distinct(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup_actions as actions
            context, _ = actions.prepare(self.request_id, "delete", {"digest": "private-digest"}, app.secret_key)
            actions.bind(context, self.request_id)
            actions.initialize(context, 1)
            actions.record(context, 0, "deleted")
            actions.finish(context)
            path = root / ".log_cleanup_requests" / (self.request_id + ".json")
            before = path.read_bytes()
            duplicate, created = actions.prepare(self.request_id, "delete", {"digest": "private-digest"}, app.secret_key)
            self.assertFalse(created)
            self.assertEqual(duplicate.row, context.row)
            for action, data in (("delete", {}), ("reconcile", {"digest": "private-digest"})):
                with self.subTest(action=action), self.assertRaises(actions.CleanupActionError) as rejected:
                    actions.prepare(self.request_id, action, data, app.secret_key)
                self.assertEqual(rejected.exception.status, 409)
            with self.assertRaises(actions.CleanupActionError):
                actions.finish(context)
            self.assertEqual(path.read_bytes(), before)

    def test_invalid_transitions_never_claim_success(self):
        for operation in ("unbound", "wrong_bind", "same_reconcile", "zero", "boolean", "oversize", "early_finish", "index", "wrong_status"):
            with self.subTest(operation=operation), isolated_app() as (app, root):
                from fls_manager import log_cleanup_actions as actions
                context, _ = actions.prepare(self.request_id, "reconcile" if operation == "same_reconcile" else "delete", {}, app.secret_key)
                with self.assertRaises(actions.CleanupActionError):
                    if operation == "unbound":
                        actions.initialize(context, 1)
                    elif operation in ("wrong_bind", "same_reconcile"):
                        actions.bind(context, self.cleanup_id if operation == "wrong_bind" else self.request_id)
                    else:
                        actions.bind(context, self.request_id)
                        if operation in ("zero", "boolean", "oversize"):
                            actions.initialize(context, {"zero": 0, "boolean": True, "oversize": 201}[operation])
                        else:
                            actions.initialize(context, 1)
                            if operation == "early_finish":
                                actions.finish(context)
                            else:
                                actions.record(context, 1 if operation == "index" else 0, "skipped" if operation == "wrong_status" else "deleted")
                self.assertEqual(actions.original_result(self.request_id, app.secret_key)["status"], "unknown")

    def test_query_ignores_mutable_requests_logs_and_writer_locks(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup, log_cleanup_actions as actions
            context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
            actions.bind(context, self.request_id)
            actions.initialize(context, 1)
            actions.record(context, 0, "deleted")
            actions.finish(context)
            path = root / ".log_cleanup_requests" / (self.request_id + ".json")
            before = path.read_bytes()
            with patch.object(actions, "_locked", side_effect=AssertionError("GET acquired writer lock")), \
                    patch.object(actions, "_write", side_effect=AssertionError("GET wrote")), \
                    patch.object(log_cleanup, "get_cleanup_request", side_effect=AssertionError("GET read mutable request")), \
                    patch.object(log_cleanup, "reconcile_cleanup", side_effect=AssertionError("GET reconciled")), \
                    patch.object(log_cleanup, "delete_log_file", side_effect=AssertionError("GET unlinked")):
                response = app.test_client().get(self.endpoint, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(path.read_bytes(), before)

    def test_capacity_persistence_failure_and_corruption_never_replace_records(self):
        for failure in ("capacity", "initial", "update", "corrupt"):
            with self.subTest(failure=failure), isolated_app() as (app, root):
                from fls_manager import log_cleanup_actions as actions
                path = root / ".log_cleanup_requests" / (self.request_id + ".json")
                if failure == "initial":
                    with patch.object(actions, "_write", side_effect=OSError("fixture")), self.assertRaises(actions.CleanupActionError):
                        actions.prepare(self.request_id, "delete", {}, app.secret_key)
                    self.assertFalse(path.exists())
                    continue
                context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
                if failure == "capacity":
                    with patch.object(actions, "MAX_RECORDS", 1):
                        self.assertFalse(actions.prepare(self.request_id, "delete", {}, app.secret_key)[1])
                        with self.assertRaises(actions.CleanupActionError) as full:
                            actions.prepare(self.cleanup_id, "delete", {}, app.secret_key)
                        self.assertEqual(full.exception.code, "cleanup_receipts_full")
                elif failure == "update":
                    before = path.read_bytes()
                    with patch.object(actions, "_write", side_effect=OSError("fixture")), self.assertRaises(actions.CleanupActionError):
                        actions.bind(context, self.request_id)
                    self.assertEqual(path.read_bytes(), before)
                    self.assertIsNone(context.row["cleanup_id"])
                else:
                    path.write_bytes(b"broken")
                    with self.assertRaises(actions.CleanupActionError):
                        actions.prepare(self.request_id, "delete", {}, app.secret_key)
                    self.assertEqual(path.read_bytes(), b"broken")
                    self.assertEqual(app.test_client().get(self.endpoint, headers=self.headers).status_code, 503)

    def test_concurrent_preparation_claims_once(self):
        with isolated_app() as (app, _root):
            from fls_manager import log_cleanup_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: actions.prepare(self.request_id, "delete", {}, app.secret_key)[1], range(4)))
            self.assertEqual(results.count(True), 1)

    def test_oversized_tampered_and_linked_records_fail_closed(self):
        for mutation in ("oversize", "signature", "hardlink", "symlink"):
            with self.subTest(mutation=mutation), isolated_app() as (app, root):
                from fls_manager import log_cleanup_actions as actions
                actions.prepare(self.request_id, "delete", {}, app.secret_key)
                path = root / ".log_cleanup_requests" / (self.request_id + ".json")
                if mutation == "oversize":
                    path.write_bytes(b" " * (actions.MAX_RECORD_BYTES + 1))
                elif mutation == "signature":
                    row = json.loads(path.read_bytes())
                    row["signature"] = "0" * 64
                    path.write_text(json.dumps(row), encoding="ascii")
                else:
                    try:
                        if mutation == "hardlink":
                            if not hasattr(os, "link"):
                                self.skipTest("platform has no hardlink API")
                            os.link(path, path.with_suffix(".alias"))
                        else:
                            path.rename(path.with_suffix(".target"))
                            path.symlink_to(path.with_suffix(".target"))
                    except OSError as exc:
                        self.skipTest("platform link permission: " + str(exc))
                self.assertEqual(app.test_client().get(self.endpoint, headers=self.headers).status_code, 503)

    def test_query_validates_identity_and_recovery_exclusion(self):
        with isolated_app() as (app, root):
            from fls_manager.backup_lease import release_process_lease, try_process_lease
            client = app.test_client()
            self.assertEqual(client.get(self.endpoint + "?reconcile=1", headers=self.headers).status_code, 400)
            self.assertEqual(client.get(self.endpoint, headers={**self.headers, "X-FLS-Installation": "f" * 32}).status_code, 409)
            lease = try_process_lease(root / ".backup_native_restore.lock")
            self.assertIsNotNone(lease)
            try:
                self.assertEqual(client.get(self.endpoint, headers=self.headers).status_code, 503)
            finally:
                release_process_lease(lease)
            self.assertFalse((root / ".log_cleanup_requests").exists())

    def test_separate_workers_claim_once_and_restart_query_stays_unknown(self):
        with isolated_app() as (app, root):
            command = [sys.executable, "-c", (
                "from fls_manager.log_cleanup_actions import prepare\n"
                "context,created=prepare('a'*32,'delete',{},'bulk-workflow-secret')\n"
                "print(int(created))\n")]
            workers = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
            try:
                claims = []
                for worker in workers:
                    output, error = worker.communicate(timeout=10)
                    self.assertEqual(worker.returncode, 0, error)
                    claims.append(int(output.strip()))
                self.assertEqual(sum(claims), 1)
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                    worker.communicate()
            response = app.test_client().get(self.endpoint, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["receipt"]["state"], "unknown")
            self.assertIsNone(response.json["receipt"]["counts"])
            self.assertEqual(len(list((root / ".log_cleanup_requests").glob("*.json"))), 1)

    def test_reader_keeps_original_object_during_atomic_publication(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup_actions as actions
            from fls_manager.receipt_io import open_receipt
            context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
            actions.bind(context, self.request_id)
            path = root / ".log_cleanup_requests" / (self.request_id + ".json")
            with os.fdopen(open_receipt(path), "rb") as reader:
                before = reader.read()
                actions.initialize(context, 1)
                actions.record(context, 0, "deleted")
                actions.finish(context)
                reader.seek(0)
                self.assertEqual(reader.read(), before)
            self.assertEqual(actions.original_result(self.request_id, app.secret_key)["counts"]["deleted"], 1)
            self.assertNotEqual(path.read_bytes(), before)

    def test_publication_failure_retains_previous_evidence_for_every_transition(self):
        for transition in ("bind", "initialize", "record", "finish"):
            with self.subTest(transition=transition), isolated_app() as (app, root):
                from fls_manager import log_cleanup_actions as actions
                context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
                if transition != "bind":
                    actions.bind(context, self.request_id)
                if transition in ("record", "finish"):
                    actions.initialize(context, 1)
                if transition == "finish":
                    actions.record(context, 0, "deleted")
                path = root / ".log_cleanup_requests" / (self.request_id + ".json")
                before = path.read_bytes()
                row_before = json.loads(json.dumps(context.row))
                with patch.object(actions, "publish_receipt", side_effect=OSError("fixture")), self.assertRaises(actions.CleanupActionError):
                    if transition == "bind":
                        actions.bind(context, self.request_id)
                    elif transition == "initialize":
                        actions.initialize(context, 1)
                    elif transition == "record":
                        actions.record(context, 0, "deleted")
                    else:
                        actions.finish(context)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(context.row, row_before)
                self.assertEqual(actions.original_result(self.request_id, app.secret_key)["status"], "unknown")
                self.assertEqual(list(path.parent.iterdir()), [path])

    def test_signed_contradictory_schemas_are_unavailable_and_preserved(self):
        mutations = (
            {"version": True}, {"request_id": "b" * 32}, {"action": "other"},
            {"cleanup_id": "b" * 32}, {"items": []}, {"items": ["deleted"]},
            {"state": "finished", "status": "completed", "code": "delete_finished"},
            {"cleanup_id": "a" * 32, "items": [None], "state": "finished", "status": "completed", "code": "delete_finished"},
            {"cleanup_id": "a" * 32, "items": ["skipped"]},
            {"cleanup_id": "a" * 32, "items": ["unknown"], "state": "finished", "status": "completed", "code": "delete_finished"},
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation), isolated_app() as (app, root):
                from fls_manager import log_cleanup_actions as actions
                context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
                row = {**context.row, **mutation}
                raw = actions._encoded({**row, "signature": actions._signature(row, app.secret_key, b"receipt")})
                path = root / ".log_cleanup_requests" / (self.request_id + ".json")
                path.write_bytes(raw)
                response = app.test_client().get(self.endpoint, headers=self.headers)
                self.assertEqual(response.status_code, 503, response.json)
                self.assertEqual(path.read_bytes(), raw)

    def test_stale_context_cannot_overwrite_new_evidence(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup_actions as actions
            context, _ = actions.prepare(self.request_id, "delete", {}, app.secret_key)
            actions.bind(context, self.request_id)
            actions.initialize(context, 2)
            duplicate, created = actions.prepare(self.request_id, "delete", {}, app.secret_key)
            self.assertFalse(created)
            actions.record(context, 0, "deleted")
            path = root / ".log_cleanup_requests" / (self.request_id + ".json")
            before = path.read_bytes()
            with self.assertRaises(actions.CleanupActionError) as stale:
                actions.record(duplicate, 1, "missing")
            self.assertEqual(stale.exception.status, 409)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(actions.original_result(self.request_id, app.secret_key)["counts"]["unknown"], 1)

    def test_bad_ids_do_not_create_storage(self):
        with isolated_app() as (app, root):
            for request_id in ("invalid", "A" * 32, "a" * 31, "a" * 33):
                with self.subTest(request_id=request_id):
                    response = app.test_client().get("/api/logs/cleanup/action-requests/" + request_id, headers=self.headers)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            self.assertFalse((root / ".log_cleanup_requests").exists())
            self.assertFalse((root / ".log_cleanup_requests.lock").exists())
