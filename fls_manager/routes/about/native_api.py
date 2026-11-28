from flask import current_app, jsonify

from . import bp
from ...service_info import maintenance_info


@bp.get("/api/about/native/info")
def native_maintenance_info():
    response = jsonify(maintenance_info(current_app.config["NATIVE_MAINTENANCE_RUNTIME"]))
    response.headers["Cache-Control"] = "no-store"
    return response
