"""Immutable submission results for online installation and explicit followups."""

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

from flask import g, has_request_context

from . import backup_commit
from .action_receipts import _unique
from .backup_lease import release_process_lease, try_process_lease
from .paths import BASE_DIR
from .receipt_io import open_receipt, publish_receipt

ACTIONS = ("install", "install_stop", "install_retry", "install_start_retry",
           "install_task_confirm", "install_task_retry", "install_reload")
MAX_RECORDS = 4096
MAX_RECORD_BYTES = 16 * 1024
_LOCK = threading.Lock()
_FIELDS = {"version", "request_id", "action", "intent", "install_id", "child_install_id",
           "state", "status", "stop", "publication", "scheduler", "code"}
_OUTCOMES = {
    "install": {("accepted", "not_applicable", "unknown", "unknown", "install_accepted")},
    "install_stop": {
        ("requested", "persisted", "not_applicable", "not_applicable", "stop_requested"),
        ("unchanged", "already_requested", "not_applicable", "not_applicable", "stop_already_requested")},
    "install_retry": {
        ("accepted", "not_applicable", "unknown", "unknown", "retry_accepted"),
        ("unchanged", "not_applicable", "unknown", "unknown", "retry_already_exists")},
    "install_start_retry": {("accepted", "not_applicable", "unknown", "unknown", "start_retry_accepted")},
    "install_task_confirm": {
        ("confirmed", "not_applicable", "published", "not_attempted", "published"),
        ("confirmed", "not_applicable", "not_published", "not_attempted", "not_published")},
    "install_task_retry": {
        ("imported", "not_applicable", "published", "applied", "tasks_imported"),
        ("unchanged", "not_applicable", "unchanged", "not_attempted", "tasks_already_present"),
        ("scheduler_pending", "not_applicable", "published", "failed", "scheduler_reload_failed"),
        ("unknown", "not_applicable", "published", "unknown", "operation_unavailable")},
    "install_reload": {
        ("applied", "not_applicable", "published", "applied", "scheduler_applied"),
        ("applied", "not_applicable", "unknown", "applied", "scheduler_applied"),
        ("scheduler_pending", "not_applicable", "published", "failed", "scheduler_reload_failed"),
        ("scheduler_pending", "not_applicable", "unknown", "failed", "scheduler_reload_failed")},
}
_OUTCOME_FIELDS = ("status", "stop", "publication", "scheduler", "code")


class InstallActionError(ValueError):
    def __init__(self, code="install_action_receipt_unavailable", status=503):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass
class InstallActionContext:
    row: dict
    key: object = field(repr=False)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("install action signing key unavailable")
    return hmac.new(key, b"fls-online-install-action-v1:" + domain + b":" + _encoded(value), hashlib.sha256).hexdigest()


def _validate(row):
    if (not isinstance(row, dict) or set(row) != _FIELDS
            or type(row["version"]) is not int or row["version"] != 1
            or not valid_id(row["request_id"]) or not isinstance(row["action"], str)
            or row["action"] not in ACTIONS or not valid_id(row["install_id"])
            or not isinstance(row["intent"], str) or not re.fullmatch(r"[a-f0-9]{64}", row["intent"])):
        raise ValueError("invalid install action schema")
    action, request_id, install_id = row["action"], row["request_id"], row["install_id"]
    if (action == "install") != (request_id == install_id):
        raise ValueError("invalid install action binding")
    if any(not isinstance(row[key], str) for key in ("state", *_OUTCOME_FIELDS)):
        raise ValueError("invalid install action outcome types")
    outcome = tuple(row[key] for key in _OUTCOME_FIELDS)
    known = outcome in _OUTCOMES[action]
    if row["state"] == "prepared":
        valid = outcome == ("unknown", "unknown", "unknown", "unknown", "interrupted")
    else:
        valid = row["state"] == "finished" and (known
            or outcome[:4] == ("unknown", "unknown", "unknown", "unknown")
                and outcome[4] in ("operation_unavailable", "legacy_request_exists")
            or outcome[:4] == ("rejected", "not_attempted", "not_attempted", "not_attempted")
                and outcome[4] in ("invalid_request", "not_found", "conflict", "overwrite_confirmation_required"))
    child = row["child_install_id"]
    has_child = action == "install_retry" and row["state"] == "finished" and known
    if (not valid or (has_child and (not valid_id(child) or child in (request_id, install_id)))
            or not has_child and child is not None):
        raise ValueError("contradictory install action receipt")


def _path(request_id):
    if not valid_id(request_id):
        raise InstallActionError("invalid_install_action_request_id", 400)
    return BASE_DIR / ".online_install_actions" / (request_id + ".json")


def _parents(*, create=False):
    base = backup_commit._identity(BASE_DIR)
    if not backup_commit._valid_identity(base, directory=True):
        raise ValueError("invalid install action base")
    directory = BASE_DIR / ".online_install_actions"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    identity = backup_commit._identity(directory)
    if identity is None:
        raise FileNotFoundError()
    if not backup_commit._valid_identity(identity, directory=True):
        raise ValueError("invalid install action directory")
    if os.name != "nt":
        info = directory.lstat()
        if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid():
            raise ValueError("install action directory is not private")
    return ((BASE_DIR, base), (directory, identity))


