import json

from flask import jsonify, request

from . import bp
from ... import panel_control


def _handle(callback):
    try:
        body, status = callback()
        response = jsonify({"ok": True, **body})
    except panel_control.ControlError as exc:
        response, status = jsonify({"ok": False, "error_code": exc.code, "msg": str(exc)}), exc.status
    except Exception:
        response, status = jsonify({"ok": False, "error_code": "control_unavailable",
                                    "msg": panel_control.MESSAGES["control_unavailable"]}), 503
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/api/about/native/control-requests")
def native_control_submit():
    def submit():
        if request.args:
            raise panel_control.ControlError("invalid_control_request", 400)
        if not request.is_json:
            raise panel_control.ControlError("invalid_control_request", 415)
        raw = request.stream.read(4097)
        if len(raw) > 4096:
            raise panel_control.ControlError("invalid_control_request", 413)
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=panel_control._unique)
        except (ValueError, TypeError, RecursionError):
            raise panel_control.ControlError("invalid_control_request", 400) from None
        operation, created = panel_control.submit_request(data)
        return {"operation": operation}, 202 if created else 200
    return _handle(submit)


@bp.get("/api/about/native/control-requests/<request_id>")
def native_control_detail(request_id):
    def detail():
        if request.args:
            raise panel_control.ControlError("invalid_control_request", 400)
        return {"operation": panel_control.get_request(request_id)}, 200
    return _handle(detail)
