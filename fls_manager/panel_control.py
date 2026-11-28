"""Persist control intent before authorizing the actual startup owner to exit."""

import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import backup_commit, instance_identity, instance_lock, source_update
from .backup_lease import release_process_lease, try_process_lease
from .paths import BASE_DIR
from .receipt_io import open_receipt

STORE = BASE_DIR / ".panel-control"
LOCK = BASE_DIR / ".panel-control.lock"
DISPATCH = BASE_DIR / ".panel-control-dispatch.lock"
ID = re.compile(r"[a-f0-9]{32}\Z")
MAX_RECORDS = 1000
MAX_BYTES = 16384
HANDSHAKE_TIMEOUT = 15
EXIT_TIMEOUT = 30
PHASES = {"accepted", "ready", "dispatched", "armed", "start_requested", "start_returned",
          "owner_released", "rejected", "unknown"}
AUTHORIZED = PHASES - {"accepted", "ready", "rejected"}
MESSAGES = {
    "invalid_control_request": "面板控制请求格式无效",
    "control_not_found": "未找到原控制请求，不能据此确认未执行",
    "control_changed": "同一请求标识不能更改控制内容，请查询原请求",
    "control_instance_changed": "面板实例或本次启动已变化，请重新读取并确认",
    "control_busy": "原控制请求或源码维护仍在处理，请先查询原请求",
    "control_capacity": "控制记录已满，不能受理新操作",
    "control_unavailable": "控制记录无法核对，请保留原请求标识，勿重复操作",
    "control_unsupported": "当前部署无法执行原生面板控制",
    "control_start_failed": "控制进程未获执行授权，请查询原请求",
    "control_unknown": "控制结果尚未确认，请查询原请求并核对实际启动身份",
}


class ControlError(RuntimeError):
    def __init__(self, code="control_unavailable", status=503):
        super().__init__(MESSAGES[code])
        self.code, self.status = code, status


def _unique(pairs):
    row = {}
    for key, value in pairs:
        if key in row:
            raise ValueError("duplicate control field")
        row[key] = value
    return row


def _encoded(row):
    return json.dumps(row, sort_keys=True, separators=(",", ":")).encode("ascii")


def _directory(*, create=False):
    if create:
        STORE.mkdir(mode=0o700, exist_ok=True)
        backup_commit._sync_directory(BASE_DIR)
    identity = backup_commit._identity(STORE)
    if identity is not None and identity["kind"] != stat.S_IFDIR:
        raise ValueError("invalid control directory")
    return identity


@contextmanager
def _transaction(*, write=False):
    descriptor = None
    try:
        if not write and backup_commit._identity(LOCK) is None:
            if _directory() is not None:
                raise ControlError()
            yield
            return
        deadline = time.monotonic() + 1
        while descriptor is None:
            descriptor = try_process_lease(LOCK, create=write, shared=not write)
            if descriptor is None:
                if time.monotonic() >= deadline:
                    raise ControlError("control_busy")
                time.sleep(0.01)
        yield
    except ControlError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ControlError() from exc
    finally:
        release_process_lease(descriptor)


def _bytes(path, limit):
    identity = backup_commit._identity(path)
    if identity is None:
        return None
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit
                or (info.st_dev, info.st_ino) != (identity["device"], identity["inode"])):
            raise ValueError("invalid control receipt")
        raw = stream.read(limit + 1)
    backup_commit._expect(path, identity)
    if len(raw) > limit:
        raise ValueError("control receipt exceeds limit")
    return raw


