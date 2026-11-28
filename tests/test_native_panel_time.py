import json
import multiprocessing
import os
import shutil
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN
from tests.test_notify_action_recovery import isolated_app


def abandoned_time_request(root, phase):
    os.environ["FLS_BASE_DIR"] = root
    from fls_manager import time_jobs

    data = {"request_id": "a" * 32, "mode": "reset", "confirm": True,
            "expected_revision": time_jobs.current_time()["revision"]}
    with patch.object(threading.Thread, "start"):
        time_jobs.submit_request(data)
    row = time_jobs._read("a" * 32)
    if phase == "saving":
        time_jobs._advance(row, "saving", saved=None, target_revision=row["input_revision"])
    elif phase == "applying":
        time_jobs._advance(row, "applying", saved=True, saved_revision=row["input_revision"],
                           target_revision=row["input_revision"], apply_status="unknown")
    # Process exit releases the real owner lease without running a worker.


def submit_time_worker(root, data, entered, release, samples, applications, results):
    os.environ["FLS_BASE_DIR"] = root
    os.environ["FLS_TOKEN"] = TOKEN
    os.environ["FLS_SECRET_KEY"] = "bulk-workflow-secret"
    from fls_manager.app import create_app
    from fls_manager import time_jobs

    def sample():
        with samples.get_lock():
            samples.value += 1
        entered.set()
        if not release.wait(15):
            raise RuntimeError("sample barrier timed out")
        return datetime.now(timezone.utc)

    def apply():
        with applications.get_lock():
            applications.value += 1

    with patch("fls_manager.app.dispatch_frontend_open_event"), patch.object(
        time_jobs, "fetch_network_utc_time_supervised", side_effect=sample,
    ), patch("fls_manager.scheduler.reload_scheduler", side_effect=apply):
        app = create_app()
        response = app.test_client().post("/api/about/native/time-requests", headers={"X-Token": TOKEN}, json=data)
        results.put(response.status_code)
        if not release.wait(15):
            raise RuntimeError("request barrier timed out")
        for worker in threading.enumerate():
            if worker.name.startswith("fls-about-time-"):
                worker.join(10)
                if worker.is_alive():
                    raise RuntimeError("time worker outlived test")


