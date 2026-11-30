import threading
import time
import unittest
import io
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_native_script_pull_api import FakeResponse
from tests.test_native_script_import_api import zip_bytes, tar_bytes
from tests.test_ui_route_components import TOKEN, isolated_app


class NativeScriptTransferReceiptTests(unittest.TestCase):
    request_id = "a" * 32

    def headers(self, app):
        return {"X-Token": TOKEN, "X-FLS-Installation": app.config["NATIVE_INSTALLATION"]["installation_id"]}

    def body(self, **changes):
        return {"request_id": self.request_id, "record_result": True,
                "url": "https://example.invalid/private.py?token=private-value", "path": "private.py", **changes}

    def original(self, client, app, request_id=None):
        result = client.get("/api/scripts/transfer-action-requests/" + (request_id or self.request_id),
                            headers=self.headers(app))
        self.assertEqual(result.status_code, 200, result.json)
        return result.json["receipt"]

    def wait_original(self, client, app, request_id=None):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            receipt = self.original(client, app, request_id)
            if receipt["state"] == "recorded":
                return receipt
            time.sleep(0.01)
        self.fail("worker did not record its original result")

    def test_file_start_recovery_ignores_replaced_target_and_missing_history_and_never_replays(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_pull
            client = app.test_client()
            with patch.object(native_pull, "requests", SimpleNamespace(get=lambda *a, **k: FakeResponse([b"ok"], 2))):
                result = client.post("/api/scripts/pull", json=self.body(), headers=self.headers(app))
                self.assertEqual(result.status_code, 202, result.json)
                receipt = self.wait_original(client, app)
            self.assertEqual(receipt["status"], "completed")
            self.assertEqual(receipt["job_id"], result.json["job"]["id"])
            (root / "scripts/private.py").write_bytes(b"later replacement")
            (root / "data/script_pull_jobs.json").unlink()
            raw = (root / ".script_transfer_requests" / (self.request_id + ".json")).read_bytes()
            with patch.object(native_pull, "_ensure_loaded", side_effect=AssertionError("recovery touched history")), \
                    patch.object(native_pull, "start_directory_job", side_effect=AssertionError("recovery replayed")):
                self.assertEqual(self.original(client, app), receipt)
                duplicate = client.post("/api/scripts/pull", json=self.body(), headers=self.headers(app))
                self.assertEqual(duplicate.status_code, 200, duplicate.json)
                self.assertEqual(duplicate.json["receipt"], receipt)
            self.assertNotIn(b"private", raw)
            self.assertEqual((root / "scripts/private.py").read_bytes(), b"later replacement")

    def test_file_write_failures_before_and_after_publication_keep_original_unknown(self):
        for failure in ("prepared", "bound", "published", "sync", "finished"):
            with self.subTest(failure=failure), isolated_app() as (app, root):
                from fls_manager import backup_commit, script_transfer_actions as actions
                from fls_manager import script_rename
                from fls_manager.routes.scripts import native_pull
                client = app.test_client()
                publish_module = script_rename if os.name == "nt" else native_pull
                publish_name = "_move_no_replace" if os.name == "nt" else "_publish_no_replace"
                original_write, original_publish, original_sync = actions._write, getattr(publish_module, publish_name), backup_commit._sync_directory
                finished = threading.Event()
                network = Mock(return_value=FakeResponse([b"ok"], 2))

                def write(row, key):
                    if (failure == "prepared" and row["job_id"] is None
                            or failure == "bound" and row["job_id"] is not None
                            or failure == "finished" and row["state"] == "finished"):
                        raise OSError("fixture receipt unavailable")
                    return original_write(row, key)

                def publish(*args, **kwargs):
                    original_publish(*args, **kwargs)
                    if failure == "published":
                        raise OSError("fixture lost result after publication")

                def sync(path):
                    if failure == "sync" and path == root / "scripts":
                        raise OSError("fixture directory flush unavailable")
                    return original_sync(path)

                original_run = native_pull._run_pull

                def worker(*args):
                    try:
                        return original_run(*args)
                    finally:
                        finished.set()

                with patch.object(actions, "_write", side_effect=write), \
                        patch.object(publish_module, publish_name, side_effect=publish) as publisher, \
                        patch.object(backup_commit, "_sync_directory", side_effect=sync), \
                        patch.object(native_pull, "requests", SimpleNamespace(get=network)), \
                        patch.object(native_pull, "_run_pull", side_effect=worker):
                    result = client.post("/api/scripts/pull", json=self.body(), headers=self.headers(app))
                    if failure in ("prepared", "bound"):
                        self.assertEqual(result.status_code, 503, result.json)
                        network.assert_not_called()
                    else:
                        self.assertEqual(result.status_code, 202, result.json)
                        self.assertTrue(finished.wait(4))
                    self.assertEqual(publisher.call_count, int(failure not in ("prepared", "bound")))
                if failure == "prepared":
                    self.assertEqual(client.get("/api/scripts/transfer-action-requests/" + self.request_id,
                                                headers=self.headers(app)).status_code, 404)
                else:
                    receipt = self.original(client, app)
                    self.assertEqual(receipt["status"], "unknown")
                    self.assertEqual(receipt["state"], "recorded" if failure in ("published", "sync") else "unknown")
                self.assertEqual((root / "scripts/private.py").exists(), failure not in ("prepared", "bound"))

    def test_cancel_receipt_is_separate_from_final_worker_stop_and_duplicate_does_not_cancel_again(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_pull
            ready, release = threading.Event(), threading.Event()

            def chunks():
                ready.set()
                release.wait(4)
                yield b"ok"

            client = app.test_client()
            try:
                with patch.object(native_pull, "requests", SimpleNamespace(get=lambda *a, **k: FakeResponse(chunks(), 2))):
                    started = client.post("/api/scripts/pull", json=self.body(), headers=self.headers(app))
                    self.assertTrue(ready.wait(4))
                    job_id = started.json["job"]["id"]
                    endpoint = "/api/scripts/pull/" + job_id + "/cancel"
                    cancel_body = {"request_id": "c" * 32, "record_result": True}
                    result = client.post(endpoint, json=cancel_body, headers=self.headers(app))
                    self.assertEqual(result.status_code, 202, result.json)
                    self.assertEqual(result.json["receipt"]["status"], "accepted")
                    self.assertEqual(self.original(client, app)["state"], "unknown")
                    with patch.object(native_pull, "_ensure_loaded", side_effect=AssertionError("duplicate accessed job")):
                        duplicate = client.post(endpoint, json=cancel_body, headers=self.headers(app))
                    self.assertEqual(duplicate.json["receipt"], result.json["receipt"])
                    release.set()
                    self.assertEqual(self.wait_original(client, app)["status"], "cancelled")
                    self.assertEqual(self.original(client, app, "c" * 32)["status"], "accepted")
            finally:
                release.set()
            self.assertFalse((root / "scripts/private.py").exists())

    def test_flag_and_installation_failures_never_dispatch_and_rejection_is_frozen(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_pull
            client = app.test_client()
            with patch.object(native_pull, "_ensure_loaded", side_effect=AssertionError("invalid request accessed history")):
                for body, headers in ((self.body(record_result=False), self.headers(app)),
                                      (self.body(), {"X-Token": TOKEN}),
                                      (self.body(extra=True), self.headers(app))):
                    self.assertEqual(client.post("/api/scripts/pull", json=body, headers=headers).status_code, 400)
            target = root / "scripts/private.py"
            target.write_bytes(b"keep")
            result = client.post("/api/scripts/pull", json=self.body(), headers=self.headers(app))
            self.assertEqual(result.status_code, 409, result.json)
            self.assertEqual(result.json["receipt"]["status"], "rejected")
            target.unlink()
            duplicate = client.post("/api/scripts/pull", json=self.body(), headers=self.headers(app))
            self.assertEqual(duplicate.json["receipt"], result.json["receipt"])
            self.assertFalse(target.exists())

    def upload(self, client, app, *, content=b"fixture", filename="private.py", path="private.py", **extra):
        return client.post("/api/scripts/import", data={"request_id": self.request_id, "path": path,
            "record_result": "true", "file": (io.BytesIO(content), filename), **extra},
            headers=self.headers(app), content_type="multipart/form-data")

    def test_import_file_zip_and_tar_retain_original_after_history_is_removed(self):
        for kind in ("file", "zip", "tar.gz"):
            with self.subTest(kind=kind), isolated_app() as (app, root):
                from fls_manager.routes.scripts import native_import
                client = app.test_client()
                content = b"fixture" if kind == "file" else (zip_bytes if kind == "zip" else tar_bytes)({"nested/x.py": b"fixture"})
                filename = "private.py" if kind == "file" else "private." + kind
                result = self.upload(client, app, content=content, filename=filename)
                self.assertEqual(result.status_code, 202, result.json)
                receipt = self.wait_original(client, app)
                self.assertEqual(receipt["status"], "completed", receipt)
                self.assertEqual(receipt["transport"], "import")
                (root / "data/script_import_jobs.json").unlink()
                with patch.object(native_import, "_ensure_loaded", side_effect=AssertionError("replay read history")), \
                        patch.object(native_import.SCRIPT_IMPORT_LOCK, "claim", side_effect=AssertionError("replay created upload owner")):
                    duplicate = self.upload(client, app, content=content, filename=filename)
                    self.assertEqual(duplicate.status_code, 200, duplicate.json)
                    self.assertEqual(duplicate.json["receipt"], receipt)
                self.assertEqual(list((root / "data").glob(".script-import-*.upload")), [])

    def test_import_prepared_failure_has_no_managed_upload_and_digest_is_part_of_intent(self):
        with isolated_app() as (app, root):
            from fls_manager import script_transfer_actions as actions
            from fls_manager.routes.scripts import native_import
            client = app.test_client()
            with patch.object(actions, "_write", side_effect=OSError("fixture disk unavailable")), \
                    patch.object(native_import.SCRIPT_IMPORT_LOCK, "claim", side_effect=AssertionError("prepared failure claimed upload")):
                result = self.upload(client, app)
                self.assertEqual(result.status_code, 503, result.json)
            self.assertEqual(list((root / "data").glob(".script-import-*.upload")), [])
            with patch.object(native_import, "start_directory_job", side_effect=RuntimeError("fixture no worker")):
                result = self.upload(client, app)
                self.assertEqual(result.status_code, 503, result.json)
                self.assertEqual(result.json["receipt"]["status"], "rejected")
            changed = self.upload(client, app, content=b"different")
            self.assertEqual(changed.status_code, 409, changed.json)
            self.assertEqual(changed.json["code"], "transfer_request_conflict")
            self.assertFalse((root / "scripts/private.py").exists())

    def test_import_publish_failure_after_mutation_is_unknown_for_files_and_archives(self):
        for kind in ("file", "zip"):
            with self.subTest(kind=kind), isolated_app() as (app, root):
                from fls_manager.routes.scripts import native_import
                client = app.test_client()
                def uncertain(*args):
                    raise OSError("fixture flush failed after publication")
                content = b"fixture" if kind == "file" else zip_bytes({"x.py": b"fixture"})
                with patch.object(native_import, "_verify_original_publish", side_effect=uncertain):
                    result = self.upload(client, app, content=content, filename="private.py" if kind == "file" else "private.zip")
                    self.assertEqual(result.status_code, 202, result.json)
                    receipt = self.wait_original(client, app)
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(receipt["code"], "publish_unknown")
                self.assertTrue((root / "scripts/private.py").exists())

    def test_repo_start_and_cancel_have_independent_receipts(self):
        from tests.test_native_script_repo_pull_api import NativeScriptRepoPullApiTests
        fixture = NativeScriptRepoPullApiTests()
        for cancel in (False, True):
            with self.subTest(cancel=cancel), isolated_app() as (app, root):
                from fls_manager.routes.scripts import native_repo_pull
                client = app.test_client()
                source = fixture._source_repo(root)
                command = fixture._clone_command(source, delay=1 if cancel else 0)
                with patch.object(native_repo_pull, "build_repo_pull_command", side_effect=command):
                    result = client.post("/api/scripts/repo-pull", json=self.body(url="https://example.invalid/repo.git", path="repo"),
                                         headers=self.headers(app))
                    self.assertEqual(result.status_code, 202, result.json)
                    if cancel:
                        endpoint = "/api/scripts/repo-pull/" + result.json["job"]["id"] + "/cancel"
                        stopped = client.post(endpoint, json={"request_id": "c" * 32, "record_result": True}, headers=self.headers(app))
                        self.assertEqual(stopped.status_code, 202, stopped.json)
                        self.assertEqual(stopped.json["receipt"]["status"], "accepted")
                    receipt = self.wait_original(client, app)
                self.assertEqual(receipt["status"], "cancelled" if cancel else "completed", receipt)
                self.assertEqual(receipt["transport"], "repo")

    def test_import_cancel_request_result_does_not_claim_worker_has_already_stopped(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_import
            client = app.test_client()
            ready, release = threading.Event(), threading.Event()
            copy = native_import._copy_upload
            def slow_copy(*args):
                ready.set()
                release.wait(4)
                return copy(*args)
            try:
                with patch.object(native_import, "_copy_upload", side_effect=slow_copy):
                    started = self.upload(client, app)
                    self.assertEqual(started.status_code, 202, started.json)
                    self.assertTrue(ready.wait(4))
                    endpoint = "/api/scripts/import/" + started.json["job"]["id"] + "/cancel"
                    result = client.post(endpoint, json={"request_id": "c" * 32, "record_result": True}, headers=self.headers(app))
                    self.assertEqual(result.status_code, 202, result.json)
                    self.assertEqual(result.json["receipt"]["status"], "accepted")
                    self.assertEqual(self.original(client, app)["status"], "unknown")
                    release.set()
                    self.assertEqual(self.wait_original(client, app)["status"], "cancelled")
                    self.assertEqual(self.original(client, app, "c" * 32)["status"], "accepted")
            finally:
                release.set()

    def test_cancel_prepared_or_final_receipt_failure_never_repeats_cancellation(self):
        for transport, route, module_name in (("file", "pull", "native_pull"), ("repo", "repo-pull", "native_repo_pull"),
                                              ("import", "import", "native_import")):
            for phase in ("prepared", "finished"):
                with self.subTest(transport=transport, phase=phase), isolated_app() as (app, root):
                    from fls_manager import script_transfer_actions as actions
                    from importlib import import_module
                    module = import_module("fls_manager.routes.scripts." + module_name)
                    prefix = "SCRIPT_" + {"file": "PULL", "repo": "REPO_PULL", "import": "IMPORT"}[transport]
                    jobs, lock, cancels = (getattr(module, prefix + suffix) for suffix in ("_JOBS", "_LOCK", "_CANCEL"))
                    job_id = "b" * 32
                    cancel = Mock()
                    job = {"id": job_id, "request_id": self.request_id, "status": "pending", "updated_at": "",
                           "path": "fixture.py", "phase": "queued", "kind": "file" if transport == "import" else transport}
                    jobs[job_id], cancels[job_id] = job, cancel
                    write = actions._write
                    def fail_write(row, key):
                        if row["state"] == phase:
                            raise OSError("fixture receipt unavailable")
                        return write(row, key)
                    endpoint = "/api/scripts/" + route + "/" + job_id + "/cancel"
                    client = app.test_client()
                    with patch.object(lock, "refresh"), patch.object(module, "_ensure_loaded"), \
                            patch.object(module, "_save_locked"), patch.object(actions, "_write", side_effect=fail_write):
                        result = client.post(endpoint, json={"request_id": "c" * 32, "record_result": True}, headers=self.headers(app))
                        self.assertEqual(result.status_code, 503, result.json)
                        self.assertEqual(cancel.set.call_count, int(phase == "finished"))
                    if phase == "finished":
                        with patch.object(module, "_ensure_loaded", side_effect=AssertionError("duplicate cancelled again")):
                            duplicate = client.post(endpoint, json={"request_id": "c" * 32, "record_result": True}, headers=self.headers(app))
                        self.assertEqual(duplicate.status_code, 200, duplicate.json)
                        self.assertEqual(duplicate.json["receipt"]["state"], "unknown")
                        self.assertEqual(cancel.set.call_count, 1)

    def test_multipart_duplicate_flag_and_digest_failure_do_not_create_managed_upload(self):
        from werkzeug.datastructures import MultiDict
        from werkzeug.test import EnvironBuilder
        with isolated_app() as (app, root):
            from fls_manager.routes.scripts import native_import
            client = app.test_client()
            data = MultiDict([("request_id", self.request_id), ("path", "private.py"),
                              ("record_result", "true"), ("record_result", "true"),
                              ("file", (io.BytesIO(b"fixture"), "private.py"))])
            with patch.object(native_import.SCRIPT_IMPORT_LOCK, "claim", side_effect=AssertionError("invalid import claimed upload")):
                result = client.post("/api/scripts/import", data=data, headers=self.headers(app), content_type="multipart/form-data")
            self.assertEqual(result.status_code, 400, result.json)
            self.assertFalse((root / ".script_transfer_requests").exists())
            builder = EnvironBuilder(path="/api/scripts/import", method="POST", data={"request_id": self.request_id,
                "path": "private.py", "record_result": "true", "file": (io.BytesIO(b"fixture"), "private.py")},
                headers=self.headers(app))
            try:
                with app.request_context(builder.get_environ()):
                    from flask import request
                    stream = request.files["file"].stream
                    with patch.object(stream, "read", side_effect=OSError("fixture upload receive failed")), \
                            patch.object(native_import.SCRIPT_IMPORT_LOCK, "claim", side_effect=AssertionError("digest failure claimed upload")):
                        result = app.full_dispatch_request()
                        self.assertEqual(result.status_code, 503, result.json)
            finally:
                builder.close()
            self.assertFalse((root / ".script_transfer_requests").exists())
            self.assertEqual(list((root / "data").glob(".script-import-*.upload")), [])

    def test_repo_sync_and_final_receipt_failures_never_infer_original_completion(self):
        from tests.test_native_script_repo_pull_api import NativeScriptRepoPullApiTests
        fixture = NativeScriptRepoPullApiTests()
        for phase in ("before_publish", "after_publish", "finished"):
            with self.subTest(phase=phase), isolated_app() as (app, root):
                from fls_manager import backup_commit, script_transfer_actions as actions
                from fls_manager.routes.scripts import native_repo_pull
                client = app.test_client()
                source = fixture._source_repo(root)
                sync_tree, sync_dir, write = native_repo_pull.sync_staged_tree, backup_commit._sync_directory, actions._write
                run, done = native_repo_pull._run_clone, threading.Event()
                def worker(*args):
                    try:
                        run(*args)
                    finally:
                        done.set()
                def tree(path):
                    if phase == "before_publish":
                        raise OSError("fixture tree flush unavailable")
                    return sync_tree(path)
                def directory(path):
                    if phase == "after_publish" and path == root / "scripts":
                        raise OSError("fixture parent flush unavailable")
                    return sync_dir(path)
                def receipt(row, key):
                    if phase == "finished" and row["state"] == "finished":
                        raise OSError("fixture final receipt unavailable")
                    return write(row, key)
                with patch.object(native_repo_pull, "_run_clone", side_effect=worker), \
                        patch.object(native_repo_pull, "build_repo_pull_command", side_effect=fixture._clone_command(source, delay=0)), \
                        patch.object(native_repo_pull, "sync_staged_tree", side_effect=tree), \
                        patch.object(backup_commit, "_sync_directory", side_effect=directory), \
                        patch.object(actions, "_write", side_effect=receipt):
                    result = client.post("/api/scripts/repo-pull", json=self.body(url="https://example.invalid/repo.git", path="repo"),
                                         headers=self.headers(app))
                    self.assertEqual(result.status_code, 202, result.json)
                    self.assertTrue(done.wait(4))
                original = self.original(client, app)
                self.assertEqual(original["status"], "failed" if phase == "before_publish" else "unknown", original)
                self.assertEqual((root / "scripts/repo").exists(), phase != "before_publish")

    def test_import_final_receipt_failure_keeps_prepared_after_successful_publication(self):
        with isolated_app() as (app, root):
            from fls_manager import script_transfer_actions as actions
            from fls_manager.routes.scripts import native_import
            client, done = app.test_client(), threading.Event()
            write, run = actions._write, native_import._run_import
            def receipt(row, key):
                if row["state"] == "finished":
                    raise OSError("fixture final receipt unavailable")
                return write(row, key)
            def worker(*args):
                try:
                    run(*args)
                finally:
                    done.set()
            with patch.object(actions, "_write", side_effect=receipt), patch.object(native_import, "_run_import", side_effect=worker):
                result = self.upload(client, app)
                self.assertEqual(result.status_code, 202, result.json)
                self.assertTrue(done.wait(4))
            self.assertEqual(self.original(client, app)["state"], "unknown")
            self.assertEqual((root / "scripts/private.py").read_bytes(), b"fixture")
