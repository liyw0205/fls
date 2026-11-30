"""Keep direct cleanup evidence separate from mutable requests and later observations."""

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
MAX_ITEMS = 200
ACTIONS = ("delete", "reconcile")
_REJECTED = ("invalid_request", "preview_expired", "preview_mismatch", "not_found", "busy")
_RESULTS = {"delete": ("deleted", "missing", "busy", "conflict", "failed", "unknown"),
            "reconcile": ("missing", "conflict", "unknown", "skipped")}
_FIELDS = {"version", "request_id", "action", "intent", "state", "status", "cleanup_id", "code", "items"}
_LOCK = threading.Lock()


class CleanupActionError(ValueError):
    def __init__(self, code="cleanup_receipt_unavailable", status=503):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass
class CleanupContext:
    row: dict
    key: object = field(repr=False)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("cleanup signing key unavailable")
    return hmac.new(key, b"fls-log-cleanup-v1:" + domain + b":" + _encoded(value), hashlib.sha256).hexdigest()


def _outcome(action, items):
    if "unknown" in items:
        return "unknown", "deletion_unknown" if action == "delete" else "observation_unknown"
    return "completed", "delete_finished" if action == "delete" else "observation_finished"


def _validate(row):
    if (not isinstance(row, dict) or set(row) != _FIELDS
            or type(row["version"]) is not int or row["version"] != 1
            or not valid_id(row["request_id"]) or row["action"] not in ACTIONS
            or not isinstance(row["intent"], str) or not re.fullmatch(r"[a-f0-9]{64}", row["intent"])):
        raise ValueError("invalid cleanup action schema")
    action, cleanup_id, items = row["action"], row["cleanup_id"], row["items"]
    if cleanup_id is not None and (not valid_id(cleanup_id)
            or (action == "delete") != (cleanup_id == row["request_id"])):
        raise ValueError("invalid cleanup binding")
    if items is not None and (cleanup_id is None or not isinstance(items, list)
            or not 1 <= len(items) <= MAX_ITEMS
            or any(item is not None and item not in _RESULTS[action] for item in items)):
        raise ValueError("invalid cleanup evidence")
    if row["state"] == "prepared" and row["status"] == "unknown" and row["code"] == "interrupted":
        return
    if (row["state"] == "finished" and row["status"] == "rejected"
            and row["code"] in _REJECTED and items is None):
        return
    if (row["state"] == "finished" and items is not None and None not in items
            and (row["status"], row["code"]) == _outcome(action, items)):
        return
    raise ValueError("contradictory cleanup outcome")


def _path(request_id):
    if not valid_id(request_id):
        raise CleanupActionError("invalid_cleanup_request_id", 400)
    return BASE_DIR / ".log_cleanup_requests" / (request_id + ".json")


def _parents(*, create=False):
    base = backup_commit._identity(BASE_DIR)
    if not backup_commit._valid_identity(base, directory=True):
        raise ValueError("invalid cleanup base directory")
    directory = BASE_DIR / ".log_cleanup_requests"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    identity = backup_commit._identity(directory)
    if identity is None:
        raise FileNotFoundError()
    if not backup_commit._valid_identity(identity, directory=True):
        raise ValueError("invalid cleanup receipt directory")
    if os.name != "nt":
        info = directory.lstat()
        if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid():
            raise ValueError("cleanup receipt directory is not private")
    return ((BASE_DIR, base), (directory, identity))


def _read(request_id, key):
    path = _path(request_id)
    checked = _parents()
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1)
                or info.st_size > MAX_RECORD_BYTES or getattr(info, "st_file_attributes", 0) & 0x400
                or os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid())):
            raise ValueError("invalid cleanup receipt file")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    for parent, identity in checked:
        backup_commit._expect(parent, identity)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized cleanup receipt")
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid cleanup receipt")
    signature = row.pop("signature", None)
    if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, _signature(row, key, b"receipt"))):
        raise ValueError("invalid cleanup receipt signature")
    _validate(row)
    if row["request_id"] != request_id:
        raise ValueError("cleanup receipt identity mismatch")
    return row