def _key(*, create=False):
    raw = _bytes(STORE / "key", 64)
    if raw is None and create:
        if any(STORE.glob("request-*.json")):
            raise ValueError("missing control key")
        descriptor = os.open(STORE / "key", os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        raw = os.urandom(32).hex().encode("ascii")
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        backup_commit._sync_directory(STORE)
    if raw is None or re.fullmatch(rb"[a-f0-9]{64}", raw) is None:
        raise ValueError("invalid control key")
    return raw


def _validate(row, request_id):
    if (not isinstance(row, dict) or set(row) != {
            "version", "request_id", "action", "expected_instance_id", "expected_boot_id", "deployment",
            "phase", "created_at", "updated_at", "base", "storage",
        } or type(row["version"]) is not int or row["version"] != 1
            or any(not isinstance(row[field], str) or ID.fullmatch(row[field]) is None
                   for field in ("request_id", "expected_instance_id", "expected_boot_id"))
            or row["request_id"] != request_id or row["action"] not in ("restart", "stop")
            or not isinstance(row["phase"], str) or row["phase"] not in PHASES
            or not isinstance(row["deployment"], dict) or set(row["deployment"]) != {"mode", "unit"}
            or row["deployment"]["mode"] not in ("standalone", "systemd")
            or not isinstance(row["deployment"]["unit"], str)
            or (row["deployment"]["mode"] == "standalone" and row["deployment"]["unit"] != "")
            or (row["deployment"]["mode"] == "systemd"
                and re.fullmatch(r"[A-Za-z0-9_.@\-]{1,200}\.service", row["deployment"]["unit"]) is None)
            or any(type(row[field]) is not int or not 0 <= row[field] <= 253402300799
                   for field in ("created_at", "updated_at"))
            or row["updated_at"] < row["created_at"]
            or not backup_commit._valid_identity(row["base"], directory=True)
            or not backup_commit._valid_identity(row["storage"], directory=True)):
        raise ValueError("invalid control record")
    backup_commit._expect(BASE_DIR, row["base"])
    backup_commit._expect(STORE, row["storage"])


def _read(request_id):
    if not isinstance(request_id, str) or ID.fullmatch(request_id) is None:
        raise ControlError("invalid_control_request", 400)
    if _directory() is None:
        return None
    raw = _bytes(STORE / ("request-" + request_id + ".json"), MAX_BYTES)
    if raw is None:
        return None
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid control object")
    signature = row.pop("signature")
    if not isinstance(signature, str) or not hmac.compare_digest(
        signature, hmac.new(_key(), _encoded(row), hashlib.sha256).hexdigest(),
    ):
        raise ValueError("invalid control signature")
    _validate(row, request_id)
    return row


def _save(row):
    _validate(row, row["request_id"])
    raw = _encoded({**row, "signature": hmac.new(_key(), _encoded(row), hashlib.sha256).hexdigest()})
    if len(raw) > MAX_BYTES:
        raise ValueError("control receipt exceeds limit")
    descriptor, temporary = tempfile.mkstemp(prefix=".control-", dir=STORE)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        backup_commit._expect(BASE_DIR, row["base"])
        backup_commit._expect(STORE, row["storage"])
        backup_commit._replace(Path(temporary), STORE / ("request-" + row["request_id"] + ".json"))
        backup_commit._sync_directory(STORE)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _rows():
    if _directory() is None:
        return []
    rows = []
    for index, path in enumerate(STORE.iterdir()):
        if index > MAX_RECORDS * 2 + 1:
            raise ValueError("excessive control files")
        if path.name == "key":
            continue
        if re.fullmatch(r"owner-[a-f0-9]{32}\.lock", path.name):
            continue
        match = re.fullmatch(r"request-([a-f0-9]{32})\.json", path.name)
        if match is None:
            raise ValueError("unexpected control file")
        row = _read(match[1])
        if row is None:
            raise ValueError("missing control receipt")
        rows.append(row)
    return rows


def _held(path):
    try:
        descriptor = try_process_lease(path, create=False)
    except FileNotFoundError:
        return False
    active = descriptor is None
    release_process_lease(descriptor)
    return active


def _public(row):
    current = instance_identity.current_instance()
    phase = row["phase"]
    active = _held(STORE / ("owner-" + row["request_id"] + ".lock"))
    status = "dispatched" if phase in AUTHORIZED else "accepted"
    if phase == "rejected":
        status = "rejected"
    elif phase == "unknown" or (phase in {"accepted", "ready"} and (
            current["status"] != "managed" or current["boot_id"] != row["expected_boot_id"])):
        status = "unknown"
    elif (phase == "start_returned" and current["status"] == "managed"
          and current["instance_id"] == row["expected_instance_id"]
          and current["boot_id"] != row["expected_boot_id"]):
        status = "restart_observed"
    error = {"unknown": "control_unknown", "rejected": "control_start_failed"}.get(status, "")
    return {field: row[field] for field in ("request_id", "action", "expected_instance_id", "expected_boot_id",
                                           "phase", "created_at", "updated_at")} | {
        "status": status, "dispatcher_active": active, "error_code": error, "message": MESSAGES.get(error, ""),
        "observed_boot_id": current["boot_id"] if status == "restart_observed" else None,
    }


def get_request(request_id):
    with _transaction():
        row = _read(request_id)
        if row is None:
            raise ControlError("control_not_found", 404)
        return _public(row)


def available():
    # Capability inspection must not run deployment commands or create state.
    from .routes.about.helpers import fls_control_script
    try:
        script = backup_commit._identity(fls_control_script())
        return (instance_identity.current_instance()["status"] == "managed"
                and script is not None and script["kind"] == stat.S_IFREG)
    except (OSError, RuntimeError, ValueError):
        return False


def _transition(request_id, expected, phase):
    with _transaction(write=True):
        row = _read(request_id)
        if row is None or row["phase"] not in expected:
            raise ControlError()
        row = dict(row, phase=phase, updated_at=max(int(time.time()), row["updated_at"]))
        _save(row)
        return row


def _fail_request(request_id):
    with _transaction(write=True):
        row = _read(request_id)
        if row is not None and row["phase"] not in {"rejected", "owner_released", "start_returned"}:
            row = dict(row, phase="unknown" if row["phase"] in AUTHORIZED else "rejected",
                       updated_at=max(int(time.time()), row["updated_at"]))
            _save(row)


def _deployment():
    from .routes.about.helpers import fls_control_script, systemd_fls_unit
    import shutil

    script = fls_control_script()
    identity = backup_commit._identity(script)
    if identity is None or identity["kind"] != stat.S_IFREG:
        raise ControlError("control_unsupported", 409)
    unit = systemd_fls_unit()
    if unit:
        systemctl = shutil.which("systemctl")
        result = subprocess.run([systemctl, "show", unit, "--property=MainPID", "--property=Restart"],
                                capture_output=True, text=True, timeout=3, check=True)
        values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        # A loaded unit may belong to a different FLS installation.
        if values.get("MainPID") != str(os.getpid()):
            unit = ""
        elif values.get("Restart") not in {"no", "on-failure", "on-abnormal", "on-abort", "on-watchdog"}:
            raise ControlError("control_unsupported", 409)
    return {"mode": "systemd" if unit else "standalone", "unit": unit}


def _launch_dispatcher(row):
    from .daemon_log import _detached_options
    import shutil

    command = [sys.executable, "-u", str(Path(__file__).with_name("panel_control_dispatch.py")), row["request_id"]]
    if row["deployment"]["mode"] == "systemd":
        runner = shutil.which("systemd-run")
        if not runner:
            raise ControlError("control_unsupported", 409)
        # The transient unit survives cleanup of the original service cgroup.
        command = [runner, "--quiet", "--collect", "--service-type=exec",
                   "--unit=fls-native-control-" + row["request_id"],
                   "--setenv=FLS_BASE_DIR=" + str(BASE_DIR), *command]
        subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=5, check=True)
    else:
        process = subprocess.Popen(command, cwd=tempfile.gettempdir(),
                                   env=dict(os.environ, FLS_BASE_DIR=str(BASE_DIR)), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_detached_options())
        threading.Thread(target=process.wait, name="fls-control-child-wait", daemon=True).start()


