import json

from flask import current_app, jsonify, request

from .bp import bp
from ._common import log_file_group_name
from ... import log_cleanup, log_cleanup_actions
from ...directory_jobs import directory_job_operation


MAX_BODY_BYTES = 384 * 1024


def _response(payload, status=200):
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response, status


def _body():
    if not request.is_json:
        raise log_cleanup.CleanupError("请求必须使用 JSON", "json_required", 415)
    if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
        raise log_cleanup.CleanupError("请求超过大小限制", "request_too_large", 413)
    raw = request.stream.read(MAX_BODY_BYTES + 1)
    if len(raw) > MAX_BODY_BYTES:
        raise log_cleanup.CleanupError("请求超过大小限制", "request_too_large", 413)
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=log_cleanup._unique)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise log_cleanup.CleanupError("JSON 格式无效或字段重复", "invalid_json", 400) from exc
    if not isinstance(body, dict):
        raise log_cleanup.CleanupError("请求必须是 JSON 对象", "invalid_json", 400)
    return body


def _failure(error):
    return _response({"ok": False, "code": error.code, "msg": str(error)}, error.status)


def _recorded_cleanup(action, body, cleanup_id=None):
    context = None
    try:
        allowed = {"request_id", "record_result"}
        if action == "delete":
            allowed |= {"preview_id", "digest"}
        if (set(body) != allowed or body["record_result"] is not True or request.args
                or not log_cleanup_actions.valid_id(request.headers.get("X-FLS-Installation"))
                or not log_cleanup_actions.valid_id(body.get("request_id"))
                or action == "delete" and (not log_cleanup.valid_id(body["preview_id"])
                                          or not log_cleanup.valid_version(body["digest"]))
                or action == "reconcile" and (not log_cleanup.valid_id(cleanup_id) or cleanup_id == body["request_id"])):
            raise log_cleanup_actions.CleanupActionError("invalid_cleanup_body", 400)
        context, created = log_cleanup_actions.prepare(body["request_id"], action,
            {"body": body, "cleanup_id": cleanup_id}, current_app.secret_key)
        if created:
            log_cleanup_actions.bind(context, body["request_id"] if action == "delete" else cleanup_id)
            if action == "delete":
                log_cleanup.execute_cleanup(body["request_id"], body["preview_id"], body["digest"], action_context=context)
            else:
                log_cleanup.reconcile_cleanup(cleanup_id, action_context=context)
        return _response({"ok": True, "receipt": log_cleanup_actions.public_receipt(context.row)})
    except (log_cleanup.CleanupError, log_cleanup_actions.CleanupActionError) as exc:
        if context is not None and context.row["items"] is None:
            rejected = {"invalid_cleanup": "invalid_request", "preview_expired": "preview_expired",
                        "preview_mismatch": "preview_mismatch", "request_mismatch": "invalid_request",
                        "cleanup_request_missing": "not_found", "cleanup_busy": "busy"}.get(exc.code)
            if rejected is not None:
                try:
                    log_cleanup_actions.reject(context, rejected)
                except log_cleanup_actions.CleanupActionError as failure:
                    exc = failure
        return _response({"ok": False, "code": exc.code,
                          **({"receipt": log_cleanup_actions.public_receipt(context.row)} if context is not None else {})}, exc.status)


@bp.route("/api/logs/cleanup/capabilities")
def api_log_cleanup_capabilities():
    return _response({"ok": True, "capabilities": {
        "supported": True, "max_files": log_cleanup.MAX_FILES,
        "max_groups": log_cleanup.MAX_GROUPS, "preview_ttl_seconds": log_cleanup.PREVIEW_TTL,
    }})


@bp.get("/api/logs/cleanup/action-capabilities")
@directory_job_operation
def api_log_cleanup_action_capabilities():
    if request.args:
        return _response({"ok": False, "code": "invalid_cleanup_query"}, 400)
    return _response({"ok": True, "capabilities": {
        "version": 1, "original_results": True, "actions": list(log_cleanup_actions.ACTIONS),
        "max_records": log_cleanup_actions.MAX_RECORDS, "max_record_bytes": log_cleanup_actions.MAX_RECORD_BYTES,
        "max_items": log_cleanup_actions.MAX_ITEMS, "automatic_expiry": False}})


@bp.route("/api/logs/cleanup/preview", methods=["POST"])
@directory_job_operation
def api_log_cleanup_preview():
    try:
        preview = log_cleanup.preview_cleanup(_body(), lambda path: log_file_group_name(path, strict=True))
        return _response({"ok": True, "preview": preview})
    except log_cleanup.CleanupError as exc:
        return _failure(exc)


@bp.route("/api/logs/cleanup", methods=["POST"])
@directory_job_operation
def api_log_cleanup():
    try:
        body = _body()
        if "record_result" in body:
            return _recorded_cleanup("delete", body)
        if set(body) != {"request_id", "preview_id", "digest"}:
            raise log_cleanup.CleanupError("清理请求字段无效", "invalid_cleanup", 400)
        result = log_cleanup.execute_cleanup(body["request_id"], body["preview_id"], body["digest"])
        return _response({"ok": True, "request": result})
    except log_cleanup.CleanupError as exc:
        return _failure(exc)


@bp.route("/api/logs/cleanup/requests/<request_id>")
def api_log_cleanup_request(request_id):
    try:
        return _response({"ok": True, "request": log_cleanup.get_cleanup_request(request_id)})
    except log_cleanup.CleanupError as exc:
        return _failure(exc)


@bp.get("/api/logs/cleanup/action-requests/<request_id>")
@directory_job_operation
def api_log_cleanup_original_result(request_id):
    try:
        if request.args:
            raise log_cleanup_actions.CleanupActionError("invalid_cleanup_query", 400)
        return _response({"ok": True, "receipt": log_cleanup_actions.original_result(request_id, current_app.secret_key)})
    except log_cleanup_actions.CleanupActionError as exc:
        return _response({"ok": False, "code": exc.code}, exc.status)


@bp.route("/api/logs/cleanup/requests/<request_id>/reconcile", methods=["POST"])
@directory_job_operation
def api_log_cleanup_reconcile(request_id):
    try:
        body = _body()
        if "record_result" in body:
            return _recorded_cleanup("reconcile", body, request_id)
        if body:
            raise log_cleanup.CleanupError("核对请求字段无效", "invalid_cleanup", 400)
        return _response({"ok": True, "request": log_cleanup.reconcile_cleanup(request_id)})
    except log_cleanup.CleanupError as exc:
        return _failure(exc)
