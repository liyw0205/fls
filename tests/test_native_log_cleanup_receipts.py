import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app
from tests import test_native_log_cleanup


class NativeLogCleanupReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    observation_id = "b" * 32
    log = test_native_log_cleanup.NativeLogCleanupTests.log
    preview = test_native_log_cleanup.NativeLogCleanupTests.preview
    headers = {"X-Token": TOKEN}

    def write_headers(self, app):
        return {**self.headers, "X-FLS-Installation": app.config["NATIVE_INSTALLATION"]["installation_id"]}

    def body(self, preview):
        return {"request_id": self.request_id, "preview_id": preview["preview_id"],
                "digest": preview["digest"], "record_result": True}

    def original(self, app, request_id=None):
        response = app.test_client().get("/api/logs/cleanup/action-requests/" + (request_id or self.request_id), headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json["receipt"]

    def reconcile(self, app, request_id=None):
        return app.test_client().post("/api/logs/cleanup/requests/" + self.request_id + "/reconcile",
            json={"request_id": request_id or self.observation_id, "record_result": True}, headers=self.write_headers(app))

    def test_confirmed_delete_replay_uses_original_only_and_leaves_replacement(self):
        for selection in ("file", "group"):
            with self.subTest(selection=selection), isolated_app() as (app, root):
                from fls_manager import log_cleanup
                path = self.log(root)
                client = app.test_client()
                preview = self.preview(client, path) if selection == "file" else self.preview(client, groups=["Alpha"])
                body = self.body(preview)
                response = client.post("/api/logs/cleanup", json=body, headers=self.write_headers(app))
                self.assertEqual(response.status_code, 200, response.json)
                receipt = self.original(app)
                self.assertEqual(receipt["counts"]["deleted"], 1)
                self.assertEqual((receipt["status"], receipt["code"]), ("completed", "delete_finished"))
                self.assertFalse(path.exists())
                self.log(root)
                for record in (root / ".log_cleanup").iterdir():
                    record.unlink()
                with patch.object(log_cleanup, "_read", side_effect=AssertionError("replay read mutable history")), \
                        patch.object(log_cleanup, "delete_log_file", side_effect=AssertionError("replay deleted")):
                    replay = client.post("/api/logs/cleanup", json=body, headers=self.write_headers(app))
                self.assertEqual(replay.status_code, 200, replay.json)
                self.assertEqual(replay.json["receipt"], receipt)
                self.assertTrue(path.exists())
                conflict = client.post("/api/logs/cleanup", json={**body, "digest": "f" * 64}, headers=self.write_headers(app))
                self.assertEqual(conflict.status_code, 409)

    def test_partial_delete_evidence_preserves_each_direct_status(self):
        with isolated_app() as (app, root):
            from fls_manager.log_access import file_version, open_log_file
            paths = [self.log(root, name + ".log") for name in ("a", "b", "c", "d")]
            client = app.test_client()
            preview = self.preview(client, files=[{"filename": p.name, "version": file_version(p.lstat())} for p in paths])
            paths[2].unlink()
            paths[3].write_bytes(b"changed")
            with open_log_file(paths[1], "ab"):
                response = client.post("/api/logs/cleanup", json=self.body(preview), headers=self.write_headers(app))
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(self.original(app)["counts"], dict(deleted=1, missing=1, busy=1, conflict=1, failed=0, unknown=0))

    def test_reservation_binding_and_initialization_failure_never_delete(self):
        for stage in ("prepare", "bind", "initialize", "capacity"):
            with self.subTest(stage=stage), isolated_app() as (app, root):
                from fls_manager import log_cleanup, log_cleanup_actions as actions
                path = self.log(root)
                client = app.test_client()
                preview = self.preview(client, path)
                real_write = actions._write

                def failure(row, key):
                    if (stage == "prepare" or stage == "bind" and row["cleanup_id"] is not None
                            or stage == "initialize" and row["items"] is not None):
                        raise OSError("fixture")
                    return real_write(row, key)

                with patch.object(actions, "_write", side_effect=failure), patch.object(actions, "MAX_RECORDS", 0 if stage == "capacity" else 4096), \
                        patch.object(log_cleanup, "delete_log_file", side_effect=AssertionError("deleted before evidence ready")):
                    response = client.post("/api/logs/cleanup", json=self.body(preview), headers=self.write_headers(app))
                self.assertEqual(response.status_code, 503, response.json)
                self.assertTrue(path.exists())
                self.assertFalse((root / ".log_cleanup" / ("request-" + self.request_id + ".json")).exists())

    def test_per_item_save_failure_stops_later_deletions_and_replay_does_not_resume(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup_actions as actions
            paths = [self.log(root, name + ".log") for name in ("a", "b")]
            client = app.test_client()
            body = self.body(self.preview(client, groups=["Alpha"]))
            real_record = actions.record
            with patch.object(actions, "record", side_effect=actions.CleanupActionError()) as save:
                response = client.post("/api/logs/cleanup", json=body, headers=self.write_headers(app))
            self.assertEqual(response.status_code, 503, response.json)
            self.assertEqual(save.call_count, 1)
            self.assertFalse(paths[0].exists())
            self.assertTrue(paths[1].exists())
            self.assertEqual(self.original(app)["counts"]["unknown"], 2)
            self.log(root, "a.log")
            with patch.object(actions, "record", wraps=real_record) as no_resume:
                replay = client.post("/api/logs/cleanup", json=body, headers=self.write_headers(app))
            self.assertEqual(replay.status_code, 200)
            no_resume.assert_not_called()
            self.assertTrue(all(p.exists() for p in paths))

    def test_mutable_save_failure_keeps_direct_evidence_and_observation_independent(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup
            path = self.log(root)
            client = app.test_client()
            body = self.body(self.preview(client, path))
            real_write = log_cleanup._write

            def fail_final(kind, row):
                if kind == "request" and row["items"][0]["status"] == "deleted":
                    raise OSError("fixture")
                return real_write(kind, row)

            with patch.object(log_cleanup, "_write", side_effect=fail_final):
                response = client.post("/api/logs/cleanup", json=body, headers=self.write_headers(app))
            self.assertEqual(response.status_code, 503, response.json)
            original = self.original(app)
            self.assertEqual(original["status"], "unknown")
            self.assertEqual(original["counts"]["deleted"], 1)
            record = root / ".log_cleanup_requests" / (self.request_id + ".json")
            before = record.read_bytes()
            with patch.object(log_cleanup, "delete_log_file", side_effect=AssertionError("observation deleted")):
                observation = self.reconcile(app)
            self.assertEqual(observation.status_code, 200, observation.json)
            self.assertEqual(self.original(app, self.observation_id)["counts"], dict(missing=1, conflict=0, unknown=0, skipped=0))
            self.assertEqual(record.read_bytes(), before)
            self.assertFalse(path.exists())

    def test_observation_skips_known_and_records_only_current_unknown_targets(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup, log_cleanup_actions as actions
            paths = [self.log(root, name + ".log") for name in ("a", "b", "c")]
            client = app.test_client()
            body = self.body(self.preview(client, groups=["Alpha"]))
            real_record = actions.record

            def interrupt(context, index, status):
                if index == 1:
                    raise actions.CleanupActionError()
                return real_record(context, index, status)

            with patch.object(actions, "record", side_effect=interrupt):
                self.assertEqual(client.post("/api/logs/cleanup", json=body, headers=self.write_headers(app)).status_code, 503)
            # a was fully recorded, b was unlinked without saved evidence, c was untouched.
            self.assertFalse(paths[0].exists())
            self.assertFalse(paths[1].exists())
            self.assertTrue(paths[2].exists())
            self.log(root, "c.log").write_bytes(b"replacement")
            record = root / ".log_cleanup_requests" / (self.request_id + ".json")
            before = record.read_bytes()
            with patch.object(log_cleanup, "delete_log_file", side_effect=AssertionError("observation deleted")):
                response = self.reconcile(app)
            self.assertEqual(response.status_code, 200, response.json)
            receipt = self.original(app, self.observation_id)
            self.assertEqual(receipt["counts"], dict(missing=1, conflict=1, unknown=0, skipped=1))
            self.assertEqual(receipt["code"], "observation_finished")
            self.assertEqual(record.read_bytes(), before)
            with patch.object(log_cleanup, "_read", side_effect=AssertionError("duplicate observed again")):
                replay = self.reconcile(app)
            self.assertEqual(replay.json["receipt"], receipt)

    def test_old_request_cannot_be_used_to_backfill_original_evidence(self):
        with isolated_app() as (app, root):
            path = self.log(root)
            client = app.test_client()
            body = self.body(self.preview(client, path))
            legacy = {key: value for key, value in body.items() if key != "record_result"}
            self.assertEqual(client.post("/api/logs/cleanup", json=legacy, headers=self.headers).status_code, 200)
            self.log(root)
            response = client.post("/api/logs/cleanup", json=body, headers=self.write_headers(app))
            self.assertEqual(response.status_code, 200, response.json)
            receipt = self.original(app)
            self.assertEqual(receipt["status"], "unknown")
            self.assertIsNone(receipt["counts"])
            self.assertTrue(path.exists())

    def test_terminal_save_failure_keeps_unknown_and_never_replays(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup_actions as actions
            path = self.log(root)
            client = app.test_client()
            body = self.body(self.preview(client, path))
            with patch.object(actions, "finish", side_effect=actions.CleanupActionError()):
                response = client.post("/api/logs/cleanup", json=body, headers=self.write_headers(app))
            self.assertEqual(response.status_code, 503, response.json)
            self.assertFalse(path.exists())
            self.assertEqual(self.original(app)["status"], "unknown")
            self.log(root)
            self.assertEqual(client.post("/api/logs/cleanup", json=body, headers=self.write_headers(app)).status_code, 200)
            self.assertTrue(path.exists())

    def test_invalid_new_protocol_never_reserves_or_falls_back(self):
        for change in ("flag", "extra", "query", "installation", "id", "preview", "digest"):
            with self.subTest(change=change), isolated_app() as (app, root):
                path = self.log(root)
                client = app.test_client()
                body = self.body(self.preview(client, path))
                headers, endpoint = self.write_headers(app), "/api/logs/cleanup"
                if change == "flag":
                    body["record_result"] = 1
                elif change == "extra":
                    body["extra"] = True
                elif change == "query":
                    endpoint += "?current=1"
                elif change == "installation":
                    headers.pop("X-FLS-Installation")
                else:
                    body[{"id": "request_id", "preview": "preview_id", "digest": "digest"}[change]] = "invalid"
                self.assertEqual(client.post(endpoint, json=body, headers=headers).status_code, 400)
                self.assertFalse((root / ".log_cleanup_requests").exists())
                self.assertTrue(path.exists())

    def test_restore_and_installation_guards_precede_reservation(self):
        with isolated_app() as (app, root):
            from fls_manager.backup_lease import release_process_lease, try_process_lease
            path = self.log(root)
            client = app.test_client()
            body = self.body(self.preview(client, path))
            headers = self.write_headers(app)
            denied = app.test_client().post("/api/logs/cleanup", json=body)
            self.assertEqual(denied.status_code, 400)  # CSRF guard runs before authentication.
            self.assertIn("CSRF", denied.json["msg"])
            self.assertEqual(app.test_client().get("/api/logs/cleanup/action-requests/" + self.request_id).status_code, 401)
            self.assertEqual(client.post("/api/logs/cleanup", json=body, headers={**headers, "X-FLS-Installation": "f" * 32}).status_code, 409)
            lease = try_process_lease(root / ".backup_native_restore.lock")
            self.assertIsNotNone(lease)
            try:
                self.assertEqual(client.post("/api/logs/cleanup", json=body, headers=headers).status_code, 503)
            finally:
                release_process_lease(lease)
            self.assertFalse((root / ".log_cleanup_requests").exists())
            self.assertTrue(path.exists())

    def test_concurrent_duplicate_requests_unlink_only_once(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup
            path = self.log(root)
            body = self.body(self.preview(app.test_client(), path))
            headers = self.write_headers(app)
            with patch.object(log_cleanup, "delete_log_file", wraps=log_cleanup.delete_log_file) as unlink:
                with ThreadPoolExecutor(max_workers=3) as pool:
                    responses = list(pool.map(lambda _: app.test_client().post("/api/logs/cleanup", json=body, headers=headers), range(3)))
            self.assertTrue(all(response.status_code == 200 for response in responses), [r.json for r in responses])
            self.assertEqual(unlink.call_count, 1)
            self.assertEqual(self.original(app)["counts"]["deleted"], 1)

    def test_missing_and_expired_targets_are_rejected_without_side_effects(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup
            path = self.log(root)
            client = app.test_client()
            preview = self.preview(client, path)
            with patch.object(log_cleanup.time, "time", return_value=preview["expires_at"] + 1):
                response = client.post("/api/logs/cleanup", json=self.body(preview), headers=self.write_headers(app))
            self.assertEqual(response.status_code, 409, response.json)
            receipt = self.original(app)
            self.assertEqual((receipt["state"], receipt["status"], receipt["code"]), ("recorded", "rejected", "preview_expired"))
            self.assertTrue(path.exists())
            response = self.reconcile(app)
            self.assertEqual(response.status_code, 404, response.json)
            receipt = self.original(app, self.observation_id)
            self.assertEqual((receipt["status"], receipt["code"]), ("rejected", "not_found"))

    def test_worker_exit_before_or_after_unlink_keeps_unknown_and_never_resumes(self):
        for phase in ("before", "after"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                paths = [self.log(root, name + ".log") for name in ("a", "b")]
                body = self.body(self.preview(app.test_client(), groups=["Alpha"]))
                code = (
                    "import json,os\nfrom unittest.mock import patch\n"
                    "from fls_manager.app import create_app\n"
                    "from fls_manager import log_cleanup_actions as actions\n"
                    "from fls_manager.log_access import LogAccess\n"
                    "with patch('fls_manager.app.dispatch_frontend_open_event'):\n app=create_app()\n"
                    "target,method=(LogAccess,'unlink') if os.environ['CLEANUP_PHASE']=='before' else (actions,'record')\n"
                    "with patch.object(target,method,side_effect=lambda *args,**kwargs:os._exit(42)):\n"
                    " app.test_client().post('/api/logs/cleanup',json=json.loads(os.environ['CLEANUP_BODY']),"
                    "headers={'X-Token':os.environ['FLS_TOKEN'],'X-FLS-Installation':app.config['NATIVE_INSTALLATION']['installation_id']})\n"
                )
                result = subprocess.run([sys.executable, "-u", "-c", code], capture_output=True, timeout=15,
                    env={**os.environ, "CLEANUP_PHASE": phase, "CLEANUP_BODY": json.dumps(body)})
                self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
                self.assertEqual(paths[0].exists(), phase == "before")
                self.assertTrue(paths[1].exists())
                receipt = self.original(app)
                self.assertEqual((receipt["status"], receipt["counts"]["unknown"]), ("unknown", 2))
                record = root / ".log_cleanup_requests" / (self.request_id + ".json")
                before = record.read_bytes()
                observed = self.reconcile(app)
                self.assertEqual(observed.status_code, 200, observed.json)
                observation = self.original(app, self.observation_id)
                self.assertEqual(observation["counts"], dict(missing=0 if phase == "before" else 1,
                    conflict=0, unknown=2 if phase == "before" else 1, skipped=0))
                self.assertEqual((observation["state"], observation["status"], observation["code"]), ("recorded", "unknown", "observation_unknown"))
                self.assertEqual(record.read_bytes(), before)
                self.log(root, "a.log")
                replay = app.test_client().post("/api/logs/cleanup", json=body, headers=self.write_headers(app))
                self.assertEqual(replay.status_code, 200, replay.json)
                self.assertEqual(replay.json["receipt"], receipt)
                self.assertTrue(all(p.exists() for p in paths))

    def test_observation_save_failures_do_not_change_original_or_delete(self):
        for phase in ("initialize", "record", "finish"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager import log_cleanup, log_cleanup_actions as actions
                self.log(root)
                body = self.body(self.preview(app.test_client(), groups=["Alpha"]))
                with patch.object(actions, "record", side_effect=actions.CleanupActionError()):
                    self.assertEqual(app.test_client().post("/api/logs/cleanup", json=body, headers=self.write_headers(app)).status_code, 503)
                record = root / ".log_cleanup_requests" / (self.request_id + ".json")
                before = record.read_bytes()
                with patch.object(actions, phase, side_effect=actions.CleanupActionError()), \
                        patch.object(log_cleanup, "delete_log_file", side_effect=AssertionError("observation deleted")):
                    response = self.reconcile(app)
                self.assertEqual(response.status_code, 503, response.json)
                receipt = self.original(app, self.observation_id)
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(record.read_bytes(), before)
                self.assertEqual(self.reconcile(app).status_code, 200)
                self.assertEqual(self.original(app, self.observation_id), receipt)

    def test_observation_requires_separate_id_and_rejects_malformed_fields(self):
        with isolated_app() as (app, root):
            for body in ({"request_id": self.request_id, "record_result": True},
                         {"request_id": self.observation_id, "record_result": False},
                         {"request_id": self.observation_id, "record_result": True, "extra": 1}):
                with self.subTest(body=body):
                    response = app.test_client().post("/api/logs/cleanup/requests/" + self.request_id + "/reconcile",
                        json=body, headers=self.write_headers(app))
                    self.assertEqual(response.status_code, 400, response.json)
            self.assertFalse((root / ".log_cleanup_requests").exists())

    def test_mutable_initial_or_intent_failure_stops_all_deletions(self):
        for stage in ("initial", "intent"):
            with self.subTest(stage=stage), isolated_app() as (app, root):
                from fls_manager import log_cleanup
                paths = [self.log(root, name + ".log") for name in ("a", "b")]
                body = self.body(self.preview(app.test_client(), groups=["Alpha"]))
                real_write = log_cleanup._write

                def failure(kind, row):
                    if kind == "request" and (stage == "initial" or "deleting" in [item["status"] for item in row["items"]]):
                        raise OSError("fixture")
                    return real_write(kind, row)

                with patch.object(log_cleanup, "_write", side_effect=failure):
                    response = app.test_client().post("/api/logs/cleanup", json=body, headers=self.write_headers(app))
                self.assertEqual(response.status_code, 503, response.json)
                self.assertTrue(all(path.exists() for path in paths))
                self.assertEqual(self.original(app)["counts"]["unknown"], 2)
                self.assertEqual(app.test_client().post("/api/logs/cleanup", json=body, headers=self.write_headers(app)).status_code, 200)
                self.assertTrue(all(path.exists() for path in paths))

    def test_action_capabilities_are_constant_readonly_and_authenticated(self):
        with isolated_app() as (app, root):
            from fls_manager import log_cleanup, log_cleanup_actions as actions
            endpoint = "/api/logs/cleanup/action-capabilities"
            self.assertEqual(app.test_client().get(endpoint).status_code, 401)
            with patch.object(actions, "prepare", side_effect=AssertionError("capability reserved")), \
                    patch.object(actions, "original_result", side_effect=AssertionError("capability read receipt")), \
                    patch.object(log_cleanup, "_read", side_effect=AssertionError("capability read mutable state")), \
                    patch.object(log_cleanup, "reconcile_cleanup", side_effect=AssertionError("capability observed")), \
                    patch.object(log_cleanup, "delete_log_file", side_effect=AssertionError("capability deleted")):
                response = app.test_client().get(endpoint, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json, {"ok": True, "capabilities": {
                "version": 1, "original_results": True, "actions": ["delete", "reconcile"],
                "max_records": 4096, "max_record_bytes": 16384, "max_items": 200, "automatic_expiry": False}})
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            self.assertFalse((root / ".log_cleanup_requests").exists())
            self.assertFalse((root / ".log_cleanup_requests.lock").exists())
            self.assertFalse((root / ".log_cleanup").exists())

    def test_action_capabilities_reject_query_replacement_and_restore(self):
        with isolated_app() as (app, root):
            from fls_manager.backup_lease import release_process_lease, try_process_lease
            endpoint = "/api/logs/cleanup/action-capabilities"
            self.assertEqual(app.test_client().get(endpoint + "?current=1", headers=self.headers).status_code, 400)
            self.assertEqual(app.test_client().get(endpoint, headers={**self.headers, "X-FLS-Installation": "f" * 32}).status_code, 409)
            lease = try_process_lease(root / ".backup_native_restore.lock")
            self.assertIsNotNone(lease)
            try:
                self.assertEqual(app.test_client().get(endpoint, headers=self.headers).status_code, 503)
            finally:
                release_process_lease(lease)
            self.assertFalse((root / ".log_cleanup_requests").exists())