def _read(request_id, key):
    path, checked = _path(request_id), _parents()
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1)
                or info.st_size > MAX_RECORD_BYTES or getattr(info, "st_file_attributes", 0) & 0x400
                or os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid())):
            raise ValueError("invalid install action file")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    for parent, identity in checked:
        backup_commit._expect(parent, identity)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized install action receipt")
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid install action receipt")
    signature = row.pop("signature", None)
    if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, _signature(row, key, b"receipt"))):
        raise ValueError("invalid install action signature")
    _validate(row)
    if row["request_id"] != request_id:
        raise ValueError("install action identity mismatch")
    return row


def _write(row, key):
    _validate(row)
    raw = _encoded({**row, "signature": _signature(row, key, b"receipt")})
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized install action receipt")
    checked = _parents(create=True)
    path = _path(row["request_id"])
    previous = backup_commit._identity(path)
    if previous is not None and not backup_commit._valid_identity(previous, directory=False):
        raise ValueError("invalid install action target")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".install-action-", dir=path.parent)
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
            path = BASE_DIR / ".online_install_actions.lock"
            while lease is None:
                lease = try_process_lease(path)
                if lease is None:
                    if time.monotonic() >= deadline:
                        raise InstallActionError("install_action_receipts_busy")
                    time.sleep(0.01)
            held, identity = os.fstat(lease), backup_commit._identity(path)
            if (held.st_nlink != 1 or identity is None
                    or (held.st_dev, held.st_ino) != (identity["device"], identity["inode"])):
                raise ValueError("install action lock identity changed")
            yield
    except InstallActionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise InstallActionError() from None
    finally:
        release_process_lease(lease)


def public_receipt(row):
    return {"request_id": row["request_id"], "kind": "online_script_install", "action": row["action"],
            "state": "unknown" if row["state"] == "prepared" else "recorded",
            **{key: row[key] for key in ("install_id", "child_install_id", *_OUTCOME_FIELDS)}}


def original_result(request_id, key):
    _path(request_id)
    try:
        return public_receipt(_read(request_id, key))
    except FileNotFoundError:
        raise InstallActionError("install_action_receipt_missing", 404) from None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise InstallActionError() from None


def recorded_initial_submission(install_id):
    context = getattr(g, "online_install_action", None) if has_request_context() else None
    return context is not None and context.row["action"] == "install" and context.row["install_id"] == install_id


def guard_legacy_submission(install_id):
    if not valid_id(install_id):
        return
    context = getattr(g, "online_install_action", None) if has_request_context() else None
    if (context is not None and context.row["action"] in ("install", "install_start_retry")
            and context.row["install_id"] == install_id):
        return
    try:
        path = _path(install_id)
        try:
            checked = _parents()
        except FileNotFoundError:
            return
        if backup_commit._identity(path) is not None:
            raise InstallActionError("install_action_request_recorded", 409)
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
    except InstallActionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError):
        raise InstallActionError() from None


def prepare(request_id, action, install_id, data, key):
    _path(request_id)
    row = {"version": 1, "request_id": request_id, "action": action,
           "intent": _signature({"action": action, "install_id": install_id, "input": data}, key, b"intent"),
           "install_id": install_id, "child_install_id": None, "state": "prepared",
           "status": "unknown", "stop": "unknown", "publication": "unknown", "scheduler": "unknown", "code": "interrupted"}
    try:
        _validate(row)
    except (ValueError, TypeError):
        raise InstallActionError("invalid_install_action", 400) from None
    with _locked():
        try:
            previous = _read(request_id, key)
        except FileNotFoundError:
            previous = None
        if previous is not None:
            if any(previous[key] != row[key] for key in ("action", "intent", "install_id")):
                raise InstallActionError("install_action_request_conflict", 409)
            return InstallActionContext(previous, key), False
        checked = _parents(create=True)
        with os.scandir(checked[-1][0]) as entries:
            if sum(1 for _ in entries) >= MAX_RECORDS:
                raise InstallActionError("install_action_receipts_full")
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
        _write(row, key)
        return InstallActionContext(row, key), True


def finish(context, status, stop, publication, scheduler, code, *, child_install_id=None):
    with _locked():
        previous = _read(context.row["request_id"], context.key)
        if previous != context.row or previous["state"] != "prepared":
            raise InstallActionError("install_action_receipt_frozen", 409)
        row = {**previous, "state": "finished", "status": status, "stop": stop,
               "publication": publication, "scheduler": scheduler, "code": code,
               "child_install_id": child_install_id}
        _write(row, context.key)
        context.row = row


def mark_attempted():
    if has_request_context() and getattr(g, "online_install_action", None) is not None:
        g.online_install_action_attempted = True


def observe(status, stop, publication, scheduler, code, *, child_install_id=None):
    context = getattr(g, "online_install_action", None) if has_request_context() else None
    if context is not None:
        values = dict(zip(_OUTCOME_FIELDS, (status, stop, publication, scheduler, code)))
        _validate({**context.row, **values, "state": "finished", "child_install_id": child_install_id})
        g.online_install_action_outcome = (*values.values(), child_install_id)
