"""Record original task saves independently of mutable tasks and scheduler state."""

import hashlib
import hmac
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

from . import backup_commit, models
from .action_receipts import ActionReceiptError, _read
from .data_access import PanelStorageBusy
from .paths import DATA_DIR
from .task_file_coordination import TASK_FILES_LOCK
from .utils import now_str

_FIELDS = {"version", "request_id", "action", "task_id", "intent", "state", "saved",
           "reload_status", "code", "changed", "updated_at", "signature"}


class TaskSaveError(ValueError):
    def __init__(self, code, status=503):
        self.code, self.status = code, status
        super().__init__(code)


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("task save signing key unavailable")
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hmac.new(key, b"fls-task-save-v1:" + domain + b":" + raw, hashlib.sha256).hexdigest()


def validate_receipt(request_id, row, key):
    if (not isinstance(row, dict) or set(row) != _FIELDS or row["request_id"] != request_id
            or type(row["version"]) is not int or row["version"] != 1
            or row["action"] not in ("create", "edit")
            or not isinstance(row["task_id"], str) or not 1 <= len(row["task_id"]) <= 200
            or re.search(r"[\x00-\x1f\x7f]", row["task_id"])
            or row["action"] == "create" and row["task_id"] != request_id
            or any(not isinstance(row[field], str) or not re.fullmatch(r"[a-f0-9]{64}", row[field])
                   for field in ("intent", "signature"))
            or not hmac.compare_digest(row["signature"], _signature(
                {k: v for k, v in row.items() if k != "signature"}, key, b"receipt"))):
        raise ValueError("invalid task save receipt")
    timestamp = row["updated_at"]
    if (not isinstance(timestamp, str) or len(timestamp) != 19
            or datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S") != timestamp):
        raise ValueError("invalid task save timestamp")
    state, saved, reload, code, changed = (row[k] for k in ("state", "saved", "reload_status", "code", "changed"))
    valid = (
        state == "prepared" and saved is None and reload == "unknown" and code == "interrupted" and changed is None
        or state == "saved" and saved is True and reload == "unknown" and code == "interrupted" and type(changed) is bool
        or state == "completed" and saved is True and type(changed) is bool
            and (reload, code) in (("succeeded", "saved"), ("failed", "reload_failed"))
        or state == "rejected" and saved is False and changed is False and reload == "not_attempted"
            and code in ("conflict", "missing", "invalid")
    )
    if not valid:
        raise ValueError("contradictory task save receipt")
    return row


def public_receipt(row):
    return {"action": row["action"], "task_id": row["task_id"],
            "state": "recorded" if row["state"] in ("completed", "rejected") else "unknown",
            **{key: row[key] for key in ("saved", "reload_status", "code")}}


def _write(row, key):
    directory = DATA_DIR / "task_save_requests"
    directory.mkdir(mode=0o700, exist_ok=True)
    parent = backup_commit._identity(directory)
    if not backup_commit._valid_identity(parent, directory=True):
        raise ValueError("invalid task save directory")
    path = directory / (row["request_id"] + ".json")
    previous = backup_commit._identity(path)
    if previous is not None and not backup_commit._valid_identity(previous, directory=False):
        raise ValueError("invalid task save target")
    row["signature"] = _signature({k: v for k, v in row.items() if k != "signature"}, key, b"receipt")
    raw = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".task-save-", dir=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        backup_commit._expect(directory, parent)
        backup_commit._expect(path, previous)
        backup_commit._replace(Path(temporary), path)
        backup_commit._sync_directory(directory)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _result(row):
    body = {"ok": row["state"] == "completed" and row["reload_status"] == "succeeded",
            "request_id": row["request_id"], "task_id": row["task_id"], "saved": row["saved"],
            "reload_required": row["reload_status"] == "failed", "receipt": {
                "request_id": row["request_id"], "kind": "task_save", **public_receipt(row)}}
    if body["ok"]:
        body["created" if row["action"] == "create" else "changed"] = row["changed"]
        return body, 201 if row["action"] == "create" and row["changed"] else 200
    code = row["code"]
    body["msg"] = {"conflict": "任务已变化或提交标识已使用，请核对原请求",
                   "missing": "任务不存在，原操作未保存", "invalid": "任务设置无效，原操作未保存",
                   "reload_failed": "任务已保存，但原次调度器重载失败，请核对后单独重载",
                   "interrupted": "原保存或重载结果未知，请查询原请求，不要重复提交"}[code]
    return body, {"conflict": 409, "missing": 404, "invalid": 400}.get(code, 503)


def save_task(data, task_id, *, key, parse_task, validate_task, reload_scheduler):
    action = "edit" if task_id is not None else "create"
    request_id = data.get("request_id")
    allowed = {"request_id", "record_result", "task"} | ({"expected_updated_at"} if action == "edit" else set())
    if (set(data) != allowed or data.get("record_result") is not True
            or not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id)
            or not isinstance(data.get("task"), dict)
            or action == "edit" and not isinstance(data.get("expected_updated_at"), str)):
        raise TaskSaveError("invalid_task_save_request", 400)
    task_id = request_id if action == "create" else task_id
    if not isinstance(task_id, str) or not 1 <= len(task_id) <= 200 or re.search(r"[\x00-\x1f\x7f]", task_id):
        raise TaskSaveError("invalid_task_save_request", 400)
    intent = _signature({"action": action, "task_id": task_id, "input": data}, key, b"intent")
    with models.COLLECTION_MUTATION_LOCK, models.TASKS_MUTATION_LOCK, TASK_FILES_LOCK:
        try:
            try:
                row = validate_receipt(request_id, _read("task_save", request_id), key)
            except ActionReceiptError as exc:
                if exc.code != "action_receipt_missing":
                    raise
            else:
                if row["intent"] != intent or row["action"] != action or row["task_id"] != task_id:
                    raise TaskSaveError("task_save_request_conflict", 409)
                return _result(row)
            row = {"version": 1, "request_id": request_id, "action": action, "task_id": task_id,
                   "intent": intent, "state": "prepared", "saved": None, "reload_status": "unknown",
                   "code": "interrupted", "changed": None, "updated_at": now_str()}
            _write(row, key)

            def reject(code):
                row.update(state="rejected", saved=False, reload_status="not_attempted", code=code, changed=False)
                _write(row, key)
                return _result(row)

            tasks = models.load_tasks()
            current = next((item for item in tasks if item.get("id") == task_id), None)
            if action == "edit" and current is None:
                return reject("missing")
            if action == "create" and current is not None:
                return reject("conflict")
            if action == "edit" and str(current.get("updated_at") or "") != data["expected_updated_at"]:
                return reject("conflict")
            try:
                task = parse_task(data["task"], current)
                validate_task(task, form={})
                if task.get("collection_id") and not models.get_collection(task["collection_id"]):
                    return reject("invalid")
            except ValueError:
                return reject("invalid")
            fields = tuple(task)
            if action == "create":
                task.update(id=task_id, run_count=0, pinned=False, created_at=now_str(), updated_at=now_str())

            def update(items):
                target = next((item for item in items if item.get("id") == task_id), None)
                if action == "create":
                    if target is not None:
                        raise TaskSaveError("task_save_request_conflict", 409)
                    items.append(task)
                    return True
                if target is None or str(target.get("updated_at") or "") != data["expected_updated_at"]:
                    raise TaskSaveError("task_save_request_conflict", 409)
                if all(target.get(field) == task.get(field) for field in fields):
                    return False
                target.update({field: task[field] for field in fields})
                target["updated_at"] = now_str()
                return True

            _, changed = models.mutate_tasks(update)
            row.update(state="saved", saved=True, changed=changed, updated_at=now_str())
            _write(row, key)
            try:
                reload_scheduler()
            except Exception:
                reload, code = "failed", "reload_failed"
            else:
                reload, code = "succeeded", "saved"
            row.update(state="completed", reload_status=reload, code=code, updated_at=now_str())
            _write(row, key)
            return _result(row)
        except (TaskSaveError, PanelStorageBusy):
            raise
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
            raise TaskSaveError("task_save_receipt_unavailable") from None
