"""Keep original debug admission and stop intents separate from mutable runs."""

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
_LOCK = threading.Lock()
_FIELDS = {"version", "request_id", "action", "intent", "debug_id", "state", "status", "code"}
_REJECTED = {"invalid_request", "not_found", "busy", "unsupported"}
_UNKNOWN = {"interrupted", "operation_unavailable", "legacy_request_exists"}


class DebugActionError(ValueError):
    def __init__(self, code="debug_receipt_unavailable", status=503):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass
class DebugActionContext:
    row: dict
    key: object = field(repr=False)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("debug signing key unavailable")
    return hmac.new(key, b"fls-script-debug-v1:" + domain + b":" + _encoded(value), hashlib.sha256).hexdigest()


def _validate(row):
    if (not isinstance(row, dict) or set(row) != _FIELDS
            or type(row["version"]) is not int or row["version"] != 1
            or not valid_id(row["request_id"]) or not valid_id(row["debug_id"])
            or row["action"] not in ("start", "stop")
            or (row["request_id"] == row["debug_id"]) != (row["action"] == "start")
            or not isinstance(row["intent"], str) or not re.fullmatch(r"[a-f0-9]{64}", row["intent"])):
        raise ValueError("invalid debug action receipt schema")
    status, code = row["status"], row["code"]
    valid = (row["state"] == "prepared" and status == "unknown" and code == "interrupted"
        or row["state"] == "finished" and (
            status == "unknown" and code in _UNKNOWN
            or status == "rejected" and code in _REJECTED
            or row["action"] == "start" and status == "accepted" and code == "start_accepted"
            or row["action"] == "stop" and (
                status == "accepted" and code == "stop_requested"
                or status == "unchanged" and code in ("already_terminal", "stop_already_requested"))))
    if not valid:
        raise ValueError("contradictory debug action receipt")


def _path(request_id):
    if not valid_id(request_id):
        raise DebugActionError("invalid_debug_action_request_id", 400)
    return BASE_DIR / ".script_debug_requests" / (request_id + ".json")


def _parents(*, create=False):
    base = backup_commit._identity(BASE_DIR)
    if not backup_commit._valid_identity(base, directory=True):
        raise ValueError("invalid debug action base")
    directory = BASE_DIR / ".script_debug_requests"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    identity = backup_commit._identity(directory)
    if identity is None:
        raise FileNotFoundError()
    if not backup_commit._valid_identity(identity, directory=True):
        raise ValueError("invalid debug action directory")
    if os.name != "nt":
        info = directory.lstat()
        if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid():
            raise ValueError("debug action directory is not private")
    return ((BASE_DIR, base), (directory, identity))


def _read(request_id, key):
    path = _path(request_id)
    checked = _parents()
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1)
                or info.st_size > MAX_RECORD_BYTES or getattr(info, "st_file_attributes", 0) & 0x400
                or os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid())):
            raise ValueError("invalid debug action file")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    for parent, identity in checked:
        backup_commit._expect(parent, identity)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized debug action receipt")
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid debug action receipt")
    signature = row.pop("signature", None)
    if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, _signature(row, key, b"receipt"))):
        raise ValueError("invalid debug action signature")
    _validate(row)
    if row["request_id"] != request_id:
        raise ValueError("debug action identity mismatch")
    return row


def _write(row, key):
    _validate(row)
    raw = _encoded({**row, "signature": _signature(row, key, b"receipt")})
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized debug action receipt")
    checked = _parents(create=True)
    path = _path(row["request_id"])
    previous = backup_commit._identity(path)
    if previous is not None and not backup_commit._valid_identity(previous, directory=False):
        raise ValueError("invalid debug action target")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".debug-action-", dir=path.parent)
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
            path = BASE_DIR / ".script_debug_requests.lock"
            while lease is None:
                lease = try_process_lease(path)
                if lease is None:
                    if time.monotonic() >= deadline:
                        raise DebugActionError("debug_receipts_busy")
                    time.sleep(0.01)
            held, identity = os.fstat(lease), backup_commit._identity(path)
            if (held.st_nlink != 1 or identity is None
                    or (held.st_dev, held.st_ino) != (identity["device"], identity["inode"])):
                raise ValueError("debug action lock identity changed")
            yield
    except DebugActionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise DebugActionError() from None
    finally:
        release_process_lease(lease)


def public_receipt(row):
    return {"request_id": row["request_id"], "kind": "script_debug", "action": row["action"],
            "state": "unknown" if row["state"] == "prepared" else "recorded",
            "status": row["status"], "debug_id": row["debug_id"], "code": row["code"]}


def original_result(request_id, key):
    _path(request_id)
    try:
        return public_receipt(_read(request_id, key))
    except FileNotFoundError:
        raise DebugActionError("debug_receipt_missing", 404) from None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise DebugActionError() from None


def prepare(request_id, action, debug_id, data, key):
    path = _path(request_id)
    if (action not in ("start", "stop") or not valid_id(debug_id)
            or (request_id == debug_id) != (action == "start")):
        raise DebugActionError("invalid_debug_action", 400)
    with _locked():
        intent = _signature({"action": action, "debug_id": debug_id, "input": data}, key, b"intent")
        try:
            row = _read(request_id, key)
        except FileNotFoundError:
            row = None
        if row is not None:
            if row["action"] != action or row["intent"] != intent or row["debug_id"] != debug_id:
                raise DebugActionError("debug_request_conflict", 409)
            return DebugActionContext(row, key), False
        checked = _parents(create=True)
        count = 0
        with os.scandir(path.parent) as entries:
            for entry in entries:
                count += 1
                if count >= MAX_RECORDS:
                    raise DebugActionError("debug_receipts_full")
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
        row = {"version": 1, "request_id": request_id, "action": action, "intent": intent,
               "debug_id": debug_id, "state": "prepared", "status": "unknown", "code": "interrupted"}
        _write(row, key)
        return DebugActionContext(row, key), True


def finish(context, status, code):
    with _locked():
        previous = _read(context.row["request_id"], context.key)
        if previous != context.row or previous["state"] != "prepared":
            raise DebugActionError("debug_receipt_frozen", 409)
        row = {**previous, "state": "finished", "status": status, "code": code}
        _write(row, context.key)
        context.row = row
