"""Durable virtual-time requests; reads never sample, save or apply time."""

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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import backup_commit
from .backup_lease import release_process_lease, try_process_lease
from .config import config_transaction, normalize_config_data, save_config
from .data_access import directory_access
from .models import TASKS_MUTATION_LOCK
from .network_time import fetch_network_utc_time_supervised
from .paths import BASE_DIR, CONFIG_FILE, DATA_DIR
from .receipt_io import open_receipt
from .storage import read_json

STORE = BASE_DIR / ".time-jobs"
LOCK = BASE_DIR / ".time-jobs.lock"
ID = re.compile(r"[a-f0-9]{32}\Z")
REVISION = re.compile(r"[a-f0-9]{64}\Z")
MAX_RECORDS = 1000
MAX_BYTES = 16384
MESSAGES = {
    "invalid_time_request": "时间请求格式无效，请重新确认输入",
    "time_request_missing": "未找到原时间请求，不能据此确认未执行",
    "time_request_changed": "请求标识已用于其他时间操作，请查询原请求",
    "time_jobs_busy": "时间维护仍在处理，请查询原请求",
    "time_jobs_capacity": "时间请求记录已满，保留原记录，不能受理新操作",
    "time_jobs_unavailable": "时间请求无法核对，请保留原标识，勿重复提交",
    "time_config_changed": "面板配置或目录已变化，请重新读取并确认",
    "time_sample_failed": "网络取时失败或已超时，未保存校准",
    "time_start_failed": "时间作业未获执行授权，请查询原请求",
    "time_interrupted": "原时间作业已中断，请核对保存及调度应用结果",
    "time_apply_failed": "时间配置已保存，调度器尚未确认应用成功",
}


