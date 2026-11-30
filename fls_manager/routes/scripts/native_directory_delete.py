from flask import jsonify, request

from . import bp
from ...data_access import PanelStorageBusy
from ...directory_jobs import DirectoryJobHistoryError, directory_job_operation
from ...script_directory_delete import ScriptDirectoryDeleteError, directory_delete_preview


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