def _matching_owner(row):
    current = instance_identity.current_instance()
    return (current["status"] == "managed" and current["instance_id"] == row["expected_instance_id"]
            and current["boot_id"] == row["expected_boot_id"])


def _wait_phase(request_id, phase):
    deadline = time.monotonic() + HANDSHAKE_TIMEOUT
    while time.monotonic() < deadline:
        with _transaction():
            row = _read(request_id)
        if row is None or row["phase"] in {"rejected", "unknown"}:
            raise ControlError("control_start_failed")
        if row["phase"] == phase:
            return row
        time.sleep(0.02)
    raise ControlError("control_start_failed")


def _exit_owner():
    # Execute only inside the verified owner; never target a delayed numeric PID.
    os._exit(0)


def _owner_worker(row, launch, admission):
    launch.wait()
    if not admission["authorized"]:
        return
    try:
        _launch_dispatcher(row)
        _wait_phase(row["request_id"], "ready")
        if not _matching_owner(row):
            raise ControlError("control_instance_changed", 409)
        _transition(row["request_id"], {"ready"}, "dispatched")
        _wait_phase(row["request_id"], "armed")
        time.sleep(1.2)
        if not _matching_owner(row):
            raise ControlError("control_instance_changed", 409)
        with _transaction():
            latest = _read(row["request_id"])
            if latest is None or latest["phase"] != "armed":
                raise ControlError()
        _exit_owner()
    except Exception:
        try:
            _fail_request(row["request_id"])
        except (ControlError, OSError, ValueError):
            pass


