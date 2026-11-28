import json
import multiprocessing
import os
import unittest
from unittest.mock import patch

from test_auth_backup import (
    csrf_token_from_html,
    isolated_fls_env,
    load_app,
    read_json,
)


def setup_worker(root, mode, token, ready, start, results):
    os.environ["FLS_BASE_DIR"] = root
    os.environ["FLS_SECRET_KEY"] = "unit-test-secret"
    os.environ.pop("FLS_TOKEN", None)
    with patch("fls_manager.app.dispatch_frontend_open_event"):
        client = load_app().test_client()
        from fls_manager.config import initialize_admin_token
        initialized = []

        def initialize(value):
            accepted = initialize_admin_token(value)
            initialized.append(accepted)
            return accepted
        if mode == "native":
            csrf = client.get("/api/auth/setup").get_json()["csrf_token"]
        else:
            csrf = csrf_token_from_html(client.get("/setup").get_data(as_text=True))
        ready.put(mode)
        if not start.wait(15):
            raise RuntimeError("initializer barrier timed out")
        data = {"token": token, "confirm_token": token}
        with patch("fls_manager.routes.auth_routes.initialize_admin_token", side_effect=initialize):
            if mode == "native":
                response = client.post("/api/auth/setup", json=data, headers={"X-CSRF-Token": csrf})
            else:
                response = client.post("/setup", data={**data, "csrf_token": csrf})
        results.put((mode, token, response.status_code, initialized == [True]))


