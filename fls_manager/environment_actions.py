"""Keep original installation evidence independent of mutable jobs and inventory."""

import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import backup_commit
from .action_receipts import _unique
from .backup_lease import release_process_lease, try_process_lease
from .paths import BASE_DIR
from .receipt_io import open_receipt, publish_receipt

MAX_RECORDS = 4096
MAX_RECORD_BYTES = 16 * 1024
ACTIONS = ("install", "uninstall", "runtime", "cancel", "retry", "confirm_stopped")
_STARTS = {"install", "uninstall", "runtime", "retry"}
_REJECTED = {"invalid_request", "not_found", "busy", "not_cancellable",
             "confirmation_required", "unsupported", "launch_failed"}
_UNKNOWN = {"interrupted", "supervisor_failed", "receipt_persistence_failed", "stop_unconfirmed"}
_FIELDS = {"version", "request_id", "action", "intent", "state", "status", "install_id", "code", "returncode"}
_LOCK = threading.Lock()


class EnvironmentActionError(ValueError):
    def __init__(self, code="environment_receipt_unavailable", status=503):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass
class EnvironmentContext:
    row: dict
    key: object = field(repr=False)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("environment signing key unavailable")
    return hmac.new(key, b"fls-environment-v1:" + domain + b":" + _encoded(value), hashlib.sha256).hexdigest()


def _validate(row):
    if (not isinstance(row, dict) or set(row) != _FIELDS
            or type(row["version"]) is not int or row["version"] != 1
            or not valid_id(row["request_id"]) or row["action"] not in ACTIONS
            or not isinstance(row["intent"], str) or not re.fullmatch(r"[a-f0-9]{64}", row["intent"])
            or row["install_id"] is not None and not valid_id(row["install_id"])):
        raise ValueError("invalid environment receipt schema")
    action, status, code, rc = row["action"], row["status"], row["code"], row["returncode"]
    exit_code = type(rc) is int and -(2 ** 31) <= rc < 2 ** 32
    valid = (row["state"] == "prepared" and status == "unknown" and code == "interrupted" and rc is None
        or row["state"] == "finished" and (
            rc is None and (status == "unknown" and code in _UNKNOWN
                            or status == "rejected" and code in _REJECTED)
            or row["install_id"] is not None and (
                action in _STARTS and exit_code and (
                    status == "succeeded" and code == "exit_zero" and rc == 0
                    or status == "failed" and code == "exit_nonzero" and rc != 0)
                or rc is None and (
                    action == "cancel" and status == "accepted" and code == "cancel_requested"
                    or action == "confirm_stopped" and status == "confirmed" and code == "stop_acknowledged"))))
    if not valid:
        raise ValueError("contradictory environment receipt")


def _path(request_id):
    if not valid_id(request_id):
        raise EnvironmentActionError("invalid_environment_request_id", 400)
    return BASE_DIR / ".environment_requests" / (request_id + ".json")


def _parents(*, create=False):
    base = backup_commit._identity(BASE_DIR)
    if not backup_commit._valid_identity(base, directory=True):
        raise ValueError("invalid environment base directory")
    directory = BASE_DIR / ".environment_requests"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    identity = backup_commit._identity(directory)
    if identity is None:
        raise FileNotFoundError()
    if not backup_commit._valid_identity(identity, directory=True):
        raise ValueError("invalid environment receipt directory")
    if os.name != "nt":
        info = directory.lstat()
        if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid():
            raise ValueError("environment receipt directory is not private")
    return ((BASE_DIR, base), (directory, identity))


def _read(request_id, key):
    path = _path(request_id)
    checked = _parents()
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1)
                or info.st_size > MAX_RECORD_BYTES or getattr(info, "st_file_attributes", 0) & 0x400
                or os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid())):
            raise ValueError("invalid environment receipt file")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    for parent, identity in checked:
        backup_commit._expect(parent, identity)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized environment receipt")
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid environment receipt")
    signature = row.pop("signature", None)
    if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, _signature(row, key, b"receipt"))):
        raise ValueError("invalid environment receipt signature")
    _validate(row)
    if row["request_id"] != request_id:
        raise ValueError("environment receipt identity mismatch")
    return row


def _write(row, key):
    _validate(row)
    raw = _encoded({**row, "signature": _signature(row, key, b"receipt")})
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized environment receipt")
    checked = _parents(create=True)
    path = _path(row["request_id"])
    previous = backup_commit._identity(path)
    if previous is not None and not backup_commit._valid_identity(previous, directory=False):
        raise ValueError("invalid environment receipt target")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".environment-receipt-", dir=path.parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
        backup_commit._expect(path, previous)
        publish_receipt(Path(temporary), path)
        for parent, _ in reversed(checked):
            backup_commit._sync_directory(parent)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


@contextmanager
def _locked():
    lease = None
    try:
        with _LOCK:
            deadline = time.monotonic() + 5
            path = BASE_DIR / ".environment_requests.lock"
            while lease is None:
                lease = try_process_lease(path)
                if lease is None:
                    if time.monotonic() >= deadline:
                        raise EnvironmentActionError("environment_receipts_busy")
                    time.sleep(0.01)
            held, identity = os.fstat(lease), backup_commit._identity(path)
            if (held.st_nlink != 1 or identity is None
                    or (held.st_dev, held.st_ino) != (identity["device"], identity["inode"])):
                raise ValueError("environment lock identity changed")
            yield
    except EnvironmentActionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise EnvironmentActionError() from None
    finally:
        release_process_lease(lease)


def public_receipt(row):
    return {"request_id": row["request_id"], "kind": "environment", "action": row["action"],
            "state": "unknown" if row["state"] == "prepared" else "recorded", "status": row["status"],
            "install_id": row["install_id"], "code": row["code"], "returncode": row["returncode"]}


def original_result(request_id, key):
    _path(request_id)
    try:
        return public_receipt(_read(request_id, key))
    except FileNotFoundError:
        raise EnvironmentActionError("environment_receipt_missing", 404) from None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise EnvironmentActionError() from None


def prepare(request_id, action, data, key):
    path = _path(request_id)
    if action not in ACTIONS:
        raise EnvironmentActionError("invalid_environment_action", 400)
    with _locked():
        intent = _signature({"action": action, "input": data}, key, b"intent")
        try:
            row = _read(request_id, key)
        except FileNotFoundError:
            row = None
        if row is not None:
            if row["action"] != action or row["intent"] != intent:
                raise EnvironmentActionError("environment_request_conflict", 409)
            return EnvironmentContext(row, key), False
        checked = _parents(create=True)
        count = 0
        with os.scandir(path.parent) as entries:
            for entry in entries:
                count += 1
                if count >= MAX_RECORDS:
                    raise EnvironmentActionError("environment_receipts_full")
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
        row = {"version": 1, "request_id": request_id, "action": action, "intent": intent,
               "state": "prepared", "status": "unknown", "install_id": None,
               "code": "interrupted", "returncode": None}
        _write(row, key)
        return EnvironmentContext(row, key), True


def _change(context, **changes):
    with _locked():
        previous = _read(context.row["request_id"], context.key)
        if previous != context.row or previous["state"] != "prepared":
            raise EnvironmentActionError("environment_receipt_frozen", 409)
        row = {**previous, **changes}
        _write(row, context.key)
        context.row = row


def bind_install(context, install_id):
    if context.row["install_id"] is not None or not valid_id(install_id):
        raise EnvironmentActionError("environment_install_conflict", 409)
    _change(context, install_id=install_id)


def finish(context, status, code, *, returncode=None):
    _change(context, state="finished", status=status, code=code, returncode=returncode)