class TimeJobError(RuntimeError):
    def __init__(self, code="time_jobs_unavailable", status=503):
        super().__init__(MESSAGES[code])
        self.code, self.status = code, status


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate time field")
        value[key] = item
    return value


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _input(data):
    if not isinstance(data, dict) or data.get("mode") not in ("beijing", "utc_offset", "custom", "reset", "apply"):
        raise TimeJobError("invalid_time_request", 400)
    fields = {"request_id", "mode", "expected_revision", "confirm"}
    if data["mode"] in ("utc_offset", "custom"):
        fields.add("timezone_offset_hours")
    if data["mode"] == "custom":
        fields.add("custom_time")
    if (set(data) != fields or not isinstance(data["request_id"], str)
            or ID.fullmatch(data["request_id"]) is None or data["confirm"] is not True
            or not isinstance(data["expected_revision"], str) or REVISION.fullmatch(data["expected_revision"]) is None):
        raise TimeJobError("invalid_time_request", 400)
    offset = data.get("timezone_offset_hours", 8 if data["mode"] == "beijing" else 0)
    if type(offset) is not int or not -23 <= offset <= 23:
        raise TimeJobError("invalid_time_request", 400)
    custom = data.get("custom_time", "")
    if data["mode"] == "custom":
        try:
            if not isinstance(custom, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}", custom) is None:
                raise ValueError
            datetime.strptime(custom, "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            raise TimeJobError("invalid_time_request", 400) from None
    return offset, custom


def _snapshot():
    with directory_access():
        cfg = read_json(CONFIG_FILE, {}, strict=True)
        if not isinstance(cfg, dict):
            raise ValueError("invalid time configuration")
        cfg = normalize_config_data(cfg)
        return cfg, hashlib.sha256(_encoded(cfg)).hexdigest(), backup_commit._identity(DATA_DIR)


def current_time():
    cfg, revision, _identity = _snapshot()
    now = datetime.now(timezone.utc)
    offset, delta = cfg["timezone_offset_hours"], cfg["panel_time_offset_seconds"]
    return {"system_utc": now.isoformat(), "panel_time": (now + timedelta(seconds=delta)).astimezone(
        timezone(timedelta(hours=offset))).isoformat(), "timezone_offset_hours": offset,
        "panel_time_offset_seconds": delta, "revision": revision}


def _directory(*, create=False):
    if create:
        STORE.mkdir(mode=0o700, exist_ok=True)
        backup_commit._sync_directory(BASE_DIR)
    identity = backup_commit._identity(STORE)
    if identity is not None and identity["kind"] != stat.S_IFDIR:
        raise ValueError("invalid time job directory")
    return identity


@contextmanager
def _transaction(*, write=False):
    fd = None
    try:
        if not write and backup_commit._identity(LOCK) is None:
            if _directory() is not None:
                raise TimeJobError()
            yield
            return
        deadline = time.monotonic() + 1
        while fd is None:
            fd = try_process_lease(LOCK, create=write, shared=not write)
            if fd is None:
                if time.monotonic() >= deadline:
                    raise TimeJobError("time_jobs_busy")
                time.sleep(0.01)
        yield
    except TimeJobError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise TimeJobError() from exc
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
            raise ValueError("invalid time file")
        raw = stream.read(limit + 1)
    backup_commit._expect(path, identity)
    if len(raw) > limit:
        raise ValueError("time record exceeds limit")
    return raw


def _key(*, create=False):
    raw = _bytes(STORE / "key", 64)
    if raw is None and create:
        if any(STORE.glob("request-*.json")):
            raise ValueError("missing time key")
        fd = os.open(STORE / "key", os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        raw = os.urandom(32).hex().encode("ascii")
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        backup_commit._sync_directory(STORE)
    if raw is None or re.fullmatch(rb"[a-f0-9]{64}", raw) is None:
        raise ValueError("invalid time key")
    return raw


def _validate(row, request_id):
    fields = {"version", "request_id", "mode", "input_revision", "timezone_offset_hours", "custom_time", "fingerprint",
              "base", "storage", "data", "status", "phase", "saved", "apply_status", "saved_revision",
              "timezone_after", "offset_after", "target_revision", "error_code", "created_at", "updated_at"}
    if (not isinstance(row, dict) or set(row) != fields or type(row["version"]) is not int or row["version"] != 1
            or row["request_id"] != request_id or not isinstance(request_id, str) or ID.fullmatch(request_id) is None
            or row["mode"] not in ("beijing", "utc_offset", "custom", "reset", "apply")
            or not all(isinstance(row[key], str) and REVISION.fullmatch(row[key]) for key in ("input_revision", "fingerprint"))
            or type(row["timezone_offset_hours"]) is not int or not -23 <= row["timezone_offset_hours"] <= 23
            or not isinstance(row["custom_time"], str) or len(row["custom_time"]) > 19
            or row["phase"] not in ("accepted", "sampling", "saving", "saved", "applying", "completed", "rejected", "unknown")
            or row["status"] not in ("accepted", "running", "completed", "rejected", "unknown")
            or not (row["saved"] is None or type(row["saved"]) is bool)
            or row["apply_status"] not in ("not_started", "unknown", "succeeded", "failed")
            or not isinstance(row["saved_revision"], str) or row["saved_revision"] and REVISION.fullmatch(row["saved_revision"]) is None
            or not isinstance(row["target_revision"], str) or row["target_revision"] and REVISION.fullmatch(row["target_revision"]) is None
            or row["error_code"] not in ("", *MESSAGES)
            or type(row["timezone_after"]) is not int or not -23 <= row["timezone_after"] <= 23
            or type(row["offset_after"]) is not int
            or any(type(row[key]) is not int or not 0 <= row[key] <= 253402300799 for key in ("created_at", "updated_at"))
            or row["updated_at"] < row["created_at"]
            or any(not backup_commit._valid_identity(row[key], directory=True) for key in ("base", "storage", "data"))):
        raise ValueError("invalid time receipt")
    status = {"accepted": "accepted", "completed": "completed", "rejected": "rejected", "unknown": "unknown"}.get(row["phase"], "running")
    if (row["status"] != status
            or row["phase"] in ("accepted", "sampling", "rejected") and row["saved"] is not False
            or row["phase"] == "saving" and row["saved"] is not None
            or row["phase"] in ("saved", "applying", "completed") and (row["saved"] is not True or not row["saved_revision"])
            or row["phase"] == "completed" and row["apply_status"] not in ("succeeded", "failed")):
        raise ValueError("inconsistent time receipt")
    payload = {"request_id": request_id, "mode": row["mode"], "expected_revision": row["input_revision"], "confirm": True}
    if row["mode"] in ("utc_offset", "custom"):
        payload["timezone_offset_hours"] = row["timezone_offset_hours"]
    if row["mode"] == "custom":
        payload["custom_time"] = row["custom_time"]
    try:
        offset, custom = _input(payload)
    except TimeJobError as exc:
        raise ValueError("invalid persisted time input") from exc
    if (offset != row["timezone_offset_hours"] or custom != row["custom_time"]
            or hashlib.sha256(_encoded(payload)).hexdigest() != row["fingerprint"]
            or row["saved"] is True and not row["saved_revision"]
            or row["phase"] == "saving" and not row["target_revision"]
            or row["saved"] is True and row["mode"] != "apply" and row["target_revision"] != row["saved_revision"]
            or row["apply_status"] in ("succeeded", "failed") and row["phase"] != "completed"
            or row["phase"] in ("rejected", "unknown") and not row["error_code"]):
        raise ValueError("inconsistent time input or result")
    backup_commit._expect(BASE_DIR, row["base"])
    backup_commit._expect(STORE, row["storage"])


def _read(request_id):
    if not isinstance(request_id, str) or ID.fullmatch(request_id) is None:
        raise TimeJobError("invalid_time_request", 400)
    if _directory() is None:
        return None
    raw = _bytes(STORE / ("request-" + request_id + ".json"), MAX_BYTES)
    if raw is None:
        return None
    row = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(row, dict):
        raise ValueError("invalid time object")
    signature = row.pop("signature")
    if not isinstance(signature, str) or not hmac.compare_digest(signature, hmac.new(_key(), _encoded(row), hashlib.sha256).hexdigest()):
        raise ValueError("invalid time signature")
    _validate(row, request_id)
    return row


def _save(row):
    _validate(row, row["request_id"])
    raw = _encoded({**row, "signature": hmac.new(_key(), _encoded(row), hashlib.sha256).hexdigest()})
    if len(raw) > MAX_BYTES:
        raise ValueError("time record exceeds limit")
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
            raise ValueError("excessive time files")
        if path.name == "key" or re.fullmatch(r"owner-[a-f0-9]{32}\.lock", path.name):
            continue
        match = re.fullmatch(r"request-([a-f0-9]{32})\.json", path.name)
        if match is None or len(ids) >= MAX_RECORDS:
            raise ValueError("invalid time history")
        ids.append(match[1])
    return ids


def _held(request_id):
    try:
        fd = try_process_lease(STORE / ("owner-" + request_id + ".lock"), create=False)
    except FileNotFoundError:
        return False
    active = fd is None
    release_process_lease(fd)
    return active


def _public(row):
    owner = _held(row["request_id"])
    result = {key: row[key] for key in ("request_id", "mode", "input_revision", "timezone_offset_hours", "custom_time",
              "status", "phase", "saved", "apply_status", "saved_revision", "timezone_after", "offset_after",
              "error_code", "created_at", "updated_at")}
    if row["status"] in ("accepted", "running") and not owner:
        result.update(status="unknown", error_code="time_interrupted")
        if row["phase"] == "applying":
            result["apply_status"] = "unknown"
    return {**result, "owner_active": owner, "message": MESSAGES.get(result["error_code"], "")}


def get_request(request_id):
    with _transaction():
        row = _read(request_id)
        if row is None:
            raise TimeJobError("time_request_missing", 404)
        return _public(row)


def list_requests(*, limit=25, offset=0):
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset <= MAX_RECORDS:
        raise TimeJobError("invalid_time_request", 400)
    with _transaction():
        rows = [_read(request_id) for request_id in _ids()]
        if any(row is None for row in rows):
            raise TimeJobError()
        rows.sort(key=lambda row: (row["created_at"], row["request_id"]), reverse=True)
        return {"items": [_public(row) for row in rows[offset:offset + limit]], "total": len(rows),
                "limit": limit, "offset": offset, "has_more": offset + limit < len(rows)}


def _advance(row, phase, **updates):
    with _transaction(write=True):
        if _read(row["request_id"]) != row:
            raise TimeJobError()
        status = {"completed": "completed", "rejected": "rejected", "unknown": "unknown"}.get(phase, "running")
        following = {**row, "phase": phase, "status": status, "updated_at": max(int(time.time()), row["updated_at"]), **updates}
        _save(following)
        return following


def _worker(row, owner_fd, launch, admission):
    launch.wait()
    if not admission["authorized"]:
        return
    try:
        sample = None
        if row["mode"] in ("beijing", "utc_offset"):
            row = _advance(row, "sampling")
            try:
                sample = fetch_network_utc_time_supervised()
            except Exception:
                raise TimeJobError("time_sample_failed") from None
        with TASKS_MUTATION_LOCK, config_transaction():
            cfg, revision, identity = _snapshot()
            if revision != row["input_revision"] or identity != row["data"]:
                raise TimeJobError("time_config_changed", 409)
            offset = cfg["timezone_offset_hours"] if row["mode"] in ("reset", "apply") else row["timezone_offset_hours"]
            delta = 0
            if row["mode"] == "custom":
                sample = datetime.strptime(row["custom_time"], "%Y-%m-%dT%H:%M:%S").replace(
                    tzinfo=timezone(timedelta(hours=offset))).astimezone(timezone.utc)
            if sample is not None:
                delta = int((sample - datetime.now(timezone.utc)).total_seconds())
            if row["mode"] != "apply":
                updates = {"timezone_offset_hours": offset, "panel_time_offset_seconds": delta}
                target = hashlib.sha256(_encoded(normalize_config_data({**cfg, **updates}))).hexdigest()
                row = _advance(row, "saving", saved=None, target_revision=target)
                save_config(updates)
                cfg, revision, _identity = _snapshot()
                if revision != target:
                    raise TimeJobError()
                row = _advance(row, "saved", saved=True, saved_revision=revision,
                               timezone_after=cfg["timezone_offset_hours"], offset_after=cfg["panel_time_offset_seconds"])
            else:
                row = _advance(row, "saved", saved=True, saved_revision=revision,
                               timezone_after=cfg["timezone_offset_hours"], offset_after=cfg["panel_time_offset_seconds"])
            row = _advance(row, "applying", apply_status="unknown")
            try:
                from .scheduler import reload_scheduler
                reload_scheduler()
                applied, error = "succeeded", ""
            except Exception:
                applied, error = "failed", "time_apply_failed"
            row = _advance(row, "completed", apply_status=applied, error_code=error)
    except Exception as exc:
        try:
            phase = "rejected" if row["saved"] is False else "unknown"
            _advance(row, phase, error_code=exc.code if isinstance(exc, TimeJobError) else "time_jobs_unavailable")
        except Exception:
            # A lost acknowledgement cannot authorize another save/application.
            pass
    finally:
        release_process_lease(owner_fd)


def submit_request(data):
    offset, custom = _input(data)
    fingerprint = hashlib.sha256(_encoded(data)).hexdigest()
    with _transaction():
        previous = _read(data["request_id"])
        if previous is not None:
            if previous["fingerprint"] != fingerprint:
                raise TimeJobError("time_request_changed", 409)
            return _public(previous), False
    # Snapshot outside the record transaction; the worker checks again before any mutation.
    cfg, revision, identity = _snapshot()
    owner_fd, transferred = None, False
    launch, admission = threading.Event(), {"authorized": False}
    try:
        with _transaction(write=True):
            previous = _read(data["request_id"])
            if previous is not None:
                if previous["fingerprint"] != fingerprint:
                    raise TimeJobError("time_request_changed", 409)
                return _public(previous), False
            if revision != data["expected_revision"]:
                raise TimeJobError("time_config_changed", 409)
            ids = _ids()
            for request_id in ids:
                _read(request_id)
                if _held(request_id):
                    raise TimeJobError("time_jobs_busy", 409)
            if len(ids) >= MAX_RECORDS:
                raise TimeJobError("time_jobs_capacity", 409)
            _directory(create=True)
            _key(create=True)
            owner_fd = try_process_lease(STORE / ("owner-" + data["request_id"] + ".lock"), shared=True)
            if owner_fd is None:
                raise TimeJobError()
            now = int(time.time())
            row = {"version": 1, "request_id": data["request_id"], "mode": data["mode"],
                   "input_revision": revision, "timezone_offset_hours": offset, "custom_time": custom,
                   "fingerprint": fingerprint, "base": backup_commit._identity(BASE_DIR), "storage": _directory(),
                   "data": identity, "status": "accepted", "phase": "accepted", "saved": False,
                   "apply_status": "not_started", "saved_revision": "", "target_revision": "", "timezone_after": cfg["timezone_offset_hours"],
                   "offset_after": cfg["panel_time_offset_seconds"], "error_code": "", "created_at": now, "updated_at": now}
            _save(row)
        try:
            thread = threading.Thread(target=_worker, args=(row, owner_fd, launch, admission),
                                      name="fls-about-time-" + row["request_id"][:8], daemon=True)
            thread.start()
        except Exception:
            _advance(row, "rejected", error_code="time_start_failed")
            raise TimeJobError("time_start_failed") from None
        admission["authorized"] = transferred = True
        launch.set()
        return get_request(data["request_id"]), True
    finally:
        launch.set()
        if not transferred:
            release_process_lease(owner_fd)
