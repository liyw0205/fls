"""Preserve direct backup action evidence independently of jobs and archive state."""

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
ACTIONS = ("create", "delete", "cancel")
PREFLIGHT_ACTIONS = ("upload", "cancel")
RESTORE_ACTIONS = ("submit", "resolve", "recover_directories")
FOLLOWUP_ACTIONS = ("reload_scheduler", "install_dependencies", "cleanup_dependencies")
MAINTENANCE_ACTIONS = ("cleanup_dependencies", "recover_directories", "finalize_directories", "acknowledge_archive")
_FIELDS = {"version", "request_id", "action", "intent", "state", "status", "job_id", "code"}
_PREFLIGHT_FIELDS = (_FIELDS - {"job_id"}) | {"preflight_id"}
_RESTORE_FIELDS = (_FIELDS - {"job_id"}) | {"restore_id"}
_FOLLOWUP_FIELDS = _RESTORE_FIELDS | {"operation_id"}
_MAINTENANCE_FIELDS = _FOLLOWUP_FIELDS | {"event_id"}
_OUTCOMES = {
    "create": {("accepted", "backup_submitted"), ("rejected", "busy")},
    "delete": {("completed", "deleted"), ("failed", "not_deleted"),
               ("rejected", "not_found"), ("rejected", "stale_file")},
    "cancel": {("accepted", "cancel_requested"), ("rejected", "not_found"), ("rejected", "not_cancellable")},
}
_PREFLIGHT_OUTCOMES = {
    "upload": {("accepted", "preflight_submitted"), ("rejected", "capacity"), ("rejected", "busy")},
    "cancel": _OUTCOMES["cancel"],
}
_RESTORE_OUTCOMES = {
    "submit": {("accepted", "restore_submitted"), ("failed", "restore_start_failed")} | {
        ("rejected", code) for code in (
            "restore_id_conflict", "restore_busy", "directory_recovery_required",
            "dependency_cleanup_required", "preflight_not_found", "preflight_not_ready",
            "preflight_expired", "preflight_identity_conflict", "dependency_file_missing",
            "restore_history_full", "preflight_already_used", "restore_previous_unresolved",
            "insufficient_restore_storage", "preflight_archive_changed", "live_restore_target_invalid",
        )
    },
    "resolve": {("completed", "operator_confirmed_restored"), ("completed", "operator_confirmed_not_applied")} | {
        ("rejected", code) for code in (
            "restore_still_active", "directory_recovery_required", "restore_not_found", "restore_already_resolved",
        )
    },
    "recover_directories": {("completed", code) for code in (
        "directories_rolled_back", "directory_cleanup_restored", "directory_cleanup_not_applied",
    )} | {("rejected", code) for code in (
        "restore_still_active", "restore_not_found", "restore_identity_conflict",
    )},
}
_FOLLOWUP_REJECTIONS = {
    ("rejected", code) for code in (
        "restore_not_found", "restore_not_committed", "restore_outcome_unknown",
        "operation_id_conflict", "restore_busy", "directory_recovery_required",
        "restore_operation_capacity", "dependency_cleanup_required",
    )
}
_FOLLOWUP_OUTCOMES = {
    "reload_scheduler": _FOLLOWUP_REJECTIONS | {
        ("completed", "scheduler_reloaded"), ("failed", "scheduler_reload_failed"),
        ("rejected", "scheduler_not_required"), ("rejected", "scheduler_retry_confirmation_required"),
    },
    "install_dependencies": _FOLLOWUP_REJECTIONS | {
        ("accepted", "dependency_submitted"), ("failed", "dependency_start_failed"),
        ("rejected", "dependencies_not_requested"), ("rejected", "dependency_retry_confirmation_required"),
        ("rejected", "dependency_archive_unavailable"),
    },
    "cleanup_dependencies": {
        ("accepted", "dependency_cleanup_requested"), ("completed", "dependency_resources_cleaned"),
        ("rejected", "restore_not_found"), ("rejected", "operation_id_conflict"),
        ("rejected", "restore_busy"), ("rejected", "dependency_busy"),
    },
}
_MAINTENANCE_OUTCOMES = {
    "cleanup_dependencies": {
        ("accepted", "dependency_maintenance_requested"), ("completed", "dependency_evidence_finalized"),
    } | {("rejected", code) for code in (
        "dependency_evidence_not_found", "dependency_evidence_changed", "dependency_cleanup_blocked", "restore_busy",
    )},
    "recover_directories": {("completed", "directories_rolled_back")} | {("rejected", code) for code in (
        "restore_still_active", "directory_evidence_not_found", "directory_evidence_changed",
        "restore_receipt_available", "directory_finalization_started",
    )},
    "finalize_directories": {("completed", "directory_evidence_finalized")} | {("rejected", code) for code in (
        "restore_still_active", "directory_evidence_not_found", "directory_evidence_changed", "directory_finalization_blocked",
    )},
    "acknowledge_archive": {("completed", "archive_maintenance_acknowledged")} | {("rejected", code) for code in (
        "archive_maintenance_changed", "archive_maintenance_required",
    )},
}
_LOCK = threading.Lock()


