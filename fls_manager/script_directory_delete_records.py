"""Keep immutable deletion scopes and original results apart from live checkpoints."""

import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import backup_commit
from .action_receipts import _unique
from .paths import BASE_DIR
from .receipt_io import open_receipt, publish_receipt
from .script_directory_delete import MAX_BYTES, MAX_DEPTH, MAX_ENTRIES, MAX_PATH_BYTES, MAX_RELATIVE_BYTES, _encoded
from .utils import now_str

SCOPE_LIMIT = 8 * 1024 * 1024
RECEIPT_LIMIT = 16 * 1024
PHASES = {"prepared", "root_handoff", "ready", "entry_handoff", "entry_ready", "entry_delete", "complete"}
CODES = {"", "interrupted", "deleted", "snapshot_conflict", "reference_conflict", "start_failed",
         "storage_unavailable", "atomic_move_unavailable", "entry_unknown", "attempt_limit"}
_SCOPE_FIELDS = {"version", "job_id", "path", "revision", "total", "snapshot"}
_CHECKPOINT_FIELDS = {"version", "job_id", "request_id", "revision", "total", "cursor", "phase",
                      "status", "code", "updated_at"}
_RECEIPT_FIELDS = {"version", "request_id", "job_id", "action", "intent", "state", "status",
                   "deleted", "total", "code", "updated_at"}


