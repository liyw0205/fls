import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_ui_route_components import TOKEN, isolated_app


class NativeOnlineSourceReceiptTests(unittest.TestCase):
    request_id = "a" * 32
    original_id = "b" * 32
    prefix = "/api/online-scripts/"

    def headers(self, app):
        return {"X-Token": TOKEN, "X-FLS-Installation": app.config["NATIVE_INSTALLATION"]["installation_id"]}

    def save_body(self, app):
        from fls_manager.online_scripts import source
        from fls_manager.routes.online_scripts.source_json import _source_cache_revision
        return {"record_result": True, "request_id": self.request_id,
                "cache_revision": _source_cache_revision(source.read_cache_text(strict=True)),
                "json_text": json.dumps([{"id": "demo", "name": "private name", "type": "raw",
                    "link": "https://example.invalid/private.sh"}])}

    def seed(self, *, published=False, failed=False):
        from fls_manager.online_scripts import constants, source
        fingerprint = source.online_script_cache_fingerprint()
        constants.update_online_refresh_state(id="c" * 32, request_id=self.original_id, running=False,
            status="失败" if failed else "结果未知", error="fixture original failure",
            expected_cache_fingerprint=fingerprint,
            published_cache_fingerprint=fingerprint if published else "",
            source_fingerprint=source.online_script_source_fingerprint())

    def original(self, app, request_id=None):
        response = app.test_client().get(self.prefix + "source-action-requests/" + (request_id or self.request_id),
            headers=self.headers(app))
        self.assertEqual(response.status_code, 200, response.json)
        return response.json["receipt"]

    def join_refresh(self):
        for worker in threading.enumerate():
            if worker.name == "fls-online-scripts-refresh":
                worker.join(8)
                self.assertFalse(worker.is_alive(), "fixture refresh worker did not exit")

    def test_real_save_is_frozen_after_later_cache_changes_and_never_replayed(self):
        with isolated_app() as (app, root):
            from fls_manager import online_source_actions as actions
            from fls_manager.online_scripts import source
            from fls_manager.routes.online_scripts import source_json, refresh
            client = app.test_client()
            body = self.save_body(app)
            saved = client.put(self.prefix + "source", json=body, headers=self.headers(app))
            self.assertEqual(saved.status_code, 200, saved.json)
            self.assertEqual(saved.json["receipt"]["code"], "source_saved")
            source.save_online_script_cache([])
            path = root / ".online_source_requests" / (self.request_id + ".json")
            raw = path.read_bytes()
            before = source.read_cache_text()
            with patch.object(source_json, "read_cache_text", side_effect=AssertionError("current cache")), \
                    patch.object(source_json, "save_online_script_cache", side_effect=AssertionError("save")), \
                    patch.object(refresh, "get_online_refresh_state", side_effect=AssertionError("history")), \
                    patch.object(actions, "_write", side_effect=AssertionError("writer")):
                receipt = self.original(app)
                replay = client.put(self.prefix + "source", json=body, headers=self.headers(app))
                unmarked = client.put(self.prefix + "source", json={key: value for key, value in body.items()
                    if key != "record_result"}, headers=self.headers(app))
            self.assertEqual(receipt, saved.json["receipt"])
            self.assertEqual(replay.json["receipt"], receipt)
            self.assertEqual(unmarked.status_code, 409, unmarked.json)
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(source.read_cache_text(), before)
            self.assertNotIn(b"private", raw)

    def test_save_effect_then_terminal_or_postsave_read_failure_remains_unknown(self):
        for mode in ("terminal", "read"):
            with self.subTest(mode=mode), isolated_app() as (app, _):
                from fls_manager import online_source_actions as actions
                from fls_manager.online_scripts import source
                from fls_manager.routes.online_scripts import source_json
                body = self.save_body(app)
                write, read, reads = actions._write, source_json.read_cache_text, []

                def fail_terminal(row, key):
                    if row["state"] == "finished":
                        raise OSError("terminal fixture failure")
                    return write(row, key)

                def fail_read(*args, **kwargs):
                    reads.append(True)
                    if len(reads) == 2:
                        raise OSError("postsave fixture failure")
                    return read(*args, **kwargs)

                fault = patch.object(actions, "_write", side_effect=fail_terminal) if mode == "terminal" \
                    else patch.object(source_json, "read_cache_text", side_effect=fail_read)
                with fault:
                    result = app.test_client().put(self.prefix + "source", json=body, headers=self.headers(app))
                self.assertEqual(result.status_code, 503 if mode == "terminal" else 500, result.json)
                self.assertEqual(source.load_online_script_cache()[0]["id"], "demo")
                receipt = self.original(app)
                self.assertEqual(receipt["status"], "unknown")
                with patch.object(source_json, "save_online_script_cache", side_effect=AssertionError("repeat save")):
                    replay = app.test_client().put(self.prefix + "source", json=body, headers=self.headers(app))
                self.assertEqual(replay.json["receipt"], receipt)

    def test_concurrent_http_save_has_one_cache_write_and_one_frozen_result(self):
        with isolated_app() as (app, _):
            from fls_manager.routes.online_scripts import source_json
            body, headers = self.save_body(app), self.headers(app)
            write = source_json.save_online_script_cache
            with patch.object(source_json, "save_online_script_cache", wraps=write) as effect:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(lambda _: app.test_client().put(self.prefix + "source", json=body,
                        headers=headers), range(4)))
            for result in results:
                self.assertEqual(result.status_code, 200, result.json)
                self.assertIn(result.json["receipt"]["status"], ("unknown", "saved"))
            self.assertEqual(effect.call_count, 1)
            self.assertEqual(self.original(app)["status"], "saved")

    def test_save_validation_and_revision_conflict_freeze_rejection_without_writes(self):
        for mode in ("revision", "invalid_json", "oversized"):
            with self.subTest(mode=mode), isolated_app() as (app, _):
                from fls_manager.online_scripts import source
                from fls_manager.routes.online_scripts import source_json
                body = self.save_body(app)
                if mode == "revision":
                    body["cache_revision"] = "0" * 64
                elif mode == "invalid_json":
                    body["json_text"] = "{}"
                before = source.read_cache_text()
                with patch.object(source_json, "SOURCE_CACHE_MAX_BYTES", 4 if mode == "oversized" else 4 * 1024 * 1024), \
                        patch.object(source_json, "save_online_script_cache", side_effect=AssertionError("write")):
                    result = app.test_client().put(self.prefix + "source", json=body, headers=self.headers(app))
                self.assertEqual(result.status_code, {"revision": 409, "invalid_json": 400, "oversized": 413}[mode], result.json)
                self.assertEqual(self.original(app)["status"], "rejected")
                self.assertEqual(source.read_cache_text(), before)

    def test_prepare_and_capacity_failures_block_all_five_operations(self):
        for action in ("source_save", "refresh", "refresh_retry", "refresh_confirm", "refresh_recover"):
            for mode in ("prepare", "full"):
                with self.subTest(action=action, mode=mode), isolated_app() as (app, _):
                    from fls_manager import online_source_actions as actions
                    from fls_manager.routes.online_scripts import source_json, refresh
                    body = {"request_id": self.request_id, "record_result": True}
                    if action == "source_save":
                        body, method, path = self.save_body(app), "put", "source"
                    else:
                        method, path = "post", action.replace("_", "-")
                        if action != "refresh":
                            path += "/" + self.original_id
                        if action in ("refresh", "refresh_retry"):
                            body["proxy_id"] = ""
                    if mode == "full":
                        actions.prepare("d" * 32, "source_save", None, {}, app.secret_key)
                    fault = patch.object(actions, "_write", side_effect=OSError("fixture disk full")) if mode == "prepare" \
                        else patch.object(actions, "MAX_RECORDS", 1)
                    with fault, patch.object(source_json, "_save_source_json") as save, \
                            patch.object(refresh, "_submit_online_refresh") as start, \
                            patch.object(refresh, "_submit_online_refresh_retry") as retry, \
                            patch.object(refresh, "_confirm_online_refresh_result") as confirm, \
                            patch.object(refresh, "_recover_online_refresh") as recover:
                        result = getattr(app.test_client(), method)(self.prefix + path, json=body, headers=self.headers(app))
                    self.assertEqual(result.status_code, 503, result.json)
                    for operation in (save, start, retry, confirm, recover):
                        operation.assert_not_called()

    def test_confirm_freezes_both_conclusions_and_repair_does_not_publish(self):
        for action, published, terminal in (("refresh_confirm", False, False), ("refresh_confirm", True, False),
                                          ("refresh_recover", False, False), ("refresh_confirm", False, True),
                                          ("refresh_recover", False, True)):
            with self.subTest(action=action, published=published, terminal=terminal), isolated_app() as (app, root):
                from fls_manager import online_source_actions as actions
                from fls_manager.online_scripts import constants, source
                from fls_manager.routes.online_scripts import refresh
                self.seed(published=published)
                if action == "refresh_recover":
                    constants.ONLINE_REFRESH_HISTORY_FILE.write_text("{}", encoding="utf-8")
                endpoint = self.prefix + action.replace("_", "-") + "/" + self.original_id
                body = {"request_id": self.request_id, "record_result": True}
                cache = source.read_cache_text()
                write = actions._write

                def save_result(row, key):
                    if terminal and row["state"] == "finished":
                        raise OSError("terminal result fixture failure")
                    return write(row, key)

                with patch.object(actions, "_write", side_effect=save_result), \
                        patch.object(refresh, "start_refresh_thread", side_effect=AssertionError("fetch")):
                    result = app.test_client().post(endpoint, json=body, headers=self.headers(app))
                self.assertEqual(result.status_code, 503 if terminal else 200, result.json)
                self.assertEqual(result.json["receipt"]["code"], "interrupted" if terminal else
                    "receipt_recovered" if action == "refresh_recover" else "published" if published else "not_published")
                if action == "refresh_recover":
                    self.assertIn(self.original_id, json.loads(constants.ONLINE_REFRESH_HISTORY_FILE.read_bytes()))
                else:
                    self.assertEqual(constants.get_online_refresh_request(self.original_id)["confirmation"],
                        "published" if published else "not_published")
                self.assertEqual(source.read_cache_text(), cache)
                constants.ONLINE_REFRESH_STATE_FILE.unlink(missing_ok=True)
                constants.ONLINE_REFRESH_HISTORY_FILE.unlink(missing_ok=True)
                source.save_online_script_cache([])
                path = root / ".online_source_requests" / (self.request_id + ".json")
                raw = path.read_bytes()
                with patch.object(refresh, "_confirm_online_refresh_result", side_effect=AssertionError("reconfirm")), \
                        patch.object(refresh, "_recover_online_refresh", side_effect=AssertionError("repair")), \
                        patch.object(actions, "_write", side_effect=AssertionError("writer")):
                    receipt = self.original(app)
                    duplicate = app.test_client().post(endpoint, json=body, headers=self.headers(app))
                self.assertEqual(receipt, result.json["receipt"])
                self.assertEqual(duplicate.json["receipt"], receipt)
                self.assertEqual(path.read_bytes(), raw)

    def test_refresh_and_retry_use_real_worker_once_without_claiming_publication(self):
        for retry, terminal in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(retry=retry, terminal=terminal), isolated_app() as (app, root):
                from fls_manager import online_source_actions as actions
                from fls_manager.online_scripts import source, constants
                from fls_manager.routes.online_scripts import refresh
                if retry:
                    self.seed(failed=True)
                calls = []

                class Download:
                    status_code = 200
                    headers = {}

                    def iter_content(self, **kwargs):
                        yield b"[]"

                    def close(self):
                        pass

                def fetch(*args, **kwargs):
                    calls.append(True)
                    return Download()

                endpoint = self.prefix + ("refresh-retry/" + self.original_id if retry else "refresh")
                body = {"request_id": self.request_id, "record_result": True, "proxy_id": ""}
                write = actions._write

                def save_result(row, key):
                    if terminal and row["state"] == "finished":
                        raise OSError("terminal result fixture failure")
                    return write(row, key)

                with patch.object(actions, "_write", side_effect=save_result), \
                        patch.object(source.requests, "get", side_effect=fetch):
                    try:
                        result = app.test_client().post(endpoint, json=body, headers=self.headers(app))
                    finally:
                        self.join_refresh()
                self.assertEqual(result.status_code, 503 if terminal else 202, result.json)
                self.assertEqual(len(calls), 1)
                self.assertEqual(result.json["receipt"]["status"], "unknown" if terminal else "accepted")
                self.assertEqual(result.json["receipt"]["original_request_id"], self.original_id if retry else None)
                raw = (root / ".online_source_requests" / (self.request_id + ".json")).read_bytes()
                constants.ONLINE_REFRESH_STATE_FILE.unlink(missing_ok=True)
                constants.ONLINE_REFRESH_HISTORY_FILE.unlink(missing_ok=True)
                with patch.object(refresh, "get_online_refresh_state", side_effect=AssertionError("state")), \
                        patch.object(refresh, "start_refresh_thread", side_effect=AssertionError("launch")), \
                        patch.object(actions, "_write", side_effect=AssertionError("writer")):
                    self.assertEqual(self.original(app), result.json["receipt"])
                    duplicate = app.test_client().post(endpoint, json=body, headers=self.headers(app))
                    legacy = {key: value for key, value in body.items() if key != "record_result"}
                    if retry:
                        legacy["retry_request_id"] = legacy.pop("request_id")
                    unmarked = app.test_client().post(endpoint, json=legacy, headers=self.headers(app))
                    web = app.test_client().post(endpoint.replace("/api/", "/"), data=legacy, headers={"X-Token": TOKEN})
                self.assertEqual(duplicate.json["receipt"], result.json["receipt"])
                self.assertEqual(unmarked.status_code, 409, unmarked.json)
                self.assertEqual(web.status_code, 409, web.get_data(as_text=True)[:1000])
                self.assertEqual((root / ".online_source_requests" / (self.request_id + ".json")).read_bytes(), raw)

    def test_legacy_web_preserves_corrupt_original_without_retry_or_claiming_not_started(self):
        for retry in (False, True):
            with self.subTest(retry=retry), isolated_app() as (app, root):
                from fls_manager import online_source_actions as actions
                from fls_manager.routes.online_scripts import refresh
                body = {"request_id": self.request_id, "record_result": True, "proxy_id": ""}
                actions.prepare(self.request_id, "refresh_retry" if retry else "refresh",
                    self.original_id if retry else None, body, app.secret_key)
                path = root / ".online_source_requests" / (self.request_id + ".json")
                corrupt = b'{"private":"fixture corrupt original"}'
                path.write_bytes(corrupt)
                endpoint = "/online-scripts/" + ("refresh-retry/" + self.original_id if retry else "refresh")
                form = {"retry_request_id" if retry else "request_id": self.request_id, "proxy_id": ""}
                with patch.object(refresh, "reserve_online_refresh", side_effect=AssertionError("reserve")), \
                        patch.object(refresh, "start_refresh_thread", side_effect=AssertionError("launch")):
                    result = app.test_client().post(endpoint, data=form, headers={"X-Token": TOKEN})
                self.assertEqual(result.status_code, 503)
                html = result.get_data(as_text=True)
                self.assertIn("结果仍未知", html)
                self.assertNotIn("同步未启动", html)
                self.assertNotIn("重试未启动", html)
                self.assertNotIn('action="/online-scripts/refresh"', html)
                self.assertNotIn("fixture corrupt original", html)
                self.assertEqual(path.read_bytes(), corrupt)

    def test_legacy_refresh_with_same_id_is_not_claimed_as_new_admission(self):
        with isolated_app() as (app, _):
            from fls_manager.routes.online_scripts import refresh
            from fls_manager.online_scripts import constants, source
            constants.update_online_refresh_state(id="c" * 32, request_id=self.request_id, running=False,
                status="已完成", expected_cache_fingerprint=source.online_script_cache_fingerprint(),
                source_fingerprint=source.online_script_source_fingerprint())
            with patch.object(refresh, "start_refresh_thread", side_effect=AssertionError("relaunch")):
                result = app.test_client().post(self.prefix + "refresh", json={"request_id": self.request_id,
                    "record_result": True, "proxy_id": ""}, headers=self.headers(app))
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["receipt"]["code"], "legacy_request_exists")
            self.assertEqual(self.original(app)["status"], "unknown")

    def test_strict_bodies_auth_csrf_and_installation_fail_before_registration(self):
        with isolated_app() as (app, root):
            from fls_manager.routes.online_scripts import refresh
            client = app.test_client()
            endpoint = self.prefix + "refresh"
            body = {"request_id": self.request_id, "record_result": True, "proxy_id": ""}
            cases = ({**body, "record_result": False}, {**body, "extra": "no"},
                     {**body, "request_id": "bad"}, {**body, "proxy_id": 1})
            with patch.object(refresh, "_submit_online_refresh", side_effect=AssertionError("dispatch")):
                for data in cases:
                    self.assertEqual(client.post(endpoint, json=data, headers=self.headers(app)).status_code, 400)
                duplicate = client.post(endpoint, data='{"record_result":true,"record_result":true}',
                    content_type="application/json", headers=self.headers(app))
                self.assertEqual(duplicate.status_code, 400)
                missing = client.post(endpoint, json=body, headers={"X-Token": TOKEN})
                self.assertEqual(missing.status_code, 400, missing.json)
                changed = client.post(endpoint, json=body,
                    headers={**self.headers(app), "X-FLS-Installation": "f" * 32})
                self.assertEqual(changed.status_code, 409, changed.json)
                self.assertEqual(client.post(endpoint, json=body).status_code, 400)
                with client.session_transaction() as session:
                    session.update(token=TOKEN, token_expire_at=4102444800, security_verified=True, csrf_token="fixture")
                self.assertEqual(client.post(endpoint, json=body,
                    headers={"X-FLS-Installation": self.headers(app)["X-FLS-Installation"]}).status_code, 400)
            self.assertFalse((root / ".online_source_requests").exists())
