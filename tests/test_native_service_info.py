import json
import subprocess
import os
import unittest
from unittest.mock import patch

from test_auth_backup import isolated_fls_env, load_app


class NativeServiceInfoTests(unittest.TestCase):
    def git(self, root, *args):
        return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.DEVNULL, text=True).strip()

    def repository(self, root, count=1):
        self.git(root, "init", "-q")
        self.git(root, "config", "user.email", "fixture@example.invalid")
        self.git(root, "config", "user.name", "Fixture")
        for index in range(count):
            (root / "source.txt").write_text(str(index), encoding="utf-8")
            self.git(root, "add", "source.txt")
            self.git(root, "commit", "-q", "-m", f"Fixture {index}")
        return self.git(root, "rev-parse", "HEAD")

    def login(self, app):
        client = app.test_client()
        self.assertTrue(client.post("/api/auth/session", json={"token": "unit-token"}).get_json()["authenticated"])
        return client

    def test_metadata_is_authenticated_and_does_not_start_jobs(self):
        with isolated_fls_env(token="unit-token"):
            app = load_app()
            self.assertEqual(app.test_client().get("/api/about/native/info").status_code, 401)
            client = self.login(app)
            with patch("fls_manager.routes.about.helpers.start_about_job", side_effect=AssertionError("GET started a job")):
                response = client.get("/api/about/native/info")
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            data = response.get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["api_version"], 1)
            self.assertEqual(data["source"]["status"], "not_repository")
            self.assertEqual(data["source"]["commits"], [])
            self.assertTrue(data["capabilities"]["source_update"])
            self.assertFalse(data["capabilities"]["panel_control"])
            self.assertTrue(data["capabilities"]["virtual_time"])

    def test_real_repository_is_bounded_readonly_and_never_contacts_remote(self):
        with isolated_fls_env(token="unit-token") as root:
            head = self.repository(root, 13)
            self.git(root, "remote", "add", "origin", "disabled://private-user:private-password@invalid.example/repo")
            (root / "source.txt").write_text("user work", encoding="utf-8")
            receipt = root / ".backup_native_evidence"
            receipt.write_bytes(b"preserve root receipt")
            index_before = (root / ".git" / "index").read_bytes()
            config_before = (root / ".git" / "config").read_bytes()
            client = self.login(load_app())
            from fls_manager import service_info
            commands = []
            read_git = service_info._read_git

            def record(args, deadline):
                commands.append(args)
                return read_git(args, deadline)

            with patch.object(service_info, "_read_git", side_effect=record):
                response = client.get("/api/about/native/info")
            source = response.get_json()["source"]
            self.assertEqual(source["status"], "ready")
            self.assertEqual(source["current"]["sha"], head)
            self.assertEqual(len(source["commits"]), 10)
            self.assertEqual(source["history_limit"], 10)
            self.assertEqual(source["current"]["subject"], "Fixture 12")
            self.assertEqual({args[0] for args in commands}, {"log", "rev-parse"})
            self.assertEqual((root / "source.txt").read_text(encoding="utf-8"), "user work")
            self.assertEqual(receipt.read_bytes(), b"preserve root receipt")
            self.assertEqual((root / ".git" / "index").read_bytes(), index_before)
            self.assertEqual((root / ".git" / "config").read_bytes(), config_before)
            payload = response.get_data(as_text=True)
            for hidden in (str(root), "private-user", "private-password", "invalid.example"):
                self.assertNotIn(hidden, payload)

    def test_startup_metadata_does_not_claim_checkout_is_running_version(self):
        with isolated_fls_env(token="unit-token") as root:
            self.repository(root)
            version = root / "version.json"
            version.write_text(json.dumps({"version": "startup-version", "versionCode": 17}), encoding="utf-8")
            client = self.login(load_app())
            first = client.get("/api/about/native/info").get_json()
            version.write_text(json.dumps({"version": "new-source-version", "versionCode": 18}), encoding="utf-8")
            second = client.get("/api/about/native/info").get_json()
            self.assertEqual(first["runtime"], second["runtime"])
            self.assertEqual(second["runtime"]["startup_version"], "startup-version")
            self.assertEqual(second["runtime"]["startup_version_code"], 17)
            self.assertRegex(second["runtime"]["worker_id"], r"^[0-9a-f]{32}$")
            self.assertNotEqual(load_app().config["NATIVE_MAINTENANCE_RUNTIME"]["worker_id"], first["runtime"]["worker_id"])

    def test_missing_git_and_parent_repository_are_explicit(self):
        with isolated_fls_env(token="unit-token") as root:
            self.repository(root)
            client = self.login(load_app())
            from fls_manager import service_info
            with patch.object(service_info.shutil, "which", return_value=None):
                source = client.get("/api/about/native/info").get_json()["source"]
                self.assertEqual(source["status"], "git_missing")
                self.assertIsNone(source["current"])
            nested = root / "nested"
            nested.mkdir()
            with patch.object(service_info, "BASE_DIR", nested), patch.object(service_info, "_read_git", side_effect=AssertionError("parent repository inspected")):
                self.assertEqual(service_info.source_snapshot()["status"], "not_repository")

    def test_git_environment_cannot_redirect_to_another_repository(self):
        with isolated_fls_env(token="unit-token") as root:
            head = self.repository(root)
            client = self.login(load_app())
            with patch.dict(os.environ, {"GIT_DIR": str(root / "missing"), "GIT_WORK_TREE": str(root / "elsewhere")}):
                source = client.get("/api/about/native/info").get_json()["source"]
            self.assertEqual(source["status"], "ready")
            self.assertEqual(source["current"]["sha"], head)

    def test_changed_head_and_failures_never_expose_partial_or_raw_results(self):
        with isolated_fls_env(token="unit-token") as root:
            self.repository(root)
            client = self.login(load_app())
            from fls_manager import service_info
            original = service_info._read_git

            def changed(args, deadline):
                if args == ["rev-parse", "--verify", "HEAD"]:
                    return "f" * 40
                return original(args, deadline)

            with patch.object(service_info, "_read_git", side_effect=changed):
                source = client.get("/api/about/native/info").get_json()["source"]
                self.assertEqual(source["status"], "changed")
                self.assertIsNone(source["current"])
                self.assertEqual(source["commits"], [])
            with patch.object(service_info, "_read_git", side_effect=OSError("private-token /private/location")):
                response = client.get("/api/about/native/info")
                self.assertEqual(response.get_json()["source"]["status"], "unavailable")
                self.assertNotIn("private", response.get_data(as_text=True))

    def test_commit_text_and_version_metadata_have_strict_bounds(self):
        with isolated_fls_env(token="unit-token") as root:
            self.repository(root)
            self.git(root, "commit", "--allow-empty", "-q", "-m", "password=1234567890 credential fixture " + "x" * 2000)
            (root / "version.json").write_bytes(b"x" * 16385)
            client = self.login(load_app())
            data = client.get("/api/about/native/info").get_json()
            self.assertEqual(data["source"]["status"], "ready")
            self.assertLessEqual(len(data["source"]["current"]["subject"]), 256)
            self.assertNotIn("1234567890", json.dumps(data))
            self.assertEqual(data["runtime"]["startup_version"], "")

    def test_output_and_deadline_failures_always_stop_supervisor(self):
        with isolated_fls_env():
            load_app()
            from fls_manager import service_info
            for mode in ("output", "timeout"):
                with self.subTest(mode=mode):
                    clock, stopped = [0], []

                    class Process:
                        def __init__(self, command, **kwargs):
                            if mode == "output":
                                kwargs["stdout"].write(b"x" * (service_info.OUTPUT_LIMIT + 1))
                                kwargs["stdout"].flush()

                        def start(self, timeout):
                            pass

                        def wait(self, timeout):
                            clock[0] = 2
                            raise subprocess.TimeoutExpired("fixture", timeout)

                        def stop(self):
                            stopped.append(True)

                    with patch.object(service_info, "DirectoryProcess", Process), patch.object(service_info.time, "monotonic", side_effect=lambda: clock[0]):
                        with self.assertRaises(service_info.SourceInfoError):
                            service_info._read_git(["log"], 1)
                    self.assertEqual(stopped, [True])


if __name__ == "__main__":
    unittest.main()
