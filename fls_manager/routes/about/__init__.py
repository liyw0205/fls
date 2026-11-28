from flask import Blueprint

bp = Blueprint("about", __name__)

from . import page
from . import version
from . import jobs
from . import panel_control
from . import time_sync
from . import native_api
from . import native_control
from . import native_time
