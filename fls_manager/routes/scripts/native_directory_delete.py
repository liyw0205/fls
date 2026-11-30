import json

from flask import current_app, jsonify, request

from . import bp
from ...data_access import PanelStorageBusy
from ...directory_jobs import DirectoryJobHistoryError, directory_job_operation
from ...script_directory_delete import ScriptDirectoryDeleteError, directory_delete_preview
from ... import script_directory_delete_jobs as jobs
from ...script_directory_delete_records import DirectoryDeleteRecordError
from ...script_directory_delete_transaction import DirectoryDeleteTransactionError
from ...action_receipts import _unique


def _body():
    if request.args or not request.is_json:
        raise jobs.DirectoryDeleteJobError("invalid_delete_body", 400)
    limit = 16 * 1024
    if request.content_length is not None and request.content_length > limit:
        raise jobs.DirectoryDeleteJobError("delete_body_too_large", 413)
    raw = request.stream.read(limit + 1)
    if len(raw) > limit:
        raise jobs.DirectoryDeleteJobError("delete_body_too_large", 413)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, UnicodeError):
        raise jobs.DirectoryDeleteJobError("invalid_delete_body", 400) from None


def _result(function):
    try:
        if request.args:
            raise jobs.DirectoryDeleteJobError("invalid_delete_body", 400)
        body, status = function()
    except (ScriptDirectoryDeleteError, jobs.DirectoryDeleteJobError, DirectoryDeleteRecordError) as exc:
        body, status = {"ok": False, "code": exc.code, "msg": "目录删除操作无法继续，请查看原结果与现场"}, exc.status
    except DirectoryDeleteTransactionError as exc:
        body, status = {"ok": False, "code": exc.code, "msg": "原删除范围发生变化，未继续删除"}, 409
    except PanelStorageBusy:
        raise
    except (DirectoryJobHistoryError, OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        body, status = {"ok": False, "code": "delete_record_unavailable", "msg": "目录删除记录无法读取"}, 503
    response = jsonify(body)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@bp.get("/api/scripts/directory-delete/capabilities")
@directory_job_operation
def api_script_directory_delete_capabilities():
    return _result(lambda: ({"ok": True, "directory_delete": 1}, 200))


@bp.post("/api/scripts/directory-delete")
@directory_job_operation
def api_script_directory_delete_start():
    def submit():
        receipt, started = jobs.start_delete(_body(), current_app.secret_key)
        return {"ok": True, "receipt": receipt}, 202 if started else 200
    return _result(submit)


@bp.get("/api/scripts/directory-delete/requests/<request_id>")
@directory_job_operation
def api_script_directory_delete_result(request_id):
    return _result(lambda: ({"ok": True, "receipt": jobs.original_result(request_id, current_app.secret_key)}, 200))


@bp.get("/api/scripts/directory-delete/jobs/<job_id>")
@directory_job_operation
def api_script_directory_delete_job(job_id):
    return _result(lambda: ({"ok": True, "job": jobs.current_job(job_id, current_app.secret_key)}, 200))


@bp.get("/api/scripts/directory-delete/jobs/<job_id>/remaining-preview")
@directory_job_operation
def api_script_directory_delete_remaining(job_id):
    return _result(lambda: ({"ok": True, "preview": jobs.remaining_preview(job_id, current_app.secret_key)}, 200))


@bp.post("/api/scripts/directory-delete/jobs/<job_id>/continue")
@directory_job_operation
def api_script_directory_delete_continue(job_id):
    def submit():
        receipt, started = jobs.continue_delete(job_id, _body(), current_app.secret_key)
        return {"ok": True, "receipt": receipt}, 202 if started else 200
    return _result(submit)


@bp.route("/api/scripts/directory-delete/preview")
@directory_job_operation
def api_script_directory_delete_preview():
    try:
        if set(request.args) != {"path"} or len(request.args.getlist("path")) != 1:
            raise ScriptDirectoryDeleteError("invalid_path", 400)
        body, status = {"ok": True, "preview": directory_delete_preview(request.args["path"])}, 200
    except ScriptDirectoryDeleteError as exc:
        body, status = {"ok": False, "code": exc.code, "msg": "目录删除范围无法确认，请检查状态后重新预览"}, exc.status
    except PanelStorageBusy:
        raise
    except (DirectoryJobHistoryError, OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        body, status = {"ok": False, "code": "history_unavailable", "msg": "目录或相关操作记录无法读取"}, 503
    response = jsonify(body)
    response.headers["Cache-Control"] = "no-store"
    return response, status