class BackupActionError(ValueError):
    def __init__(self, code="backup_receipt_unavailable", status=503):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass
class BackupContext:
    row: dict
    key: object = field(repr=False)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def valid_job_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def _valid_maintenance_targets(request_id, action, restore_id, operation_id, event_id):
    if action == "acknowledge_archive":
        return restore_id is None and operation_id is None and valid_id(event_id) and event_id != request_id
    return (valid_id(restore_id) and restore_id != request_id and event_id is None
            and (valid_id(operation_id) and operation_id != request_id if action == "cleanup_dependencies"
                 else operation_id is None))


def _encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("backup signing key unavailable")
    return hmac.new(key, b"fls-backup-action-v1:" + domain + b":" + _encoded(value), hashlib.sha256).hexdigest()


def _validate(row):
    version = row.get("version") if isinstance(row, dict) else None
    if type(version) is not int or version not in (1, 2, 3, 4, 5):
        raise ValueError("invalid backup action version")
    fields, actions, outcomes = {
        1: (_FIELDS, ACTIONS, _OUTCOMES),
        2: (_PREFLIGHT_FIELDS, PREFLIGHT_ACTIONS, _PREFLIGHT_OUTCOMES),
        3: (_RESTORE_FIELDS, RESTORE_ACTIONS, _RESTORE_OUTCOMES),
        4: (_FOLLOWUP_FIELDS, FOLLOWUP_ACTIONS, _FOLLOWUP_OUTCOMES),
        5: (_MAINTENANCE_FIELDS, MAINTENANCE_ACTIONS, _MAINTENANCE_OUTCOMES),
    }[version]
    if (set(row) != fields
            or not valid_id(row["request_id"]) or row["action"] not in actions
            or not isinstance(row["intent"], str) or not re.fullmatch(r"[a-f0-9]{64}", row["intent"])):
        raise ValueError("invalid backup action schema")
    action = row["action"]
    if version == 5:
        if not _valid_maintenance_targets(row["request_id"], action, row["restore_id"], row["operation_id"], row["event_id"]):
            raise ValueError("invalid maintenance action target binding")
    elif version == 4:
        if (not valid_id(row["restore_id"]) or row["restore_id"] == row["request_id"]
                or not valid_id(row["operation_id"])
                or (action == "cleanup_dependencies") != (row["operation_id"] != row["request_id"])):
            raise ValueError("invalid followup action target binding")
    elif version in (2, 3):
        target = row["preflight_id" if version == 2 else "restore_id"]
        root_action = "upload" if version == 2 else "submit"
        if (not valid_id(target) or (action == root_action) != (target == row["request_id"])):
            raise ValueError("invalid backup action target binding")
    else:
        job_id = row["job_id"]
        if (action == "create" and job_id != row["request_id"]
            or action == "delete" and job_id is not None
            or action == "cancel" and (not valid_job_id(job_id) or job_id == row["request_id"])):
            raise ValueError("invalid backup action binding")
    outcome = row["status"], row["code"]
    if row["state"] == "prepared" and outcome == ("unknown", "interrupted"):
        return
    if row["state"] == "finished" and (outcome in outcomes[action]
            or outcome == ("unknown", "legacy_result_unavailable")):
        return
    raise ValueError("contradictory backup action outcome")


