import json

from flask import current_app, g, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from .bp import bp
from ...action_receipts import _unique
from ...data_access import PanelStorageBusy
from ...directory_jobs import directory_job_operation
from ...online_scripts.constants import online_refresh_task_link_request_id
from ...online_task_actions import (
    ACTIONS, TaskActionError, finish, original_result, prepare, public_receipt, valid_id,
)


def response(payload, status=200):
    result = jsonify(payload)
    result.status_code = status
    result.headers["Cache-Control"] = "no-store"
    return result


def read_action_body():
    if not request.is_json:
        return request.form, None
    try:
        raw = request.get_data(cache=True)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(data, dict):
            raise ValueError()
        if "record_result" in data and len(raw) > 16 * 1024:
            return None, response({"ok": False, "code": "task_action_request_too_large"}, 413)
        return data, None
    except RequestEntityTooLarge:
        return None, response({"ok": False, "code": "task_action_request_too_large"}, 413)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, response({"ok": False, "code": "invalid_task_action_body"}, 400)


def recorded_action(action, body, callback, *, original_id=None, script_id=None, refresh_id=None):
    context = None
    try:
        allowed = {"request_id", "record_result"}
        operation_id = original_id or body.get("request_id")
        if action == "import_tasks":
            allowed |= {"task_indexes", "enable_task"}
            indexes = body.get("task_indexes")
            if (not isinstance(indexes, list) or not indexes
                    or any(not isinstance(value, str) or not value.isascii() or not value.isdecimal()
                           or len(value) > 6 or int(value) < 1 for value in indexes)
                    or len(set(indexes)) != len(indexes) or type(body.get("enable_task")) is not bool):
                raise TaskActionError("invalid_task_action_body", 400)
        elif action in ("task_link", "refresh_task_link"):
            allowed |= {"proxy_id"}
            if not isinstance(body.get("proxy_id"), str) or len(body["proxy_id"]) > 200:
                raise TaskActionError("invalid_task_action_body", 400)
            if action == "refresh_task_link":
                allowed |= {"task_link_request_id"}
                operation_id = body.get("task_link_request_id")
                if operation_id != online_refresh_task_link_request_id(refresh_id, script_id):
                    raise TaskActionError("task_action_request_conflict", 409)
        elif action in ("import_archive", "task_link_archive"):
            allowed |= {"acknowledge"}
            if body.get("acknowledge") != "archive":
                raise TaskActionError("invalid_task_action_body", 400)
        if (not request.is_json or not isinstance(body, dict) or body.get("record_result") is not True
                or set(body) != allowed or request.args
                or not valid_id(request.headers.get("X-FLS-Installation"))):
            raise TaskActionError("invalid_task_action_body", 400)
        context, created = prepare(body.get("request_id"), action, operation_id, refresh_id,
            {"body": body, "script_id": script_id}, current_app.secret_key)
        if not created:
            return response({"ok": True, "receipt": public_receipt(context.row)})
        g.online_task_action = context
        g.online_task_action_attempted = False
        g.online_task_action_outcome = None
        payload, status_code = callback(operation_id)
        outcome = g.online_task_action_outcome
        if outcome is None:
            outcome = ("unknown", "unknown", "unknown",
                       "legacy_request_exists" if payload.get("replayed") else "operation_unavailable")
            if status_code in (400, 404, 409, 413) and not g.online_task_action_attempted and not payload.get("replayed"):
                outcome = ("rejected", "not_attempted", "not_attempted",
                           {404: "not_found", 409: "conflict"}.get(status_code, "invalid_request"))
        finish(context, *outcome)
        return response({**payload, "receipt": public_receipt(context.row)}, status_code)
    except (TaskActionError, PanelStorageBusy, OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError) as exc:
        payload = {"ok": False, "code": getattr(exc, "code", "task_action_receipt_unavailable")}
        if context is not None:
            payload["receipt"] = public_receipt(context.row)
        return response(payload, getattr(exc, "status", 503))


@bp.get("/api/online-scripts/task-action-capabilities")
@directory_job_operation
def api_online_task_action_capabilities():
    if request.args:
        return response({"ok": False, "code": "invalid_task_action_query"}, 400)
    return response({"ok": True, "capabilities": {"version": 1, "original_results": True,
        "actions": list(ACTIONS), "max_records": 4096, "max_record_bytes": 16384,
        "automatic_expiry": False}})


@bp.get("/api/online-scripts/task-action-requests/<request_id>")
@directory_job_operation
def api_online_task_action_result(request_id):
    try:
        if request.args:
            raise TaskActionError("invalid_task_action_query", 400)
        return response({"ok": True, "receipt": original_result(request_id, current_app.secret_key)})
    except TaskActionError as exc:
        return response({"ok": False, "code": exc.code}, exc.status)
