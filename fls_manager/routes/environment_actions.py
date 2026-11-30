import json
import logging
import os
import subprocess
import threading
from functools import wraps

from flask import current_app, g, has_request_context, jsonify, make_response, request
from werkzeug.exceptions import RequestEntityTooLarge

from ..action_receipts import _unique
from ..directory_jobs import directory_job, start_directory_job
from ..environment_actions import (
    EnvironmentActionError, bind_install, finish, prepare, public_receipt, valid_id,
)


def environment_context():
    return getattr(g, "environment_context", None) if has_request_context() else None


def _response(payload, status):
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response, status


def _body():
    request.max_content_length = 64 * 1024
    raw = request.get_data(cache=True)
    if len(raw) > 64 * 1024:
        raise EnvironmentActionError("invalid_environment_body", 413)
    try:
        body = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, UnicodeError):
        raise EnvironmentActionError("invalid_environment_body", 400) from None
    if not isinstance(body, dict):
        raise EnvironmentActionError("invalid_environment_body", 400)
    return body


def recorded_environment(action):
    def decorate(function):
        def recorded(*args, **kwargs):
            context = None
            try:
                body = _body()
                allowed = {"request_id", "record_result"}
                if action in ("install", "uninstall"):
                    allowed.add("name")
                if action == "confirm_stopped":
                    allowed.add("confirm_not_running")
                if (body.get("record_result") is not True or set(body) - allowed or request.args
                        or not valid_id(request.headers.get("X-FLS-Installation"))
                        or not valid_id(body.get("request_id"))
                        or "install_id" in kwargs and not valid_id(kwargs["install_id"])
                        or action in ("cancel", "retry", "confirm_stopped")
                        and body["request_id"] == kwargs.get("install_id")):
                    raise EnvironmentActionError("invalid_environment_body", 400)
                context, created = prepare(body["request_id"], action,
                    {"body": body, "target": kwargs}, current_app.secret_key)
                if not created:
                    return _response({"ok": True, "receipt": public_receipt(context.row)}, 200)
                target = kwargs.get("install_id") if action in ("cancel", "confirm_stopped") else body["request_id"]
                bind_install(context, target)
                g.environment_context = context
                g.environment_command_attempted = False
                if action == "runtime" and os.name == "nt":
                    finish(context, "rejected", "unsupported")
                    return _response({"ok": False, "code": "unsupported", "receipt": public_receipt(context.row)}, 409)
                response = make_response(function(*args, **kwargs))
                if (context.row["state"] == "prepared" and 400 <= response.status_code < 500
                        and not g.environment_command_attempted):
                    code = {400: "invalid_request", 404: "not_found", 409: "busy"}.get(response.status_code, "invalid_request")
                    finish(context, "rejected", code)
                payload = response.get_json(silent=True)
                if isinstance(payload, dict):
                    response = _response({**payload, "receipt": public_receipt(context.row)}, response.status_code)
                return response
            except EnvironmentActionError as exc:
                payload = {"ok": False, "code": exc.code}
                if context is not None:
                    payload["receipt"] = public_receipt(context.row)
                return _response(payload, exc.status)
            except RequestEntityTooLarge:
                return _response({"ok": False, "code": "invalid_environment_body"}, 413)

        @wraps(function)
        def guarded(*args, **kwargs):
            body = request.get_json(silent=True) if request.is_json else None
            if not isinstance(body, dict) or "record_result" not in body:
                return function(*args, **kwargs)
            with directory_job():
                return recorded(*args, **kwargs)

        return guarded
    return decorate


def record_environment_event(status, code):
    context = environment_context()
    if context is not None:
        finish(context, status, code)


def start_environment_process(factory, *args, **kwargs):
    context = environment_context()
    if context is None:
        return factory(*args, **kwargs)
    ready = threading.Event()
    result = {}

    def observe():
        ready.wait()
        try:
            process = result.get("process")
            if process is None:
                finish(context, "unknown", "supervisor_failed")
                return
            try:
                rc = process.wait()
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                finish(context, "unknown", "supervisor_failed")
                return
            if type(rc) is not int or not -(2 ** 31) <= rc < 2 ** 32:
                finish(context, "unknown", "supervisor_failed")
            else:
                finish(context, "succeeded" if rc == 0 else "failed",
                       "exit_zero" if rc == 0 else "exit_nonzero", returncode=rc)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
            # Never replace a published original result or infer it from a job/log.
            logging.getLogger(__name__).warning("environment original exit result could not be saved")
        finally:
            if result.get("process") is not None:
                try:
                    # The supervisor owns its own inherited handles and leases.
                    kwargs["stdout"].close()
                except (OSError, RuntimeError, ValueError):
                    logging.getLogger(__name__).warning("environment parent log could not be closed")

    try:
        start_directory_job(observe, name="fls-environment-result-" + context.row["request_id"])
    except RuntimeError:
        finish(context, "rejected", "launch_failed")
        raise
    try:
        g.environment_command_attempted = True
        result["process"] = factory(*args, **kwargs)
        return result["process"]
    finally:
        ready.set()