def _domain(version, purpose):
    return {1: b"", 2: b"preflight-", 3: b"restore-", 4: b"followup-", 5: b"maintenance-"}[version] + purpose


def _path(request_id):
    if not valid_id(request_id):
        raise BackupActionError("invalid_backup_request_id", 400)
    return BASE_DIR / ".backup_action_requests" / (request_id + ".json")


def _parents(*, create=False):
    base = backup_commit._identity(BASE_DIR)
    if not backup_commit._valid_identity(base, directory=True):
        raise ValueError("invalid backup base directory")
    directory = BASE_DIR / ".backup_action_requests"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    identity = backup_commit._identity(directory)
    if identity is None:
        raise FileNotFoundError()
    if not backup_commit._valid_identity(identity, directory=True):
        raise ValueError("invalid backup receipt directory")
    if os.name != "nt":
        info = directory.lstat()
        if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid():
            raise ValueError("backup receipt directory is not private")
    return ((BASE_DIR, base), (directory, identity))


def _read(request_id, key):
    path = _path(request_id)
    checked = _parents()
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1)
                or info.st_size > MAX_RECORD_BYTES or getattr(info, "st_file_attributes", 0) & 0x400
                or os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid())):
            raise ValueError("invalid backup receipt file")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    for parent, identity in checked:
        backup_commit._expect(parent, identity)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized backup receipt")
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid backup receipt")
    signature = row.pop("signature", None)
    _validate(row)
    domain = _domain(row["version"], b"receipt")
    if (not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature)
            or not hmac.compare_digest(signature, _signature(row, key, domain))):
        raise ValueError("invalid backup receipt signature")
    if row["request_id"] != request_id:
        raise ValueError("backup receipt identity mismatch")
    return row


def _write(row, key):
    _validate(row)
    domain = _domain(row["version"], b"receipt")
    raw = _encoded({**row, "signature": _signature(row, key, domain)})
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("oversized backup receipt")
    checked = _parents(create=True)
    path = _path(row["request_id"])
    previous = backup_commit._identity(path)
    if previous is not None and not backup_commit._valid_identity(previous, directory=False):
        raise ValueError("invalid backup receipt target")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".backup-action-", dir=path.parent)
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
            path = BASE_DIR / ".backup_action_requests.lock"
            while lease is None:
                lease = try_process_lease(path)
                if lease is None:
                    if time.monotonic() >= deadline:
                        raise BackupActionError("backup_receipts_busy")
                    time.sleep(0.01)
            held, identity = os.fstat(lease), backup_commit._identity(path)
            if (held.st_nlink != 1 or identity is None
                    or (held.st_dev, held.st_ino) != (identity["device"], identity["inode"])):
                raise ValueError("backup lock identity changed")
            yield
    except BackupActionError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise BackupActionError() from None
    finally:
        release_process_lease(lease)


def public_receipt(row):
    kind, target = {1: ("backup", "job_id"), 2: ("backup_preflight", "preflight_id"),
                    3: ("backup_restore", "restore_id"), 4: ("backup_followup", "restore_id"),
                    5: ("backup_maintenance", "restore_id")}[row["version"]]
    return {"request_id": row["request_id"], "kind": kind, "action": row["action"],
            "state": "unknown" if row["state"] == "prepared" else "recorded",
            "status": row["status"], target: row[target], "code": row["code"],
            **({"operation_id": row["operation_id"]} if row["version"] in (4, 5) else {}),
            **({"event_id": row["event_id"]} if row["version"] == 5 else {})}


def original_result(request_id, key):
    return _original_result(request_id, key, version=1)


def preflight_original_result(request_id, key):
    return _original_result(request_id, key, version=2)


def restore_original_result(request_id, key):
    return _original_result(request_id, key, version=3)


def followup_original_result(request_id, key):
    return _original_result(request_id, key, version=4)


