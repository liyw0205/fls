import multiprocessing
import os
import unittest
from unittest.mock import patch

from tests.test_bulk_workflows import TOKEN, isolated_app


def config_writer(root, paused, ready, release, results):
    os.environ["FLS_BASE_DIR"] = root
    from fls_manager import config
    from fls_manager.data_access import PanelStorageBusy

    original = config.load_config

    def snapshot():
        current = original()
        if paused:
            ready.set()
            if not release.wait(15):
                raise RuntimeError("configuration barrier timed out")
        return current

    try:
        with patch.object(config, "load_config", side_effect=snapshot):
            config.save_config({"timezone_offset_hours": 0} if paused else {"port": 19123})
        results.put("saved")
    except PanelStorageBusy:
        results.put("busy")


class ConfigTransactionTests(unittest.TestCase):
    def stop(self, process):
        process.join(10)
        if process.is_alive():
            process.terminate()
            process.join(5)
        self.assertEqual(process.exitcode, 0)

    def competing_save(self, root):
        context = multiprocessing.get_context("spawn")
        results = context.Queue()
        process = context.Process(target=config_writer, args=(str(root), False, None, None, results))
        process.start()
        try:
            return results.get(timeout=15)
        finally:
            self.stop(process)

    def test_another_worker_cannot_publish_between_read_and_save(self):
        with isolated_app() as (_app, root):
            from fls_manager.config import load_config, save_config

            save_config({"port": 5700, "timezone_offset_hours": 8,
                         "extension": {"preserve": True}})
            context = multiprocessing.get_context("spawn")
            ready, release = context.Event(), context.Event()
            first_result, second_result = context.Queue(), context.Queue()
            first = context.Process(target=config_writer, args=(str(root), True, ready, release, first_result))
            second = context.Process(target=config_writer, args=(str(root), False, ready, release, second_result))
            first.start()
            try:
                self.assertTrue(ready.wait(15))
                second.start()
                try:
                    self.assertEqual(second_result.get(timeout=15), "busy")
                finally:
                    self.stop(second)
            finally:
                release.set()
                self.stop(first)
            self.assertEqual(first_result.get(timeout=5), "saved")
            self.assertEqual(load_config()["port"], 5700)
            save_config({"port": 19123})
            self.assertEqual(load_config()["timezone_offset_hours"], 0)
            self.assertEqual(load_config()["port"], 19123)
            self.assertEqual(load_config()["extension"], {"preserve": True})

    def test_nested_transactions_and_exceptions_release_the_process_lease(self):
        with isolated_app() as (_app, root):
            from fls_manager.config import config_transaction, load_config, save_config
            from fls_manager.backup_lease import release_process_lease, try_process_lease

            with self.assertRaisesRegex(RuntimeError, "abort"):
                with config_transaction():
                    with config_transaction():
                        save_config({"timezone_offset_hours": 0})
                    self.assertIsNone(try_process_lease(root / ".panel_config.lock"))
                    raise RuntimeError("abort")
            lease = try_process_lease(root / ".panel_config.lock")
            self.assertIsNotNone(lease)
            release_process_lease(lease)
            self.assertEqual(load_config()["timezone_offset_hours"], 0)

    def test_busy_native_save_is_rejected_before_receipt_or_application(self):
        with isolated_app() as (app, root):
            from fls_manager.backup_lease import release_process_lease, try_process_lease
            from fls_manager.config import save_config
            from fls_manager.paths import CONFIG_FILE

            save_config({"port": 5700})
            client = app.test_client()
            headers = {"X-Token": TOKEN}
            revision = client.get("/api/config/settings", headers=headers).json["revision"]
            before = CONFIG_FILE.read_bytes()
            lease = try_process_lease(root / ".panel_config.lock")
            self.assertIsNotNone(lease)
            try:
                with patch("fls_manager.routes.config.native.cleanup_logs") as cleanup, patch(
                    "fls_manager.routes.config.native.reload_scheduler",
                ) as reload:
                    response = client.post("/api/config/settings", headers=headers, json={
                        "request_id": "a" * 32, "expected_revision": revision,
                        "settings": {"port": 19123},
                    })
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json["code"], "panel_storage_busy")
                    cleanup.assert_not_called()
                    reload.assert_not_called()
                self.assertEqual(CONFIG_FILE.read_bytes(), before)
                self.assertFalse((root / "data/config_requests").exists())
            finally:
                release_process_lease(lease)

    def test_revision_check_to_publication_is_one_transaction_for_all_forms(self):
        from tests.test_config_apply_recovery import ConfigApplyRecoveryTests

        for mode in ("native", "web", "notification"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager.config import load_config, save_config
                from fls_manager.routes.config import native, page
                from fls_manager import notify_actions

                save_config({"port": 5700, "timezone_offset_hours": 0,
                             "notify_items": [{"id": "n", "name": "Notify", "channel": "webhook",
                                               "enabled": True, "log_mode": "full", "config": {}}],
                             "notify_default_ids": []})
                client, headers = app.test_client(), {"X-Token": TOKEN}
                outcomes, calls = [], []
                module, name = (notify_actions, "notification_config") if mode == "notification" else (
                    page if mode == "web" else native, "_config_snapshot",
                )
                original = getattr(module, name)

                def checked(*args, **kwargs):
                    snapshot = original(*args, **kwargs)
                    calls.append(True)
                    if len(calls) == (2 if mode == "web" else 1):
                        outcomes.append(self.competing_save(root))
                    return snapshot

                if mode == "web":
                    forms = ConfigApplyRecoveryTests()
                    data = forms.data(forms.form(client, headers=headers), admin_token=TOKEN)
                elif mode == "native":
                    data = {"request_id": "a" * 32, "settings": {"theme": "editorial"},
                            "expected_revision": client.get("/api/config/settings", headers=headers).json["revision"]}
                else:
                    data = {"request_id": "b" * 32, "action": "toggle", "item_id": "n", "enabled": False,
                            "version": notify_actions.notification_version(original(), "n")}
                with patch.object(module, name, side_effect=checked), patch.object(
                    native, "cleanup_logs",
                ), patch.object(native, "reload_scheduler"), patch.object(page, "cleanup_logs"), patch.object(
                    page, "reload_scheduler",
                ):
                    if mode == "web":
                        response = client.post("/config", data=data, headers=headers)
                    else:
                        response = client.post("/api/notify/action" if mode == "notification" else "/api/config/settings",
                                               json=data, headers=headers)
                self.assertEqual(response.status_code, 302 if mode == "web" else 200, response.get_data(as_text=True))
                self.assertEqual(outcomes, ["busy"])
                self.assertEqual(load_config()["port"], 5700)
                self.assertEqual(load_config()["timezone_offset_hours"], 0)
