"""Preserve original file mutations without retaining paths or file contents."""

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
from .receipt_io import publish_receipt
from .task_file_coordination import TASK_FILES_LOCK
from .utils import now_str

_FIELDS = {"version", "request_id", "action", "intent", "state", "saved", "changed",
           "code", "http_status", "updated_at", "signature"}
_SUCCESS = {"create_file": "created", "create_directory": "created", "edit": "saved", "delete": "deleted"}
_REJECTIONS = {"invalid_body": 400, "invalid_content": 400, "invalid_revision": 400, "invalid_path": 400,
               "file_too_large": 413, "target_exists": 409, "parent_not_found": 404, "recovery_required": 409,
               "revision_conflict": 409, "not_file": 400, "not_found": 404, "references_ack_required": 409,
               "script_busy_or_recovery_required": 409, "too_many_references": 413, "not_utf8_text": 415}


class ScriptFileActionError(ValueError):
    def __init__(self, code, status=503):
        self.code, self.status = code, status
        super().__init__(code)


def _signature(value, key, domain):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("file action signing key unavailable")
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hmac.new(key, b"fls-script-file-action-v1:" + domain + b":" + raw, hashlib.sha256).hexdigest()


def validate_receipt(request_id, row, key):
    if (not isinstance(row, dict) or set(row) != _FIELDS or row["request_id"] != request_id
            or type(row["version"]) is not int or row["version"] != 1
            or row["action"] not in _SUCCESS
            or any(not isinstance(row[field], str) or not re.fullmatch(r"[a-f0-9]{64}", row[field])
                   for field in ("intent", "signature"))
            or not hmac.compare_digest(row["signature"], _signature(
                {k: v for k, v in row.items() if k != "signature"}, key, b"receipt"))):
        raise ValueError("invalid file action receipt")
    timestamp = row["updated_at"]
    if (not isinstance(timestamp, str) or len(timestamp) != 19
            or datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S") != timestamp
            or type(row["http_status"]) is not int):
        raise ValueError("invalid file action metadata")
    state, saved, changed, code, status = (row[k] for k in ("state", "saved", "changed", "code", "http_status"))
    valid = (
        state == "prepared" and saved is None and changed is None and code == "interrupted" and status == 503
        or state == "completed" and saved is True and type(changed) is bool
            and (changed is True or row["action"] == "edit")
            and code == _SUCCESS[row["action"]]
            and status == (201 if row["action"].startswith("create_") else 200)
        or state == "rejected" and saved is False and changed is False
            and code in _REJECTIONS and status == _REJECTIONS[code]
    )
    if not valid:
        raise ValueError("contradictory file action receipt")
    return row


def public_receipt(row):
    return {"action": row["action"], "state": "unknown" if row["state"] == "prepared" else "recorded",
            **{key: row[key] for key in ("saved", "changed", "code")}}


def _write(row, key):
    directory = DATA_DIR / "script_file_requests"
    directory.mkdir(mode=0o700, exist_ok=True)
    parent = backup_commit._identity(directory)
    if not backup_commit._valid_identity(parent, directory=True):
        raise ValueError("invalid file action directory")
    path = directory / (row["request_id"] + ".json")
    previous = backup_commit._identity(path)
    if previous is not None and not backup_commit._valid_identity(previous, directory=False):
        raise ValueError("invalid file action target")
    row["signature"] = _signature({k: v for k, v in row.items() if k != "signature"}, key, b"receipt")
    raw = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".script-file-action-", dir=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        backup_commit._expect(directory, parent)
        backup_commit._expect(path, previous)
        publish_receipt(Path(temporary), path)
        backup_commit._sync_directory(directory)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _result(row, payload=None):
    body = {**(payload or {}), "ok": row["state"] == "completed", "request_id": row["request_id"],
            "receipt": {"request_id": row["request_id"], "kind": "script_file", **public_receipt(row)}}
    if row["state"] != "completed":
        body["code"] = row["code"]
        body.setdefault("msg", "原文件操作结果未知，请查询原请求" if row["state"] == "prepared" else "原文件操作未写入")
    return body, row["http_status"]


