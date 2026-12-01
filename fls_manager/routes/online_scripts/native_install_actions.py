"""Record installation actions before entering the existing operation claims."""

import json
from functools import wraps

from flask import current_app, g, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from .bp import bp
from ...action_receipts import _unique
from ...directory_jobs import directory_job_operation
from ...online_install_actions import (
    ACTIONS, InstallActionError, finish, original_result, prepare, public_receipt, valid_id,
)


def response(payload, status=200):
    result = jsonify(payload)
    result.status_code = status
    result.headers["Cache-Control"] = "no-store"
    return result


def _validate_body(action, body):
    allowed = {"request_id", "record_result"}
    if action in ("install", "install_retry"):
        allowed |= {"proxy_id", "force"}
        if (not isinstance(body.get("proxy_id"), str) or len(body["proxy_id"]) > 200
                or type(body.get("force")) is not bool):
            raise InstallActionError("invalid_install_action_body", 400)
    if action == "install":
        allowed |= {"import_task", "enable_task", "task_indexes"}
        indexes = body.get("task_indexes")
        if (type(body.get("import_task")) is not bool or type(body.get("enable_task")) is not bool
                or not isinstance(indexes, list) or len(indexes) > 4096
                or any(not isinstance(value, str) or not value.isascii() or not value.isdecimal()
                       or not value.strip("0") for value in indexes)
                or len(set(indexes)) != len(indexes)
                or body["import_task"] and not indexes
                or not body["import_task"] and (indexes or body["enable_task"])):
            raise InstallActionError("invalid_install_action_body", 400)
    if (set(body) != allowed or body.get("record_result") is not True or request.args
            or not valid_id(request.headers.get("X-FLS-Installation"))):
        raise InstallActionError("invalid_install_action_body", 400)


def recorded_install_action(action):
    def decorate(function):
        @wraps(function)
        def recorded(*args, **kwargs):
            context = None
            try:
                if not request.is_json:
                    if "record_result" in request.form:
                        raise InstallActionError("invalid_install_action_body", 400)
                    return function(*args, **kwargs)
                raw = request.get_data(cache=True)
                try:
                    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
                except (ValueError, UnicodeDecodeError, RecursionError):
                    raise InstallActionError("invalid_install_action_body", 400) from None
                if not isinstance(body, dict):
                    raise InstallActionError("invalid_install_action_body", 400)
                if "record_result" not in body:
                    return function(*args, **kwargs)
                if len(raw) > 16 * 1024:
                    raise InstallActionError("install_action_request_too_large", 413)
                _validate_body(action, body)
                install_id = body.get("request_id") if action == "install" else kwargs.get("install_id")
                context, created = prepare(body.get("request_id"), action, install_id,
                    {"body": body, "script_id": kwargs.get("script_id")}, current_app.secret_key)
                if not created:
                    return response({"ok": True, "receipt": public_receipt(context.row)})
                g.online_install_action = context
                g.online_install_action_attempted = False
                g.online_install_action_outcome = None
                try:
                    result = current_app.make_response(function(*args, **kwargs))
                    payload, status = result.get_json(), result.status_code
                    if not isinstance(payload, dict):
                        raise ValueError("installation API did not return an object")
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
                    payload, status = {"ok": False, "code": "install_operation_unavailable"}, 503
                outcome = g.online_install_action_outcome
                if outcome is None:
                    outcome = ("unknown", "unknown", "unknown", "unknown",
                        "legacy_request_exists" if payload.get("replayed") else "operation_unavailable", None)
                    if status in (400, 404, 409, 413) and not g.online_install_action_attempted and not payload.get("replayed"):
                        code = ("overwrite_confirmation_required" if payload.get("confirm_required") else
                                {404: "not_found", 409: "conflict"}.get(status, "invalid_request"))
                        outcome = ("rejected", "not_attempted", "not_attempted", "not_attempted", code, None)
                finish(context, *outcome[:5], child_install_id=outcome[5])
                return response({**payload, "receipt": public_receipt(context.row)}, status)
            except RequestEntityTooLarge:
                return response({"ok": False, "code": "install_action_request_too_large"}, 413)
            except (InstallActionError, OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError) as exc:
                payload = {"ok": False, "code": getattr(exc, "code", "install_action_receipt_unavailable")}
                if context is not None:
                    payload["receipt"] = public_receipt(context.row)
                return response(payload, getattr(exc, "status", 503))
        return recorded
    return decorate


@bp.get("/api/online-scripts/install-action-capabilities")
@directory_job_operation
def api_online_install_action_capabilities():
    if request.args:
        return response({"ok": False, "code": "invalid_install_action_query"}, 400)
    return response({"ok": True, "capabilities": {"version": 1, "original_results": True,
        "actions": list(ACTIONS), "max_records": 4096, "max_record_bytes": 16384,
        "automatic_expiry": False}})


@bp.get("/api/online-scripts/install-action-requests/<request_id>")
@directory_job_operation
def api_online_install_action_result(request_id):
    try:
        if request.args:
            raise InstallActionError("invalid_install_action_query", 400)
        return response({"ok": True, "receipt": original_result(request_id, current_app.secret_key)})
    except InstallActionError as exc:
        return response({"ok": False, "code": exc.code}, exc.status)
