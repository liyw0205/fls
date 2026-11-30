"""Record original transfer evidence independently of mutable job histories."""

import hashlib
import hmac
import json
import logging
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
_FIELDS = {"version", "request_id", "transport", "action", "intent", "state", "status", "job_id", "code"}
_REJECTED = {"invalid_request", "target_exists", "not_found", "not_cancellable", "busy", "worker_start_failed"}
_UNKNOWN = {"interrupted", "job_persistence_failed", "cleanup_failed", "publish_unknown"}
_FAILED = {"file": {"download_failed", "too_large", "target_exists", "path_changed"},
           "repo": {"clone_failed", "target_exists", "path_changed"},
           "import": {"import_failed", "too_large", "target_exists"}}


class TransferActionError(ValueError):
    def __init__(self, code="transfer_receipt_unavailable", status=503):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass
class TransferContext:
    row: dict
    key: object = field(repr=False)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("transfer signing key unavailable")
    return hmac.new(key, b"fls-script-transfer-v1:" + domain + b":" + _encoded(value), hashlib.sha256).hexdigest()


def _validate(row):
    if (not isinstance(row, dict) or set(row) != _FIELDS
            or type(row["version"]) is not int or row["version"] != 1
            or not valid_id(row["request_id"]) or row["transport"] not in _FAILED
            or row["action"] not in ("start", "cancel")
            or not isinstance(row["intent"], str) or not re.fullmatch(r"[a-f0-9]{64}", row["intent"])
            or row["job_id"] is not None and not valid_id(row["job_id"])):
        raise ValueError("invalid transfer receipt schema")
    status, code = row["status"], row["code"]
    valid = (row["state"] == "prepared" and status == "unknown" and code == "interrupted"
        or row["state"] == "finished" and (
            status == "unknown" and code in _UNKNOWN
            or status == "rejected" and code in _REJECTED
            or row["job_id"] is not None and (
                row["action"] == "cancel" and status == "accepted" and code == "cancel_requested"
                or row["action"] == "start" and (
                    status == "completed" and code == "published"
                    or status == "cancelled" and code == "cancelled"
                    or status == "failed" and code in _FAILED[row["transport"]]))))
    if not valid:
        raise ValueError("contradictory transfer receipt")


def _path(request_id):
    if not valid_id(request_id):
        raise TransferActionError("invalid_transfer_request_id", 400)
    return BASE_DIR / ".script_transfer_requests" / (request_id + ".json")


def _parents(*, create=False):
    base = backup_commit._identity(BASE_DIR)
    if not backup_commit._valid_identity(base, directory=True):
        raise ValueError("invalid transfer base directory")
    directory = BASE_DIR / ".script_transfer_requests"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    identity = backup_commit._identity(directory)
    if identity is None:
        raise FileNotFoundError()
    if not backup_commit._valid_identity(identity, directory=True):
        raise ValueError("invalid transfer receipt directory")
    if os.name != "nt":
        info = directory.lstat()
        if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid():
            raise ValueError("transfer receipt directory is not private")
    return ((BASE_DIR, base), (directory, identity))


def _read(request_id, key):
    path = _path(request_id)
    checked = _parents()
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1)
                or info.st_size > MAX_RECORD_BYTES or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("invalid transfer receipt file")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    for parent, identity in checked:
        backup_commit._expect(parent, identity)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized transfer receipt")
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid transfer receipt")
    signature = row.pop("signature", None)
    if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, _signature(row, key, b"receipt"))):
        raise ValueError("invalid transfer receipt signature")
    _validate(row)
    if row["request_id"] != request_id:
        raise ValueError("transfer receipt identity mismatch")
    return row


def _write(row, key):
    _validate(row)
    raw = _encoded({**row, "signature": _signature(row, key, b"receipt")})
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized transfer receipt")
    checked = _parents(create=True)
    path = _path(row["request_id"])
    previous = backup_commit._identity(path)
    if previous is not None and not backup_commit._valid_identity(previous, directory=False):
        raise ValueError("invalid transfer receipt target")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".transfer-receipt-", dir=path.parent)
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
            path = BASE_DIR / ".script_transfer_requests.lock"
            while lease is None:
                lease = try_process_lease(path)
                if lease is None:
                    if time.monotonic() >= deadline:
                        raise TransferActionError("transfer_receipts_busy")
                    time.sleep(0.01)
            held, identity = os.fstat(lease), backup_commit._identity(path)
            if (held.st_nlink != 1 or identity is None
                    or (held.st_dev, held.st_ino) != (identity["device"], identity["inode"])):
                raise ValueError("transfer lock identity changed")
            yield
    except TransferActionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise TransferActionError() from None
    finally:
        release_process_lease(lease)


def public_receipt(row):
    return {"request_id": row["request_id"], "kind": "script_transfer", "transport": row["transport"],
            "action": row["action"], "state": "unknown" if row["state"] == "prepared" else "recorded",
            "status": row["status"], "job_id": row["job_id"], "code": row["code"]}


def original_result(request_id, key):
    _path(request_id)
    try:
        return public_receipt(_read(request_id, key))
    except FileNotFoundError:
        raise TransferActionError("transfer_receipt_missing", 404) from None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise TransferActionError() from None


def prepare(request_id, transport, action, data, key):
    path = _path(request_id)
    with _locked():
        intent = _signature({"transport": transport, "action": action, "input": data}, key, b"intent")
        try:
            row = _read(request_id, key)
        except FileNotFoundError:
            row = None
        if row is not None:
            if row["transport"] != transport or row["action"] != action or row["intent"] != intent:
                raise TransferActionError("transfer_request_conflict", 409)
            return TransferContext(row, key), False
        checked = _parents(create=True)
        count = 0
        with os.scandir(path.parent) as entries:
            for entry in entries:
                count += 1
                if count >= MAX_RECORDS:
                    raise TransferActionError("transfer_receipts_full")
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
        row = {"version": 1, "request_id": request_id, "transport": transport, "action": action,
               "intent": intent, "state": "prepared", "status": "unknown", "job_id": None, "code": "interrupted"}
        _write(row, key)
        return TransferContext(row, key), True


def _change(context, **changes):
    with _locked():
        previous = _read(context.row["request_id"], context.key)
        if previous != context.row or previous["state"] != "prepared":
            raise TransferActionError("transfer_receipt_frozen", 409)
        row = {**previous, **changes}
        _write(row, context.key)
        context.row = row


def bind_job(context, job_id):
    if context.row["job_id"] is not None or not valid_id(job_id):
        raise TransferActionError("transfer_job_conflict", 409)
    _change(context, job_id=job_id)


def finish(context, status, code):
    _change(context, state="finished", status=status, code=code)


def finish_worker(context, status, code):
    try:
        finish(context, status, code)
    except TransferActionError:
        logging.getLogger(__name__).warning("Original transfer result could not be persisted")


def sync_staged_tree(root):
    if os.name != "nt":
        backup_commit._sync_tree(root)
        return
    # Git marks its objects read-only. Only the private stage is made writable
    # for FlushFileBuffers, then its original attributes are restored.
    readonly = []
    try:
        for current, _directories, files in os.walk(root, followlinks=False):
            for name in files:
                path = Path(current) / name
                identity = backup_commit._identity(path)
                mode = path.lstat().st_mode
                if not mode & stat.S_IWRITE:
                    readonly.append((path, identity, mode))
                    backup_commit._expect(path, identity)
                    path.chmod(mode | stat.S_IWRITE)
        backup_commit._sync_tree(root)
    finally:
        for path, identity, mode in readonly:
            backup_commit._expect(path, identity)
            path.chmod(mode)