def submit_request(data):
    fields = {"request_id", "action", "expected_instance_id", "expected_boot_id", "confirm"}
    if (not isinstance(data, dict) or set(data) != fields or data["confirm"] is not True
            or data["action"] not in ("restart", "stop")
            or any(not isinstance(data[field], str) or ID.fullmatch(data[field]) is None
                   for field in ("request_id", "expected_instance_id", "expected_boot_id"))):
        raise ControlError("invalid_control_request", 400)
    launch, admission = threading.Event(), {"authorized": False}
    try:
        with _transaction(write=True):
            previous = _read(data["request_id"])
            if previous is not None:
                if any(previous[field] != data[field] for field in fields - {"request_id", "confirm"}):
                    raise ControlError("control_changed", 409)
                return _public(previous), False
            if not _matching_owner(data):
                raise ControlError("control_instance_changed", 409)
            rows = _rows()
            if len(rows) >= MAX_RECORDS:
                raise ControlError("control_capacity", 409)
            if _held(DISPATCH) or any(
                row["expected_boot_id"] == data["expected_boot_id"] and row["phase"] != "rejected"
                for row in rows
            ):
                raise ControlError("control_busy", 409)
            deployment = _deployment()
            _directory(create=True)
            _key(create=True)
            now = int(time.time())
            row = {"version": 1, **{field: data[field] for field in fields - {"confirm"}},
                   "deployment": deployment, "phase": "accepted", "created_at": now, "updated_at": now,
                   "base": backup_commit._identity(BASE_DIR), "storage": _directory()}
            _save(row)
        try:
            thread = threading.Thread(target=_owner_worker, args=(row, launch, admission),
                                      daemon=True, name="fls-panel-control-" + data["request_id"][:8])
            thread.start()
        except Exception:
            _transition(data["request_id"], {"accepted"}, "rejected")
            raise ControlError("control_start_failed") from None
        admission["authorized"] = True
        return get_request(data["request_id"]), True
    finally:
        launch.set()


def _start_panel(deployment):
    from .routes.about.helpers import fls_control_script
    import shutil

    if deployment["mode"] == "systemd":
        systemctl = shutil.which("systemctl")
        if not systemctl:
            raise ControlError("control_unsupported", 409)
        command = [systemctl, "start", deployment["unit"]]
    else:
        script = fls_control_script()
        identity = backup_commit._identity(script)
        if identity is None or identity["kind"] != stat.S_IFREG:
            raise ControlError("control_unsupported", 409)
        command = (["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "start"]
                   if script.suffix.lower() == ".ps1" else
                   ["cmd.exe", "/d", "/c", str(script), "start"] if os.name == "nt" else ["sh", str(script), "start"])
    # A launch is never replayed after this call, including an ambiguous exception.
    subprocess.run(command, cwd=str(BASE_DIR), stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True)


def dispatch_request(request_id):
    guard = owner = None
    try:
        guard = try_process_lease(DISPATCH)
        if guard is None:
            return
        with _transaction():
            row = _read(request_id)
            if row is None or row["phase"] != "accepted":
                return
        owner = try_process_lease(STORE / ("owner-" + request_id + ".lock"), shared=True)
        if owner is None:
            raise ControlError()
        with source_update.SourceOperation(BASE_DIR):
            row = _transition(request_id, {"accepted"}, "ready")
            row = _wait_phase(request_id, "dispatched")
            row = _transition(request_id, {"dispatched"}, "armed")
            deadline = time.monotonic() + EXIT_TIMEOUT
            while True:
                with _transaction():
                    latest = _read(request_id)
                if latest is None or latest["phase"] != "armed":
                    return
                marker, _ = instance_identity._read_marker()
                if (marker is None or marker["instance_id"] != row["expected_instance_id"]
                        or marker.get("boot_id") != row["expected_boot_id"]):
                    raise ControlError("control_instance_changed", 409)
                probe = instance_lock._acquire_lock_file(BASE_DIR / ".fls-manager.lock", create=False)
                if probe is not None:
                    instance_lock.release_instance_lock(probe)
                    break
                if time.monotonic() >= deadline:
                    raise ControlError("control_unknown")
                time.sleep(0.05)
            if row["action"] == "restart":
                _transition(request_id, {"armed"}, "start_requested")
                _start_panel(row["deployment"])
                _transition(request_id, {"start_requested"}, "start_returned")
            else:
                _transition(request_id, {"armed"}, "owner_released")
    except Exception:
        try:
            _fail_request(request_id)
        except (ControlError, OSError, ValueError):
            pass
    finally:
        release_process_lease(owner)
        release_process_lease(guard)
