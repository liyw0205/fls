import json

from flask import jsonify, request

from . import bp
from ... import time_jobs
from ...data_access import PanelStorageBusy


def _query(allowed=()):
    if any(key not in allowed or len(values) != 1 for key, values in request.args.lists()):
        raise time_jobs.TimeJobError("invalid_time_request", 400)


def _response(body, status=200):
    response = jsonify(body)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def _handle(callback):
    try:
        body, status = callback()
        return _response({"ok": True, **body}, status)
    except PanelStorageBusy:
        raise
    except time_jobs.TimeJobError as exc:
        return _response({"ok": False, "error_code": exc.code, "msg": str(exc)}, exc.status)
    except Exception:
        return _response({"ok": False, "error_code": "time_jobs_unavailable", "msg": time_jobs.MESSAGES["time_jobs_unavailable"]}, 503)


def _body():
    _query()
    if not request.is_json:
        raise time_jobs.TimeJobError("invalid_time_request", 415)
    if request.content_length is not None and request.content_length > 4096:
        raise time_jobs.TimeJobError("invalid_time_request", 413)
    raw = request.stream.read(4097)
    if len(raw) > 4096:
        raise time_jobs.TimeJobError("invalid_time_request", 413)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=time_jobs._unique)
    except (ValueError, TypeError, RecursionError):
        raise time_jobs.TimeJobError("invalid_time_request", 400) from None


@bp.get("/api/about/native/time")
def native_time_current():
    def current():
        _query()
        return time_jobs.current_time(), 200
    return _handle(current)


@bp.post("/api/about/native/time-requests")
def native_time_submit():
    def submit():
        job, created = time_jobs.submit_request(_body())
        return {"job": job}, 202 if created else 200
    return _handle(submit)


@bp.get("/api/about/native/time-requests")
def native_time_history():
    def history():
        _query(("limit", "offset"))
        values = {key: request.args.get(key, default) for key, default in (("limit", "25"), ("offset", "0"))}
        if any(not value.isascii() or not value.isdecimal() or len(value) > 4 for value in values.values()):
            raise time_jobs.TimeJobError("invalid_time_request", 400)
        return time_jobs.list_requests(**{key: int(value) for key, value in values.items()}), 200
    return _handle(history)


@bp.get("/api/about/native/time-requests/<request_id>")
def native_time_detail(request_id):
    def detail():
        _query()
        return {"job": time_jobs.get_request(request_id)}, 200
    return _handle(detail)
