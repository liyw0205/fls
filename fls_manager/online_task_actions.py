"""Immutable results for online task import and external task-source actions."""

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

ACTIONS = ("import_tasks", "import_confirm", "import_reload", "import_archive",
           "task_link", "refresh_task_link", "task_link_confirm", "task_link_archive")
SUBMISSIONS = ("import_tasks", "task_link", "refresh_task_link")
MAX_RECORDS = 4096
MAX_RECORD_BYTES = 16 * 1024
_LOCK = threading.Lock()
_FIELDS = {"version", "request_id", "action", "intent", "operation_request_id",
           "refresh_request_id", "state", "status", "publication", "scheduler", "code"}
_OUTCOMES = {
    "import_tasks": {("imported", "published", "applied", "tasks_imported"),
                     ("unchanged", "unchanged", "not_attempted", "tasks_already_present"),
                     ("scheduler_pending", "published", "failed", "scheduler_reload_failed")},
    "import_confirm": {("confirmed", "published", "not_attempted", "published"),
                       ("confirmed", "not_published", "not_attempted", "not_published")},
    "import_reload": {("applied", "published", "applied", "scheduler_applied"),
                      ("applied", "unknown", "applied", "scheduler_applied"),
                      ("scheduler_pending", "published", "failed", "scheduler_reload_failed"),
                      ("scheduler_pending", "unknown", "failed", "scheduler_reload_failed")},
    "import_archive": {("archived", "unknown", "not_attempted", "request_archived")},
    "task_link": {("synchronized", "merged", "not_applicable", "tasks_synchronized"),
                  ("unchanged", "unchanged", "not_applicable", "task_source_already_present"),
                  ("failed", "not_merged", "not_applicable", "task_source_unavailable")},
    "refresh_task_link": {("synchronized", "merged", "not_applicable", "tasks_synchronized"),
                          ("unchanged", "unchanged", "not_applicable", "task_source_already_present"),
                          ("failed", "not_merged", "not_applicable", "task_source_unavailable")},
    "task_link_confirm": {("confirmed", "merged", "not_applicable", "merged"),
                          ("confirmed", "not_merged", "not_applicable", "not_merged")},
    "task_link_archive": {("archived", "unknown", "not_applicable", "request_archived")},
}


class TaskActionError(ValueError):
    def __init__(self, code="task_action_receipt_unavailable", status=503):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass
class TaskActionContext:
    row: dict
    key: object = field(repr=False)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("task action signing key unavailable")
    return hmac.new(key, b"fls-online-task-action-v1:" + domain + b":" + _encoded(value), hashlib.sha256).hexdigest()


def _validate(row):
    if (not isinstance(row, dict) or set(row) != _FIELDS
            or type(row["version"]) is not int or row["version"] != 1
            or not valid_id(row["request_id"]) or row["action"] not in ACTIONS
            or not valid_id(row["operation_request_id"])
            or not isinstance(row["intent"], str) or not re.fullmatch(r"[a-f0-9]{64}", row["intent"])):
        raise ValueError("invalid task action schema")
    action, request_id, operation = row["action"], row["request_id"], row["operation_request_id"]
    if action in ("import_tasks", "task_link"):
        bound = operation == request_id and row["refresh_request_id"] is None
    elif action == "refresh_task_link":
        bound = (operation != request_id and valid_id(row["refresh_request_id"])
                 and row["refresh_request_id"] not in (request_id, operation))
    else:
        bound = operation != request_id and row["refresh_request_id"] is None
    outcome = (row["status"], row["publication"], row["scheduler"], row["code"])
    generic = (outcome == ("unknown", "unknown", "unknown", "interrupted") if row["state"] == "prepared"
        else row["state"] == "finished" and (
            outcome in _OUTCOMES[action]
            or outcome[:3] == ("unknown", "unknown", "unknown")
                and outcome[3] in ("operation_unavailable", "legacy_request_exists")
            or outcome[:3] == ("rejected", "not_attempted", "not_attempted")
                and outcome[3] in ("invalid_request", "not_found", "conflict")))
    if not bound or not generic:
        raise ValueError("contradictory task action receipt")


def _path(request_id, *, reservation=False):
    if not valid_id(request_id):
        raise TaskActionError("invalid_task_action_request_id", 400)
    return BASE_DIR / ".online_task_actions" / (("operation-" if reservation else "") + request_id + ".json")


def _parents(*, create=False):
    base = backup_commit._identity(BASE_DIR)
    if not backup_commit._valid_identity(base, directory=True):
        raise ValueError("invalid task action base")
    directory = BASE_DIR / ".online_task_actions"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    identity = backup_commit._identity(directory)
    if identity is None:
        raise FileNotFoundError()
    if not backup_commit._valid_identity(identity, directory=True):
        raise ValueError("invalid task action directory")
    if os.name != "nt":
        info = directory.lstat()
        if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid():
            raise ValueError("task action directory is not private")
    return ((BASE_DIR, base), (directory, identity))


def _read(request_id, key, *, reservation=False):
    path, checked = _path(request_id, reservation=reservation), _parents()
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1)
                or info.st_size > MAX_RECORD_BYTES or getattr(info, "st_file_attributes", 0) & 0x400
                or os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid())):
            raise ValueError("invalid task action file")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    for parent, identity in checked:
        backup_commit._expect(parent, identity)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized task action receipt")
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid task action receipt")
    signature = row.pop("signature", None)
    if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, _signature(row, key, b"receipt"))):
        raise ValueError("invalid task action signature")
    _validate(row)
    if (row["operation_request_id"] if reservation else row["request_id"]) != request_id:
        raise ValueError("task action identity mismatch")
    if reservation and row["action"] != "refresh_task_link":
        raise ValueError("invalid task action reservation")
    return row


