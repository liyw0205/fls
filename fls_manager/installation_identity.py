"""Persist an installation identity independently of workers and managed boots."""

import json
import os
import re
import stat
import tempfile
import threading
import time
import uuid
from pathlib import Path

from . import backup_commit
from .backup_lease import release_process_lease, try_process_lease
from .paths import BASE_DIR
from .receipt_io import open_receipt

ID = re.compile(r"[a-f0-9]{32}\Z")
_LOCK = threading.Lock()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate installation field")
        result[key] = value
    return result


def _read(base):
    path = base / ".fls-installation.json"
    identity = backup_commit._identity(path)
    if identity is None:
        return None, None
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096
                or (info.st_dev, info.st_ino) != (identity["device"], identity["inode"])):
            raise ValueError("invalid installation file")
        raw = stream.read(4097)
    backup_commit._expect(path, identity)
    if len(raw) > 4096:
        raise ValueError("installation file exceeds limit")
    row = json.loads(raw, object_pairs_hook=_unique)
    if (not isinstance(row, dict) or set(row) != {"version", "installation_id", "base"}
            or type(row["version"]) is not int or row["version"] != 1
            or not isinstance(row["installation_id"], str) or not ID.fullmatch(row["installation_id"])
            or not backup_commit._valid_identity(row["base"], directory=True)):
        raise ValueError("invalid installation identity")
    return row, identity


def initialize_installation(base=BASE_DIR):
    """Only startup may create a marker; invalid existing evidence is preserved."""
    base = Path(base).resolve()
    lease = None
    temporary = None
    try:
        with _LOCK:
            lock_path = base / ".fls-installation.lock"
            deadline = time.monotonic() + 5
            while lease is None:
                lease = try_process_lease(lock_path)
                if lease is None:
                    if time.monotonic() >= deadline:
                        return None
                    time.sleep(0.01)
            lock_identity = backup_commit._identity(lock_path)
            held = os.fstat(lease)
            if (held.st_nlink != 1 or lock_identity is None
                    or (held.st_dev, held.st_ino) != (lock_identity["device"], lock_identity["inode"])):
                raise ValueError("installation lock changed")
            root_identity = backup_commit._identity(base)
            if not backup_commit._valid_identity(root_identity, directory=True):
                raise ValueError("invalid installation directory")
            row, previous = _read(base)
            if row is not None and row["base"] == root_identity:
                return row
            row = {"version": 1, "installation_id": uuid.uuid4().hex, "base": root_identity}
            fd, temporary = tempfile.mkstemp(prefix=".fls-installation-", dir=base)
            with os.fdopen(fd, "wb") as stream:
                stream.write(json.dumps(row, sort_keys=True, separators=(",", ":")).encode("ascii"))
                stream.flush()
                os.fsync(stream.fileno())
            backup_commit._expect(base, root_identity)
            backup_commit._expect(lock_path, lock_identity)
            backup_commit._expect(base / ".fls-installation.json", previous)
            backup_commit._replace(Path(temporary), base / ".fls-installation.json")
            backup_commit._sync_directory(base)
            return row
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        return None
    finally:
        try:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
        finally:
            release_process_lease(lease)


def current_installation(expected, base=BASE_DIR):
    result = {"status": "unavailable", "installation_id": None}
    try:
        base = Path(base).resolve()
        if expected is None:
            return result
        backup_commit._expect(base, expected["base"])
        row, _ = _read(base)
        if row == expected:
            return {"status": "ready", "installation_id": row["installation_id"]}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        pass
    return result


def installation_before_request():
    from flask import current_app, jsonify, request

    if (not request.path.startswith("/api/") or request.path.startswith("/api/auth/")
            or "X-FLS-Installation" not in request.headers):
        return None
    expected = request.headers["X-FLS-Installation"]
    if not ID.fullmatch(expected):
        status, code = 400, "invalid_installation"
    else:
        current = current_installation(current_app.config.get("NATIVE_INSTALLATION"))
        if current["status"] != "ready":
            status, code = 503, "installation_unavailable"
        elif current["installation_id"] != expected:
            status, code = 409, "installation_changed"
        else:
            return None
    response = jsonify(ok=False, error_code=code)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response
