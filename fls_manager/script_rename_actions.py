"""Keep original rename attempts independent of mutable recovery state."""

import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
from datetime import datetime
from pathlib import Path

from . import backup_commit, models
from .action_receipts import ActionReceiptError, _read
from .data_access import PanelStorageBusy
from .paths import DATA_DIR, SCRIPT_DIR, SCRIPT_RENAME_FILE, TASK_FILE
from .receipt_io import publish_receipt
from .task_file_coordination import TASK_FILES_LOCK
from .utils import now_str

_FIELDS = {"version", "request_id", "operation_id", "action", "intent", "state", "saved",
           "reload_status", "code", "http_status", "updated_at", "signature"}
_SUCCESS = {"rename": "renamed", "resume": "resumed", "rollback": "rolled_back", "reload": "reloaded"}
_REJECTIONS = {"invalid_body": 400, "invalid_references": 400, "invalid_action": 400,
               "not_found": 404, "rename_conflict": 409, "operation_conflict": 409,
               "rename_revision_conflict": 409, "operation_finished": 409, "reload_unavailable": 409}


class ScriptRenameActionError(ValueError):
    def __init__(self, code, status=503):
        self.code, self.status = code, status
        super().__init__(code)


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("rename action signing key unavailable")
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hmac.new(key, b"fls-script-rename-action-v1:" + domain + b":" + raw, hashlib.sha256).hexdigest()