def _write(row, key, *, reservation=False):
    _validate(row)
    raw = _encoded({**row, "signature": _signature(row, key, b"receipt")})
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized task action receipt")
    checked = _parents(create=True)
    path = _path(row["operation_request_id"] if reservation else row["request_id"], reservation=reservation)
    previous = backup_commit._identity(path)
    if previous is not None and (reservation or not backup_commit._valid_identity(previous, directory=False)):
        raise ValueError("invalid task action target")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".task-action-", dir=path.parent)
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
            path = BASE_DIR / ".online_task_actions.lock"
            while lease is None:
                lease = try_process_lease(path)
                if lease is None:
                    if time.monotonic() >= deadline:
                        raise TaskActionError("task_action_receipts_busy")
                    time.sleep(0.01)
            held, identity = os.fstat(lease), backup_commit._identity(path)
            if (held.st_nlink != 1 or identity is None
                    or (held.st_dev, held.st_ino) != (identity["device"], identity["inode"])):
                raise ValueError("task action lock identity changed")
            yield
    except TaskActionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise TaskActionError() from None
    finally:
        release_process_lease(lease)


def public_receipt(row):
    return {"request_id": row["request_id"], "kind": "online_script_task", "action": row["action"],
            "state": "unknown" if row["state"] == "prepared" else "recorded",
            **{key: row[key] for key in ("operation_request_id", "refresh_request_id", "status", "publication", "scheduler", "code")}}


def original_result(request_id, key):
    _path(request_id)
    try:
        return public_receipt(_read(request_id, key))
    except FileNotFoundError:
        raise TaskActionError("task_action_receipt_missing", 404) from None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise TaskActionError() from None


def _require_unreserved(request_id):
    try:
        checked = _parents()
    except FileNotFoundError:
        return
    if any(backup_commit._identity(_path(request_id, reservation=flag)) is not None for flag in (False, True)):
        raise TaskActionError("task_action_request_recorded", 409)
    for parent, identity in checked:
        backup_commit._expect(parent, identity)


def recorded_submission(request_id):
    context = getattr(g, "online_task_action", None) if has_request_context() else None
    return (context is not None and context.row["action"] in SUBMISSIONS
            and context.row["operation_request_id"] == request_id)


def guard_legacy_submission(request_id):
    if recorded_submission(request_id):
        return
    try:
        _require_unreserved(request_id)
    except TaskActionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError):
        raise TaskActionError() from None


def prepare(request_id, action, operation_id, refresh_id, data, key):
    _path(request_id)
    row = {"version": 1, "request_id": request_id, "action": action,
           "intent": _signature({"action": action, "operation_request_id": operation_id,
               "refresh_request_id": refresh_id, "input": data}, key, b"intent"),
           "operation_request_id": operation_id, "refresh_request_id": refresh_id,
           "state": "prepared", "status": "unknown", "publication": "unknown", "scheduler": "unknown", "code": "interrupted"}
    try:
        _validate(row)
    except ValueError:
        raise TaskActionError("invalid_task_action", 400) from None
    with _locked():
        try:
            previous = _read(request_id, key)
        except FileNotFoundError:
            previous = None
        if previous is not None:
            if any(previous[key] != row[key] for key in ("action", "intent", "operation_request_id", "refresh_request_id")):
                raise TaskActionError("task_action_request_conflict", 409)
            return TaskActionContext(previous, key), False
        _require_unreserved(request_id)
        reserved = False
        if action == "refresh_task_link":
            if backup_commit._identity(_path(operation_id)) is not None:
                raise TaskActionError("task_action_request_conflict", 409)
            try:
                _read(operation_id, key, reservation=True)
                reserved = True
            except FileNotFoundError:
                pass
        checked = _parents(create=True)
        with os.scandir(checked[-1][0]) as entries:
            count, total = 0, 0
            for entry in entries:
                total += 1
                count += not entry.name.startswith("operation-")
                if count >= MAX_RECORDS or total >= MAX_RECORDS * 2:
                    raise TaskActionError("task_action_receipts_full")
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
        # The permanent marker protects the legacy ID; each explicit retry has a new action ID.
        if action == "refresh_task_link" and not reserved:
            _write(row, key, reservation=True)
        _write(row, key)
        return TaskActionContext(row, key), True


def finish(context, status, publication, scheduler, code):
    with _locked():
        previous = _read(context.row["request_id"], context.key)
        if previous != context.row or previous["state"] != "prepared":
            raise TaskActionError("task_action_receipt_frozen", 409)
        row = {**previous, "state": "finished", "status": status,
               "publication": publication, "scheduler": scheduler, "code": code}
        _write(row, context.key)
        context.row = row


def mark_attempted():
    if has_request_context() and getattr(g, "online_task_action", None) is not None:
        g.online_task_action_attempted = True


def observe(status, publication, scheduler, code):
    if has_request_context() and getattr(g, "online_task_action", None) is not None:
        outcome = (status, publication, scheduler, code)
        if outcome not in _OUTCOMES[g.online_task_action.row["action"]]:
            raise ValueError("invalid task action observation")
        g.online_task_action_outcome = outcome
