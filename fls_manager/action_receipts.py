"""Observe durable action checkpoints without resuming or inferring mutations."""

import json
import os
import re
import stat
import uuid
from datetime import datetime

from . import backup_commit
from .data_access import PanelStorageBusy, directory_access
from .paths import DATA_DIR
from .receipt_io import open_receipt
from .task_bulk import BULK_ACTIONS

_DIRECTORIES = {"task": "task_bulk_requests", "collection_save": "collection_save_requests",
                "collection_delete": "collection_delete_requests", "global_env": "global_env_requests",
                "config_save": "config_requests", "config_apply": "config_requests",
                "proxy_config": "proxy_requests", "proxy_check": "proxy_checks",
                "notify_config": "notify_requests", "notify_delivery": "native_notify_deliveries",
                "task_save": "task_save_requests", "script_file": "script_file_requests",
                "script_rename": "script_rename_requests"}
_STATUSES = {"not_attempted", "unknown", "succeeded", "skipped", "failed"}
_LIMIT = 1024 * 1024


class ActionReceiptError(ValueError):
    def __init__(self, code, status):
        self.code, self.status = code, status
        super().__init__(code)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate action receipt field")
        result[key] = value
    return result


def _target(value):
    return isinstance(value, str) and bool(value) and "\x00" not in value


def _read(kind, request_id):
    limit = 16 * 1024 if kind in ("notify_delivery", "task_save", "script_file", "script_rename") else 64 * 1024 if kind == "proxy_check" else _LIMIT
    directory = DATA_DIR / _DIRECTORIES[kind]
    path = directory / (request_id + ".json")
    with directory_access():
        data_identity = backup_commit._identity(DATA_DIR)
        parent = backup_commit._identity(directory)
        if parent is None:
            raise ActionReceiptError("action_receipt_missing", 404)
        if parent["kind"] != stat.S_IFDIR:
            raise ValueError("invalid action receipt directory")
        identity = backup_commit._identity(path)
        if identity is None:
            raise ActionReceiptError("action_receipt_missing", 404)
        with os.fdopen(open_receipt(path), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit
                    or (info.st_dev, info.st_ino) != (identity["device"], identity["inode"])):
                raise ValueError("invalid action receipt file")
            raw = stream.read(limit + 1)
        backup_commit._expect(DATA_DIR, data_identity)
        backup_commit._expect(directory, parent)
        # Writers replace receipts atomically. An opened previous checkpoint remains valid.
        if len(raw) > limit:
            raise ValueError("action receipt exceeds limit")
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict) or row.get("request_id") != request_id:
        raise ValueError("invalid action receipt identity")
    return row


def _task(row):
    ids, rows = row.get("task_ids"), row.get("results")
    if (row.get("action") not in BULK_ACTIONS or not isinstance(ids, list) or not ids
            or any(not _target(value) for value in ids) or len(set(ids)) != len(ids)
            or not isinstance(rows, list) or len(rows) != len(ids)
            or any(not isinstance(item, dict) or item.get("task_id") != target
                   or item.get("status") not in _STATUSES for target, item in zip(ids, rows))):
        raise ValueError("invalid task checkpoint")
    payload = row.get("payload")
    if "payload" in row and (
        not isinstance(payload, dict) or type(row.get("http_status")) is not int
        or not 200 <= row["http_status"] <= 599 or payload.get("request_id") != row["request_id"]
        or payload.get("action") != row["action"] or payload.get("results") != rows
        or ("saved" in payload and payload["saved"] is not None and type(payload["saved"]) is not bool)
        or ("reload_required" in payload and type(payload["reload_required"]) is not bool)
    ):
        raise ValueError("invalid final task checkpoint")
    complete = payload is not None and all(item["status"] != "unknown" for item in rows)
    return {"action": row["action"], "state": "recorded" if complete else "unknown",
            "saved": payload.get("saved") if payload is not None else None,
            "reload_required": payload.get("reload_required", False) if payload is not None else False,
            "results": [{"target_id": item["task_id"], "status": item["status"]} for item in rows]}


def _collection(kind, row):
    if kind == "collection_save":
        desired = row.get("desired")
        if (not isinstance(desired, dict) or not _target(desired.get("id"))
                or row.get("state") not in ("prepared", "failed", "completed")
                or not isinstance(row.get("input"), dict) or "before" not in row
                or row["before"] is not None and not isinstance(row["before"], dict)):
            raise ValueError("invalid collection save checkpoint")
        target = desired["id"]
        complete = row["state"] in ("failed", "completed")
        saved = True if row["state"] == "completed" else False if row["state"] == "failed" else None
    else:
        collection, members = row.get("collection"), row.get("members")
        if (not isinstance(collection, dict) or not _target(collection.get("id"))
                or not isinstance(members, list) or any(not _target(value) for value in members)
                or len(set(members)) != len(members)
                or any(key in row and type(row[key]) is not bool for key in ("completed", "members_cleared"))
                or row.get("completed") is True and row.get("members_cleared") is not True):
            raise ValueError("invalid collection delete checkpoint")
        target = collection["id"]
        complete = row.get("completed") is True
        saved = True if complete else None
    return {"state": "recorded" if complete else "unknown", "saved": saved,
            "results": [{"target_id": target, "status": "succeeded" if saved is True else
                         "failed" if saved is False else "unknown"}]}


