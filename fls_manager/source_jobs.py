"""Durable source requests; observation never dispatches or repairs a job."""

import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import backup_commit, source_update
from .backup_lease import release_process_lease, try_process_lease
from .paths import BASE_DIR
from .receipt_io import open_receipt

STORE = BASE_DIR / ".source-jobs"
LOCK = BASE_DIR / ".source-jobs.lock"
ID = re.compile(r"[a-f0-9]{32}\Z")
MAX_RECORDS = 1000
MAX_BYTES = 16384
STAGES = {"accepted", "checking", "fetching", "refreshed", "switching", "verified",
          "succeeded", "rejected", "unknown"}
STATUSES = {"accepted", "running", "succeeded", "rejected", "unknown"}
MESSAGES = {
    **source_update.MESSAGES,
    "invalid_source_job": "源码维护请求格式无效",
    "source_job_not_found": "未找到原源码维护请求，不能据此确认未执行",
    "source_job_changed": "同一请求标识不能变更维护内容，请查询原请求",
    "source_jobs_busy": "维护记录正在处理，请稍后查询原请求",
    "source_jobs_capacity": "源码维护记录已满，保留现有请求，不能受理新操作",
    "source_jobs_unavailable": "源码维护记录无法核对，请保留原请求标识，勿重复更新",
    "source_start_failed": "后台作业未获执行授权，请查询原请求",
    "source_interrupted": "原作业已中断，执行结果未知，请核对源码和原记录",
}


class SourceJobError(RuntimeError):
    def __init__(self, code="source_jobs_unavailable", status=503):
        super().__init__(MESSAGES[code])
        self.code, self.status = code, status


def _unique(pairs):
    row = {}
    for key, value in pairs:
        if key in row:
            raise ValueError("duplicate source job field")
        row[key] = value
    return row


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _directory(*, create=False):
    if create:
        STORE.mkdir(mode=0o700, exist_ok=True)
        backup_commit._sync_directory(BASE_DIR)
    identity = backup_commit._identity(STORE)
    if identity is not None and identity["kind"] != stat.S_IFDIR:
        raise ValueError("invalid source job directory")
    return identity


@contextmanager
def _transaction(*, write=False):
    fd = None
    try:
        if not write and backup_commit._identity(LOCK) is None:
            if _directory() is not None:
                raise SourceJobError()
            yield False
            return
        deadline = time.monotonic() + 1
        while fd is None:
            fd = try_process_lease(LOCK, create=write, shared=not write)
            if fd is None:
                if time.monotonic() >= deadline:
                    raise SourceJobError("source_jobs_busy")
                time.sleep(0.01)
        yield True
    except SourceJobError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise SourceJobError() from exc
    finally:
        release_process_lease(fd)