def maintenance_original_result(request_id, key):
    return _original_result(request_id, key, version=5)


def _original_result(request_id, key, *, version):
    _path(request_id)
    try:
        row = _read(request_id, key)
        if row["version"] != version:
            raise FileNotFoundError()
        return public_receipt(row)
    except FileNotFoundError:
        raise BackupActionError("backup_receipt_missing", 404) from None
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise BackupActionError() from None


def prepare(request_id, action, data, key, *, job_id=None):
    if action not in ACTIONS:
        raise BackupActionError("invalid_backup_action", 400)
    return _prepare(request_id, action, data, key, version=1, target_name="job_id", target=job_id)


def prepare_preflight(request_id, action, data, key, *, preflight_id):
    if (action not in PREFLIGHT_ACTIONS or not valid_id(preflight_id)
            or action == "upload" and request_id != preflight_id
            or action == "cancel" and request_id == preflight_id):
        raise BackupActionError("invalid_preflight_action", 400)
    return _prepare(request_id, action, data, key, version=2, target_name="preflight_id", target=preflight_id)


def prepare_restore(request_id, action, data, key, *, restore_id, authorize=None):
    if (action not in RESTORE_ACTIONS or not valid_id(restore_id)
            or (action == "submit") != (request_id == restore_id)):
        raise BackupActionError("invalid_restore_action", 400)
    return _prepare(request_id, action, data, key, version=3, target_name="restore_id", target=restore_id,
                    authorize=authorize)


def prepare_followup(request_id, action, data, key, *, restore_id, operation_id):
    if (action not in FOLLOWUP_ACTIONS or not valid_id(restore_id) or restore_id == request_id
            or not valid_id(operation_id)
            or (action == "cleanup_dependencies") != (operation_id != request_id)):
        raise BackupActionError("invalid_followup_action", 400)
    return _prepare(request_id, action, data, key, version=4, target_name="restore_id",
                    target=restore_id, operation_id=operation_id)


def prepare_maintenance(request_id, action, data, key, *, restore_id=None, operation_id=None, event_id=None, authorize=None):
    if (action not in MAINTENANCE_ACTIONS
            or not _valid_maintenance_targets(request_id, action, restore_id, operation_id, event_id)):
        raise BackupActionError("invalid_maintenance_action", 400)
    return _prepare(request_id, action, data, key, version=5, target_name="restore_id",
                    target=restore_id, operation_id=operation_id, event_id=event_id, authorize=authorize)


def _prepare(request_id, action, data, key, *, version, target_name, target, operation_id=None, event_id=None, authorize=None):
    path = _path(request_id)
    with _locked():
        if authorize is not None:
            authorize()
        domain = _domain(version, b"intent")
        targets = {target_name: target}
        if version in (4, 5):
            targets["operation_id"] = operation_id
        if version == 5:
            targets["event_id"] = event_id
        intent = _signature({"action": action, "input": data, **targets}, key, domain)
        try:
            row = _read(request_id, key)
        except FileNotFoundError:
            row = None
        if row is not None:
            if row["version"] != version or row["action"] != action or row["intent"] != intent:
                raise BackupActionError("backup_request_conflict", 409)
            return BackupContext(row, key), False
        checked = _parents(create=True)
        count = 0
        if MAX_RECORDS <= 0:
            raise BackupActionError("backup_receipts_full")
        with os.scandir(path.parent) as entries:
            for entry in entries:
                count += 1
                if count >= MAX_RECORDS:
                    raise BackupActionError("backup_receipts_full")
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
        row = {"version": version, "request_id": request_id, "action": action, "intent": intent,
               "state": "prepared", "status": "unknown", **targets, "code": "interrupted"}
        if authorize is not None:
            authorize()
        _write(row, key)
        return BackupContext(row, key), True


def finish(context, status, code):
    with _locked():
        previous = _read(context.row["request_id"], context.key)
        if previous != context.row or previous["state"] != "prepared":
            raise BackupActionError("backup_receipt_frozen", 409)
        row = {**previous, "state": "finished", "status": status, "code": code}
        _write(row, context.key)
        context.row = row