class DirectoryDeleteRecordError(ValueError):
    def __init__(self, code="delete_record_unavailable", status=503):
        self.code, self.status = code, status
        super().__init__(code)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _hex(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _relative(value):
    return (isinstance(value, str) and bool(value)
            and len(value.encode("utf-8")) <= MAX_RELATIVE_BYTES
            and not value.startswith(("/", "\\")) and "\\" not in value
            and not PureWindowsPath(value).drive and all(ord(char) >= 32 for char in value)
            and all(part not in ("", ".", "..") for part in value.split("/"))
            and PurePosixPath(value).as_posix() == value)


def _timestamp(value):
    return (isinstance(value, str) and len(value) == 19
            and datetime.strptime(value, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S") == value)


def _common(row, fields):
    if not isinstance(row, dict) or set(row) != fields or type(row["version"]) is not int or row["version"] != 1:
        raise ValueError("invalid deletion record schema")


def _validate_scope(row):
    _common(row, _SCOPE_FIELDS)
    if not valid_id(row["job_id"]) or not _relative(row["path"]) or not _hex(row["revision"]):
        raise ValueError("invalid deletion scope identity")
    snapshot = row["snapshot"]
    if (not isinstance(snapshot, dict) or set(snapshot) != {"ancestors", "entries", "reference_revision"}
            or not _hex(snapshot["reference_revision"]) or not isinstance(snapshot["entries"], list)
            or not isinstance(snapshot["ancestors"], list)
            or type(row["total"]) is not int or not 1 <= row["total"] <= MAX_ENTRIES
            or len(snapshot["entries"]) != row["total"]):
        raise ValueError("invalid deletion scope size")
    paths, size, path_size = {}, 0, 0
    for entry in snapshot["entries"]:
        if not isinstance(entry, dict) or not _relative(entry.get("path")):
            raise ValueError("invalid deletion scope path")
        path, metadata = entry["path"], entry.get("metadata")
        if (path in paths or not (path == row["path"] or path.startswith(row["path"] + "/"))
                or len(path.split("/")) > MAX_DEPTH + 1
                or not isinstance(metadata, list) or len(metadata) != 7
                or any(type(value) is not int or abs(value) > 2 ** 64 for value in metadata)
                or metadata[0] < 0 or metadata[1] <= 0 or metadata[4] < 0
                or metadata[2] not in (stat.S_IFREG, stat.S_IFDIR)
                or stat.S_IFMT(metadata[3]) != metadata[2]):
            raise ValueError("invalid deletion scope object")
        directory = metadata[2] == stat.S_IFDIR
        if (set(entry) != ({"path", "metadata"} if directory else {"path", "metadata", "sha256"})
                or not directory and not _hex(entry["sha256"])
                or path == row["path"] and not directory
                or path != row["path"] and paths.get(str(PurePosixPath(path).parent)) != stat.S_IFDIR):
            raise ValueError("invalid deletion scope tree")
        paths[path] = metadata[2]
        size += 0 if directory else metadata[4]
        path_size += len(path.encode("utf-8"))
    if size > MAX_BYTES or path_size > MAX_PATH_BYTES:
        raise ValueError("oversized deletion scope")
    ancestors = [""] + ["/".join(row["path"].split("/")[:index])
                         for index in range(1, len(row["path"].split("/")))]
    if len(snapshot["ancestors"]) != len(ancestors):
        raise ValueError("invalid deletion scope ancestors")
    for item, path in zip(snapshot["ancestors"], ancestors):
        if (not isinstance(item, dict) or set(item) != {"path", "identity"} or item["path"] != path
                or not isinstance(item["identity"], list) or len(item["identity"]) != 3
                or any(type(value) is not int for value in item["identity"])
                or item["identity"][0] < 0 or item["identity"][1] <= 0 or item["identity"][2] != stat.S_IFDIR):
            raise ValueError("invalid deletion ancestor identity")
    if hashlib.sha256(_encoded(snapshot)).hexdigest() != row["revision"]:
        raise ValueError("deletion scope digest mismatch")


def _validate_checkpoint(row):
    _common(row, _CHECKPOINT_FIELDS)
    if (not all(valid_id(row[field]) for field in ("job_id", "request_id")) or not _hex(row["revision"])
            or type(row["total"]) is not int or not 1 <= row["total"] <= MAX_ENTRIES
            or type(row["cursor"]) is not int or not 0 <= row["cursor"] <= row["total"]
            or row["phase"] not in PHASES or row["status"] not in ("running", "partial", "unknown", "completed")
            or row["code"] not in CODES or not _timestamp(row["updated_at"])
            or row["phase"] == "complete" and row["cursor"] != row["total"]
            or row["cursor"] == row["total"] and row["phase"] != "complete"
            or row["phase"] in ("prepared", "root_handoff") and row["cursor"] != 0
            or row["status"] == "completed" and (row["phase"] != "complete" or row["code"] != "deleted")):
        raise ValueError("invalid deletion checkpoint")


def _validate_receipt(row):
    _common(row, _RECEIPT_FIELDS)
    if (not all(valid_id(row[field]) for field in ("request_id", "job_id"))
            or row["action"] not in ("delete", "continue") or not _hex(row["intent"])
            or row["action"] == "delete" and row["request_id"] != row["job_id"]
            or type(row["total"]) is not int or not 1 <= row["total"] <= MAX_ENTRIES
            or type(row["deleted"]) is not int or not 0 <= row["deleted"] <= row["total"]
            or row["code"] not in CODES or not _timestamp(row["updated_at"])
            or not (row["state"] == "prepared" and row["status"] == "unknown" and row["code"] == "interrupted"
                    or row["state"] == "finished" and row["status"] in ("partial", "unknown", "completed")
                    and (row["status"] == "completed" and row["deleted"] == row["total"] and row["code"] == "deleted"
                         or row["status"] != "completed" and row["code"] not in ("", "deleted")))):
        raise ValueError("invalid deletion original receipt")


def _path(kind, identifier):
    if not valid_id(identifier):
        raise DirectoryDeleteRecordError("invalid_delete_id", 400)
    if kind == "receipt":
        return BASE_DIR / ".script_directory_delete_requests" / (identifier + ".json")
    if kind not in ("scope", "checkpoint"):
        raise ValueError("invalid deletion record kind")
    return BASE_DIR / ".script_directory_delete_jobs" / identifier / (kind + ".json")


def _parents(path, *, create=False):
    checked = []
    current = BASE_DIR
    for part in (None, *path.parent.relative_to(BASE_DIR).parts):
        if part is not None:
            current /= part
            if create:
                for parent, identity in checked:
                    backup_commit._expect(parent, identity)
                current.mkdir(mode=0o700, exist_ok=True)
        identity = backup_commit._identity(current)
        if not backup_commit._valid_identity(identity, directory=True):
            raise FileNotFoundError() if identity is None else ValueError("invalid deletion record directory")
        if part is not None and os.name != "nt":
            info = current.lstat()
            if stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.geteuid():
                raise ValueError("deletion directory is not private")
        checked.append((current, identity))
    return checked


def signature(row, key, kind):
    key = key.encode("utf-8") if isinstance(key, str) else key
    if not isinstance(key, bytes) or not key:
        raise ValueError("deletion signing key unavailable")
    return hmac.new(key, b"fls-directory-delete-v1:" + kind.encode("ascii") + b":" + _encoded(row), hashlib.sha256).hexdigest()


def _read(kind, identifier, key):
    path = _path(kind, identifier)
    try:
        checked = _parents(path)
        limit = SCOPE_LIMIT if kind == "scope" else RECEIPT_LIMIT
        with os.fdopen(open_receipt(path), "rb") as stream:
            info = os.fstat(stream.fileno())
            # Atomic publication may unlink the valid previous object after we open it.
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1) or info.st_size > limit
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise ValueError("invalid deletion record file")
            raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("oversized deletion record")
        for parent, identity in checked:
            backup_commit._expect(parent, identity)
        row = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(row, dict):
            raise ValueError("invalid deletion record")
        seal = row.pop("signature", None)
        if not _hex(seal) or not hmac.compare_digest(seal, signature(row, key, kind)):
            raise ValueError("invalid deletion signature")
        {"scope": _validate_scope, "checkpoint": _validate_checkpoint, "receipt": _validate_receipt}[kind](row)
        if row["request_id" if kind == "receipt" else "job_id"] != identifier:
            raise ValueError("deletion record identity mismatch")
        return row
    except FileNotFoundError:
        raise DirectoryDeleteRecordError("delete_record_missing", 404) from None
    except DirectoryDeleteRecordError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError, UnicodeError):
        raise DirectoryDeleteRecordError() from None


def _write(kind, row, key):
    try:
        {"scope": _validate_scope, "checkpoint": _validate_checkpoint, "receipt": _validate_receipt}[kind](row)
        raw = _encoded({**row, "signature": signature(row, key, kind)})
        if len(raw) > (SCOPE_LIMIT if kind == "scope" else RECEIPT_LIMIT):
            raise ValueError("oversized deletion record")
        identifier = row["request_id" if kind == "receipt" else "job_id"]
        path = _path(kind, identifier)
        try:
            previous = _read(kind, identifier, key)
        except DirectoryDeleteRecordError as exc:
            if exc.status != 404:
                raise
        else:
            if kind == "scope" or kind == "receipt" and (
                    previous["state"] == "finished" or any(previous[field] != row[field]
                        for field in ("job_id", "action", "intent", "total", "request_id"))
                    or row["deleted"] < previous["deleted"]):
                raise ValueError("immutable deletion record")
            if kind == "checkpoint" and (any(previous[field] != row[field] for field in ("job_id", "revision", "total"))
                    or row["cursor"] < previous["cursor"] or row["cursor"] > previous["cursor"] + 1):
                raise ValueError("deletion progress cannot move backwards or skip entries")
        checked = _parents(path, create=True)
        existing = backup_commit._identity(path)
        if existing is not None and not backup_commit._valid_identity(existing, directory=False):
            raise ValueError("invalid deletion record target")
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=".delete-record-", dir=path.parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            for parent, identity in checked:
                backup_commit._expect(parent, identity)
            backup_commit._expect(path, existing)
            publish_receipt(Path(temporary), path)
            for parent, _identity in reversed(checked):
                backup_commit._sync_directory(parent)
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
    except DirectoryDeleteRecordError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError, UnicodeError):
        raise DirectoryDeleteRecordError() from None


