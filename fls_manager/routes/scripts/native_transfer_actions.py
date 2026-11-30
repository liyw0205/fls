import hashlib
import json
from functools import wraps

from flask import current_app, g, jsonify, make_response, request
from werkzeug.exceptions import RequestEntityTooLarge

from . import bp
from ...directory_jobs import directory_job_operation
from ...action_receipts import _unique
from ...script_transfer_actions import TransferActionError, finish, original_result, prepare, public_receipt, valid_id


def transfer_context():
    return getattr(g, "script_transfer_context", None)


def _json_body():
    request.max_content_length = 64 * 1024
    if request.content_length is not None and request.content_length > 64 * 1024:
        raise TransferActionError("invalid_transfer_body", 413)
    raw = request.get_data(cache=True)
    if len(raw) > 64 * 1024:
        raise TransferActionError("invalid_transfer_body", 413)
    try:
        value = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, UnicodeError):
        raise TransferActionError("invalid_transfer_body", 400) from None
    if not isinstance(value, dict):
        raise TransferActionError("invalid_transfer_body", 400)
    return value


def _multipart_body():
    from .native_import import SCRIPT_IMPORT_MAX_BYTES, SCRIPT_IMPORT_MAX_REQUEST_BYTES
    request.max_content_length = SCRIPT_IMPORT_MAX_REQUEST_BYTES
    if "record_result" not in request.form:
        return None
    if (set(request.form) != {"request_id", "path", "record_result"}
            or any(len(request.form.getlist(field)) != 1 for field in request.form)
            or request.form["record_result"] != "true"
            or set(request.files) != {"file"} or len(request.files.getlist("file")) != 1):
        raise TransferActionError("invalid_transfer_body", 400)
    upload = request.files["file"]
    total, digest = 0, hashlib.sha256()
    try:
        upload.stream.seek(0)
        for chunk in iter(lambda: upload.stream.read(128 * 1024), b""):
            total += len(chunk)
            if total > SCRIPT_IMPORT_MAX_BYTES:
                raise TransferActionError("transfer_upload_too_large", 413)
            digest.update(chunk)
        upload.stream.seek(0)
    except (OSError, ValueError):
        raise TransferActionError("transfer_upload_unreadable") from None
    return {"request_id": request.form["request_id"], "record_result": True,
            "path": request.form["path"], "filename": upload.filename, "bytes": total, "sha256": digest.hexdigest()}


def recorded_transfer(transport, action, *, multipart=False):
    def decorate(function):
        @wraps(function)
        def guarded(*args, **kwargs):
            context = None
            try:
                if multipart:
                    body = _multipart_body()
                    if body is None:
                        return function(*args, **kwargs)
                elif request.is_json:
                    body = _json_body()
                else:
                    return function(*args, **kwargs)
                if "record_result" not in body:
                    return function(*args, **kwargs)
                allowed = {"request_id", "record_result"}
                if action == "start":
                    allowed |= {"path", "filename", "bytes", "sha256"} if multipart else {"url", "path", "proxy_id"}
                if (body.get("record_result") is not True or set(body) - allowed or request.args
                        or not valid_id(request.headers.get("X-FLS-Installation"))):
                    raise TransferActionError("invalid_transfer_body", 400)
                data = {"body": body, "job_id": kwargs.get("job_id")}
                context, created = prepare(body.get("request_id"), transport, action, data, current_app.secret_key)
                if not created:
                    return _response({"ok": True, "receipt": public_receipt(context.row)}, 200)
                g.script_transfer_context = context
                response = make_response(function(*args, **kwargs))
                payload = response.get_json(silent=True)
                if context.row["state"] == "prepared" and response.status_code >= 400:
                    code = payload.get("code") if isinstance(payload, dict) else None
                    rejection = {"target_exists": "target_exists", "not_found": "not_found",
                                 "not_cancellable": "not_cancellable", "too_many_active_jobs": "busy",
                                 "worker_start_failed": "worker_start_failed"}.get(code)
                    if code == "worker_start_failed" or response.status_code < 500:
                        finish(context, "rejected", rejection or "invalid_request")
                if isinstance(payload, dict):
                    response = _response({**payload, "receipt": public_receipt(context.row)}, response.status_code)
                return response
            except TransferActionError as exc:
                body = {"ok": False, "code": exc.code}
                if context is not None:
                    body["receipt"] = public_receipt(context.row)
                return _response(body, exc.status)
            except RequestEntityTooLarge:
                return _response({"ok": False, "code": "too_large" if multipart else "request_too_large"}, 413)
        return guarded
    return decorate


def _response(body, status):
    response = jsonify(body)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@bp.get("/api/scripts/transfer-action-capabilities")
@directory_job_operation
def api_script_transfer_capabilities():
    if request.args:
        return _response({"ok": False, "code": "invalid_transfer_query"}, 400)
    return _response({"ok": True, "capabilities": {"version": 1, "original_results": True,
        "transports": ["file", "repo", "import"], "actions": ["start", "cancel"],
        "max_records": 4096, "max_record_bytes": 16384, "automatic_expiry": False}}, 200)


@bp.get("/api/scripts/transfer-action-requests/<request_id>")
@directory_job_operation
def api_script_transfer_result(request_id):
    try:
        if request.args:
            raise TransferActionError("invalid_transfer_query", 400)
        body, status = {"ok": True, "receipt": original_result(request_id, current_app.secret_key)}, 200
    except TransferActionError as exc:
        body, status = {"ok": False, "code": exc.code}, exc.status
    response = jsonify(body)
    response.headers["Cache-Control"] = "no-store"
    return response, status
