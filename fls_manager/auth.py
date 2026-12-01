import time
import os
from urllib.parse import quote, urlencode, unquote, urlsplit

from flask import request, redirect, url_for, session, jsonify, current_app

from .config import fls_get_admin_token
from .native_sessions import native_session_from_request
from .security import security_enabled
from .backup_recovery_requests import allow_pending_recovery

FLS_AUTH_SHORT_SECONDS = 3600
FLS_AUTH_REMEMBER_SECONDS = 14 * 24 * 3600


def query_token_enabled():
    value = os.environ.get("FLS_ALLOW_QUERY_TOKEN", "").strip().lower()
    return value in ("1", "true", "yes", "on")


def safe_local_next_url(value, default="/"):
    """Return only a same-origin relative redirect target."""
    raw = str(value or "").strip()
    if len(raw) > 2048 or not raw or not raw.startswith("/") or raw.startswith("//"):
        return default

    if any(ord(char) < 0x20 for char in raw) or "\\" in raw:
        return default

    decoded = raw
    for _ in range(8):
        next_value = unquote(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    else:
        return default

    try:
        parsed = urlsplit(decoded)
    except ValueError:
        return default

    decoded_path = parsed.path or ""
    if (
        parsed.scheme
        or parsed.netloc
        or not decoded.startswith("/")
        or decoded.startswith("//")
        or decoded_path.startswith("//")
        or "\\" in decoded_path
        or any(ord(char) < 0x20 for char in decoded)
        or any(part in (".", "..") for part in decoded_path.split("/"))
    ):
        return default

    return raw


def _is_api_request():
    path = request.path or ""

    if path.startswith("/api/"):
        return True

    accept = request.headers.get("Accept", "")
    xhr = request.headers.get("X-Requested-With", "")

    return "application/json" in accept or xhr in ("XMLHttpRequest", "FLS-Ajax")


def auth_set_session(app, token, remember=False, security_verified=True):
    now_ts = int(time.time())
    max_age = FLS_AUTH_REMEMBER_SECONDS if remember else FLS_AUTH_SHORT_SECONDS

    session.clear()
    session["token"] = token
    session["token_expire_at"] = now_ts + max_age
    session["remember_login"] = bool(remember)
    session["security_verified"] = bool(security_verified)
    session.permanent = bool(remember)


def auth_clear_session():
    session.clear()


def auth_session_valid(token):
    try:
        saved = session.get("token")
        exp = int(session.get("token_expire_at", 0) or 0)

        if saved != token:
            return False

        if exp <= int(time.time()):
            auth_clear_session()
            return False

        return True

    except Exception:
        auth_clear_session()
        return False


def auth_security_verified():
    if not security_enabled():
        return True

    return bool(session.get("security_verified"))


@allow_pending_recovery
def auth_before_request():
    endpoint = request.endpoint or ""

    if endpoint == "static" or request.path.startswith("/static/"):
        return None

    if endpoint in (
        "auth.login",
        "auth.logout",
        "auth.setup",
        "auth.api_native_setup",
        "auth.verify",
        "auth.resend_code",
        "auth.api_native_session",
        "auth.api_native_logout",
    ):
        return None

    token = fls_get_admin_token()

    if endpoint in ("auth.api_native_verify", "auth.api_native_resend_code"):
        native = native_session_from_request(token)
        if native:
            if native["verified"]:
                return jsonify({"ok": False, "msg": "登录已完成安全验证"}), 400
            return None
        return jsonify({"ok": False, "msg": "登录已过期，请重新登录"}), 401

    if not token:
        if _is_api_request():
            return jsonify({
                "ok": False,
                "msg": "面板尚未设置 Token，请访问 /setup",
            }), 403

        return redirect(url_for("auth.setup"))

    header_token = request.headers.get("X-Token", "")
    if header_token and header_token == token:
        return None

    arg_token = request.args.get("token", "")
    if arg_token and not query_token_enabled():
        if _is_api_request():
            return jsonify({
                "ok": False,
                "msg": "URL Token 登录已禁用，请使用 X-Token 请求头",
            }), 403

        clean_args = dict(request.args)
        clean_args.pop("token", None)
        clean_url = request.path
        if clean_args:
            clean_url += "?" + urlencode(clean_args, doseq=True)
        return redirect(url_for("auth.login", next=clean_url))

    if arg_token:
        if arg_token == token:
            auth_set_session(
                current_app,
                token,
                remember=False,
                security_verified=not security_enabled(),
            )

            clean_args = dict(request.args)
            clean_args.pop("token", None)

            clean_url = request.path
            if clean_args:
                clean_url += "?" + urlencode(clean_args, doseq=True)

            return redirect(clean_url)

        if _is_api_request():
            return jsonify({
                "ok": False,
                "msg": "Token 错误",
            }), 403

        return redirect(url_for("auth.login"))

    native = (
        native_session_from_request(token)
        if request.path.startswith("/api/")
        else None
    )
    if native:
        if not native["verified"]:
            if _is_api_request():
                return jsonify({"ok": False, "msg": "需要安全验证"}), 401
            return redirect(url_for("auth.verify"))
        return None

    if auth_session_valid(token):
        if not auth_security_verified():
            if _is_api_request():
                return jsonify({
                    "ok": False,
                    "msg": "需要安全验证",
                }), 401

            return redirect(url_for("auth.verify"))

        return None

    if _is_api_request():
        return jsonify({
            "ok": False,
            "msg": "登录已过期",
        }), 401

    next_url = request.full_path if request.query_string else request.path
    return redirect(url_for("auth.login") + "?next=" + quote(next_url))
