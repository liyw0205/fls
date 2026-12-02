import os
import unittest
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class NativeScriptDownloadTests(unittest.TestCase):
    def test_native_session_downloads_large_binary_and_empty_files(self):
        with isolated_app() as (app, base):
            from fls_manager.native_sessions import create_native_session

            name = "归档 脚本.bin"
            data = bytes(range(256)) * (9 * 1024)
            (base / "scripts" / name).write_bytes(data)
            (base / "scripts" / "empty.py").write_bytes(b"")
            client = app.test_client()
            self.assertEqual(client.get("/api/scripts/download?path=empty.py").status_code, 401)
            with app.app_context():
                session, _csrf, _age = create_native_session(TOKEN, remember=True, verified=True)
            client.set_cookie("fls_native_session", session)
            response = client.get("/api/scripts/download", query_string={"path": name})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Content-Length"], str(len(data)))
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertIn("attachment", response.headers["Content-Disposition"])
            self.assertIn("filename*=", response.headers["Content-Disposition"])
            self.assertEqual(response.data, data)
            response.close()
            empty = client.get("/api/scripts/download?path=empty.py")
            self.assertEqual(empty.status_code, 200)
            self.assertEqual(empty.data, b"")
            empty.close()

    def test_rejects_unsafe_missing_and_special_paths_without_changing_files(self):
        with isolated_app() as (app, base):
            scripts = base / "scripts"
            (scripts / "folder").mkdir()
            (scripts / "demo.py").write_bytes(b"content")
            (scripts / "link").symlink_to(scripts / "demo.py")
            (scripts / "dir-link").symlink_to(scripts / "folder", target_is_directory=True)
            if hasattr(os, "mkfifo"):
                os.mkfifo(scripts / "pipe")
            client = app.test_client()
            for path, status in [
                ("", 400), ("../outside", 400), ("/etc/passwd", 400),
                ("C:\\secret", 400), ("link", 400), ("dir-link/a", 400),
                ("missing.py", 404), ("folder", 400),
                *(([("pipe", 400)]) if hasattr(os, "mkfifo") else []),
            ]:
                with self.subTest(path=path):
                    response = client.get("/api/scripts/download", query_string={"path": path},
                                          headers={"X-Token": TOKEN})
                    self.assertEqual(response.status_code, status, response.data)
                    self.assertNotIn(str(base), response.get_data(as_text=True))
            self.assertEqual((scripts / "demo.py").read_bytes(), b"content")

    def test_response_close_releases_file_and_directory_leases(self):
        with isolated_app() as (app, base):
            from fls_manager.routes.scripts import native_download
            from fls_manager.script_workspace import acquire_script_workspace_lease
            from fls_manager.backup_lease import release_process_lease
            from fls_manager.data_access import PanelStorageBusy

            (base / "scripts" / "large.bin").write_bytes(b"x" * (256 * 1024))
            client = app.test_client()
            opened = []
            original = native_download._open_download

            def capture(*args, **kwargs):
                result = original(*args, **kwargs)
                opened.append(result[0])
                return result

            with patch.object(native_download, "_open_download", side_effect=capture):
                response = client.get("/api/scripts/download?path=large.bin",
                                      headers={"X-Token": TOKEN}, buffered=False)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(opened[0].closed)
                with self.assertRaises(PanelStorageBusy):
                    acquire_script_workspace_lease(exclusive=True)
                response.close()
                self.assertTrue(opened[0].closed)
                lease = acquire_script_workspace_lease(exclusive=True)
                release_process_lease(lease)
                head = client.head("/api/scripts/download?path=large.bin", headers={"X-Token": TOKEN})
                self.assertEqual(head.status_code, 200)
                self.assertEqual(head.data, b"")
                head.close()
                self.assertTrue(opened[-1].closed)

    def test_shortened_file_fails_and_growth_does_not_extend_declared_download(self):
        with isolated_app() as (app, base):
            target = base / "scripts" / "large.bin"
            target.write_bytes(b"x" * (256 * 1024))
            client = app.test_client()
            response = client.get("/api/scripts/download?path=large.bin",
                                  headers={"X-Token": TOKEN}, buffered=False)
            target.write_bytes(b"short")
            with self.assertRaises(OSError):
                list(response.response)
            response.close()
            target.write_bytes(b"original")
            response = client.get("/api/scripts/download?path=large.bin",
                                  headers={"X-Token": TOKEN}, buffered=False)
            with target.open("ab") as stream:
                stream.write(b"new bytes")
            self.assertEqual(b"".join(response.response), b"original")
            response.close()

    def test_parent_link_swap_is_rejected_before_any_bytes_are_returned(self):
        with isolated_app() as (app, base):
            from fls_manager.routes.scripts import native_download

            directory = base / "scripts" / "folder"
            directory.mkdir()
            (directory / "data.bin").write_bytes(b"inside")
            outside = base / "outside"
            outside.mkdir()
            (outside / "data.bin").write_bytes(b"outside-secret")
            original = native_download._path_target
            swapped = False

            def swap(value):
                nonlocal swapped
                result = original(value)
                if not swapped:
                    swapped = True
                    directory.rename(directory.with_name("saved"))
                    directory.symlink_to(outside, target_is_directory=True)
                return result

            with patch.object(native_download, "_path_target", side_effect=swap):
                response = app.test_client().get("/api/scripts/download?path=folder/data.bin",
                                                headers={"X-Token": TOKEN})
            self.assertEqual(response.status_code, 400)
            self.assertNotIn(b"outside-secret", response.data)

    def test_restore_busy_does_not_open_file_and_web_download_stays_compatible(self):
        with isolated_app() as (app, base):
            from fls_manager.routes.scripts import native_download
            from fls_manager.data_access import PanelStorageBusy

            target = base / "scripts" / "demo.bin"
            target.write_bytes(b"\x00\xfflegacy-compatible")
            client = app.test_client()
            with patch.object(native_download, "directory_job", side_effect=PanelStorageBusy), \
                    patch.object(native_download, "_open_download") as opened:
                response = client.get("/api/scripts/download?path=demo.bin", headers={"X-Token": TOKEN})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json["code"], "panel_storage_busy")
                self.assertEqual(response.headers["Retry-After"], "1")
                opened.assert_not_called()
            response = client.get("/scripts/download/demo.bin", headers={"X-Token": TOKEN})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, target.read_bytes())
            response.close()