def validate_receipt(request_id, row, key):
    if (not isinstance(row, dict) or set(row) != _FIELDS or row["request_id"] != request_id
            or type(row["version"]) is not int or row["version"] != 1
            or row["action"] not in _SUCCESS
            or not isinstance(row["operation_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", row["operation_id"])
            or row["action"] == "rename" and row["operation_id"] != request_id
            or any(not isinstance(row[field], str) or not re.fullmatch(r"[a-f0-9]{64}", row[field])
                   for field in ("intent", "signature"))
            or not hmac.compare_digest(row["signature"], _signature(
                {k: v for k, v in row.items() if k != "signature"}, key, b"receipt"))):
        raise ValueError("invalid rename action receipt")
    timestamp = row["updated_at"]
    if (not isinstance(timestamp, str) or len(timestamp) != 19
            or datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S") != timestamp
            or type(row["http_status"]) is not int):
        raise ValueError("invalid rename action metadata")
    state, saved, reload, code, status = (row[k] for k in ("state", "saved", "reload_status", "code", "http_status"))
    valid = (
        state == "prepared" and saved is None and reload == "unknown" and code == "interrupted" and status == 503
        or state == "completed" and saved is True and (
            reload == "succeeded" and code == _SUCCESS[row["action"]] and status == 200
            or reload == "failed" and code == "reload_failed" and status == 503)
        or state == "rejected" and saved is False and reload == "not_attempted"
            and code in _REJECTIONS and status == _REJECTIONS[code]
    )
    if not valid:
        raise ValueError("contradictory rename action receipt")
    return row


def public_receipt(row):
    return {"state": "unknown" if row["state"] == "prepared" else "recorded",
            **{key: row[key] for key in ("operation_id", "action", "saved", "reload_status", "code")}}


def _write(row, key):
    directory = DATA_DIR / "script_rename_requests"
    directory.mkdir(mode=0o700, exist_ok=True)
    parent = backup_commit._identity(directory)
    if not backup_commit._valid_identity(parent, directory=True):
        raise ValueError("invalid rename action directory")
    path = directory / (row["request_id"] + ".json")
    previous = backup_commit._identity(path)
    if previous is not None and not backup_commit._valid_identity(previous, directory=False):
        raise ValueError("invalid rename action target")
    row["signature"] = _signature({k: v for k, v in row.items() if k != "signature"}, key, b"receipt")
    raw = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".script-rename-action-", dir=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        backup_commit._expect(directory, parent)
        backup_commit._expect(path, previous)
        publish_receipt(Path(temporary), path)
        backup_commit._sync_directory(directory)
        backup_commit._sync_directory(DATA_DIR)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _flush_result(record):
    # Legacy JSON writers do not fsync. The new receipt waits for those files and
    # the moved directory entry before it records a successful original result.
    for path in (TASK_FILE, SCRIPT_RENAME_FILE):
        identity = backup_commit._identity(path)
        if path == TASK_FILE and identity is None and not record.get("updates"):
            continue
        if not backup_commit._valid_identity(identity, directory=False):
            raise ValueError("invalid rename checkpoint file")
        access = os.O_RDWR if os.name == "nt" else os.O_RDONLY
        flags = access | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (info.st_dev, info.st_ino) != (identity["device"], identity["inode"])
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise ValueError("rename checkpoint file changed")
            os.fsync(fd)
        finally:
            os.close(fd)
        backup_commit._expect(path, identity)
        backup_commit._sync_directory(path.parent)
    backup_commit._sync_directory((SCRIPT_DIR / record["source"]).parent)


def _result(row, payload=None):
    body = {**(payload or {}), "ok": row["state"] == "completed" and row["reload_status"] == "succeeded",
            "request_id": row["request_id"], "receipt": {"request_id": row["request_id"],
                "kind": "script_rename", **public_receipt(row)}}
    if not body["ok"]:
        body["code"] = row["code"]
        body.setdefault("msg", "原改名结果未知，请查询原请求" if row["state"] == "prepared" else
                        "文件和任务已保存，调度器重载失败" if row["saved"] else "原改名请求未执行")
    return body, row["http_status"]


def record_rename_action(data, *, action, operation_id, key, mutate):
    request_id = data.get("request_id")
    if (not isinstance(action, str) or action not in _SUCCESS or data.get("record_result") is not True
            or not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id)
            or not isinstance(operation_id, str) or not re.fullmatch(r"[a-f0-9]{32}", operation_id)
            or action == "rename" and request_id != operation_id):
        raise ScriptRenameActionError("invalid_script_rename_request", 400)
    try:
        intent = _signature({"action": action, "operation_id": operation_id, "input": data}, key, b"intent")
        with models.TASKS_MUTATION_LOCK, TASK_FILES_LOCK:
            try:
                row = validate_receipt(request_id, _read("script_rename", request_id), key)
            except ActionReceiptError as exc:
                if exc.code != "action_receipt_missing":
                    raise
            else:
                if row["intent"] != intent or row["action"] != action or row["operation_id"] != operation_id:
                    raise ScriptRenameActionError("script_rename_request_conflict", 409)
                return _result(row)
            row = {"version": 1, "request_id": request_id, "operation_id": operation_id, "action": action,
                   "intent": intent, "state": "prepared", "saved": None, "reload_status": "unknown",
                   "code": "interrupted", "http_status": 503, "updated_at": now_str()}
            _write(row, key)
            attempted = False
            completed = None

            def before_write():
                nonlocal attempted
                attempted = True

            def on_checkpoint(record, *, reload_failed=False):
                nonlocal completed
                if record["status"] in ("succeeded", "rolled_back") or reload_failed:
                    _flush_result(record)
                    completed = "failed" if reload_failed else "succeeded"

            payload, status = mutate({k: v for k, v in data.items() if k not in ("record_result", "request_id")},
                                     before_write=before_write, on_checkpoint=on_checkpoint)
            payload = payload.get_json()
            if completed is not None:
                row.update(state="completed", saved=True, reload_status=completed,
                           code="reload_failed" if completed == "failed" else _SUCCESS[action],
                           http_status=503 if completed == "failed" else 200)
            elif not attempted and payload.get("code") in _REJECTIONS and status == _REJECTIONS[payload["code"]]:
                row.update(state="rejected", saved=False, reload_status="not_attempted",
                           code=payload["code"], http_status=status)
            else:
                return _result(row)
            row["updated_at"] = now_str()
            _write(row, key)
            return _result(row, payload)
    except (ScriptRenameActionError, PanelStorageBusy):
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise ScriptRenameActionError("script_rename_receipt_unavailable") from None
