import json
import os
import unittest
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class ScriptTransferReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    job_id = "b" * 32

    def test_missing_query_and_complete_capability_are_readonly_and_authenticated(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            endpoint = "/api/scripts/transfer-action-requests/" + self.request_id
            self.assertEqual(client.get(endpoint).status_code, 401)
            result = client.get(endpoint, headers={"X-Token": TOKEN})
            self.assertEqual(result.status_code, 404)
            self.assertEqual(result.headers.get("Cache-Control"), "no-store")
            self.assertFalse((root / ".script_transfer_requests").exists())
            capability = client.get("/api/scripts/transfer-action-capabilities", headers={"X-Token": TOKEN})
            self.assertEqual(capability.status_code, 200, capability.json)
            self.assertEqual(capability.json, {"ok": True, "capabilities": {"version": 1, "original_results": True,
                "transports": ["file", "repo", "import"], "actions": ["start", "cancel"],
                "max_records": 4096, "max_record_bytes": 16384, "automatic_expiry": False}})
            self.assertFalse((root / ".script_transfer_requests").exists())

    def test_original_result_is_independent_and_final_receipt_is_immutable(self):
        with isolated_app() as (app, root):
            from fls_manager import script_transfer_actions as actions
            key = app.secret_key
            context, created = actions.prepare(self.request_id, "file", "start",
                                               {"url": "https://private.invalid/file", "path": "private.py"}, key)
            self.assertTrue(created)
            actions.bind_job(context, self.job_id)
            self.assertEqual(actions.original_result(self.request_id, key)["state"], "unknown")
            actions.finish(context, "completed", "published")
            path = root / ".script_transfer_requests" / (self.request_id + ".json")
            raw = path.read_bytes()
            self.assertNotIn(b"private", raw)
            for module in ("native_pull", "native_repo_pull", "native_import"):
                with patch("fls_manager.routes.scripts." + module + "._ensure_loaded",
                           side_effect=AssertionError("query read mutable history")):
                    result = app.test_client().get("/api/scripts/transfer-action-requests/" + self.request_id,
                                                   headers={"X-Token": TOKEN})
                self.assertEqual(result.status_code, 200, result.json)
                self.assertEqual(result.json["receipt"], {"request_id": self.request_id,
                    "kind": "script_transfer", "transport": "file", "action": "start", "state": "recorded",
                    "status": "completed", "job_id": self.job_id, "code": "published"})
            duplicate, created = actions.prepare(self.request_id, "file", "start",
                {"url": "https://private.invalid/file", "path": "private.py"}, key)
            self.assertFalse(created)
            self.assertEqual(duplicate.row["status"], "completed")
            with self.assertRaises(actions.TransferActionError):
                actions.finish(context, "unknown", "publish_unknown")
            with self.assertRaises(actions.TransferActionError) as conflict:
                actions.prepare(self.request_id, "repo", "start", {}, key)
            self.assertEqual(conflict.exception.status, 409)
            self.assertEqual(path.read_bytes(), raw)

    def test_capacity_and_racing_reservations_never_evict_or_reuse_existing_ids(self):
        with isolated_app() as (app, root):
            from fls_manager import script_transfer_actions as actions
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: actions.prepare(self.request_id, "file", "start", {}, app.secret_key), range(4)))
            self.assertEqual(sum(created for _, created in results), 1)
            with patch.object(actions, "MAX_RECORDS", 1):
                with self.assertRaises(actions.TransferActionError) as full:
                    actions.prepare("c" * 32, "import", "start", {}, app.secret_key)
                self.assertEqual(full.exception.code, "transfer_receipts_full")
                self.assertFalse(actions.prepare(self.request_id, "file", "start", {}, app.secret_key)[1])
            self.assertEqual(len(list((root / ".script_transfer_requests").glob("*.json"))), 1)

    def test_invalid_or_contradictory_records_fail_closed_without_changing_bytes(self):
        for mutation in ("duplicate", "signature", "oversize", "contradictory", "symlink"):
            with self.subTest(mutation=mutation), isolated_app() as (app, root):
                from fls_manager import script_transfer_actions as actions
                context, _ = actions.prepare(self.request_id, "file", "start", {}, app.secret_key)
                path = root / ".script_transfer_requests" / (self.request_id + ".json")
                if mutation == "duplicate":
                    path.write_bytes(b'{"version":1,' + path.read_bytes()[1:])
                elif mutation == "signature":
                    row = json.loads(path.read_bytes())
                    row["signature"] = "0" * 64
                    path.write_text(json.dumps(row), encoding="utf-8")
                elif mutation == "oversize":
                    path.write_bytes(b" " * (actions.MAX_RECORD_BYTES + 1))
                elif mutation == "contradictory":
                    with self.assertRaises(actions.TransferActionError):
                        actions.finish(context, "completed", "download_failed")
                    continue
                else:
                    if os.name == "nt":
                        continue
                    other = root / "unrelated.json"
                    path.rename(other)
                    path.symlink_to(other)
                before = path.read_bytes()
                with self.assertRaises(actions.TransferActionError) as invalid:
                    actions.original_result(self.request_id, app.secret_key)
                self.assertEqual(invalid.exception.status, 503)
                self.assertEqual(path.read_bytes(), before)

    def test_separate_processes_share_capacity_lock_and_restart_query_does_not_write(self):
        with isolated_app() as (app, root):
            command = [sys.executable, "-c", (
                "import json\n"
                "from fls_manager.script_transfer_actions import prepare\n"
                "context,created=prepare('a'*32,'repo','start',{'fixture':True},'route-component-secret')\n"
                "print(json.dumps({'created':created,'request_id':context.row['request_id']}))\n"
            )]
            workers = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
            try:
                results = []
                for worker in workers:
                    output, error = worker.communicate(timeout=8)
                    self.assertEqual(worker.returncode, 0, error)
                    results.append(json.loads(output))
                self.assertEqual(sum(row["created"] for row in results), 1)
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                    worker.communicate()
            from fls_manager import script_transfer_actions as actions
            raw = (root / ".script_transfer_requests" / (self.request_id + ".json")).read_bytes()
            with patch.object(actions, "_locked", side_effect=AssertionError("GET acquired write lock")), \
                    patch.object(actions, "_write", side_effect=AssertionError("GET wrote receipt")):
                receipt = actions.original_result(self.request_id, app.secret_key)
            self.assertEqual(receipt["status"], "unknown")
            self.assertEqual((root / ".script_transfer_requests" / (self.request_id + ".json")).read_bytes(), raw)

    def test_restore_busy_and_installation_mismatch_do_not_change_original_records(self):
        with isolated_app() as (app, root):
            from fls_manager import script_transfer_actions as actions
            from fls_manager.backup_lease import try_process_lease, release_process_lease
            context, _ = actions.prepare(self.request_id, "file", "start", {}, app.secret_key)
            path = root / ".script_transfer_requests" / (self.request_id + ".json")
            raw = path.read_bytes()
            endpoint = "/api/scripts/transfer-action-requests/" + self.request_id
            client = app.test_client()
            mismatch = client.get(endpoint, headers={"X-Token": TOKEN, "X-FLS-Installation": "f" * 32})
            self.assertEqual(mismatch.status_code, 409, mismatch.json)
            lease = try_process_lease(root / ".backup_native_restore.lock")
            self.assertIsNotNone(lease)
            try:
                result = client.get(endpoint, headers={"X-Token": TOKEN})
                self.assertEqual(result.status_code, 503, result.json)
                self.assertEqual(result.headers.get("Cache-Control"), "no-store")
            finally:
                release_process_lease(lease)
            self.assertEqual(path.read_bytes(), raw)