def new_scope(job_id, preview, snapshot):
    return {"version": 1, "job_id": job_id, "path": preview["path"], "revision": preview["revision"],
            "total": preview["total_entries"], "snapshot": snapshot}


def new_checkpoint(scope, request_id):
    return {"version": 1, "job_id": scope["job_id"], "request_id": request_id, "revision": scope["revision"],
            "total": scope["total"], "cursor": 0, "phase": "prepared", "status": "running", "code": "",
            "updated_at": now_str()}


def new_receipt(scope, request_id, action, intent):
    return {"version": 1, "request_id": request_id, "job_id": scope["job_id"], "action": action,
            "intent": intent, "state": "prepared", "status": "unknown", "deleted": 0,
            "total": scope["total"], "code": "interrupted", "updated_at": now_str()}


def public_receipt(row):
    return {key: row[key] for key in ("request_id", "job_id", "action", "status", "deleted", "total", "code")}


def read_scope(job_id, key):
    return _read("scope", job_id, key)


def write_scope(row, key):
    _write("scope", row, key)


def read_checkpoint(job_id, key, *, scope=None):
    row = _read("checkpoint", job_id, key)
    scope = read_scope(job_id, key) if scope is None else scope
    if any(row[field] != scope[field] for field in ("job_id", "revision", "total")):
        raise DirectoryDeleteRecordError()
    return row


def write_checkpoint(row, key):
    _write("checkpoint", row, key)


def read_receipt(request_id, key):
    return _read("receipt", request_id, key)


def write_receipt(row, key):
    _write("receipt", row, key)
