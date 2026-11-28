import unittest
from collections import namedtuple
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app


class NativeDashboardTests(unittest.TestCase):
    def client(self, app):
        from fls_manager.native_sessions import create_native_session

        with app.app_context():
            session_id, _csrf, _ = create_native_session(TOKEN, remember=True, verified=True)
        client = app.test_client()
        client.set_cookie("fls_native_session", session_id)
        return client

    def test_resources_and_bounded_masked_incidents_preserve_business_data(self):
        with isolated_app() as (app, base):
            from fls_manager import models
            from fls_manager.routes import dashboard

            models.save_task_history([
                {"id": f"history-{i}", "task_id": "task-a", "task_name": "Demo",
                 "status": ("failed", "timeout", "start_failed", "unknown", "success")[i % 5],
                 "start_at": f"2026-11-29 12:{i:02}:00", "message": "token=super-secret",
                 "command": "private command", "log_file": "/private/path/log", "env": {"SECRET": "drop"}}
                for i in range(15, 0, -1)
            ])
            client = self.client(app)
            before = {p: p.read_bytes() for p in (base / "data").rglob("*.json")}
            disk = namedtuple("Usage", "total used free")(10000, 4000, 5000)
            with patch.object(dashboard, "read_mem_info", return_value={"MemTotal": 1000, "MemAvailable": 250}), \
                    patch.object(dashboard.shutil, "disk_usage", return_value=disk), \
                    patch.object(dashboard, "get_process_rss", return_value=123), \
                    patch.object(dashboard, "get_load_avg_text", return_value="1 / 2 / 3"), \
                    patch.object(dashboard, "query_task_history", wraps=models.query_task_history) as query:
                response = client.get("/api/dashboard/runtime")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            payload = response.get_json()
            self.assertEqual(payload["dashboard_version"], 1)
            self.assertEqual(payload["resources"]["ram"], {"total_bytes": 1000, "used_bytes": 750, "available_bytes": 250})
            self.assertEqual(payload["resources"]["disk"], {"total_bytes": 10000, "used_bytes": 4000, "free_bytes": 5000})
            self.assertEqual(payload["resources"]["process_rss_bytes"], 123)
            self.assertEqual(payload["resources"]["load_average"], "1 / 2 / 3")
            query.assert_called_once_with(statuses=("failed", "timeout", "start_failed", "unknown"), limit=8, include_total=False)
            self.assertEqual(len(payload["abnormal_history"]), 8)
            for item in payload["abnormal_history"]:
                self.assertEqual(set(item), {
                    "id", "task_id", "task_name", "status", "start_at", "end_at",
                    "duration_seconds", "return_code", "retry_attempt", "max_retries",
                })
                self.assertIn(item["status"], ("failed", "timeout", "start_failed", "unknown"))
                self.assertNotIn("command", item)
                self.assertNotIn("log_file", item)
                self.assertNotIn("env", item)
            body = response.get_data(as_text=True)
            for secret in ("private command", "/private/path", "super-secret", '"SECRET"'):
                self.assertNotIn(secret, body)
            self.assertEqual(before, {p: p.read_bytes() for p in (base / "data").rglob("*.json")})

    def test_missing_or_invalid_resources_are_unknown_instead_of_measured_zero(self):
        with isolated_app() as (app, _base):
            from fls_manager.routes import dashboard

            client = self.client(app)
            for memory in ({}, {"MemTotal": 1000}, {"MemTotal": 1000, "MemAvailable": 1001}, {"MemTotal": -1, "MemAvailable": 0}):
                with self.subTest(memory=memory), \
                        patch.object(dashboard, "read_mem_info", return_value=memory), \
                        patch.object(dashboard.shutil, "disk_usage", side_effect=OSError("private path")), \
                        patch.object(dashboard, "get_process_rss", return_value=0):
                    response = client.get("/api/dashboard/runtime")
                    self.assertEqual(response.status_code, 200)
                    self.assertIsNone(response.json["resources"]["ram"])
                    self.assertIsNone(response.json["resources"]["disk"])
                    self.assertIsNone(response.json["resources"]["process_rss_bytes"])
                    self.assertNotIn("private path", response.get_data(as_text=True))

    def test_actual_zero_available_resources_are_preserved(self):
        with isolated_app() as (app, _base):
            from fls_manager.routes import dashboard

            disk = namedtuple("Usage", "total used free")(1000, 1000, 0)
            with patch.object(dashboard, "read_mem_info", return_value={"MemTotal": 1000, "MemAvailable": 0}), \
                    patch.object(dashboard.shutil, "disk_usage", return_value=disk):
                response = self.client(app).get("/api/dashboard/runtime")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["resources"]["ram"]["available_bytes"], 0)
            self.assertEqual(response.json["resources"]["ram"]["used_bytes"], 1000)
            self.assertEqual(response.json["resources"]["disk"]["free_bytes"], 0)

    def test_unauthenticated_reads_do_not_sample_resources(self):
        with isolated_app() as (app, _base):
            from fls_manager.routes import dashboard

            with patch.object(dashboard, "read_mem_info") as memory, \
                    patch.object(dashboard, "query_task_history") as history:
                self.assertEqual(app.test_client().get("/api/dashboard/runtime").status_code, 401)
            memory.assert_not_called()
            history.assert_not_called()

    def test_invalid_disk_samples_are_not_reported_as_real_usage(self):
        with isolated_app() as (app, _base):
            from fls_manager.routes import dashboard

            client = self.client(app)
            usage = namedtuple("Usage", "total used free")
            for values in ((0, 0, 0), (100, -1, 50), (100, 90, 50), (True, 0, 0)):
                with self.subTest(values=values), patch.object(dashboard.shutil, "disk_usage", return_value=usage(*values)):
                    self.assertIsNone(client.get("/api/dashboard/runtime").json["resources"]["disk"])


if __name__ == "__main__":
    unittest.main()