class NativePanelTimeTests(unittest.TestCase):
    headers = {"X-Token": TOKEN}
    path = "/api/about/native/time-requests"

    def current(self, client):
        response = client.get("/api/about/native/time", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.json

    def data(self, client, mode="reset", request_id="a" * 32, **extra):
        return {"request_id": request_id, "mode": mode, "confirm": True,
                "expected_revision": self.current(client)["revision"], **extra}

    def wait(self, client, request_id="a" * 32):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            response = client.get(self.path + "/" + request_id, headers=self.headers)
            if response.status_code == 503 and response.json.get('error_code') == 'time_jobs_busy':
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                time.sleep(0.01)
                continue
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            if response.json["job"]["status"] not in ("accepted", "running") and not response.json["job"]["owner_active"]:
                return response.json["job"]
            time.sleep(0.01)
        self.fail(str(response.json))

    def test_gets_are_readonly_and_do_not_create_time_storage_or_sample(self):
        with isolated_app() as (app, root):
            from fls_manager import time_jobs
            from fls_manager.config import save_config

            save_config({"timezone_offset_hours": 0, "panel_time_offset_seconds": 61})
            client = app.test_client()
            before = {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
                      for path in root.rglob("*") if path.is_file()}
            with patch.object(time_jobs, "fetch_network_utc_time_supervised") as sample, patch(
                "fls_manager.scheduler.reload_scheduler",
            ) as reload:
                current = self.current(client)
                self.assertEqual(current["timezone_offset_hours"], 0)
                self.assertEqual(current["panel_time_offset_seconds"], 61)
                self.assertEqual(client.get(self.path, headers=self.headers).json["total"], 0)
                self.assertEqual(client.get(self.path + "/" + "a" * 32, headers=self.headers).status_code, 404)
                sample.assert_not_called()
                reload.assert_not_called()
            after = {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
                     for path in root.rglob("*") if path.is_file()}
            self.assertEqual(before, after)
            self.assertFalse(time_jobs.STORE.exists())
            self.assertFalse(time_jobs.LOCK.exists())

    def test_four_modes_save_only_time_keys_and_replay_never_samples_or_applies(self):
        for mode in ("beijing", "utc_offset", "custom", "reset"):
            with self.subTest(mode=mode), isolated_app() as (app, _root):
                from fls_manager import time_jobs
                from fls_manager.config import load_config, save_config

                save_config({"timezone_offset_hours": -7, "panel_time_offset_seconds": 900,
                             "extension": {"preserve": True}})
                client = app.test_client()
                extra = {"timezone_offset_hours": 0} if mode in ("utc_offset", "custom") else {}
                if mode == "custom":
                    extra["custom_time"] = "2026-11-29T12:34:56"
                data = self.data(client, mode, **extra)
                with patch.object(time_jobs, "fetch_network_utc_time_supervised", return_value=datetime.now(timezone.utc)) as sample, patch(
                    "fls_manager.scheduler.reload_scheduler",
                ) as reload:
                    self.assertEqual(client.post(self.path, headers=self.headers, json=data).status_code, 202)
                    result = self.wait(client)
                    self.assertEqual(result["status"], "completed")
                    self.assertTrue(result["saved"])
                    self.assertEqual(result["apply_status"], "succeeded")
                    replay = client.post(self.path, headers=self.headers, json=data)
                    self.assertEqual(replay.status_code, 200)
                    self.assertEqual(replay.json["job"], result)
                    self.assertEqual(sample.call_count, int(mode in ("beijing", "utc_offset")))
                    reload.assert_called_once()
                cfg = load_config()
                self.assertEqual(cfg["timezone_offset_hours"], 8 if mode == "beijing" else -7 if mode == "reset" else 0)
                self.assertEqual(cfg["extension"], {"preserve": True})
                if mode == "reset":
                    self.assertEqual(cfg["panel_time_offset_seconds"], 0)
                elif mode == "custom":
                    self.assertEqual(cfg["timezone_offset_hours"], 0)
                    actual = datetime.now(timezone.utc).timestamp() + cfg["panel_time_offset_seconds"]
                    self.assertLess(abs(actual - datetime(2026, 11, 29, 12, 34, 56, tzinfo=timezone.utc).timestamp()), 3)

    def test_failed_apply_is_separate_and_explicit_apply_does_not_save_or_sample(self):
        with isolated_app() as (app, _root):
            from fls_manager import time_jobs
            from fls_manager.paths import CONFIG_FILE

            client = app.test_client()
            with patch("fls_manager.scheduler.reload_scheduler", side_effect=RuntimeError("private detail")):
                client.post(self.path, headers=self.headers, json=self.data(client))
                result = self.wait(client)
            self.assertTrue(result["saved"])
            self.assertEqual(result["apply_status"], "failed")
            self.assertNotIn("private detail", json.dumps(result))
            before = CONFIG_FILE.read_bytes()
            apply = self.data(client, "apply", request_id="b" * 32)
            with patch.object(time_jobs, "save_config") as save, patch.object(
                time_jobs, "fetch_network_utc_time_supervised",
            ) as sample, patch("fls_manager.scheduler.reload_scheduler") as reload:
                self.assertEqual(client.post(self.path, headers=self.headers, json=apply).status_code, 202)
                applied = self.wait(client, "b" * 32)
                self.assertEqual(applied["apply_status"], "succeeded")
                self.assertEqual(client.post(self.path, headers=self.headers, json=apply).status_code, 200)
                save.assert_not_called()
                sample.assert_not_called()
                reload.assert_called_once()
            self.assertEqual(CONFIG_FILE.read_bytes(), before)

    def test_config_change_during_network_sample_rejects_before_saving(self):
        with isolated_app() as (app, _root):
            from fls_manager import time_jobs
            from fls_manager.config import load_config, save_config

            save_config({"timezone_offset_hours": -7, "panel_time_offset_seconds": 900})
            entered, release = threading.Event(), threading.Event()

            def sample():
                entered.set()
                self.assertTrue(release.wait(5))
                return datetime.now(timezone.utc)

            client = app.test_client()
            data = self.data(client, "beijing")
            with patch.object(time_jobs, "fetch_network_utc_time_supervised", side_effect=sample), patch(
                "fls_manager.scheduler.reload_scheduler",
            ) as reload:
                try:
                    self.assertEqual(client.post(self.path, headers=self.headers, json=data).status_code, 202)
                    self.assertTrue(entered.wait(5))
                    save_config({"notify_default_ids": ["changed"]})
                finally:
                    release.set()
                result = self.wait(client)
                self.assertEqual(result["status"], "rejected")
                self.assertFalse(result["saved"])
                self.assertEqual(result["error_code"], "time_config_changed")
                reload.assert_not_called()
            self.assertEqual(load_config()["timezone_offset_hours"], -7)
            self.assertEqual(load_config()["panel_time_offset_seconds"], 900)

    def test_save_acknowledgement_loss_stays_unknown_without_replay(self):
        with isolated_app() as (app, _root):
            from fls_manager import time_jobs
            from fls_manager.config import load_config, save_config

            save_config({"timezone_offset_hours": 0, "panel_time_offset_seconds": 900})
            client = app.test_client()
            data = self.data(client)

            def publish(values):
                save_config(values)
                raise OSError("lost save acknowledgement")

            with patch.object(time_jobs, "save_config", side_effect=publish) as save, patch(
                "fls_manager.scheduler.reload_scheduler",
            ) as reload:
                client.post(self.path, headers=self.headers, json=data)
                result = self.wait(client)
                self.assertEqual(result["status"], "unknown")
                self.assertIsNone(result["saved"])
                self.assertEqual(client.post(self.path, headers=self.headers, json=data).status_code, 200)
                save.assert_called_once()
                reload.assert_not_called()
            self.assertEqual(load_config()["panel_time_offset_seconds"], 0)

    def test_unverified_publication_cannot_be_reported_as_saved(self):
        with isolated_app() as (app, _root):
            from fls_manager import time_jobs
            from fls_manager.config import save_config

            save_config({"panel_time_offset_seconds": 900})
            client = app.test_client()
            with patch.object(time_jobs, "save_config"), patch("fls_manager.scheduler.reload_scheduler") as reload:
                client.post(self.path, headers=self.headers, json=self.data(client))
                result = self.wait(client)
                self.assertEqual(result["status"], "unknown")
                self.assertIsNone(result["saved"])
                reload.assert_not_called()

    def test_auth_csrf_and_invalid_bounded_input_have_no_mutations(self):
        with isolated_app() as (app, root):
            from fls_manager import time_jobs
            from tests.test_native_config_api import NativeConfigApiTests

            client = app.test_client()
            self.assertEqual(client.get("/api/about/native/time").status_code, 401)
            native, csrf = NativeConfigApiTests().session(app)
            data = self.data(client)
            self.assertEqual(native.post(self.path, json=data).status_code, 400)
            for body in ([], {}, dict(data, confirm=1), dict(data, mode="unknown"),
                         dict(data, timezone_offset_hours=8), dict(data, expected_revision="invalid"),
                         dict(data, mode="utc_offset", timezone_offset_hours=True),
                         dict(data, mode="utc_offset", timezone_offset_hours=24),
                         dict(data, mode="custom", timezone_offset_hours=0, custom_time="2026-02-30T12:00:00")):
                with self.subTest(body=body):
                    self.assertEqual(native.post(self.path, headers=csrf, json=body).status_code, 400)
            raw = json.dumps(data)[:-1] + ',"mode":"reset"}'
            self.assertEqual(native.post(self.path, headers=csrf, data=raw, content_type="application/json").status_code, 400)
            self.assertEqual(native.post(self.path, headers=csrf, data=b" " * 4097, content_type="application/json").status_code, 413)
            self.assertFalse(time_jobs.STORE.exists())
            self.assertFalse(list(root.glob(".time-jobs*")))

    def test_previous_id_is_observed_even_when_live_config_is_corrupt(self):
        with isolated_app() as (app, _root):
            from fls_manager.paths import CONFIG_FILE

            client = app.test_client()
            data = self.data(client)
            with patch("fls_manager.scheduler.reload_scheduler"):
                client.post(self.path, headers=self.headers, json=data)
                result = self.wait(client)
            CONFIG_FILE.write_text("{", encoding="utf-8")
            response = client.post(self.path, headers=self.headers, json=data)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["job"], result)
            self.assertEqual(CONFIG_FILE.read_text(encoding="utf-8"), "{")

    def test_restore_blocks_new_time_changes_but_keeps_original_receipt_readable(self):
        with isolated_app() as (app, root):
            from fls_manager import time_jobs
            from tests.test_native_storage_busy import NativeStorageBusyTests

            busy = NativeStorageBusyTests()
            client, headers = busy.prepare(app)
            restoring = busy.restore_after_auth(app)
            data = self.data(client)
            with patch("fls_manager.scheduler.reload_scheduler"):
                self.assertEqual(client.post(self.path, headers=headers, json=data).status_code, 202)
                result = self.wait(client)
            following = self.data(client, request_id="b" * 32)
            record = time_jobs.STORE / ("request-" + data["request_id"] + ".json")
            original, before = record.read_bytes(), busy.snapshot(root)
            with patch.object(time_jobs, "fetch_network_utc_time_supervised") as sample, patch.object(
                time_jobs, "save_config",
            ) as save, patch("fls_manager.scheduler.reload_scheduler") as reload:
                with restoring():
                    busy.assert_busy(client.get("/api/about/native/time"))
                with restoring():
                    busy.assert_busy(client.post(self.path, headers=headers, json=following))
                with restoring():
                    observed = client.get(self.path + "/" + data["request_id"])
                self.assertEqual(observed.status_code, 200)
                self.assertEqual(observed.json["job"], result)
                sample.assert_not_called()
                save.assert_not_called()
                reload.assert_not_called()
            self.assertEqual(record.read_bytes(), original)
            self.assertEqual(busy.snapshot(root), before)
            self.assertFalse((time_jobs.STORE / ("request-" + "b" * 32 + ".json")).exists())

    def test_owner_exit_preserves_original_id_and_never_recovers_by_writing(self):
        for phase in ("accepted", "saving", "applying"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager import time_jobs

                context = multiprocessing.get_context("spawn")
                process = context.Process(target=abandoned_time_request, args=(str(root), phase))
                process.start()
                process.join(15)
                if process.is_alive():
                    process.terminate()
                    process.join(5)
                self.assertEqual(process.exitcode, 0)
                before = {path.name: path.read_bytes() for path in time_jobs.STORE.iterdir()}
                with patch.object(time_jobs, "save_config") as save, patch.object(
                    time_jobs, "fetch_network_utc_time_supervised",
                ) as sample, patch("fls_manager.scheduler.reload_scheduler") as reload:
                    job = self.wait(app.test_client())
                    self.assertEqual(job["status"], "unknown")
                    self.assertEqual(job["phase"], phase)
                    self.assertIs(job["saved"], False if phase == "accepted" else None if phase == "saving" else True)
                    self.assertFalse(job["owner_active"])
                    self.assertEqual(time_jobs.list_requests()["total"], 1)
                    data = self.data(app.test_client())
                    self.assertEqual(app.test_client().post(self.path, headers=self.headers, json=data).status_code, 200)
                    save.assert_not_called()
                    sample.assert_not_called()
                    reload.assert_not_called()
                self.assertEqual(before, {path.name: path.read_bytes() for path in time_jobs.STORE.iterdir()})

    def test_two_http_workers_submit_one_sample_save_and_application(self):
        with isolated_app() as (app, root):
            client = app.test_client()
            data = self.data(client, "beijing")
            context = multiprocessing.get_context("spawn")
            entered, release, results = context.Event(), context.Event(), context.Queue()
            samples, applications = context.Value("i", 0), context.Value("i", 0)
            workers = [context.Process(target=submit_time_worker,
                                      args=(str(root), data, entered, release, samples, applications, results)) for _ in range(2)]
            started = []
            try:
                workers[0].start()
                started.append(workers[0])
                self.assertEqual(results.get(timeout=15), 202)
                self.assertTrue(entered.wait(10))
                workers[1].start()
                started.append(workers[1])
                self.assertEqual(results.get(timeout=15), 200)
                self.assertEqual(samples.value, 1)
                self.assertEqual(applications.value, 0)
            finally:
                release.set()
                for worker in started:
                    worker.join(15)
                    if worker.is_alive():
                        worker.terminate()
                        worker.join(5)
                    self.assertEqual(worker.exitcode, 0)
            result = self.wait(client)
            self.assertTrue(result["saved"])
            self.assertEqual(result["apply_status"], "succeeded")
            self.assertEqual(samples.value, 1)
            self.assertEqual(applications.value, 1)

    def test_data_directory_replacement_during_sample_rejects_unchanged_revision(self):
        with isolated_app() as (app, root):
            from fls_manager import time_jobs
            from fls_manager.config import load_config, save_config
            from fls_manager.paths import DATA_DIR

            save_config({"timezone_offset_hours": -7, "panel_time_offset_seconds": 900})
            entered, release = threading.Event(), threading.Event()

            def sample():
                entered.set()
                self.assertTrue(release.wait(5))
                return datetime.now(timezone.utc)

            client = app.test_client()
            data = self.data(client, "beijing")
            with patch.object(time_jobs, "fetch_network_utc_time_supervised", side_effect=sample), patch(
                "fls_manager.scheduler.reload_scheduler",
            ) as reload:
                try:
                    client.post(self.path, headers=self.headers, json=data)
                    self.assertTrue(entered.wait(5))
                    shutil.copytree(DATA_DIR, root / "replacement-data")
                    DATA_DIR.rename(root / "old-data")
                    (root / "replacement-data").rename(DATA_DIR)
                    self.assertEqual(self.current(client)["revision"], data["expected_revision"])
                finally:
                    release.set()
                result = self.wait(client)
                self.assertEqual(result["error_code"], "time_config_changed")
                self.assertFalse(result["saved"])
                reload.assert_not_called()
            self.assertEqual(load_config()["panel_time_offset_seconds"], 900)

    def test_admission_failure_and_thread_failure_do_not_authorize_mutation(self):
        for kind in ("publication", "thread"):
            with self.subTest(kind=kind), isolated_app() as (app, _root):
                from fls_manager import time_jobs

                client = app.test_client()
                data = self.data(client)
                target = patch.object(time_jobs, "_save", side_effect=OSError("disk fault")) if kind == "publication" else patch.object(
                    threading.Thread, "start", side_effect=RuntimeError("thread fault"),
                )
                with target, patch.object(time_jobs, "save_config") as save, patch.object(
                    time_jobs, "fetch_network_utc_time_supervised",
                ) as sample, patch("fls_manager.scheduler.reload_scheduler") as reload:
                    self.assertEqual(client.post(self.path, headers=self.headers, json=data).status_code, 503)
                    save.assert_not_called()
                    sample.assert_not_called()
                    reload.assert_not_called()
                if kind == "thread":
                    result = self.wait(client)
                    self.assertEqual(result["status"], "rejected")
                    self.assertEqual(result["error_code"], "time_start_failed")
                    self.assertEqual(client.post(self.path, headers=self.headers, json=data).status_code, 200)

    def test_capacity_changed_id_and_corruption_never_discard_or_replay_records(self):
        with isolated_app() as (app, _root):
            from fls_manager import time_jobs

            client = app.test_client()
            data = self.data(client)
            with patch("fls_manager.scheduler.reload_scheduler"):
                client.post(self.path, headers=self.headers, json=data)
                self.wait(client)
            self.assertEqual(client.post(self.path, headers=self.headers, json=dict(data, mode="apply")).status_code, 409)
            following = self.data(client, request_id="b" * 32)
            with patch.object(time_jobs, "MAX_RECORDS", 1):
                self.assertEqual(client.post(self.path, headers=self.headers, json=following).status_code, 409)
                self.assertEqual(time_jobs.list_requests()["total"], 1)
            target = time_jobs.STORE / ("request-" + data["request_id"] + ".json")
            original = target.read_bytes()
            row = json.loads(original)
            row["offset_after"] += 1
            target.write_text(json.dumps(row), encoding="utf-8")
            with patch.object(time_jobs, "save_config") as save, patch("fls_manager.scheduler.reload_scheduler") as reload:
                self.assertEqual(client.get(self.path + "/" + data["request_id"], headers=self.headers).status_code, 503)
                self.assertEqual(client.post(self.path, headers=self.headers, json=following).status_code, 503)
                save.assert_not_called()
                reload.assert_not_called()

    def test_wait_observes_transient_real_receipt_writer_busy_without_resubmitting(self):
        with isolated_app() as (app, _root):
            from fls_manager import time_jobs
            from fls_manager.backup_lease import try_process_lease, release_process_lease

            client = app.test_client()
            data = self.data(client)
            with patch('fls_manager.scheduler.reload_scheduler'):
                self.assertEqual(client.post(self.path, headers=self.headers, json=data).status_code, 202)
                self.wait(client)
            lease = try_process_lease(time_jobs.LOCK, create=False)
            self.assertIsNotNone(lease)
            held = {'fd': lease, 'calls': 0}
            original = time_jobs.get_request

            def query(request_id):
                held['calls'] += 1
                try:
                    return original(request_id)
                finally:
                    release_process_lease(held['fd'])
                    held['fd'] = None

            try:
                with patch.object(time_jobs, 'get_request', side_effect=query), \
                        patch.object(time_jobs, 'submit_request', side_effect=AssertionError('observer resubmitted')):
                    result = self.wait(client)
                    self.assertEqual(result['status'], 'completed')
                    self.assertGreaterEqual(held['calls'], 2)
            finally:
                release_process_lease(held['fd'])
