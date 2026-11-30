"""Admit explicit directory deletion attempts and observe them without replay."""

import hashlib
import logging
import os
import re
import stat
import time

from . import backup_commit, models
from .backup_lease import release_process_lease, try_process_lease
from .directory_jobs import DirectoryJobLock, start_directory_job
from .paths import SCRIPT_DIR
from .script_directory_delete import capture_directory_delete_scope, _encoded, _references, _ScanBudget
from . import script_directory_delete_records as records
from . import script_directory_delete_transaction as transaction
from .script_workspace import acquire_script_workspace_lease, script_workspace
from .task_file_coordination import TASK_FILES_LOCK
from .utils import now_str

BATCH_SIZE = 16
MAX_ATTEMPT_SECONDS = 120
DELETE_IDENTITIES = DirectoryJobLock("directory-delete", lambda: None)
_LOGGER = logging.getLogger(__name__)


class DirectoryDeleteJobError(ValueError):
    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


def _input(data, *, continuation=False):
    fields = {"request_id", "revision", "confirm_references"}
    if not continuation:
        fields.add("path")
    if (not isinstance(data, dict) or set(data) != fields or not records.valid_id(data.get("request_id"))
            or not isinstance(data.get("revision"), str) or not re.fullmatch(r"[a-f0-9]{64}", data["revision"])
            or type(data.get("confirm_references")) is not bool
            or not continuation and not records._relative(data.get("path"))):
        raise DirectoryDeleteJobError("invalid_delete_body", 400)


def _previous(request_id, intent, key):
    try:
        row = records.read_receipt(request_id, key)
    except records.DirectoryDeleteRecordError as exc:
        if exc.status == 404:
            return None
        raise
    if row["intent"] != intent:
        raise DirectoryDeleteJobError("delete_request_conflict")
    return records.public_receipt(row)


def _active(job_id):
    if not records.valid_id(job_id):
        raise DirectoryDeleteJobError("invalid_delete_id", 400)
    # lease_path/probe create or retire metadata. This path is deliberately read-only.
    path = DELETE_IDENTITIES.base / ".script_job_locks" / ("directory-delete-" + job_id + ".lock")
    parent = backup_commit._identity(path.parent)
    if parent is None:
        return False
    if not backup_commit._valid_identity(parent, directory=True):
        raise records.DirectoryDeleteRecordError()
    try:
        fd = try_process_lease(path, create=False)
    except FileNotFoundError:
        return False
    if fd is None:
        backup_commit._expect(path.parent, parent)
        return True
    try:
        held = os.fstat(fd)
        try:
            current = path.lstat()
        except FileNotFoundError:
            # Owner retirement may unlink its gate after our nonmutating open.
            return False
        if held.st_nlink == 0 or current.st_nlink == 0:
            try:
                path.lstat()
            except FileNotFoundError:
                return False
            raise records.DirectoryDeleteRecordError()
        if (held.st_nlink != 1 or current.st_nlink != 1 or not stat.S_ISREG(current.st_mode)
                or getattr(current, "st_file_attributes", 0) & 0x400
                or (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino)):
            raise records.DirectoryDeleteRecordError()
        backup_commit._expect(path.parent, parent)
        return False
    finally:
        release_process_lease(fd)


def _reference_snapshot(scope):
    return _references(SCRIPT_DIR / scope["path"], scope["snapshot"]["entries"], _ScanBudget())


def _check_references(scope, expected):
    if _reference_snapshot(scope)[1] != expected:
        raise transaction.DirectoryDeleteTransactionError("reference_conflict")


def _finish(scope, checkpoint, key, status, code):
    transaction._save(checkpoint, key, status=status, code=code)
    receipt = records.read_receipt(checkpoint["request_id"], key)
    receipt.update(state="finished", status=status, deleted=checkpoint["cursor"], code=code, updated_at=now_str())
    records.write_receipt(receipt, key)


def _execute(scope, checkpoint, key, lease, reference_revision):
    deadline = time.monotonic() + MAX_ATTEMPT_SECONDS
    try:
        with models.TASKS_MUTATION_LOCK, TASK_FILES_LOCK:
            _check_references(scope, reference_revision)
            transaction.handoff_root(scope, checkpoint, key, lease)
        while checkpoint["cursor"] < scope["total"]:
            with models.TASKS_MUTATION_LOCK, TASK_FILES_LOCK:
                _check_references(scope, reference_revision)
                for _index in range(BATCH_SIZE):
                    if checkpoint["cursor"] == scope["total"]:
                        break
                    if time.monotonic() >= deadline:
                        raise transaction.DirectoryDeleteTransactionError("attempt_limit")
                    transaction.delete_next(scope, checkpoint, key, lease)
        _finish(scope, checkpoint, key, "completed", "deleted")
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError) as exc:
        code = getattr(exc, "code", "storage_unavailable")
        if code not in records.CODES:
            code = "storage_unavailable"
        _LOGGER.warning("Directory deletion attempt stopped: job=%s code=%s cursor=%s",
                        scope["job_id"], code, checkpoint["cursor"])
        status = "unknown" if checkpoint["phase"] == "entry_delete" or code == "entry_unknown" else "partial"
        try:
            _finish(scope, checkpoint, key, status, code)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
            # The prepared original remains unknown; neither GET nor a later attempt repairs it.
            _LOGGER.warning("Directory deletion result could not be persisted: job=%s", scope["job_id"])


