import json

from flask import current_app, jsonify, request

from . import bp
from ...service_info import maintenance_info
from ... import source_jobs
from ...installation_identity import current_installation


def _response(body, status=200):
    response = jsonify(body)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def _query(allowed=()):
    if any(key not in allowed or len(values) != 1 for key, values in request.args.lists()):
        raise source_jobs.SourceJobError("invalid_source_job", 400)


def _handle(callback):
    try:
        body, status = callback()
        return _response({"ok": True, **body}, status)
    except source_jobs.SourceJobError as exc:
        return _response({"ok": False, "error_code": exc.code, "msg": str(exc)}, exc.status)
    except Exception:
        return _response({"ok": False, "error_code": "source_jobs_unavailable",
                          "msg": source_jobs.MESSAGES["source_jobs_unavailable"]}, 503)


def _body():
    _query()
    if not request.is_json:
        raise source_jobs.SourceJobError("invalid_source_job", 415)
    if request.content_length is not None and request.content_length > 4096:
        raise source_jobs.SourceJobError("invalid_source_job", 413)
    raw = request.stream.read(4097)
    if len(raw) > 4096:
        raise source_jobs.SourceJobError("invalid_source_job", 413)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=source_jobs._unique)
    except (ValueError, TypeError, RecursionError):
        raise source_jobs.SourceJobError("invalid_source_job", 400) from None


@bp.get("/api/about/native/info")
def native_maintenance_info():
    body = maintenance_info(current_app.config["NATIVE_MAINTENANCE_RUNTIME"])
    body["installation"] = current_installation(current_app.config.get("NATIVE_INSTALLATION"))
    body["capabilities"].update(installation_identity=True, action_receipts=True)
    return _response(body)


@bp.get("/api/about/native/installation")
def native_installation_info():
    if request.args:
        return _response({"ok": False, "error_code": "invalid_installation"}, 400)
    installation = current_installation(current_app.config.get("NATIVE_INSTALLATION"))
    ready = installation["status"] == "ready"
    return _response({"ok": ready, "installation": installation}, 200 if ready else 503)


@bp.post("/api/about/native/source-jobs")
def native_source_submit():
    def submit():
        job, created = source_jobs.submit_job(_body())
        return {"job": job}, 202 if created else 200
    return _handle(submit)


@bp.get("/api/about/native/source-jobs")
def native_source_history():
    def history():
        _query(("limit", "offset"))
        values = {key: request.args.get(key, default) for key, default in (("limit", "25"), ("offset", "0"))}
        if any(not value.isascii() or not value.isdecimal() or len(value) > 4 for value in values.values()):
            raise source_jobs.SourceJobError("invalid_source_job", 400)
        return source_jobs.list_jobs(**{key: int(value) for key, value in values.items()}), 200
    return _handle(history)


@bp.get("/api/about/native/source-jobs/<request_id>")
def native_source_detail(request_id):
    def detail():
        _query()
        return {"job": source_jobs.get_job(request_id)}, 200
    return _handle(detail)


@bp.get("/api/about/native/source-jobs/<request_id>/log")
def native_source_log(request_id):
    def log():
        _query()
        return source_jobs.job_log(request_id), 200
    return _handle(log)
