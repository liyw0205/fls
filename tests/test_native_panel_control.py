import json
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from test_auth_backup import isolated_fls_env, load_app


class NativePanelControlTests(unittest.TestCase):
    prefix = "/api/about/native/control-requests"

    def managed(self):
        from fls_manager import instance_identity, instance_lock
        descriptor = instance_lock.acquire_instance_lock()
        return descriptor, instance_identity.register_instance(descriptor)

    def body(self, identity, request_id="a" * 32, action="restart"):
        return {"request_id": request_id, "action": action, "confirm": True,
                "expected_instance_id": identity["instance_id"], "expected_boot_id": identity["boot_id"]}

    def client(self):
        client = load_app().test_client()
        login = client.post("/api/auth/session", json={"token": "unit-token"})
        return client, {"X-CSRF-Token": login.json["csrf_token"]}

    def test_capability_requires_managed_owner_and_script_without_any_commands_or_writes(self):
        with isolated_fls_env(token="unit-token") as root:
            from fls_manager import instance_lock, panel_control as control
            client, _ = self.client()
            script = root / ("fls.bat" if os.name == "nt" else "fls.sh")
            script.write_text("fixture only", encoding="ascii")
            with patch.object(control, "_deployment", side_effect=AssertionError("GET probed deployment")), \
                    patch.object(control, "_launch_dispatcher", side_effect=AssertionError("GET launched dispatcher")):
                self.assertFalse(client.get("/api/about/native/info").json["capabilities"]["panel_control"])
                descriptor, identity = self.managed()
                try:
                    before = {str(path): (path.stat().st_mtime_ns, path.stat().st_size,
                                          None if path.suffix == ".lock" else path.read_bytes())
                              for path in root.rglob("*") if path.is_file()}
                    for _ in range(2):
                        payload = client.get("/api/about/native/info").json
                        self.assertTrue(payload["capabilities"]["panel_control"])
                        self.assertEqual(payload["instance"], identity)
                    self.assertEqual(before, {str(path): (path.stat().st_mtime_ns, path.stat().st_size,
                                                         None if path.suffix == ".lock" else path.read_bytes())
                                             for path in root.rglob("*") if path.is_file()})
                    script.unlink()
                    self.assertFalse(client.get("/api/about/native/info").json["capabilities"]["panel_control"])
                finally:
                    instance_lock.release_instance_lock(descriptor)

    def test_http_bounds_duplicate_fields_and_query_arguments_never_dispatch(self):
        with isolated_fls_env(token="unit-token"):
            from fls_manager import panel_control as control
            client, headers = self.client()
            body = {"request_id": "a" * 32, "action": "restart", "confirm": True,
                    "expected_instance_id": "b" * 32, "expected_boot_id": "c" * 32}
            with patch.object(control, "submit_request", side_effect=AssertionError("invalid request dispatched")):
                for raw, content_type, status in ((b'{"action":"restart","action":"stop"}', "application/json", 400),
                                                  (b" " * 4097, "application/json", 413),
                                                  (b"not-json", "application/json", 400),
                                                  (json.dumps(body).encode(), "text/plain", 415)):
                    response = client.post(self.prefix, data=raw, content_type=content_type, headers=headers)
                    self.assertEqual(response.status_code, status, response.json)
                    self.assertIn("no-store", response.headers["Cache-Control"])
                self.assertEqual(client.post(self.prefix + "?retry=1", json=body, headers=headers).status_code, 400)
                self.assertEqual(client.get(self.prefix + "/" + "a" * 32 + "?retry=1").status_code, 400)

    def wait(self, request_id, status):
        from fls_manager import panel_control as control
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = control.get_request(request_id)
            if result["status"] == status:
                return result
            time.sleep(0.01)
        self.fail("control did not reach " + status + ": " + repr(result))

    def test_empty_get_and_unmanaged_admission_never_create_control_state(self):
        with isolated_fls_env(token="unit-token") as root:
            from fls_manager import panel_control as control
            client, headers = self.client()
            before = set(root.rglob("*"))
            self.assertEqual(client.get(self.prefix + "/" + "a" * 32).status_code, 404)
            self.assertEqual(set(root.rglob("*")), before)
            identity = {"instance_id": "b" * 32, "boot_id": "c" * 32}
            with patch.object(control, "_launch_dispatcher") as launch:
                response = client.post(self.prefix, json=self.body(identity), headers=headers)
                self.assertEqual(response.status_code, 409, response.json)
                launch.assert_not_called()
            self.assertFalse(control.STORE.exists())

    def test_start_failure_is_saved_and_same_id_never_replays(self):
        with isolated_fls_env(token="unit-token") as root:
            from fls_manager import instance_lock, panel_control as control
            descriptor, identity = self.managed()
            try:
                client, headers = self.client()
                body = self.body(identity)
                with patch.object(control, "_deployment", return_value={"mode": "standalone", "unit": ""}), \
                        patch.object(control.threading, "Thread", side_effect=RuntimeError("test thread failure")), \
                        patch.object(control, "_exit_owner") as exit_owner:
                    response = client.post(self.prefix, json=body, headers=headers)
                    self.assertEqual(response.status_code, 503, response.json)
                    exit_owner.assert_not_called()
                record = control.get_request(body["request_id"])
                self.assertEqual(record["status"], "rejected")
                saved = {p.name: p.read_bytes() for p in control.STORE.iterdir()}
                with patch.object(control, "_launch_dispatcher") as launch, \
                        patch.object(control, "_deployment", side_effect=AssertionError("duplicate probed systemd")):
                    self.assertEqual(client.post(self.prefix, json=body, headers=headers).status_code, 200)
                    self.assertEqual(client.get(self.prefix + "/" + body["request_id"]).status_code, 200)
                    launch.assert_not_called()
                self.assertEqual(saved, {p.name: p.read_bytes() for p in control.STORE.iterdir()})
                changed = dict(body, action="stop")
                self.assertEqual(client.post(self.prefix, json=changed, headers=headers).status_code, 409)
            finally:
                instance_lock.release_instance_lock(descriptor)

    def test_stale_boot_bad_confirmation_and_authentication_never_dispatch(self):
        with isolated_fls_env(token="unit-token"):
            from fls_manager import instance_lock, panel_control as control
            descriptor, identity = self.managed()
            try:
                app = load_app()
                self.assertEqual(app.test_client().get(self.prefix + "/" + "a" * 32).status_code, 401)
                client, headers = self.client()
                self.assertEqual(client.post(self.prefix, json=self.body(identity)).status_code, 400)
                with patch.object(control, "_launch_dispatcher") as launch:
                    for changes, status in (({"confirm": False}, 400), ({"confirm": 1}, 400),
                                            ({"expected_boot_id": "f" * 32}, 409),
                                            ({"action": "kill"}, 400), ({"unexpected": True}, 400)):
                        response = client.post(self.prefix, json=dict(self.body(identity), **changes), headers=headers)
                        self.assertEqual(response.status_code, status, response.json)
                    launch.assert_not_called()
            finally:
                instance_lock.release_instance_lock(descriptor)

    def test_capacity_tamper_and_changed_receipt_fail_closed_without_replay(self):
        with isolated_fls_env(token="unit-token"):
            from fls_manager import instance_lock, panel_control as control
            descriptor, identity = self.managed()
            try:
                with patch.object(control, "_deployment", return_value={"mode": "standalone", "unit": ""}), \
                        patch.object(control.threading, "Thread", side_effect=RuntimeError("fixture")):
                    with self.assertRaises(control.ControlError):
                        control.submit_request(self.body(identity))
                with patch.object(control, "MAX_RECORDS", 1), patch.object(control, "_launch_dispatcher") as launch:
                    with self.assertRaises(control.ControlError) as caught:
                        control.submit_request(self.body(identity, "b" * 32))
                    self.assertEqual(caught.exception.code, "control_capacity")
                    launch.assert_not_called()
                path = control.STORE / ("request-" + "a" * 32 + ".json")
                original = path.read_bytes()
                row = json.loads(original)
                row["action"] = "stop"
                path.write_text(json.dumps(row), encoding="ascii")
                with self.assertRaises(control.ControlError):
                    control.get_request("a" * 32)
                path.write_bytes(original)
                snapshot = {p.name: p.read_bytes() for p in control.STORE.iterdir()}
                self.assertEqual(control.get_request("a" * 32)["status"], "rejected")
                self.assertEqual(snapshot, {p.name: p.read_bytes() for p in control.STORE.iterdir()})
            finally:
                instance_lock.release_instance_lock(descriptor)

    def test_thread_that_starts_then_raises_cannot_authorize_control(self):
        with isolated_fls_env(token="unit-token"):
            from fls_manager import instance_lock, panel_control as control
            descriptor, identity = self.managed()
            thread_type = control.threading.Thread
            threads = []

            class StartedThenRaised(thread_type):
                def start(self):
                    threads.append(self)
                    super().start()
                    raise RuntimeError("raised after real start")

            try:
                with patch.object(control, "_deployment", return_value={"mode": "standalone", "unit": ""}), \
                        patch.object(control.threading, "Thread", StartedThenRaised), \
                        patch.object(control, "_launch_dispatcher") as launch, \
                        patch.object(control, "_exit_owner") as exit_owner:
                    with self.assertRaises(control.ControlError):
                        control.submit_request(self.body(identity))
                    for thread in threads:
                        thread.join(3)
                        self.assertFalse(thread.is_alive())
                    launch.assert_not_called()
                    exit_owner.assert_not_called()
                self.assertEqual(control.get_request("a" * 32)["status"], "rejected")
            finally:
                instance_lock.release_instance_lock(descriptor)

    def test_launcher_that_starts_then_raises_cannot_authorize_owner_exit(self):
        with isolated_fls_env(token="unit-token"):
            from fls_manager import instance_lock, panel_control as control
            descriptor, identity = self.managed()
            dispatchers = []

            def launch_then_raise(row):
                thread = control.threading.Thread(target=control.dispatch_request, args=(row["request_id"],), daemon=True)
                dispatchers.append(thread)
                thread.start()
                raise RuntimeError("launcher raised after creating a dispatcher")

            try:
                with patch.object(control, "_deployment", return_value={"mode": "standalone", "unit": ""}), \
                        patch.object(control, "_launch_dispatcher", side_effect=launch_then_raise), \
                        patch.object(control, "_exit_owner") as exit_owner:
                    control.submit_request(self.body(identity))
                    self.wait("a" * 32, "rejected")
                    for thread in dispatchers:
                        thread.join(3)
                        self.assertFalse(thread.is_alive())
                    exit_owner.assert_not_called()
                self.assertEqual(control.get_request("a" * 32)["status"], "rejected")
            finally:
                instance_lock.release_instance_lock(descriptor)

    def test_real_owner_handoff_only_runs_harmless_start_once_and_stop_never_claims_stopped(self):
        for action in ("restart", "stop"):
            with self.subTest(action=action), isolated_fls_env(token="unit-token") as root:
                from fls_manager import instance_lock, panel_control as control
                script = root / ("fls.bat" if os.name == "nt" else "fls.sh")
                script.write_text("@echo off\r\necho start>>start-count\r\n" if os.name == "nt"
                                  else "#!/bin/sh\nprintf 'start\\n' >> start-count\n", encoding="ascii")
                code = (
                    "import json, sys, time\n"
                    "from fls_manager.instance_lock import acquire_instance_lock\n"
                    "from fls_manager.instance_identity import register_instance\n"
                    "from fls_manager.panel_control import submit_request\n"
                    "fd=acquire_instance_lock(); identity=register_instance(fd)\n"
                    "print(json.dumps(identity), flush=True)\n"
                    "body={'request_id':'a'*32,'action':sys.argv[1],'confirm':True,"
                    "'expected_instance_id':identity['instance_id'],'expected_boot_id':identity['boot_id']}\n"
                    "result=submit_request(body)\n"
                    "print(json.dumps(result), flush=True)\n"
                    "time.sleep(20)\n"
                )
                process = subprocess.Popen([sys.executable, "-c", code, action], stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True, env=dict(os.environ))
                try:
                    output, errors = process.communicate(timeout=22)
                    self.assertEqual(process.returncode, 0, output + errors)
                    old = json.loads(output.splitlines()[0])
                    result = self.wait("a" * 32, "dispatched")
                    deadline = time.monotonic() + 10
                    while result["dispatcher_active"] and time.monotonic() < deadline:
                        time.sleep(0.02)
                        result = control.get_request("a" * 32)
                    self.assertFalse(result["dispatcher_active"], result)
                    self.assertEqual(result["phase"], "start_returned" if action == "restart" else "owner_released")
                    count = root / "start-count"
                    self.assertEqual(count.read_text().splitlines() if count.exists() else [],
                                     ["start"] if action == "restart" else [])
                    descriptor, new = self.managed()
                    try:
                        self.assertEqual(new["instance_id"], old["instance_id"])
                        self.assertNotEqual(new["boot_id"], old["boot_id"])
                        status = control.get_request("a" * 32)
                        self.assertEqual(status["status"], "restart_observed" if action == "restart" else "dispatched")
                        for _ in range(2):
                            replay, created = control.submit_request(self.body(old, action=action))
                            self.assertFalse(created)
                            self.assertEqual(replay["status"], status["status"])
                        self.assertEqual(count.read_text().splitlines() if count.exists() else [],
                                         ["start"] if action == "restart" else [])
                    finally:
                        instance_lock.release_instance_lock(descriptor)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate(timeout=5)

    def test_old_dispatch_lease_blocks_a_new_boot_until_its_process_exits(self):
        with isolated_fls_env(token="unit-token") as root:
            from fls_manager import instance_lock, panel_control as control
            code = (
                "import sys\nfrom fls_manager.backup_lease import try_process_lease, release_process_lease\n"
                "from fls_manager.panel_control import DISPATCH\n"
                "fd=try_process_lease(DISPATCH); assert fd is not None\n"
                "print('ready',flush=True); sys.stdin.readline(); release_process_lease(fd)\n"
            )
            process = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(process.stdout.readline().strip(), "ready")
                descriptor, identity = self.managed()
                try:
                    with patch.object(control, "_launch_dispatcher") as launch:
                        with self.assertRaises(control.ControlError) as caught:
                            control.submit_request(self.body(identity))
                        self.assertEqual(caught.exception.code, "control_busy")
                        launch.assert_not_called()
                    self.assertFalse(control.STORE.exists())
                finally:
                    instance_lock.release_instance_lock(descriptor)
                process.communicate("exit\n", timeout=5)
                self.assertEqual(process.returncode, 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=5)

    def test_dispatcher_detects_a_replaced_boot_before_starting_a_panel(self):
        with isolated_fls_env(token="unit-token"):
            from fls_manager import instance_lock, panel_control as control
            from unittest.mock import MagicMock
            descriptor, old = self.managed()
            try:
                with patch.object(control, "_deployment", return_value={"mode": "standalone", "unit": ""}), \
                        patch.object(control.threading, "Thread", return_value=MagicMock()):
                    control.submit_request(self.body(old))
            finally:
                instance_lock.release_instance_lock(descriptor)
            descriptor, replacement = self.managed()
            self.assertNotEqual(old["boot_id"], replacement["boot_id"])
            try:
                def authorize(request_id, phase):
                    return control._transition(request_id, {"ready"}, "dispatched")

                with patch.object(control, "_wait_phase", side_effect=authorize), \
                        patch.object(control, "_start_panel") as start:
                    control.dispatch_request("a" * 32)
                    start.assert_not_called()
                self.assertEqual(control.get_request("a" * 32)["status"], "unknown")
            finally:
                instance_lock.release_instance_lock(descriptor)

    def test_systemd_requires_the_actual_owner_and_uses_an_independent_transient_unit(self):
        with isolated_fls_env(token="unit-token") as root:
            from types import SimpleNamespace
            from fls_manager import panel_control as control
            from fls_manager.routes.about import helpers
            (root / ("fls.bat" if os.name == "nt" else "fls.sh")).write_text("fixture only", encoding="ascii")
            with patch.object(helpers, "systemd_fls_unit", return_value="fls.service"), \
                    patch("shutil.which", return_value="/usr/bin/systemctl"), \
                    patch.object(control.subprocess, "run", return_value=SimpleNamespace(
                        stdout="MainPID=" + str(os.getpid()) + "\nRestart=on-failure\n",
                    )):
                deployment = control._deployment()
                self.assertEqual(deployment, {"mode": "systemd", "unit": "fls.service"})
            with patch.object(helpers, "systemd_fls_unit", return_value="fls.service"), \
                    patch("shutil.which", return_value="/usr/bin/systemctl"), \
                    patch.object(control.subprocess, "run", return_value=SimpleNamespace(
                        stdout="MainPID=0\nRestart=on-failure\n",
                    )):
                self.assertEqual(control._deployment()["mode"], "standalone")
            with patch.object(helpers, "systemd_fls_unit", return_value="fls.service"), \
                    patch("shutil.which", return_value="/usr/bin/systemctl"), \
                    patch.object(control.subprocess, "run", return_value=SimpleNamespace(
                        stdout="MainPID=" + str(os.getpid()) + "\nRestart=always\n",
                    )):
                with self.assertRaises(control.ControlError):
                    control._deployment()
            with patch("shutil.which", return_value="/usr/bin/systemd-run"), \
                    patch.object(control.subprocess, "run") as run, \
                    patch.object(control.subprocess, "Popen") as popen:
                control._launch_dispatcher({"request_id": "a" * 32, "deployment": deployment})
                command = run.call_args.args[0]
                self.assertEqual(command[0], "/usr/bin/systemd-run")
                self.assertIn("--service-type=exec", command)
                self.assertIn("--setenv=FLS_BASE_DIR=" + str(root.resolve()), command)
                self.assertIn("panel_control_dispatch.py", command[-2])
                popen.assert_not_called()
