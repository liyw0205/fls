"""Publish transaction-bound native recovery grants before data directories move."""

import copy
import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
import threading
import time
from pathlib import Path

from flask import current_app

from . import backup_commit, installation_identity, native_sessions
from .backup_lease import release_process_lease, try_process_lease
from .receipt_io import open_receipt, publish_receipt

MAX_GRANTS = 4096
MAX_GRANT_BYTES = 8192
MAX_GRANT_SECONDS = 3600
DIRECTORY = ".backup_recovery_grants"
_LOCK = threading.Lock()
_FIELDS = {"version", "restore_id", "installation_id", "base", "installation_file", "directory",
           "session_hash", "csrf_digest", "credential_fingerprint", "session_expires_at",
           "journal_digest", "issued_at", "expires_at", "signature"}


def _encoded(row):
    return json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _signature(row, key):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("recovery signing key unavailable")
    return hmac.new(key, b"fls-backup-recovery-grant-v1:" + _encoded(row), hashlib.sha256).hexdigest()


def _private(path, *, directory=False):
    identity = backup_commit._identity(path)
    if (not backup_commit._valid_identity(identity, directory=directory)
            or not directory and identity["kind"] != stat.S_IFREG):
        raise ValueError("invalid recovery grant object")
    info = path.lstat()
    if (not directory and info.st_nlink != 1
            or os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid())):
        raise ValueError("recovery grant object is not private")
    return identity


def _path(base, restore_id):
    if not isinstance(restore_id, str) or not re.fullmatch(r"[a-f0-9]{32}", restore_id):
        raise ValueError("invalid recovery grant identity")
    return Path(base) / DIRECTORY / (restore_id + ".json")


def transaction_digest(row):
    # State and outcome change during rollback; the transaction's objects do not.
    return hashlib.sha256(_encoded({key: value for key, value in row.items()
                                   if key not in ("state", "outcome")})).hexdigest()


def capture_owner(base):
    session = native_sessions.capture_recovery_identity()
    if session is None:
        return None
    expected = current_app.config.get("NATIVE_INSTALLATION")
    if installation_identity.current_installation(expected, base)["status"] != "ready":
        raise ValueError("recovery installation unavailable")
    return {"session": session, "installation": copy.deepcopy(expected),
            "installation_file": backup_commit._identity(Path(base) / ".fls-installation.json")}


def _validate(row):
    if (not isinstance(row, dict) or set(row) != _FIELDS
            or type(row["version"]) is not int or row["version"] != 1
            or any(not isinstance(row[key], str) or not re.fullmatch(r"[a-f0-9]{32}", row[key])
                   for key in ("restore_id", "installation_id"))
            or any(not isinstance(row[key], str) or not re.fullmatch(r"[a-f0-9]{64}", row[key])
                   for key in ("session_hash", "csrf_digest", "credential_fingerprint", "journal_digest", "signature"))
            or any(type(row[key]) is not int for key in ("issued_at", "expires_at", "session_expires_at"))
            or not 0 < row["issued_at"] < row["expires_at"] <= row["session_expires_at"]
            or row["expires_at"] - row["issued_at"] > MAX_GRANT_SECONDS
            or not backup_commit._valid_identity(row["base"], directory=True)
            or not backup_commit._valid_identity(row["directory"], directory=True)
            or not backup_commit._valid_identity(row["installation_file"])
            or row["installation_file"]["kind"] != stat.S_IFREG):
        raise ValueError("invalid recovery grant schema")


def read_grant(base, restore_id, *, key):
    base = Path(base)
    path = _path(base, restore_id)
    parent = _private(path.parent, directory=True)
    identity = _private(path)
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_GRANT_BYTES
                or os.name != "nt" and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid())
                or (info.st_dev, info.st_ino) != (identity["device"], identity["inode"])):
            raise ValueError("invalid recovery grant file")
        raw = stream.read(MAX_GRANT_BYTES + 1)
    if len(raw) > MAX_GRANT_BYTES:
        raise ValueError("recovery grant exceeds limit")
    row = json.loads(raw, object_pairs_hook=backup_commit._unique_object)
    _validate(row)
    if row["restore_id"] != restore_id or not hmac.compare_digest(
            row["signature"], _signature({field: value for field, value in row.items() if field != "signature"}, key)):
        raise ValueError("recovery grant signature mismatch")
    for target, expected in ((base, row["base"]), (path.parent, row["directory"]),
                             (base / ".fls-installation.json", row["installation_file"]), (path, identity)):
        backup_commit._expect(target, expected)
    if parent != row["directory"]:
        raise ValueError("recovery grant directory changed")
    expected = {"version": 1, "installation_id": row["installation_id"], "base": row["base"]}
    if installation_identity.current_installation(expected, base)["status"] != "ready":
        raise ValueError("recovery installation changed")
    return row