class NativeSetupTests(unittest.TestCase):
    def headers(self, client):
        response = client.get("/api/auth/setup")
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        return {"X-CSRF-Token": response.get_json()["csrf_token"]}

    def test_setup_requires_real_cookie_csrf_and_does_not_authenticate(self):
        with isolated_fls_env():
            app = load_app()
            client = app.test_client()
            state = client.get("/api/auth/setup")
            self.assertEqual(state.status_code, 200)
            self.assertEqual(state.get_json()["configured"], False)
            self.assertEqual(state.get_json()["setup_available"], True)
            self.assertIn("session=", state.headers["Set-Cookie"])
            body = {"token": "new-admin", "confirm_token": "new-admin"}
            csrf = state.get_json()["csrf_token"]
            for candidate, headers in (
                (client, {}),
                (client, {"X-CSRF-Token": "wrong"}),
                (app.test_client(), {"X-CSRF-Token": csrf}),
            ):
                self.assertEqual(candidate.post("/api/auth/setup", json=body, headers=headers).status_code, 400)
            response = client.post("/api/auth/setup", json=body, headers={"X-CSRF-Token": csrf})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(), {"ok": True, "configured": True, "setup_available": False})
            self.assertNotIn("new-admin", response.get_data(as_text=True))
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(client.get("/api/status").status_code, 401)
            login = client.post("/api/auth/session", json={"token": "new-admin"})
            self.assertTrue(login.get_json()["authenticated"])

    def test_configured_and_environment_panels_never_allow_overwrite(self):
        for environment in (False, True):
            with self.subTest(environment=environment), isolated_fls_env():
                client = load_app().test_client()
                headers = self.headers(client)
                from fls_manager.config import fls_get_admin_token, save_config
                if environment:
                    os.environ["FLS_TOKEN"] = "managed-token"
                else:
                    save_config({"admin_token": "managed-token"})
                response = client.post("/api/auth/setup", json={"token": "replacement", "confirm_token": "replacement"}, headers=headers)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(fls_get_admin_token(), "managed-token")
                state = client.get("/api/auth/setup").get_json()
                self.assertTrue(state["configured"])
                self.assertFalse(state["setup_available"])
                self.assertNotIn("csrf_token", state)
                self.assertNotIn("managed-token", json.dumps(state))

    def test_invalid_bounded_payloads_leave_configuration_unchanged(self):
        with isolated_fls_env():
            client = load_app().test_client()
            headers = self.headers(client)
            from fls_manager.config import fls_get_admin_token
            for body in (None, [], {}, {"token": 123456, "confirm_token": 123456},
                         {"token": "short", "confirm_token": "short"},
                         {"token": "valid-token", "confirm_token": "different"},
                         {"token": "x" * 4097, "confirm_token": "x" * 4097},
                         {"token": "valid-token", "confirm_token": "valid-token", "extra": True}):
                with self.subTest(body_type=type(body).__name__):
                    response = client.post("/api/auth/setup", data=json.dumps(body), content_type="application/json", headers=headers)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(fls_get_admin_token(), "")
            response = client.post("/api/auth/setup", data=b" " * 65537, content_type="application/json", headers=headers)
            self.assertEqual(response.status_code, 413)
            self.assertEqual(fls_get_admin_token(), "")

    def test_web_setup_uses_same_initializer_and_preserves_other_settings(self):
        with isolated_fls_env():
            client = load_app().test_client()
            from fls_manager.config import load_config, save_config
            save_config({"port": 19090})
            csrf = csrf_token_from_html(client.get("/setup").get_data(as_text=True))
            response = client.post("/setup", data={"token": "web-token", "confirm_token": "web-token", "csrf_token": csrf})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(load_config()["admin_token"], "web-token")
            self.assertEqual(load_config()["port"], 19090)
            self.assertTrue(client.get("/api/auth/setup").get_json()["configured"])

    def test_storage_error_is_redacted_and_original_config_is_preserved(self):
        with isolated_fls_env():
            client = load_app().test_client()
            headers = self.headers(client)
            from fls_manager.config import load_config
            previous = load_config()
            with patch("fls_manager.config.save_config", side_effect=OSError("secret-new-token")):
                response = client.post("/api/auth/setup", json={"token": "secret-new-token", "confirm_token": "secret-new-token"}, headers=headers)
            self.assertEqual(response.status_code, 500)
            self.assertNotIn("secret-new-token", response.get_data(as_text=True))
            self.assertEqual(load_config(), previous)

    def test_corrupt_config_is_not_replaced_by_first_setup(self):
        with isolated_fls_env():
            client = load_app().test_client()
            headers = self.headers(client)
            from fls_manager.paths import CONFIG_FILE
            CONFIG_FILE.write_text("{broken", encoding="utf-8")
            response = client.post("/api/auth/setup", json={"token": "new-token", "confirm_token": "new-token"}, headers=headers)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(CONFIG_FILE.read_text(encoding="utf-8"), "{broken")

    def test_unknown_write_result_is_resolved_by_normal_login(self):
        with isolated_fls_env():
            client = load_app().test_client()
            headers = self.headers(client)
            from fls_manager.config import save_config

            def write_then_fail(updates):
                save_config(updates)
                raise OSError("response boundary failed")

            with patch("fls_manager.config.save_config", side_effect=write_then_fail):
                response = client.post("/api/auth/setup", json={"token": "original-token", "confirm_token": "original-token"}, headers=headers)
            self.assertEqual(response.status_code, 500)
            self.assertTrue(client.get("/api/auth/setup").get_json()["configured"])
            login = client.post("/api/auth/session", json={"token": "original-token"})
            self.assertTrue(login.get_json()["authenticated"])

    def test_setup_does_not_bypass_existing_second_factor(self):
        with isolated_fls_env():
            client = load_app().test_client()
            headers = self.headers(client)
            from fls_manager.config import save_config
            save_config({"security_verify_enabled": True, "security_verify_type": "totp", "totp_secret": "JBSWY3DPEHPK3PXP"})
            response = client.post("/api/auth/setup", json={"token": "new-token", "confirm_token": "new-token"}, headers=headers)
            self.assertEqual(response.status_code, 200)
            login = client.post("/api/auth/session", json={"token": "new-token"})
            self.assertEqual(login.status_code, 202)
            self.assertTrue(login.get_json()["requires_verification"])
            self.assertEqual(client.get("/api/status").status_code, 401)

    def test_web_and_native_workers_configure_exactly_once(self):
        with isolated_fls_env() as root:
            client = load_app().test_client()
            headers = self.headers(client)
            context = multiprocessing.get_context("spawn")
            ready, results, start = context.Queue(), context.Queue(), context.Event()
            workers = [context.Process(target=setup_worker, args=(str(root), mode, token, ready, start, results))
                       for mode, token in (("native", "native-winner"), ("web", "web-winner"))]
            try:
                for worker in workers:
                    worker.start()
                    ready.get(timeout=20)
                start.set()
                outcomes = [results.get(timeout=20) for _ in workers]
                successes = [item for item in outcomes if item[3]]
                self.assertEqual(len(successes), 1, outcomes)
                self.assertTrue(all(item[2] in (200, 302, 409, 503) for item in outcomes), outcomes)
                from fls_manager.paths import CONFIG_FILE
                self.assertEqual(read_json(CONFIG_FILE)["admin_token"], successes[0][1])
                response = client.post("/api/auth/setup", json={"token": "late-token", "confirm_token": "late-token"}, headers=headers)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(read_json(CONFIG_FILE)["admin_token"], successes[0][1])
            finally:
                start.set()
                for worker in workers:
                    worker.join(timeout=10)
                    if worker.is_alive():
                        worker.terminate()
                        worker.join(timeout=5)
                    self.assertEqual(worker.exitcode, 0)

    def test_live_setup_owner_rejects_second_writer_without_mutation(self):
        with isolated_fls_env() as root:
            client = load_app().test_client()
            headers = self.headers(client)
            from fls_manager.backup_lease import release_process_lease, try_process_lease
            from fls_manager.config import fls_get_admin_token
            lease = try_process_lease(root / ".native_setup.lock")
            self.assertIsNotNone(lease)
            try:
                response = client.post("/api/auth/setup", json={"token": "new-token", "confirm_token": "new-token"}, headers=headers)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers["Retry-After"], "1")
                self.assertEqual(fls_get_admin_token(), "")
            finally:
                release_process_lease(lease)


if __name__ == "__main__":
    unittest.main()