def _launch(scope, checkpoint, key, lease, reference_revision):
    owner = None
    transferred = False
    try:
        with DELETE_IDENTITIES:
            owner = DELETE_IDENTITIES.claim(scope["job_id"])
        transferred = True
        start_directory_job(_execute, args=(scope, checkpoint, key, lease, reference_revision),
                            name="fls-script-directory-delete-" + scope["job_id"], owner=owner,
                            workspace_lease=lease)
    except BaseException:
        if owner is not None:
            owner.close()
        if not transferred:
            release_process_lease(lease)
        try:
            _finish(scope, checkpoint, key, "partial", "start_failed")
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
            pass
        raise


def start_delete(data, key):
    _input(data)
    intent = records.signature(data, key, "delete-intent")
    previous = _previous(data["request_id"], intent, key)
    if previous is not None:
        return previous, False
    lease = acquire_script_workspace_lease(exclusive=True)
    try:
        with models.TASKS_MUTATION_LOCK, TASK_FILES_LOCK, DELETE_IDENTITIES:
            previous = _previous(data["request_id"], intent, key)
            if previous is not None:
                return previous, False
            preview, snapshot = capture_directory_delete_scope(data["path"])
            if preview["revision"] != data["revision"]:
                raise DirectoryDeleteJobError("delete_revision_conflict")
            if preview["references"] and not data["confirm_references"]:
                raise DirectoryDeleteJobError("references_confirmation_required")
            scope = records.new_scope(data["request_id"], preview, snapshot)
            receipt = records.new_receipt(scope, data["request_id"], "delete", intent)
            records.write_receipt(receipt, key)
            records.write_scope(scope, key)
            checkpoint = records.new_checkpoint(scope, data["request_id"])
            records.write_checkpoint(checkpoint, key)
        worker_lease, lease = lease, None
        _launch(scope, checkpoint, key, worker_lease, snapshot["reference_revision"])
        return records.public_receipt(receipt), True
    finally:
        release_process_lease(lease)


def original_result(request_id, key):
    return records.public_receipt(records.read_receipt(request_id, key))


def current_job(job_id, key):
    scope = records.read_scope(job_id, key)
    checkpoint = records.read_checkpoint(job_id, key, scope=scope)
    active = _active(job_id)
    status = checkpoint["status"]
    if status == "running" and not active:
        status = "unknown"
    return {"job_id": job_id, "request_id": checkpoint["request_id"], "path": scope["path"],
            "status": status, "active": active, "deleted": checkpoint["cursor"], "total": scope["total"],
            "code": checkpoint["code"] or ("interrupted" if status == "unknown" else "")}


def _remaining_preview(scope, checkpoint):
    if checkpoint["cursor"] == scope["total"]:
        raise DirectoryDeleteJobError("delete_finished")
    if _active(scope["job_id"]):
        raise DirectoryDeleteJobError("delete_active")
    placement = transaction.verify_remaining(scope, checkpoint)
    references, reference_revision = _reference_snapshot(scope)
    revision = hashlib.sha256(_encoded({"checkpoint": checkpoint, "placement": placement,
                                       "reference_revision": reference_revision})).hexdigest()
    return {"job_id": scope["job_id"], "path": scope["path"], "revision": revision,
            "deleted": checkpoint["cursor"], "total": scope["total"], "references": references}, reference_revision


def remaining_preview(job_id, key):
    with script_workspace(exclusive=True), models.TASKS_MUTATION_LOCK, TASK_FILES_LOCK:
        scope = records.read_scope(job_id, key)
        checkpoint = records.read_checkpoint(job_id, key, scope=scope)
        return _remaining_preview(scope, checkpoint)[0]


def continue_delete(job_id, data, key):
    _input(data, continuation=True)
    if not records.valid_id(job_id) or data["request_id"] == job_id:
        raise DirectoryDeleteJobError("invalid_delete_id", 400)
    intent = records.signature({"job_id": job_id, **data}, key, "continue-intent")
    previous = _previous(data["request_id"], intent, key)
    if previous is not None:
        return previous, False
    lease = acquire_script_workspace_lease(exclusive=True)
    try:
        with models.TASKS_MUTATION_LOCK, TASK_FILES_LOCK, DELETE_IDENTITIES:
            previous = _previous(data["request_id"], intent, key)
            if previous is not None:
                return previous, False
            scope = records.read_scope(job_id, key)
            checkpoint = records.read_checkpoint(job_id, key, scope=scope)
            preview, reference_revision = _remaining_preview(scope, checkpoint)
            if preview["revision"] != data["revision"]:
                raise DirectoryDeleteJobError("delete_revision_conflict")
            if preview["references"] and not data["confirm_references"]:
                raise DirectoryDeleteJobError("references_confirmation_required")
            receipt = records.new_receipt(scope, data["request_id"], "continue", intent)
            receipt["deleted"] = checkpoint["cursor"]
            records.write_receipt(receipt, key)
            transaction._save(checkpoint, key, request_id=data["request_id"], status="running", code="")
        worker_lease, lease = lease, None
        _launch(scope, checkpoint, key, worker_lease, reference_revision)
        return records.public_receipt(receipt), True
    finally:
        release_process_lease(lease)
