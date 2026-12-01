import json

from flask import current_app, g, jsonify, make_response, request
from werkzeug.exceptions import RequestEntityTooLarge

from .bp import bp
from ...action_receipts import _unique
from ...data_access import PanelStorageBusy
from ...directory_jobs import directory_job_operation
from ...online_source_actions import (
    ACTIONS, SourceActionError, finish, original_result, prepare, public_receipt, valid_id,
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
        request.max_content_length = 16 * 1024
        data = json.loads(request.get_data(cache=True).decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(data, dict):
            raise ValueError()
        return data, None
    except RequestEntityTooLarge:
        return None, response({"ok": False, "code": "source_request_too_large"}, 413)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, response({"ok": False, "code": "invalid_source_action_body"}, 400)


def mark_attempted():
    if getattr(g, "online_source_action", None) is not None:
        g.online_source_action_attempted = True


def reject_recorded_request(body):
    if getattr(g, "online_source_action", None) is not None:
        return None
    request_id = body.get("retry_request_id") or body.get("request_id")
    if not valid_id(request_id):
        return None
    try:
        original_result(request_id, current_app.secret_key)
    except SourceActionError as exc:
        if exc.status == 404:
            return None
        return response({"ok": False, "code": exc.code, "request_id": request_id,
            "original_result_required": True,
            "error": "该请求的原结果暂时无法读取，结果仍未知；请保留原请求 ID，不会重新执行"}, exc.status)
    return response({"ok": False, "code": "source_request_recorded",
        "request_id": request_id, "original_result_required": True,
        "error": "该请求已有独立原结果，请查询原请求，不会重复执行"}, 409)


def recorded_action(action, body, original_id, callback):
    context = None
    try:
        allowed = {"request_id", "record_result"}
        if action == "source_save":
            allowed |= {"json_text", "cache_revision"}
        elif action in ("refresh", "refresh_retry"):
            allowed |= {"proxy_id"}
        if (not isinstance(body, dict) or body.get("record_result") is not True
                or set(body) != allowed or request.args
                or not valid_id(request.headers.get("X-FLS-Installation"))
                or action in ("refresh", "refresh_retry") and not isinstance(body.get("proxy_id"), str)):
            raise SourceActionError("invalid_source_action_body", 400)
        context, created = prepare(body.get("request_id"), action, original_id, body, current_app.secret_key)
        if not created:
            return response({"ok": True, "receipt": public_receipt(context.row)})
        g.online_source_action = context
        g.online_source_action_attempted = False
        result = make_response(callback())
        payload = result.get_json(silent=True)
        status, code = "unknown", "operation_unavailable"
        if isinstance(payload, dict) and payload.get("ok") is True:
            if action == "source_save":
                status, code = "saved", "source_saved"
            elif action in ("refresh", "refresh_retry"):
                if result.status_code == 202 and payload.get("request_id") == body["request_id"]:
                    status, code = "accepted", "refresh_accepted" if action == "refresh" else "retry_accepted"
                elif payload.get("replayed"):
                    code = "legacy_request_exists"
            elif action == "refresh_confirm" and payload.get("confirmation") in ("published", "not_published"):
                status, code = "confirmed", payload["confirmation"]
            elif action == "refresh_recover":
                status, code = "repaired", "receipt_recovered"
        elif result.status_code in (400, 404, 409, 413) and not g.online_source_action_attempted:
            status = "rejected"
            code = {404: "not_found", 409: "conflict"}.get(result.status_code, "invalid_request")
        finish(context, status, code)
        if isinstance(payload, dict):
            return response({**payload, "receipt": public_receipt(context.row)}, result.status_code)
        return response({"ok": False, "receipt": public_receipt(context.row)}, 503)
    except (SourceActionError, PanelStorageBusy, OSError, RuntimeError, ValueError, TypeError) as exc:
        payload = {"ok": False, "code": getattr(exc, "code", "source_receipt_unavailable")}
        if context is not None:
            payload["receipt"] = public_receipt(context.row)
        return response(payload, getattr(exc, "status", 503))


@bp.get("/api/online-scripts/source-action-capabilities")
@directory_job_operation
def api_online_source_action_capabilities():
    if request.args:
        return response({"ok": False, "code": "invalid_source_action_query"}, 400)
    return response({"ok": True, "capabilities": {"version": 1, "original_results": True,
        "actions": list(ACTIONS), "max_records": 4096, "max_record_bytes": 16384,
        "automatic_expiry": False}})


@bp.get("/api/online-scripts/source-action-requests/<request_id>")
@directory_job_operation
def api_online_source_action_result(request_id):
    try:
        if request.args:
            raise SourceActionError("invalid_source_action_query", 400)
        return response({"ok": True, "receipt": original_result(request_id, current_app.secret_key)})
    except SourceActionError as exc:
        return response({"ok": False, "code": exc.code, "msg": "无法读取原在线脚本源操作结果"}, exc.status)