def _global_env(row):
    if (row.get("action") not in ("new", "edit", "delete", "replace", "import")
            or row.get("state") not in ("prepared", "failed", "completed")
            or row.get("scope") != ("all" if row["action"] in ("replace", "import") else "keys")
            or not isinstance(row.get("keys"), list)
            or any(not isinstance(key, str) for key in row["keys"])
            or any(not isinstance(row.get(key), str) or not re.fullmatch(r"[a-f0-9]{64}", row[key])
                   for key in ("before", "after", "input_version"))
            or any(type(row.get(key)) is not int or row[key] < 0
                   for key in ("changed_count", "skipped_count"))):
        raise ValueError("invalid environment checkpoint")
    complete = row["state"] == "completed"
    return {"action": row["action"], "state": "recorded" if complete else "unknown",
            "saved": True if complete else None, "results": [],
            "changed_count": row["changed_count"] if complete else None,
            "skipped_count": row["skipped_count"] if complete else None}


def _config(kind, row):
    def revision(value):
        return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)

    if (row.get("kind") != kind.removeprefix("config_")
            or row.get("state") not in ("prepared", "completed", "failed", "unknown")
            or not {"saved", "apply_status"}.issubset(row)
            or row["saved"] is not None and type(row["saved"]) is not bool
            or row["apply_status"] not in ("pending", "succeeded", "failed", "unknown", None)
            or type(row.get("reauth_required")) is not bool
            or any(not revision(row.get(key)) for key in ("fingerprint", "input_revision"))
            or row.get("saved_revision") != "" and not revision(row.get("saved_revision"))
            or row["saved"] is True and not revision(row.get("saved_revision"))
            or row["state"] == "completed" and row["saved"] is not True
            or row["apply_status"] in ("succeeded", "failed") and row["state"] != "completed"
            or kind == "config_save" and not revision(row.get("target_revision"))
            or kind == "config_apply" and (row["saved"] is not True or row["reauth_required"]
                                           or row["saved_revision"] != row["input_revision"])):
        raise ValueError("invalid config checkpoint")
    saved = True if row["state"] == "completed" or kind == "config_apply" else None
    applied = row["apply_status"] if row["state"] == "completed" and row["apply_status"] in ("succeeded", "failed") else "unknown"
    return {"state": "recorded" if applied != "unknown" else "unknown", "saved": saved,
            "apply_status": applied, "reauth_required": row["reauth_required"], "results": []}


def _proxy(row, intent_key):
    from .proxy_actions import validate_proxy_receipt
    if row.get("intent_kind") != "hmac-sha256-v1":
        raise ValueError("native proxy checkpoint required")
    validate_proxy_receipt(row["request_id"], row, intent_key=intent_key)
    action, _, target = row["scope"].partition(":")
    complete = row["state"] == "completed"
    return {"action": action, "state": "recorded" if complete else "unknown",
            "saved": True if complete else None,
            "results": [{"target_id": target, "status": "succeeded" if complete else "unknown"}]}


def _notify_config(row, intent_key):
    from .notify_native import validate_notify_receipt
    validate_notify_receipt(row["request_id"], row, intent_key)
    action, _, target = row["scope"].partition(":")
    complete = row["state"] == "completed"
    return {"action": action, "state": "recorded" if complete else "unknown",
            "saved": True if complete else None,
            "results": [] if action == "default" else
                [{"target_id": target, "status": "succeeded" if complete else "unknown"}]}


