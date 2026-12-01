import copy
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from tests.test_notify_action_recovery import isolated_app
from tests.test_bulk_workflows import TOKEN
from tests import test_safe_source_update as source_tests


class NativeSourceJobsTests(unittest.TestCase):
    prefix = "/api/about/native/source-jobs"
    headers = {"X-Token": TOKEN}

    def wait(self, client, request_id):
        deadline = time.monotonic() + 15
        last = None
        while time.monotonic() < deadline:
            response = client.get(self.prefix + "/" + request_id, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            last = response.json["job"]
            if last["status"] not in ("accepted", "running") and not last["owner_active"]:
                return last
            time.sleep(0.02)
        self.fail("source job did not terminate: " + repr(last))

    def test_real_update_is_durable_and_same_id_never_switches_again(self):
        with isolated_app() as (app, root):
            git = source_tests.SafeSourceUpdateTests()
            before, after = git.repository(root)
            client = app.test_client()
            body = {"request_id": "a" * 32, "action": "update", "expected_head": before,
                    "target": after, "confirm": True}
            response = client.post(self.prefix, json=body, headers=self.headers)
            self.assertEqual(response.status_code, 202, response.json)
            job = self.wait(client, body["request_id"])
            self.assertEqual(job["status"], "succeeded")
            self.assertEqual(job["after"], after)
            self.assertFalse(job["runtime_applied"])
            self.assertFalse(job["resources_active"])
            git.git(root, "checkout", "-q", "--detach", before)
            response = client.post(self.prefix, json=body, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["job"]["status"], "succeeded")
            self.assertEqual(git.git(root, "rev-parse", "HEAD"), before)

    def test_empty_gets_do_not_create_storage_or_start_commands(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            before = {str(path.relative_to(root)) for path in root.rglob("*")}
            response = client.get(self.prefix, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json["items"], [])
            self.assertEqual(client.get(self.prefix + "/" + "a" * 32, headers=self.headers).status_code, 404)
            self.assertEqual(before, {str(path.relative_to(root)) for path in root.rglob("*")})

    def test_detail_separates_signed_checkpoint_from_current_owner_without_git_or_writes(self):
        with isolated_app() as (app, root):
            from fls_manager import source_jobs as jobs
            before, _ = source_tests.SafeSourceUpdateTests().repository(root)
            client = app.test_client()
            save = jobs._save

            def lose_terminal(row):
                if row["status"] == "succeeded":
                    raise OSError("effect completed but terminal checkpoint not saved")
                save(row)

            with patch.object(jobs, "_save", side_effect=lose_terminal):
                self.assertEqual(self.post(client, self.body(before)).status_code, 202)
                observed = self.wait(client, "a" * 32)
            self.assertEqual(observed["status"], "unknown")
            self.assertEqual(observed["checkpoint"], {"version": 1, "status": "running", "error_code": ""})
            snapshot = {path.name: path.read_bytes() for path in jobs.STORE.iterdir()}
            with patch.object(jobs.source_update.SourceOperation, "run_git", side_effect=AssertionError("GET ran Git")), \
                    patch.object(jobs, "_save", side_effect=AssertionError("GET saved a record")), \
                    patch.object(jobs.threading.Thread, "start", side_effect=AssertionError("GET dispatched")):
                for owner in (True, False):
                    with patch.object(jobs, "_held", return_value=owner):
                        response = client.get(self.prefix + "/" + "a" * 32, headers=self.headers)
                    self.assertEqual(response.status_code, 200, response.json)
                    job = response.json["job"]
                    self.assertEqual(job["checkpoint"], observed["checkpoint"])
                    self.assertEqual(job["status"], "running" if owner else "unknown")
                    self.assertEqual(job["events"][-1]["stage"], "refreshed")
                    self.assertEqual(job["after"], "")
                    self.assertFalse(job["runtime_applied"])
            self.assertEqual(snapshot, {path.name: path.read_bytes() for path in jobs.STORE.iterdir()})

    def body(self, before, after=None, request_id="a" * 32):
        return {"request_id": request_id, "action": "update" if after else "refresh",
                "expected_head": before, **({"target": after, "confirm": True} if after else {})}

    def post(self, client, body):
        return client.post(self.prefix, data=json.dumps(body), content_type="application/json", headers=self.headers)

    def test_refresh_history_and_log_are_bounded_and_only_observe(self):
        with isolated_app() as (app, root):
            from fls_manager import source_jobs as jobs
            git = source_tests.SafeSourceUpdateTests()
            before, _ = git.repository(root)
            client = app.test_client()
            for request_id in ("a" * 32, "b" * 32):
                self.assertEqual(self.post(client, self.body(before, request_id=request_id)).status_code, 202)
                self.assertEqual(self.wait(client, request_id)["status"], "succeeded")
            snapshot = {path.name: path.read_bytes() for path in jobs.STORE.iterdir()}
            with patch.object(jobs.source_update.SourceOperation, "run_git", side_effect=AssertionError("GET executed Git")):
                history = client.get(self.prefix + "?limit=1&offset=1", headers=self.headers)
                self.assertEqual(history.status_code, 200, history.json)
                self.assertEqual(history.json["total"], 2)
                self.assertEqual(len(history.json["items"]), 1)
                log = client.get(self.prefix + "/" + "a" * 32 + "/log", headers=self.headers)
                self.assertEqual(log.status_code, 200, log.json)
                self.assertEqual([event["stage"] for event in log.json["events"]],
                                 ["accepted", "fetching", "refreshed", "succeeded"])
                self.assertEqual(set(log.json), {"ok", "request_id", "status", "events", "error_code", "message"})
            self.assertEqual(history.headers["Cache-Control"], "no-store")
            self.assertEqual(snapshot, {path.name: path.read_bytes() for path in jobs.STORE.iterdir()})
            self.assertEqual(git.git(root, "rev-parse", "HEAD"), before)

    def test_changed_intent_and_full_capacity_never_evict_or_replay(self):
        with isolated_app() as (app, root):
            from fls_manager import source_jobs as jobs
            before, after = source_tests.SafeSourceUpdateTests().repository(root)
            client = app.test_client()
            body = self.body(before)
            self.assertEqual(self.post(client, body).status_code, 202)
            self.wait(client, body["request_id"])
            original = (jobs.STORE / ("request-" + body["request_id"] + ".json")).read_bytes()
            self.assertEqual(self.post(client, self.body(before, after)).status_code, 409)
            with patch.object(jobs, "MAX_RECORDS", 1):
                self.assertEqual(self.post(client, self.body(before, request_id="b" * 32)).status_code, 409)
                self.assertEqual(self.post(client, body).status_code, 200)
            self.assertEqual(original, (jobs.STORE / ("request-" + body["request_id"] + ".json")).read_bytes())

    def test_strict_request_query_json_and_size_validation(self):
        with isolated_app() as (app, root):
            from fls_manager import source_jobs as jobs
            client = app.test_client()
            body = self.body("a" * 40, "b" * 40)
            invalid = [None, [], {}, dict(body, confirm=1), dict(body, expected_head="a" * 7),
                       dict(body, target="main"), dict(body, extra=True), dict(body, request_id="../x"),
                       dict(body, action=[]), dict(body, target="B" * 40)]
            with patch.object(jobs.source_update, "SourceOperation", side_effect=AssertionError("invalid request dispatched")):
                for value in invalid:
                    with self.subTest(value=value):
                        self.assertEqual(self.post(client, value).status_code, 400)
                for suffix in ("?limit=0", "?limit=101", "?offset=1001", "?limit=1&limit=2", "?limit=-1", "?foo=1"):
                    self.assertEqual(client.get(self.prefix + suffix, headers=self.headers).status_code, 400)
                self.assertEqual(client.get(self.prefix + "/" + "a" * 32 + "?replay=1", headers=self.headers).status_code, 400)
                for raw, status in ((b'{"action":"refresh","action":"update"}', 400), (b"[" * 2000, 400), (b" " * 4097, 413)):
                    self.assertEqual(client.post(self.prefix, data=raw, content_type="application/json", headers=self.headers).status_code, status)
                self.assertEqual(client.post(self.prefix, data="{}", headers=self.headers).status_code, 415)
                self.assertEqual(client.post(self.prefix + "?x=1", json=body, headers=self.headers).status_code, 400)
            self.assertFalse(jobs.STORE.exists())

    def test_native_session_requires_csrf_and_never_bypasses_expiry(self):
        with isolated_app() as (app, _):
            from fls_manager import source_jobs as jobs
            client = app.test_client()
            self.assertEqual(client.get(self.prefix).status_code, 401)
            login = client.post("/api/auth/session", json={"token": TOKEN})
            self.assertEqual(login.status_code, 200, login.json)
            self.assertEqual(client.get(self.prefix).status_code, 200)
            body = self.body("a" * 40)
            self.assertEqual(client.post(self.prefix, json=body).status_code, 400)
            self.assertEqual(client.post(self.prefix, json=body, headers={"X-CSRF-Token": "wrong"}).status_code, 400)
            csrf = login.json["csrf_token"]
            self.assertEqual(client.post(self.prefix, json={}, headers={"X-CSRF-Token": csrf}).status_code, 400)
            client.post("/api/auth/logout", json={}, headers={"X-CSRF-Token": csrf})
            self.assertEqual(client.get(self.prefix).status_code, 401)
            self.assertFalse(jobs.STORE.exists())

    def test_acceptance_write_failure_before_or_after_publish_never_dispatches(self):
        for published in (False, True):
            with self.subTest(published=published), isolated_app() as (app, root):
                from fls_manager import source_jobs as jobs
                before, after = source_tests.SafeSourceUpdateTests().repository(root)
                client = app.test_client()
                save = jobs._save
                def fault(row):
                    if published:
                        save(row)
                    raise OSError("acceptance durability acknowledgement lost")
                with patch.object(jobs, "_save", side_effect=fault), patch.object(jobs.threading.Thread, "start") as start:
                    self.assertEqual(self.post(client, self.body(before, after)).status_code, 503)
                    start.assert_not_called()
                response = client.get(self.prefix + "/" + "a" * 32, headers=self.headers)
                self.assertEqual(response.status_code, 200 if published else 404)
                if published:
                    self.assertEqual(response.json["job"]["status"], "unknown")
                    with patch.object(jobs.threading.Thread, "start") as start:
                        self.assertEqual(self.post(client, self.body(before, after)).status_code, 200)
                        start.assert_not_called()

    def test_each_stage_failure_prevents_its_next_command_and_terminal_loss_is_unknown(self):
        for stage, published in (("fetching", False), ("switching", False), ("switching", True), ("succeeded", False)):
            with self.subTest(stage=stage, published=published), isolated_app() as (app, root):
                from fls_manager import source_jobs as jobs
                git = source_tests.SafeSourceUpdateTests()
                before, after = git.repository(root)
                client = app.test_client()
                save = jobs._save
                def fault(row):
                    if row["events"][-1]["stage"] == stage:
                        if published:
                            save(row)
                        raise OSError("stage durability lost")
                    save(row)
                with patch.object(jobs, "_save", side_effect=fault):
                    self.post(client, self.body(before, after))
                    job = self.wait(client, "a" * 32)
                self.assertEqual(job["status"], "unknown")
                self.assertEqual(git.git(root, "rev-parse", "HEAD"), after if stage == "succeeded" else before)
                if stage == "fetching":
                    self.assertFalse((root / ".git/FETCH_HEAD").exists())
                self.assertFalse(job["owner_active"])
                self.assertFalse(job["resources_active"])

    def test_thread_start_failure_even_after_actual_start_never_authorizes_commands(self):
        for started in (False, True):
            with self.subTest(started=started), isolated_app() as (app, root):
                from fls_manager import source_jobs as jobs
                before, after = source_tests.SafeSourceUpdateTests().repository(root)
                client = app.test_client()
                threads, start = [], threading.Thread.start
                def fault(thread):
                    if started:
                        start(thread)
                        threads.append(thread)
                    raise RuntimeError("start acknowledgement lost")
                with patch.object(threading.Thread, "start", fault), patch.object(jobs.source_update, "update_source") as update:
                    response = self.post(client, self.body(before, after))
                    self.assertEqual(response.status_code, 503, response.json)
                    for thread in threads:
                        thread.join(5)
                        self.assertFalse(thread.is_alive())
                    update.assert_not_called()
                job = self.wait(client, "a" * 32)
                self.assertEqual(job["status"], "rejected")
                self.assertEqual(job["error_code"], "source_start_failed")

    def test_signature_and_signed_schema_corruption_fail_closed_without_repair(self):
        with isolated_app() as (app, root):
            from fls_manager import source_jobs as jobs
            before, _ = source_tests.SafeSourceUpdateTests().repository(root)
            client = app.test_client()
            self.post(client, self.body(before))
            self.wait(client, "a" * 32)
            path = jobs.STORE / ("request-" + "a" * 32 + ".json")
            raw = path.read_bytes()
            original = json.loads(raw)
            mutations = [{"signature": "0" * 64}, {"status": []}, {"events": [{"stage": [], "at": 0}]},
                         {"after": "b" * 40}, {"base": {"device": 0, "inode": 1, "kind": 16384}},
                         {"events": original["events"][:-1]}, {"extra": True}]
            for mutation in mutations:
                with self.subTest(mutation=mutation):
                    row = {**copy.deepcopy(original), **mutation}
                    if "signature" not in mutation:
                        row.pop("signature")
                        row["signature"] = hmac.new(jobs._key(), jobs._encoded(row), hashlib.sha256).hexdigest()
                    damaged = jobs._encoded(row)
                    path.write_bytes(damaged)
                    self.assertEqual(client.get(self.prefix, headers=self.headers).status_code, 503)
                    self.assertEqual(client.get(self.prefix + "/" + "a" * 32, headers=self.headers).status_code, 503)
                    self.assertEqual(path.read_bytes(), damaged)
            path.write_bytes(raw)
            key = (jobs.STORE / "key").read_bytes()
            (jobs.STORE / "key").write_bytes(b"x" * 64)
            self.assertEqual(client.get(self.prefix, headers=self.headers).status_code, 503)
            self.assertEqual((jobs.STORE / "key").read_bytes(), b"x" * 64)
            (jobs.STORE / "key").write_bytes(key)

    def test_live_admission_transfers_the_same_operation_and_blocks_another_id(self):
        with isolated_app() as (app, root):
            from fls_manager import source_jobs as jobs
            before, _ = source_tests.SafeSourceUpdateTests().repository(root)
            entered, release = threading.Event(), threading.Event()
            refresh = jobs.source_update.refresh_source
            objects = []
            def delayed(**kwargs):
                objects.append(kwargs["operation"])
                entered.set()
                if not release.wait(10):
                    raise RuntimeError("fixture timed out")
                return refresh(**kwargs)
            with patch.object(jobs.source_update, "refresh_source", side_effect=delayed):
                client = app.test_client()
                try:
                    self.assertEqual(self.post(client, self.body(before)).status_code, 202)
                    self.assertTrue(entered.wait(5))
                    job = client.get(self.prefix + "/" + "a" * 32, headers=self.headers).json["job"]
                    self.assertEqual(job["status"], "accepted")
                    self.assertTrue(job["owner_active"])
                    self.assertTrue(job["resources_active"])
                    self.assertEqual(objects[0].gate_path.stem, jobs._read("a" * 32)["gate_id"])
                    self.assertEqual(self.post(client, self.body(before, request_id="b" * 32)).status_code, 409)
                    self.assertEqual(self.post(client, self.body(before)).status_code, 200)
                finally:
                    release.set()
                    self.wait(client, "a" * 32)
            with jobs.source_update.SourceOperation(root):
                old = client.get(self.prefix + "/" + "a" * 32, headers=self.headers).json["job"]
                self.assertFalse(old["resources_active"])

    def test_dirty_update_rejected_and_root_history_survives_data_replacement(self):
        with isolated_app() as (app, root):
            from fls_manager import source_jobs as jobs
            before, after = source_tests.SafeSourceUpdateTests().repository(root)
            (root / "source.txt").write_text("local work", encoding="utf-8")
            client = app.test_client()
            self.post(client, self.body(before, after))
            job = self.wait(client, "a" * 32)
            self.assertEqual(job["status"], "rejected")
            self.assertEqual(job["error_code"], "source_dirty")
            self.assertEqual((root / "source.txt").read_text(encoding="utf-8"), "local work")
            snapshot = {path.name: path.read_bytes() for path in jobs.STORE.iterdir()}
            (root / "data").rename(root / "old-data")
            (root / "data").mkdir()
            self.assertEqual(jobs.get_job("a" * 32)["status"], "rejected")
            self.assertEqual(snapshot, {path.name: path.read_bytes() for path in jobs.STORE.iterdir()})

    def test_dead_owner_is_unknown_while_independent_resource_lease_remains_live(self):
        with isolated_app() as (app, root):
            from fls_manager import source_jobs as jobs
            before, _ = source_tests.SafeSourceUpdateTests().repository(root)
            script = (
                "import json,sys,threading\n"
                "from fls_manager import source_jobs as jobs\n"
                "jobs.source_update.refresh_source=lambda **kwargs: threading.Event().wait(60)\n"
                "jobs.submit_job(json.loads(sys.argv[1]))\n"
                "print('accepted',flush=True)\n"
                "sys.stdin.buffer.read(1)\n"
            )
            owner = subprocess.Popen([sys.executable, "-u", "-c", script, json.dumps(self.body(before))],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=os.environ.copy())
            holder = None
            try:
                self.assertEqual(owner.stdout.readline().strip(), b"accepted")
                row = jobs._read("a" * 32)
                script = (
                    "import pathlib,sys\n"
                    "from fls_manager.backup_lease import try_process_lease,release_process_lease\n"
                    "root=pathlib.Path(sys.argv[1])\n"
                    "paths=[root/'.backup_native_restore.lock',root/'.source-maintenance-active.lock',"
                    "root/'.source-maintenance-gates'/(sys.argv[2]+'.lock')]\n"
                    "fds=[try_process_lease(path,create=False,shared=True) for path in paths]\n"
                    "assert all(fd is not None for fd in fds)\n"
                    "print('held',flush=True)\n"
                    "sys.stdin.buffer.read(1)\n"
                    "for fd in fds: release_process_lease(fd)\n"
                )
                holder = subprocess.Popen([sys.executable, "-u", "-c", script, str(root), row["gate_id"]],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertEqual(holder.stdout.readline().strip(), b"held")
                owner.kill()
                owner.wait(timeout=10)
                original = (jobs.STORE / ("request-" + "a" * 32 + ".json")).read_bytes()
                client = app.test_client()
                job = client.get(self.prefix + "/" + "a" * 32, headers=self.headers).json["job"]
                self.assertEqual(job["status"], "unknown")
                self.assertFalse(job["owner_active"])
                self.assertTrue(job["resources_active"])
                self.assertEqual(self.post(client, self.body(before, request_id="b" * 32)).status_code, 409)
                self.assertEqual(self.post(client, self.body(before)).status_code, 200)
                self.assertEqual((jobs.STORE / ("request-" + "a" * 32 + ".json")).read_bytes(), original)
                holder.stdin.write(b"x")
                holder.stdin.flush()
                self.assertEqual(holder.wait(timeout=10), 0)
                job = client.get(self.prefix + "/" + "a" * 32, headers=self.headers).json["job"]
                self.assertEqual(job["status"], "unknown")
                self.assertFalse(job["resources_active"])
            finally:
                for process in (owner, holder):
                    if process is not None:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=10)
                        process.stdin.close()
                        process.stdout.close()
                        process.stderr.close()
