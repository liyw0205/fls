"""Identify a real startup owner without treating Flask workers as restarts."""

import json
import os
import re
import stat
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import backup_commit, instance_lock
from .paths import BASE_DIR
from .receipt_io import open_receipt

MARKER = BASE_DIR / ".fls-instance.json"
ID = re.compile(r"[a-f0-9]{32}\Z")
_active = None
_failed_pid = None


def _empty(status):
    return {"status": status, "instance_id": None, "boot_id": None, "started_at": None}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate instance identity field")
        result[key] = value
    return result


def _read_marker():
    identity = backup_commit._identity(MARKER)
    if identity is None:
        return None, None
    with os.fdopen(open_receipt(MARKER), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096
                or (info.st_dev, info.st_ino) != (identity["device"], identity["inode"])):
            raise ValueError("invalid instance identity file")
        raw = stream.read(4097)
    backup_commit._expect(MARKER, identity)
    if len(raw) > 4096:
        raise ValueError("instance identity exceeds limit")
    row = json.loads(raw, object_pairs_hook=_unique)
    if (not isinstance(row, dict) or type(row.get("version")) is not int or row["version"] not in (1, 2)
            or set(row) != ({"version", "instance_id", "base", "lock"} if row["version"] == 1 else
                            {"version", "instance_id", "base", "lock", "boot_id", "started_at"})
            or not isinstance(row["instance_id"], str) or ID.fullmatch(row["instance_id"]) is None
            or not backup_commit._valid_identity(row["base"], directory=True)
            or not backup_commit._valid_identity(row["lock"]) or row["lock"]["kind"] != stat.S_IFREG):
        raise ValueError("invalid instance identity")
    if row["version"] == 2:
        if (not isinstance(row["boot_id"], str) or ID.fullmatch(row["boot_id"]) is None
                or not isinstance(row["started_at"], str) or len(row["started_at"]) > 64
                or datetime.fromisoformat(row["started_at"]).tzinfo is None):
            raise ValueError("invalid startup generation")
    return row, identity


def _write_marker(row, previous):
    fd, temporary = tempfile.mkstemp(prefix=".fls-instance-", dir=BASE_DIR)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps(row, sort_keys=True, separators=(",", ":")).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        backup_commit._expect(BASE_DIR, row["base"])
        backup_commit._expect(BASE_DIR / ".fls-manager.lock", row["lock"])
        backup_commit._expect(MARKER, previous)
        backup_commit._replace(Path(temporary), MARKER)
        backup_commit._sync_directory(BASE_DIR)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _check_lock(descriptor, expected=None):
    if not instance_lock.owns_instance_lock(descriptor):
        raise ValueError("startup instance lock is not held by this process")
    path = BASE_DIR / ".fls-manager.lock"
    identity = backup_commit._identity(path)
    held = os.fstat(descriptor)
    if (identity is None or identity["kind"] != stat.S_IFREG or not stat.S_ISREG(held.st_mode)
            or held.st_nlink != 1
            or (held.st_dev, held.st_ino) != (identity["device"], identity["inode"])
            or expected is not None and identity != expected):
        raise ValueError("startup instance lock changed")
    # A different descriptor must fail to acquire our live exclusive lock.
    probe = instance_lock._acquire_lock_file(path, create=False)
    if probe is not None:
        instance_lock.release_instance_lock(probe)
        raise ValueError("startup instance lock is not held")
    return identity


def register_instance(descriptor):
    global _active, _failed_pid
    try:
        if (_active is not None and _active["pid"] == os.getpid()
                and _active["descriptor"] == descriptor):
            existing = current_instance()
            if existing["status"] != "managed":
                raise ValueError("startup identity no longer verifiable")
            return existing
        lock = _check_lock(descriptor)
        base = backup_commit._identity(BASE_DIR)
        if base is None or base["kind"] != stat.S_IFDIR:
            raise ValueError("invalid startup directory")
        row, marker_identity = _read_marker()
        if row is None or row["base"] != base or row["lock"] != lock:
            row = {"version": 1, "instance_id": uuid.uuid4().hex, "base": base, "lock": lock}
        row = dict(row, version=2, boot_id=uuid.uuid4().hex, started_at=datetime.now(timezone.utc).isoformat())
        _write_marker(row, marker_identity)
        _check_lock(descriptor, lock)
        _active = {
            "pid": os.getpid(), "descriptor": descriptor, "marker": row,
            "boot_id": row["boot_id"], "started_at": row["started_at"],
        }
        _failed_pid = None
        return current_instance()
    except BaseException:
        _active = None
        _failed_pid = os.getpid()
        raise


def forget_instance(descriptor):
    global _active, _failed_pid
    if (_active is not None and _active["pid"] == os.getpid()
            and _active["descriptor"] == descriptor):
        _active = None
        _failed_pid = None


def current_instance():
    active = _active
    if active is None or active["pid"] != os.getpid():
        return _empty("unavailable" if _failed_pid == os.getpid() else "unmanaged")
    try:
        _check_lock(active["descriptor"], active["marker"]["lock"])
        backup_commit._expect(BASE_DIR, active["marker"]["base"])
        row, _ = _read_marker()
        if row != active["marker"]:
            raise ValueError("startup marker changed")
        return {
            "status": "managed", "instance_id": row["instance_id"],
            "boot_id": active["boot_id"], "started_at": active["started_at"],
        }
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        return _empty("unavailable")
