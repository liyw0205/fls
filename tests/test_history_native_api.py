import unittest
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app


class NativeHistoryApiTests(unittest.TestCase):
    def test_history_log_reference_names_the_recorded_run_without_reading_files(self):
        with isolated_app() as (app, base):
            from fls_manager import models
            rows = [
                {"id": "old-run", "task_id": "daily", "status": "success",
                 "log_file": str(base / "log" / "previous run.log")},
                {"id": "new-run", "task_id": "daily", "status": "success",
                 "log_file": str(base / "log" / "current.log")},
                {"id": "no-log", "task_id": "daily", "status": "success"},
            ]
            models.save_task_history(rows)
            with patch("fls_manager.logs.open_log_file", side_effect=AssertionError("DTO read log contents")):
                response = app.test_client().get("/api/history", headers={"X-Token": TOKEN})
            self.assertEqual(response.status_code, 200)
            by_id = {item["id"]: item for item in response.json["items"]}
            self.assertEqual(by_id["old-run"]["log_filename"], "previous run.log")
            self.assertEqual(by_id["new-run"]["log_filename"], "current.log")
            self.assertNotIn("log_filename", by_id["no-log"])
            self.assertNotIn(str(base), response.get_data(as_text=True))
            self.assertEqual(models.load_task_history(), rows)

    def test_task_history_exposes_only_valid_log_references_and_keeps_web_links(self):
        with isolated_app() as (app, base):
            from fls_manager import models
            from tests.test_bulk_workflows import sample_task
            from fls_manager.native_sessions import create_native_session

            models.save_tasks([sample_task("daily")])
            models.save_task_history([{
                "id": "first", "task_id": "daily", "status": "success",
                "log_file": str(base / "log" / "first.log"),
            }, {
                "id": "external", "task_id": "daily", "status": "failed",
                "log_file": str(base / "outside" / "first.log"),
            }])
            client = app.test_client()
            self.assertEqual(client.get("/api/task/daily").status_code, 401)
            with app.app_context():
                cookie, _csrf, _age = create_native_session(TOKEN, remember=True, verified=True)
            client.set_cookie("fls_native_session", cookie)
            response = client.get("/api/task/daily")
            self.assertEqual(response.status_code, 200)
            rows = {item["id"]: item for item in response.json["history"]}
            self.assertEqual(rows["first"]["log_filename"], "first.log")
            self.assertNotIn("log_filename", rows["external"])
            self.assertNotIn(str(base), response.get_data(as_text=True))
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            web = client.get("/history", headers={"X-Token": TOKEN})
            self.assertEqual(web.status_code, 200)
            self.assertIn('/logfile/first.log?back=/history', web.get_data(as_text=True))
            self.assertEqual(client.get("/api/logfile/first.log?format=json").status_code, 404)

    def test_log_references_reject_unsafe_fields_and_allow_unicode_basename(self):
        with isolated_app() as (app, base):
            from fls_manager import models

            unsafe = [None, 7, True, [], {}, "", "../outside.log", "log/../other.log",
                      str(base / "log" / ".." / "outside.log"), str(base / "outside.log"),
                      "C:\\private\\sample.log", "nested/sample.log", "a\\sample.log",
                      "x:stream.log", "sample.log\n", "a\x00.log", "a\x7f.log",
                      " sample.log", "sample.txt", "token=super-secret.log", "a" * 256 + ".log"]
            rows = [{"id": str(index), "task_id": "daily", "log_file": value}
                    for index, value in enumerate(unsafe)]
            rows.append({"id": "valid", "task_id": "daily", "log_file": "历史 运行.log"})
            models.save_task_history(rows)
            response = app.test_client().get("/api/history?limit=100", headers={"X-Token": TOKEN})
            self.assertEqual(response.status_code, 200)
            for item in response.json["items"]:
                with self.subTest(id=item["id"]):
                    if item["id"] == "valid":
                        self.assertEqual(item["log_filename"], "历史 运行.log")
                    else:
                        self.assertNotIn("log_filename", item)

    def test_deleted_task_history_opens_recorded_log_instead_of_latest_and_masks_download(self):
        with isolated_app() as (app, base):
            from fls_manager import models

            recorded = base / "log" / "previous.log"
            recorded.write_text("previous run\ntoken=super-secret\n", encoding="utf-8")
            (base / "log" / "latest.log").write_text("different latest run\n", encoding="utf-8")
            models.save_task_history([{
                "id": "previous", "task_id": "deleted-task", "status": "success",
                "log_file": str(recorded),
            }])
            client = app.test_client()
            headers = {"X-Token": TOKEN}
            row = client.get("/api/history", headers=headers).json["items"][0]
            route = "/api/logfile/" + row["log_filename"]
            text = client.get(route + "?format=json", headers=headers)
            download = client.get(route + "/download", headers=headers)
            self.assertEqual(text.status_code, 200)
            self.assertEqual(download.status_code, 200)
            self.assertIn("previous run", text.json["log"])
            self.assertNotIn("different latest run", text.json["log"])
            self.assertIn(b"previous run", download.data)
            self.assertNotIn(b"super-secret", download.data)
            self.assertEqual(client.get("/api/task/deleted-task", headers=headers).status_code, 404)
            recorded.unlink()
            self.assertEqual(client.get(route + "?format=json", headers=headers).status_code, 404)

    def test_history_api_filters_paginates_and_masks_sensitive_values(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager import models

            models.save_task_history([
                {
                    "id": "history-3", "task_id": "task-1", "task_name": "Alpha",
                    "command": "python alpha.py token=super-secret", "status": "failed",
                    "start_at": "2026-11-25 03:00:00", "message": "failed",
                    "log_file": "/private/path/alpha.log", "env": {"SECRET": "drop"},
                },
                {
                    "id": "history-2", "task_id": "task-2", "task_name": "Alpha again",
                    "command": "python alpha_again.py", "status": "failed",
                    "start_at": "2026-11-25 02:00:00", "message": "retry failed",
                },
                {
                    "id": "history-1", "task_id": "task-3", "task_name": "Beta",
                    "command": "python beta.py", "status": "success",
                    "start_at": "2026-11-25 01:00:00", "message": "ok",
                },
            ])
            client = app.test_client()
            headers = {"X-Token": TOKEN}

            first = client.get("/api/history?q=alpha&status=failed&limit=1", headers=headers)
            second = client.get("/api/history?q=alpha&status=failed&limit=1&page=2", headers=headers)

            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.headers.get("Cache-Control"), "no-store")
            self.assertEqual(first.json["total"], 2)
            self.assertEqual(first.json["pages"], 2)
            self.assertEqual(first.json["items"][0]["id"], "history-3")
            self.assertIn("token=sup*****cret", first.json["items"][0]["command"])
            self.assertNotIn("log_file", first.json["items"][0])
            self.assertNotIn("private/path", first.get_data(as_text=True))
            self.assertNotIn("drop", first.get_data(as_text=True))
            self.assertEqual(second.json["items"][0]["id"], "history-2")

    def test_history_export_is_bounded_authenticated_and_uses_safe_rows(self):
        with isolated_app() as (app, _base_dir):
            from fls_manager import models

            models.save_task_history([{
                "id": "history-1", "task_id": "task-1", "task_name": "Demo",
                "command": "=1+1 token=super-secret", "status": "success",
                "message": "ok", "log_file": "/private/path/task.log",
            }])
            client = app.test_client()
            unauthorized = client.get("/api/history/export")
            response = client.get("/api/history/export", headers={"X-Token": TOKEN})
            body = response.get_data()

            self.assertEqual(unauthorized.status_code, 401)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            self.assertIn(b"attachment; filename=\"fls-history-", response.headers["Content-Disposition"].encode())
            self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b"'=1+1 token=sup*****cret", body)
            self.assertNotIn(b"private/path", body)

    def test_history_api_rejects_invalid_filters_and_unauthenticated_reads(self):
        with isolated_app() as (app, _base_dir):
            client = app.test_client()
            self.assertEqual(client.get("/api/history").status_code, 401)
            for query in ("page=0", "page=bad", "limit=101", "status=invalid", "q=" + "x" * 201):
                with self.subTest(query=query):
                    response = client.get("/api/history?" + query, headers={"X-Token": TOKEN})
                    self.assertEqual(response.status_code, 400)
                    self.assertFalse(response.json["ok"])


if __name__ == "__main__":
    unittest.main()
