"""Freeze source-management results independently of cache and refresh history."""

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

ACTIONS = ("source_save", "refresh", "refresh_retry", "refresh_confirm", "refresh_recover")
MAX_RECORDS = 4096
MAX_RECORD_BYTES = 16 * 1024
_LOCK = threading.Lock()
_FIELDS = {"version", "request_id", "action", "intent", "refresh_request_id",
           "original_request_id", "state", "status", "code"}
_SUCCESS = {"source_save": ("saved", "source_saved"),
            "refresh": ("accepted", "refresh_accepted"),
            "refresh_retry": ("accepted", "retry_accepted"),
            "refresh_recover": ("repaired", "receipt_recovered")}


class SourceActionError(ValueError):
    def __init__(self, code="source_receipt_unavailable", status=503):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass
class SourceActionContext:
    row: dict
    key: object = field(repr=False)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("source signing key unavailable")
    return hmac.new(key, b"fls-online-source-v1:" + domain + b":" + _encoded(value), hashlib.sha256).hexdigest()


def _validate(row):
    if (not isinstance(row, dict) or set(row) != _FIELDS
            or type(row["version"]) is not int or row["version"] != 1
            or not valid_id(row["request_id"]) or row["action"] not in ACTIONS
            or not isinstance(row["intent"], str) or not re.fullmatch(r"[a-f0-9]{64}", row["intent"])):
        raise ValueError("invalid source action schema")
    action, request_id = row["action"], row["request_id"]
    refresh, original = row["refresh_request_id"], row["original_request_id"]
    if action == "source_save":
        binding_valid = refresh is None and original is None
    elif action == "refresh":
        binding_valid = refresh == request_id and original is None
    elif action == "refresh_retry":
        binding_valid = refresh == request_id and valid_id(original) and original != request_id
    else:
        binding_valid = valid_id(refresh) and refresh == original and refresh != request_id
    status, code = row["status"], row["code"]
    valid = (row["state"] == "prepared" and status == "unknown" and code == "interrupted"
        or row["state"] == "finished" and (
            status == "unknown" and code in ("operation_unavailable", "legacy_request_exists")
            or status == "rejected" and code in ("invalid_request", "not_found", "conflict")
            or action in _SUCCESS and (status, code) == _SUCCESS[action]
            or action == "refresh_confirm" and status == "confirmed" and code in ("published", "not_published")))
    if not binding_valid or not valid:
        raise ValueError("contradictory source action receipt")


def _path(request_id):
    if not valid_id(request_id):
        raise SourceActionError("invalid_source_action_request_id", 400)
    return BASE_DIR / ".online_source_requests" / (request_id + ".json")


def _parents(*, create=False):
    base = backup_commit._identity(BASE_DIR)
    if not backup_commit._valid_identity(base, directory=True):
        raise ValueError("invalid source action base")
    directory = BASE_DIR / ".online_source_requests"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    identity = backup_commit._identity(directory)
    if identity is None:
        raise FileNotFoundError()
    if not backup_commit._valid_identity(identity, directory=True):
        raise ValueError("invalid source action directory")
    if os.name != "nt":
        info = directory.lstat()
        if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid():
            raise ValueError("source action directory is not private")
    return ((BASE_DIR, base), (directory, identity))


def _read(request_id, key):
    path = _path(request_id)
    checked = _parents()
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1)
                or info.st_size > MAX_RECORD_BYTES or getattr(info, "st_file_attributes", 0) & 0x400
                or os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid())):
            raise ValueError("invalid source action file")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    for parent, identity in checked:
        backup_commit._expect(parent, identity)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized source action receipt")
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid source action receipt")
    signature = row.pop("signature", None)
    if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, _signature(row, key, b"receipt"))):
        raise ValueError("invalid source action signature")
    _validate(row)
    if row["request_id"] != request_id:
        raise ValueError("source action identity mismatch")
    return row


def _write(row, key):
    _validate(row)
    raw = _encoded({**row, "signature": _signature(row, key, b"receipt")})
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized source action receipt")
    checked = _parents(create=True)
    path = _path(row["request_id"])
    previous = backup_commit._identity(path)
    if previous is not None and not backup_commit._valid_identity(previous, directory=False):
        raise ValueError("invalid source action target")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".source-action-", dir=path.parent)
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
            path = BASE_DIR / ".online_source_requests.lock"
            while lease is None:
                lease = try_process_lease(path)
                if lease is None:
                    if time.monotonic() >= deadline:
                        raise SourceActionError("source_receipts_busy")
                    time.sleep(0.01)
            held, identity = os.fstat(lease), backup_commit._identity(path)
            if (held.st_nlink != 1 or identity is None
                    or (held.st_dev, held.st_ino) != (identity["device"], identity["inode"])):
                raise ValueError("source action lock identity changed")
            yield
    except SourceActionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise SourceActionError() from None
    finally:
        release_process_lease(lease)


def public_receipt(row):
    return {"request_id": row["request_id"], "kind": "online_script_source", "action": row["action"],
            "state": "unknown" if row["state"] == "prepared" else "recorded",
            "status": row["status"], "refresh_request_id": row["refresh_request_id"],
            "original_request_id": row["original_request_id"], "code": row["code"]}


def original_result(request_id, key):
    _path(request_id)
    try:
        return public_receipt(_read(request_id, key))
    except FileNotFoundError:
        raise SourceActionError("source_receipt_missing", 404) from None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise SourceActionError() from None


def prepare(request_id, action, original_id, data, key):
    path = _path(request_id)
    refresh = None if action == "source_save" else request_id if action in ("refresh", "refresh_retry") else original_id
    row = {"version": 1, "request_id": request_id, "action": action,
           "intent": _signature({"action": action, "original_request_id": original_id, "input": data}, key, b"intent"),
           "refresh_request_id": refresh, "original_request_id": original_id,
           "state": "prepared", "status": "unknown", "code": "interrupted"}
    try:
        _validate(row)
    except ValueError:
        raise SourceActionError("invalid_source_action", 400) from None
    with _locked():
        try:
            previous = _read(request_id, key)
        except FileNotFoundError:
            previous = None
        if previous is not None:
            if any(previous[field] != row[field] for field in (
                    "action", "intent", "refresh_request_id", "original_request_id")):
                raise SourceActionError("source_request_conflict", 409)
            return SourceActionContext(previous, key), False
        checked = _parents(create=True)
        count = 0
        with os.scandir(path.parent) as entries:
            for _ in entries:
                count += 1
                if count >= MAX_RECORDS:
                    raise SourceActionError("source_receipts_full")
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
        _write(row, key)
        return SourceActionContext(row, key), True


def finish(context, status, code):
    with _locked():
        previous = _read(context.row["request_id"], context.key)
        if previous != context.row or previous["state"] != "prepared":
            raise SourceActionError("source_receipt_frozen", 409)
        row = {**previous, "state": "finished", "status": status, "code": code}
        _write(row, context.key)
        context.row = row
