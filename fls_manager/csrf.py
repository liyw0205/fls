import secrets

from flask import abort, jsonify, request, session

from .config import fls_get_admin_token
from .native_sessions import NATIVE_SESSION_COOKIE, native_session_from_request
from .backup_recovery_requests import allow_pending_recovery


CSRF_SESSION_KEY = "csrf_token"


def csrf_token():
    token = session.get(CSRF_SESSION_KEY)

    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token

    return token


def _wants_json_response():
    if request.path.startswith("/api/"):
        return True

    accept = (request.headers.get("Accept") or "").lower()
    if "application/json" in accept:
        return True

    requested_with = (request.headers.get("X-Requested-With") or "").lower()
    if requested_with == "xmlhttprequest":
        return True

    content_type = (request.headers.get("Content-Type") or "").lower()
    if "application/json" in content_type:
        return True

    return False


@allow_pending_recovery
def csrf_before_request():
    if request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
        return None

    if request.endpoint == "auth.api_native_session":
        return None

    header_token = request.headers.get("X-Token", "")
    if header_token and header_token == fls_get_admin_token():
        return None

    native = None
    if request.path.startswith("/api/") and request.cookies.get(NATIVE_SESSION_COOKIE):
        native = native_session_from_request(fls_get_admin_token())
        if native is None:
            return jsonify({"ok": False, "msg": "登录已过期，请重新登录"}), 401
    expected = (
        native["csrf_token"]
        if native
        else session.get(CSRF_SESSION_KEY)
    )
    submitted = (
        request.headers.get("X-CSRF-Token")
        or request.form.get("csrf_token")
        or ""
    )

    if not expected or not submitted or not secrets.compare_digest(str(expected), str(submitted)):
        msg = "CSRF token 校验失败，请刷新页面后重试"
        if _wants_json_response():
            return jsonify({"ok": False, "msg": msg}), 400
        abort(400, msg)

    return None
