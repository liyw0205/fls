import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests.test_ui_route_components import isolated_app


class OnlineInstallActionReceiptTests(unittest.TestCase):
    request_id, install_id, child_id = "a" * 32, "b" * 32, "c" * 32

    def test_all_results_freeze_without_storing_installation_inputs(self):
        with isolated_app() as (app, root):
            from fls_manager import online_install_actions as actions
            index = 1
            for action, outcomes in actions._OUTCOMES.items():
                for outcome in outcomes:
                    with self.subTest(action=action, outcome=outcome):
                        identifier = f"{index:032x}"
                        index += 1
                        install_id = identifier if action == "install" else self.install_id
                        child = self.child_id if action == "install_retry" else None
                        data = {"path": "/private/path", "proxy_id": "private-proxy", "task_indexes": ["123"]}
                        context, created = actions.prepare(identifier, action, install_id, data, app.secret_key)
                        self.assertTrue(created)
                        unknown = actions.original_result(identifier, app.secret_key)
                        self.assertEqual(unknown["state"], "unknown")
                        self.assertIsNone(unknown["child_install_id"])
                        actions.finish(context, *outcome, child_install_id=child)
                        path = root / ".online_install_actions" / (identifier + ".json")
                        raw = path.read_bytes()
                        self.assertNotIn(b"private", raw)
                        self.assertNotIn(b"task_indexes", raw)
                        self.assertNotIn(app.secret_key.encode(), raw)
                        result = actions.original_result(identifier, app.secret_key)
                        self.assertEqual(set(result), {"request_id", "kind", "action", "state", "status",
                            "install_id", "child_install_id", "stop", "publication", "scheduler", "code"})
                        self.assertEqual(result["kind"], "online_script_install")
                        self.assertEqual(result["install_id"], install_id)
                        self.assertEqual(result["child_install_id"], child)
                        self.assertEqual(tuple(result[key] for key in actions._OUTCOME_FIELDS), outcome)
                        self.assertFalse(actions.prepare(identifier, action, install_id, data, app.secret_key)[1])
                        with self.assertRaises(actions.InstallActionError):
                            actions.finish(context, *outcome, child_install_id=child)
                        self.assertEqual(path.read_bytes(), raw)

    def test_child_identity_cannot_replace_original_or_action_identity(self):
        with isolated_app() as (app, root):
            from fls_manager import online_install_actions as actions
            context, _ = actions.prepare(self.request_id, "install_retry", self.install_id, {}, app.secret_key)
            outcome = ("accepted", "not_applicable", "unknown", "unknown", "retry_accepted")
            before = (root / ".online_install_actions" / (self.request_id + ".json")).read_bytes()
            for child in (None, self.request_id, self.install_id, "bad", [], True):
                with self.subTest(child=child), self.assertRaises(actions.InstallActionError):
                    actions.finish(context, *outcome, child_install_id=child)
                self.assertEqual((root / ".online_install_actions" / (self.request_id + ".json")).read_bytes(), before)
            actions.finish(context, *outcome, child_install_id=self.child_id)
            self.assertEqual(actions.original_result(self.request_id, app.secret_key)["child_install_id"], self.child_id)

    def test_original_read_never_locks_or_reads_mutable_installations(self):
        with isolated_app() as (app, root):
            from fls_manager import online_install_actions as actions
            from fls_manager.routes.online_scripts import install
            with patch.object(actions, "_locked", side_effect=AssertionError("writer")), \
                    patch.object(install, "get_online_install_job", side_effect=AssertionError("current")):
                with self.assertRaises(actions.InstallActionError) as missing:
                    actions.original_result(self.request_id, app.secret_key)
                self.assertEqual(missing.exception.status, 404)
            self.assertFalse((root / ".online_install_actions").exists())
            self.assertFalse((root / ".online_install_actions.lock").exists())
            context, _ = actions.prepare(self.request_id, "install_stop", self.install_id, {}, app.secret_key)
            actions.finish(context, "requested", "persisted", "not_applicable", "not_applicable", "stop_requested")
            with actions._locked(), patch.object(install, "get_online_install_job", side_effect=AssertionError("current")):
                result = actions.original_result(self.request_id, app.secret_key)
            self.assertEqual(result["stop"], "persisted")
            self.assertNotIn("exited", result.values())

    def test_changed_action_installation_or_selection_conflicts(self):
        with isolated_app() as (app, _):
            from fls_manager import online_install_actions as actions
            actions.prepare(self.request_id, "install_retry", self.install_id, {"force": False}, app.secret_key)
            for action, install, data in (
                ("install_retry", self.install_id, {"force": True}),
                ("install_retry", self.child_id, {"force": False}),
                ("install_start_retry", self.install_id, {"force": False}),
            ):
                with self.subTest(action=action, install=install), self.assertRaises(actions.InstallActionError) as error:
                    actions.prepare(self.request_id, action, install, data, app.secret_key)
                self.assertEqual(error.exception.status, 409)
            for action, install in (("install", self.install_id), ("install_retry", self.request_id),
                    ("install_start_retry", None), ([], self.install_id)):
                with self.subTest(action=action), self.assertRaises(actions.InstallActionError) as error:
                    actions.prepare(self.request_id, action, install, {}, app.secret_key)
                self.assertEqual(error.exception.status, 400)

    def test_failed_terminal_publish_preserves_unknown_and_never_reclaims(self):
        with isolated_app() as (app, root):
            from fls_manager import online_install_actions as actions
            context, _ = actions.prepare(self.request_id, "install", self.request_id, {}, app.secret_key)
            path = root / ".online_install_actions" / (self.request_id + ".json")
            before = path.read_bytes()
            with patch.object(actions, "publish_receipt", side_effect=OSError("terminal storage failed")):
                with self.assertRaises(actions.InstallActionError):
                    actions.finish(context, "accepted", "not_applicable", "unknown", "unknown", "install_accepted")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(actions.original_result(self.request_id, app.secret_key)["code"], "interrupted")
            self.assertFalse(actions.prepare(self.request_id, "install", self.request_id, {}, app.secret_key)[1])
            with patch.object(actions, "MAX_RECORDS", 1):
                self.assertFalse(actions.prepare(self.request_id, "install", self.request_id, {}, app.secret_key)[1])
                with self.assertRaises(actions.InstallActionError) as error:
                    actions.prepare(self.install_id, "install", self.install_id, {}, app.secret_key)
                self.assertEqual(error.exception.code, "install_action_receipts_full")

    def test_reserved_or_corrupt_action_ids_block_legacy_start_but_allow_explicit_start_recovery(self):
        with isolated_app() as (app, root):
            from flask import g
            from fls_manager import online_install_actions as actions
            actions.prepare(self.install_id, "install", self.install_id, {}, app.secret_key)
            path = root / ".online_install_actions" / (self.install_id + ".json")
            for corrupt in (False, True):
                if corrupt:
                    path.write_bytes(b"corrupt")
                with self.assertRaises(actions.InstallActionError) as error:
                    actions.guard_legacy_submission(self.install_id)
                self.assertEqual(error.exception.status, 409)
                context, _ = actions.prepare(self.request_id, "install_start_retry", self.install_id, {}, app.secret_key)
                with app.test_request_context():
                    g.online_install_action = context
                    actions.guard_legacy_submission(self.install_id)
                if corrupt:
                    self.assertEqual(path.read_bytes(), b"corrupt")

    def test_concurrent_threads_and_processes_have_one_submission_owner(self):
        with isolated_app() as (app, _):
            from fls_manager import online_install_actions as actions
            with ThreadPoolExecutor(max_workers=4) as workers:
                results = list(workers.map(lambda _: actions.prepare(self.request_id, "install",
                    self.request_id, {}, app.secret_key)[1], range(4)))
            self.assertEqual(results.count(True), 1)
            code = ("import os\nfrom fls_manager.online_install_actions import prepare\n"
                    "print(int(prepare('b'*32,'install','b'*32,{},os.environ['FLS_SECRET_KEY'])[1]))\n")
            children = [subprocess.Popen([sys.executable, "-c", code], text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
            try:
                outputs = [child.communicate(timeout=20) for child in children]
                for child, (_, errors) in zip(children, outputs):
                    self.assertEqual(child.returncode, 0, errors)
                self.assertEqual(sorted(out.strip() for out, _ in outputs), ["0", "1"])
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=5)

    def test_signed_impossible_or_corrupt_originals_cannot_be_repaired(self):
        for mode in ("signature", "duplicate", "oversize", "binding", "outcome", "child", "type"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                from fls_manager import online_install_actions as actions
                actions.prepare(self.request_id, "install_stop", self.install_id, {}, app.secret_key)
                path = root / ".online_install_actions" / (self.request_id + ".json")
                row = json.loads(path.read_bytes())
                row.pop("signature")
                if mode == "signature":
                    raw = actions._encoded({**row, "signature": "0" * 64})
                elif mode == "duplicate":
                    raw = b'{"version":1,' + path.read_bytes()[1:]
                elif mode == "oversize":
                    raw = b" " * (actions.MAX_RECORD_BYTES + 1)
                else:
                    if mode == "binding":
                        row["install_id"] = self.request_id
                    elif mode == "outcome":
                        row["status"] = "exited"
                    elif mode == "child":
                        row["child_install_id"] = self.child_id
                    else:
                        row["status"] = []
                    raw = actions._encoded({**row, "signature": actions._signature(row, app.secret_key, b"receipt")})
                path.write_bytes(raw)
                for callback in (lambda: actions.original_result(self.request_id, app.secret_key),
                        lambda: actions.prepare(self.request_id, "install_stop", self.install_id, {}, app.secret_key)):
                    with self.assertRaises(actions.InstallActionError) as error:
                        callback()
                    self.assertEqual(error.exception.status, 503)
                    self.assertEqual(path.read_bytes(), raw)

    def test_linked_receipts_are_rejected(self):
        for mode in ("symbolic", "hard"):
            with self.subTest(mode=mode), isolated_app() as (app, root):
                if mode == "hard" and not hasattr(os, "link"):
                    self.skipTest("host does not support hard links")
                from fls_manager import online_install_actions as actions
                actions.prepare(self.request_id, "install", self.request_id, {}, app.secret_key)
                path = root / ".online_install_actions" / (self.request_id + ".json")
                target = root / "linked-receipt.json"
                path.rename(target)
                try:
                    if mode == "symbolic":
                        path.symlink_to(target)
                    else:
                        os.link(target, path)
                except (OSError, NotImplementedError) as error:
                    self.skipTest(str(error))
                with self.assertRaises(actions.InstallActionError) as error:
                    actions.original_result(self.request_id, app.secret_key)
                self.assertEqual(error.exception.status, 503)

    def test_observation_is_bound_to_current_request_and_preserves_partial_effects(self):
        with isolated_app() as (app, _):
            from flask import g
            from fls_manager import online_install_actions as actions
            with app.test_request_context():
                actions.mark_attempted()
                actions.observe("ignored", "ignored", "ignored", "ignored", "ignored")
                self.assertFalse(hasattr(g, "online_install_action_outcome"))
                context, _ = actions.prepare(self.request_id, "install_task_retry", self.install_id, {}, app.secret_key)
                g.online_install_action = context
                actions.mark_attempted()
                self.assertTrue(g.online_install_action_attempted)
                actions.observe("unknown", "not_applicable", "published", "unknown", "operation_unavailable")
                outcome = g.online_install_action_outcome
                self.assertEqual(outcome, ("unknown", "not_applicable", "published", "unknown", "operation_unavailable", None))
                with self.assertRaises(ValueError):
                    actions.observe("accepted", "not_applicable", "unknown", "unknown", "install_accepted")
                self.assertEqual(g.online_install_action_outcome, outcome)


if __name__ == "__main__":
    unittest.main()