def _bytes(path, limit):
    identity = backup_commit._identity(path)
    if identity is None:
        return None
    with os.fdopen(open_receipt(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit
                or (info.st_dev, info.st_ino) != (identity["device"], identity["inode"])):
            raise ValueError("invalid source job file")
        raw = stream.read(limit + 1)
    backup_commit._expect(path, identity)
    if len(raw) > limit:
        raise ValueError("source job exceeds limit")
    return raw


def _key(*, create=False):
    raw = _bytes(STORE / "key", 64)
    if raw is None and create:
        if any(STORE.glob("request-*.json")):
            raise ValueError("missing source job key")
        fd = os.open(STORE / "key", os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        raw = os.urandom(32).hex().encode("ascii")
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        backup_commit._sync_directory(STORE)
    if raw is None or re.fullmatch(rb"[a-f0-9]{64}", raw) is None:
        raise ValueError("invalid source job key")
    return raw


def _validate(row, request_id):
    if (not isinstance(row, dict) or set(row) != {
            "version", "request_id", "action", "expected_head", "target", "gate_id", "base", "storage",
            "status", "error_code", "created_at", "updated_at", "after", "events",
        } or type(row["version"]) is not int or row["version"] != 1 or row["request_id"] != request_id
        or not isinstance(request_id, str) or ID.fullmatch(request_id) is None
        or row["action"] not in ("refresh", "update") or not isinstance(row["status"], str)
        or row["status"] not in STATUSES
        or row["error_code"] not in ("", *MESSAGES)
        or not isinstance(row["gate_id"], str) or ID.fullmatch(row["gate_id"]) is None
        or not isinstance(row["expected_head"], str) or source_update.HASH_RE.fullmatch(row["expected_head"]) is None
        or not isinstance(row["target"], str) or not isinstance(row["after"], str)
        or (row["action"] == "refresh" and row["target"] != "")
        or (row["action"] == "update" and source_update.HASH_RE.fullmatch(row["target"]) is None)
        or row["after"] and source_update.HASH_RE.fullmatch(row["after"]) is None
        or any(type(row[key]) is not int or not 0 <= row[key] <= 253402300799 for key in ("created_at", "updated_at"))
        or row["updated_at"] < row["created_at"] or not isinstance(row["events"], list)
        or not 1 <= len(row["events"]) <= 32
        or not backup_commit._valid_identity(row["base"], directory=True)
        or not backup_commit._valid_identity(row["storage"], directory=True)):
        raise ValueError("invalid source job record")
    previous = row["created_at"]
    for event in row["events"]:
        if (not isinstance(event, dict) or set(event) != {"stage", "at"}
                or not isinstance(event["stage"], str) or event["stage"] not in STAGES
                or type(event["at"]) is not int or not previous <= event["at"] <= row["updated_at"]):
            raise ValueError("invalid source job events")
        previous = event["at"]
    if (row["events"][0] != {"stage": "accepted", "at": row["created_at"]}
            or row["events"][-1]["at"] != row["updated_at"]
            or row["status"] == "succeeded" and (row["after"] != (row["target"] or row["expected_head"]) or row["error_code"])
            or row["status"] != "succeeded" and row["after"]):
        raise ValueError("inconsistent source job result")
    stages = [event["stage"] for event in row["events"]]
    expected = (["accepted", "fetching", "refreshed"] if row["action"] == "refresh" else
                ["accepted", "checking", "fetching", "checking", "switching", "verified"])
    terminal = row["status"] in {"succeeded", "rejected", "unknown"}
    prefix = stages[:-1] if terminal else stages
    if (prefix != expected[:len(prefix)] or not prefix or len(prefix) > len(expected)
            or terminal and stages[-1] != row["status"]
            or row["status"] == "succeeded" and prefix != expected
            or row["status"] == "accepted" and stages != ["accepted"]
            or row["status"] == "running" and len(stages) < 2
            or bool(row["error_code"]) != (row["status"] in {"rejected", "unknown"})):
        raise ValueError("inconsistent source job stages")
    backup_commit._expect(BASE_DIR, row["base"])
    backup_commit._expect(STORE, row["storage"])


def _read(request_id):
    if not isinstance(request_id, str) or ID.fullmatch(request_id) is None:
        raise SourceJobError("invalid_source_job", 400)
    if _directory() is None:
        return None
    raw = _bytes(STORE / ("request-" + request_id + ".json"), MAX_BYTES)
    if raw is None:
        return None
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid source job object")
    signature = row.pop("signature")
    if not isinstance(signature, str) or not hmac.compare_digest(
        signature, hmac.new(_key(), _encoded(row), hashlib.sha256).hexdigest(),
    ):
        raise ValueError("invalid source job signature")
    _validate(row, request_id)
    return row


def _save(row):
    _validate(row, row["request_id"])
    raw = _encoded({**row, "signature": hmac.new(_key(), _encoded(row), hashlib.sha256).hexdigest()})
    if len(raw) > MAX_BYTES:
        raise ValueError("source job exceeds limit")
    fd, temporary = tempfile.mkstemp(prefix=".job-", dir=STORE)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        backup_commit._expect(BASE_DIR, row["base"])
        backup_commit._expect(STORE, row["storage"])
        backup_commit._replace(Path(temporary), STORE / ("request-" + row["request_id"] + ".json"))
        backup_commit._sync_directory(STORE)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _ids():
    if _directory() is None:
        return []
    ids = []
    for count, path in enumerate(STORE.iterdir()):
        if count > MAX_RECORDS * 2 + 1:
            raise ValueError("excessive source job files")
        if path.name == "key" or re.fullmatch(r"owner-[a-f0-9]{32}\.lock", path.name):
            continue
        match = re.fullmatch(r"request-([a-f0-9]{32})\.json", path.name)
        if match is None or len(ids) >= MAX_RECORDS:
            raise ValueError("invalid source job history")
        ids.append(match[1])
    return ids


def _held(path):
    try:
        fd = try_process_lease(path, create=False)
    except FileNotFoundError:
        return False
    active = fd is None
    release_process_lease(fd)
    return active


def _public(row, *, checkpoint=False):
    owner = _held(STORE / ("owner-" + row["request_id"] + ".lock"))
    active = _held(BASE_DIR / ".source-maintenance-gates" / (row["gate_id"] + ".lock"))
    status, error = row["status"], row["error_code"]
    if status in {"accepted", "running"} and not owner:
        status, error = "unknown", "source_interrupted"
    result = {key: row[key] for key in ("request_id", "action", "expected_head", "target", "created_at", "updated_at", "after", "events")} | {
        "status": status, "error_code": error, "message": MESSAGES.get(error, ""),
        "owner_active": owner, "resources_active": active, "runtime_applied": False,
    }
    if checkpoint:
        result["checkpoint"] = {"version": 1, "status": row["status"], "error_code": row["error_code"]}
    return result


def get_job(request_id):
    with _transaction():
        row = _read(request_id)
        if row is None:
            raise SourceJobError("source_job_not_found", 404)
        return _public(row, checkpoint=True)


def list_jobs(*, limit=25, offset=0):
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset <= MAX_RECORDS:
        raise SourceJobError("invalid_source_job", 400)
    with _transaction():
        rows = [_read(request_id) for request_id in _ids()]
        if any(row is None for row in rows):
            raise SourceJobError()
        rows.sort(key=lambda row: (row["created_at"], row["request_id"]), reverse=True)
        return {"items": [_public(row) for row in rows[offset:offset + limit]], "total": len(rows),
                "limit": limit, "offset": offset, "has_more": offset + limit < len(rows)}


def job_log(request_id):
    job = get_job(request_id)
    return {"request_id": job["request_id"], "status": job["status"],
            "events": job["events"], "error_code": job["error_code"], "message": job["message"]}


def _advance(row, stage, *, status="running", error="", after=""):
    with _transaction(write=True):
        if _read(row["request_id"]) != row:
            raise SourceJobError()
        now = max(int(time.time()), row["updated_at"])
        following = dict(row, status=status, error_code=error, after=after, updated_at=now,
                         events=[*row["events"], {"stage": stage, "at": now}])
        _save(following)
        return following


def _worker(row, operation, owner_fd, launch, admission):
    launch.wait()
    if not admission["authorized"]:
        return
    status, error, after = "unknown", "source_interrupted", ""
    try:
        def progress(stage):
            nonlocal row
            row = _advance(row, stage)

        if row["action"] == "refresh":
            source_update.refresh_source(operation=operation, expected_head=row["expected_head"], progress=progress)
            after = row["expected_head"]
        else:
            result = source_update.update_source(row["target"], operation=operation, expected_head=row["expected_head"], progress=progress)
            after = result["after"]
        status, error = "succeeded", ""
    except source_update.SourceUpdateError as exc:
        error = exc.code
        if exc.code in {"source_dirty", "source_index_flags", "source_changed", "source_not_repository", "source_target_missing"}:
            status = "rejected"
    except Exception:
        error = "source_jobs_unavailable"
    finally:
        try:
            operation.__exit__(None, None, None)
        except Exception:
            status, error, after = "unknown", "source_guard_failed", ""
        try:
            _advance(row, status, status=status, error=error, after=after if status == "succeeded" else "")
        except Exception:
            # A missing terminal acknowledgement cannot turn into a replay.
            pass
        finally:
            release_process_lease(owner_fd)


def submit_job(data):
    if (not isinstance(data, dict) or not isinstance(data.get("request_id"), str) or ID.fullmatch(data["request_id"]) is None
            or data.get("action") not in ("refresh", "update")
            or not isinstance(data.get("expected_head"), str) or source_update.HASH_RE.fullmatch(data["expected_head"]) is None
            or set(data) != ({"request_id", "action", "expected_head", "target", "confirm"}
                             if data["action"] == "update" else {"request_id", "action", "expected_head"})
            or data["action"] == "update" and (data["confirm"] is not True or not isinstance(data["target"], str)
                                                 or source_update.HASH_RE.fullmatch(data["target"]) is None)):
        raise SourceJobError("invalid_source_job", 400)
    operation, owner_fd, transferred = None, None, False
    launch, admission = threading.Event(), {"authorized": False}
    try:
        with _transaction(write=True):
            previous = _read(data["request_id"])
            if previous is not None:
                if any(previous[key] != data.get(key, "") for key in ("action", "expected_head", "target")):
                    raise SourceJobError("source_job_changed", 409)
                return _public(previous), False
            ids = _ids()
            for request_id in ids:
                _read(request_id)
            if len(ids) >= MAX_RECORDS:
                raise SourceJobError("source_jobs_capacity", 409)
            operation = source_update.SourceOperation(BASE_DIR)
            try:
                operation.__enter__()
            except source_update.SourceUpdateError as exc:
                operation = None
                raise SourceJobError(exc.code, 409) from exc
            _directory(create=True)
            _key(create=True)
            owner_fd = try_process_lease(STORE / ("owner-" + data["request_id"] + ".lock"), shared=True)
            if owner_fd is None:
                raise SourceJobError()
            now = int(time.time())
            row = {"version": 1, "request_id": data["request_id"], "action": data["action"],
                   "expected_head": data["expected_head"], "target": data.get("target", ""),
                   "gate_id": operation.gate_path.stem, "base": backup_commit._identity(BASE_DIR), "storage": _directory(),
                   "status": "accepted", "error_code": "", "created_at": now, "updated_at": now,
                   "after": "", "events": [{"stage": "accepted", "at": now}]}
            _save(row)
        try:
            thread = threading.Thread(target=_worker, args=(row, operation, owner_fd, launch, admission),
                                      name="fls-about-source-" + row["request_id"][:8], daemon=True)
            thread.start()
        except Exception:
            _advance(row, "rejected", status="rejected", error="source_start_failed")
            raise SourceJobError("source_start_failed")
        admission["authorized"] = transferred = True
        launch.set()
        return get_job(data["request_id"]), True
    finally:
        launch.set()
        if not transferred:
            try:
                if operation is not None:
                    operation.__exit__(None, None, None)
            finally:
                release_process_lease(owner_fd)
