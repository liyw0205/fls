"""Independent control continuation; only explicit POST can authorize its receipt."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fls_manager.panel_control import dispatch_request


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(2)
    dispatch_request(sys.argv[1])