def _notify_delivery(row, intent_key):
    from .notify_deliveries import validate_delivery_receipt
    validate_delivery_receipt(row["request_id"], row, intent_key)
    complete = row["state"] == "completed"
    status, code = row["status"], row["code"]
    for field in ("created_at", "updated_at"):
        value = row.get(field)
        if (not isinstance(value, str) or len(value) != 19
                or datetime.strptime(value, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S") != value):
            raise ValueError("invalid delivery checkpoint timestamp")
    if (row["kind"] == "test" and (row["attempt"] != 1 or row["delivery_id"] !=
            uuid.uuid5(uuid.NAMESPACE_URL, "fls-native-notify-test:" + row["request_id"]).hex)
            or row["kind"] == "retry" and row["attempt"] < 2
            or not complete and (status != "running" or code != "")
            or complete and (status == "running"
                or status == "succeeded" and code != "accepted"
                or status == "failed" and code not in ("invalid_config", "start_failed")
                or status == "unknown" and code not in ("upstream_rejected", "invalid_response", "network_error",
                    "timeout", "response_limit", "redirect", "interrupted"))):
        raise ValueError("contradictory delivery checkpoint")
    return {"action": row["kind"], "state": "recorded" if complete else "unknown",
            "delivery_id": row["delivery_id"], "attempt": row["attempt"],
            "status": status if complete else "unknown", "code": code if complete else "interrupted"}


def _proxy_check(row, intent_key):
    from .proxy_checks import ERRORS, validate_check_receipt, valid_id
    validate_check_receipt(row["request_id"], row, intent_key)
    items = row.get("items")
    retry = row.get("retry_of")
    if (not isinstance(row.get("intent"), str) or not re.fullmatch(r"[a-f0-9]{64}", row["intent"])
            or row.get("error_code") not in ("", "start_failed", "interrupted")
            or not isinstance(retry, str) or retry == row["request_id"]
            or retry and not valid_id(retry.removeprefix("legacy-"))
            or not isinstance(items, list) or not 1 <= len(items) <= 5):
        raise ValueError("invalid proxy check checkpoint")
    public = []
    for index, item in enumerate(items, 1):
        if (not isinstance(item, dict) or item.get("mode") not in ("http", "github_ping", "github_raw", "github_git")
                or item.get("status") not in ("pending", "running", "succeeded", "failed", "unknown")
                or item.get("error_code") not in ERRORS
                or any(key not in item for key in ("reachable", "http_success", "status_code", "elapsed_ms"))
                or any(item[key] is not None and type(item[key]) is not bool for key in ("reachable", "http_success"))
                or item["status_code"] is not None and (type(item["status_code"]) is not int or not 100 <= item["status_code"] <= 599)
                or item["elapsed_ms"] is not None and (type(item["elapsed_ms"]) is not int or not 0 <= item["elapsed_ms"] <= 86400000)
                or item["status_code"] is not None and (
                    item["mode"] == "github_git" or item["reachable"] is not True
                    or item["http_success"] is not (200 <= item["status_code"] < 300))
                or item["status_code"] is None and item["http_success"] is not None
                or item["status"] in ("pending", "running") and (
                    item["error_code"] != "" or any(item[key] is not None
                        for key in ("reachable", "http_success", "status_code", "elapsed_ms")))
                or item["status"] == "succeeded" and (item["reachable"] is not True or item["error_code"] != "")
                or item["status"] == "failed" and (type(item["reachable"]) is not bool or not item["error_code"])
                or item["status"] in ("succeeded", "failed") and type(item["elapsed_ms"]) is not int):
            raise ValueError("invalid proxy check observation")
        public.append({"index": index, **{key: item[key] for key in
            ("mode", "reachable", "http_success", "status_code", "elapsed_ms", "error_code")},
            "status": item["status"] if item["status"] in ("succeeded", "failed") else "unknown"})
    succeeded = sum(item["status"] == "succeeded" for item in public)
    completed = sum(item["status"] in ("succeeded", "failed") for item in public)
    terminal = row["status"] in ("succeeded", "partial", "failed")
    start_failed = row["error_code"] == "start_failed"
    if (start_failed and (row["status"] != "failed" or any(item["status"] != "pending" for item in items))
            or terminal and not start_failed and (
                completed != len(items) or row["error_code"] != ""
                or row["status"] != ("succeeded" if succeeded == len(items) else "partial" if succeeded else "failed"))):
        raise ValueError("contradictory proxy check checkpoint")
    return {"state": "recorded" if terminal else "unknown", "check_kind": row["kind"],
            "source": row["source"], "status": row["status"] if terminal else "unknown",
            "error_code": row["error_code"], "retry_of": retry,
            "completed": completed, "total": len(items), "items": public}


def get_receipt(kind, request_id, *, intent_key=None):
    if kind not in _DIRECTORIES or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ActionReceiptError("invalid_action_request", 400)
    try:
        row = _read(kind, request_id)
        if kind == "task_save":
            from .task_saves import public_receipt, validate_receipt
            return {"request_id": request_id, "kind": kind,
                    **public_receipt(validate_receipt(request_id, row, intent_key))}
        if kind == "script_file":
            from .script_file_actions import public_receipt, validate_receipt
            return {"request_id": request_id, "kind": kind,
                    **public_receipt(validate_receipt(request_id, row, intent_key))}
        if kind == "script_rename":
            from .script_rename_actions import public_receipt, validate_receipt
            return {"request_id": request_id, "kind": kind,
                    **public_receipt(validate_receipt(request_id, row, intent_key))}
        body = (_task(row) if kind == "task" else _global_env(row) if kind == "global_env"
                else _config(kind, row) if kind in ("config_save", "config_apply")
                else _proxy(row, intent_key) if kind == "proxy_config"
                else _proxy_check(row, intent_key) if kind == "proxy_check"
                else _notify_config(row, intent_key) if kind == "notify_config"
                else _notify_delivery(row, intent_key) if kind == "notify_delivery"
                else _collection(kind, row))
        return {"request_id": request_id, "kind": kind, **body}
    except ActionReceiptError:
        raise
    except PanelStorageBusy:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        raise ActionReceiptError("action_receipt_unavailable", 503) from None