def _validate(data, method, max_bytes):
    fields = {"POST": {"path", "kind", "content"}, "PUT": {"path", "content", "revision"},
              "DELETE": {"path", "revision", "confirm_references"}}
    if (method not in fields or not isinstance(data, dict)
            or set(data) - (fields[method] | {"request_id", "record_result"})
            or data.get("record_result") is not True
            or not isinstance(data.get("request_id"), str)
            or not re.fullmatch(r"[a-f0-9]{32}", data["request_id"])
            or not isinstance(data.get("path"), str) or not 1 <= len(data["path"]) <= 4096):
        raise ScriptFileActionError("invalid_script_file_request", 400)
    if method != "DELETE":
        content = data.get("content", "") if method == "POST" else data.get("content")
        if not isinstance(content, str):
            raise ScriptFileActionError("invalid_content", 400)
        try:
            size = len(content.encode("utf-8"))
        except UnicodeEncodeError:
            raise ScriptFileActionError("invalid_content", 400) from None
        if size > max_bytes:
            raise ScriptFileActionError("file_too_large", 413)
    if method == "POST":
        kind = data.get("kind", "file")
        if kind not in ("file", "directory") or kind == "directory" and content:
            raise ScriptFileActionError("invalid_content", 400)
        return "create_" + kind
    if not isinstance(data.get("revision"), str) or not re.fullmatch(r"[a-f0-9]{64}", data["revision"]):
        raise ScriptFileActionError("invalid_revision", 400)
    if method == "DELETE" and type(data.get("confirm_references")) is not bool:
        raise ScriptFileActionError("invalid_script_file_request", 400)
    return "edit" if method == "PUT" else "delete"


def record_file_action(data, method, *, key, mutate, max_bytes):
    action = _validate(data, method, max_bytes)
    request_id = data["request_id"]
    try:
        intent = _signature({"method": method, "input": data}, key, b"intent")
        with models.TASKS_MUTATION_LOCK, TASK_FILES_LOCK:
            try:
                row = validate_receipt(request_id, _read("script_file", request_id), key)
            except ActionReceiptError as exc:
                if exc.code != "action_receipt_missing":
                    raise
            else:
                if row["intent"] != intent or row["action"] != action:
                    raise ScriptFileActionError("script_file_request_conflict", 409)
                return _result(row)
            row = {"version": 1, "request_id": request_id, "action": action, "intent": intent,
                   "state": "prepared", "saved": None, "changed": None, "code": "interrupted",
                   "http_status": 503, "updated_at": now_str()}
            _write(row, key)
            attempted = None

            def before_write(target):
                nonlocal attempted
                attempted = target

            payload, status = mutate(
                {k: v for k, v in data.items() if k not in ("request_id", "record_result")},
                before_write=before_write,
            )
            payload = payload.get_json()
            if 200 <= status < 300 and payload.get("ok") is True:
                if attempted is not None:
                    if action == "create_directory":
                        backup_commit._sync_directory(attempted)
                    backup_commit._sync_directory(attempted.parent)
                changed = payload.get("changed", True)
                if type(changed) is not bool:
                    raise ValueError("invalid file mutation result")
                row.update(state="completed", saved=True, changed=changed, code=_SUCCESS[action], http_status=status)
            elif attempted is None and payload.get("code") in _REJECTIONS and status == _REJECTIONS[payload["code"]]:
                row.update(state="rejected", saved=False, changed=False, code=payload["code"], http_status=status)
            else:
                return _result(row)
            row["updated_at"] = now_str()
            _write(row, key)
            return _result(row, payload)
    except (ScriptFileActionError, PanelStorageBusy):
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise ScriptFileActionError("script_file_receipt_unavailable") from None