def issue_grant(base, transaction, owner, *, key):
    """Called inside the commit's exclusive data lease, before its first rename."""
    base = Path(base)
    if (not isinstance(owner, dict) or set(owner) != {"session", "installation", "installation_file"}
            or transaction.get("state") != "prepared" or transaction.get("outcome") != "pending"
            or not any(entry["target"] == "data" for entry in transaction["entries"])):
        raise ValueError("invalid recovery grant owner or transaction")
    path = _path(base, transaction["request_id"])
    if backup_commit.read(base, transaction["request_id"]) != transaction:
        raise ValueError("recovery transaction changed")
    expected = owner["installation"]
    if (installation_identity.current_installation(expected, base)["status"] != "ready"
            or expected["base"] != transaction["base"]):
        raise ValueError("recovery installation changed")
    backup_commit._expect(base / ".fls-installation.json", owner["installation_file"])
    if not native_sessions.recovery_identity_valid(owner["session"]):
        raise ValueError("recovery session no longer valid")
    lease = temporary = None
    try:
        with _LOCK:
            lock_path = base / ".backup_recovery_grants.lock"
            lease = try_process_lease(lock_path)
            if lease is None:
                raise ValueError("recovery grant publication busy")
            lock_identity = _private(lock_path)
            held = os.fstat(lease)
            if held.st_nlink != 1 or (held.st_dev, held.st_ino) != (lock_identity["device"], lock_identity["inode"]):
                raise ValueError("recovery grant lock changed")
            path.parent.mkdir(mode=0o700, exist_ok=True)
            backup_commit._sync_directory(base)
            parent = _private(path.parent, directory=True)
            now = int(time.time())
            identity = owner["session"]
            row = {"version": 1, "restore_id": transaction["request_id"],
                   "installation_id": expected["installation_id"], "base": transaction["base"],
                   "installation_file": owner["installation_file"], "directory": parent,
                   "session_hash": identity["session_hash"], "csrf_digest": identity["csrf_digest"],
                   "credential_fingerprint": identity["credential_fingerprint"],
                   "session_expires_at": identity["expires_at"], "journal_digest": transaction_digest(transaction),
                   "issued_at": now, "expires_at": min(now + MAX_GRANT_SECONDS, identity["expires_at"])}
            row["signature"] = _signature(row, key)
            _validate(row)
            if path.exists() or path.is_symlink():
                previous = read_grant(base, row["restore_id"], key=key)
                if (any(previous[field] != value for field, value in row.items()
                        if field not in ("issued_at", "expires_at", "signature"))
                        or previous["expires_at"] <= now):
                    raise ValueError("recovery grant cannot be rebound or renewed")
                return previous
            for count, entry in enumerate(path.parent.iterdir(), 1):
                if (count >= MAX_GRANTS or entry.suffix != ".json"
                        or re.fullmatch(r"[a-f0-9]{32}", entry.stem) is None):
                    raise ValueError("recovery grant capacity or history invalid")
                _private(entry)
            encoded = _encoded(row)
            if len(encoded) > MAX_GRANT_BYTES:
                raise ValueError("recovery grant exceeds limit")
            fd, temporary_name = tempfile.mkstemp(prefix=".grant-", suffix=".tmp", dir=path.parent)
            temporary = Path(temporary_name)
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            backup_commit._expect(base, transaction["base"])
            backup_commit._expect(path.parent, parent)
            backup_commit._expect(lock_path, lock_identity)
            backup_commit._expect(base / ".fls-installation.json", owner["installation_file"])
            backup_commit._expect(path, None)
            if backup_commit.read(base, transaction["request_id"]) != transaction:
                raise ValueError("recovery transaction changed during publication")
            publish_receipt(temporary, path)
            temporary = None
            backup_commit._sync_directory(path.parent)
            return read_grant(base, transaction["request_id"], key=key)
    finally:
        try:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        finally:
            release_process_lease(lease)