def _write(row, key):
    _validate(row)
    raw = _encoded({**row, "signature": _signature(row, key, b"receipt")})
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized cleanup receipt")
    checked = _parents(create=True)
    path = _path(row["request_id"])
    previous = backup_commit._identity(path)
    if previous is not None and not backup_commit._valid_identity(previous, directory=False):
        raise ValueError("invalid cleanup receipt target")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".cleanup-receipt-", dir=path.parent)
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
            path = BASE_DIR / ".log_cleanup_requests.lock"
            while lease is None:
                lease = try_process_lease(path)
                if lease is None:
                    if time.monotonic() >= deadline:
                        raise CleanupActionError("cleanup_receipts_busy")
                    time.sleep(0.01)
            held, identity = os.fstat(lease), backup_commit._identity(path)
            if (held.st_nlink != 1 or identity is None
                    or (held.st_dev, held.st_ino) != (identity["device"], identity["inode"])):
                raise ValueError("cleanup lock identity changed")
            yield
    except CleanupActionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise CleanupActionError() from None
    finally:
        release_process_lease(lease)


def public_receipt(row):
    items = row["items"]
    counts = None if items is None else {status: items.count(status) + (
        items.count(None) if status == "unknown" else 0) for status in _RESULTS[row["action"]]}
    return {"request_id": row["request_id"], "kind": "log_cleanup", "action": row["action"],
            "state": "unknown" if row["state"] == "prepared" else "recorded", "status": row["status"],
            "cleanup_id": row["cleanup_id"], "code": row["code"], "counts": counts}


def original_result(request_id, key):
    _path(request_id)
    try:
        return public_receipt(_read(request_id, key))
    except FileNotFoundError:
        raise CleanupActionError("cleanup_receipt_missing", 404) from None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise CleanupActionError() from None


def prepare(request_id, action, data, key):
    path = _path(request_id)
    if action not in ACTIONS:
        raise CleanupActionError("invalid_cleanup_action", 400)
    with _locked():
        intent = _signature({"action": action, "input": data}, key, b"intent")
        try:
            row = _read(request_id, key)
        except FileNotFoundError:
            row = None
        if row is not None:
            if row["action"] != action or row["intent"] != intent:
                raise CleanupActionError("cleanup_request_conflict", 409)
            return CleanupContext(row, key), False
        checked = _parents(create=True)
        count = 0
        with os.scandir(path.parent) as entries:
            for entry in entries:
                count += 1
                if count >= MAX_RECORDS:
                    break
        if count >= MAX_RECORDS:
            raise CleanupActionError("cleanup_receipts_full")
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
        row = {"version": 1, "request_id": request_id, "action": action, "intent": intent,
               "state": "prepared", "status": "unknown", "cleanup_id": None,
               "code": "interrupted", "items": None}
        _write(row, key)
        return CleanupContext(row, key), True


def _change(context, **changes):
    with _locked():
        previous = _read(context.row["request_id"], context.key)
        if previous != context.row or previous["state"] != "prepared":
            raise CleanupActionError("cleanup_receipt_frozen", 409)
        row = {**previous, **changes}
        _write(row, context.key)
        context.row = row


def bind(context, cleanup_id):
    if (context.row["cleanup_id"] is not None or not valid_id(cleanup_id)
            or (context.row["action"] == "delete") != (cleanup_id == context.row["request_id"])):
        raise CleanupActionError("cleanup_binding_conflict", 409)
    _change(context, cleanup_id=cleanup_id)


def initialize(context, total):
    if (context.row["cleanup_id"] is None or context.row["items"] is not None
            or type(total) is not int or not 1 <= total <= MAX_ITEMS):
        raise CleanupActionError("invalid_cleanup_evidence", 409)
    _change(context, items=[None] * total)


def record(context, index, status):
    items = context.row["items"]
    if (items is None or type(index) is not int or not 0 <= index < len(items)
            or items[index] is not None or status not in _RESULTS[context.row["action"]]):
        raise CleanupActionError("invalid_cleanup_evidence", 409)
    updated = list(items)
    updated[index] = status
    _change(context, items=updated)


def finish(context):
    items = context.row["items"]
    if items is None or None in items:
        raise CleanupActionError("incomplete_cleanup_evidence", 409)
    status, code = _outcome(context.row["action"], items)
    _change(context, state="finished", status=status, code=code)


def reject(context, code):
    if context.row["items"] is not None or code not in _REJECTED:
        raise CleanupActionError("invalid_cleanup_rejection", 409)
    _change(context, state="finished", status="rejected", code=code)
