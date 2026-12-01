import hashlib
import json
import math
import re
import threading
import os
import unicodedata
import uuid

from ..paths import DATA_DIR
from ..log_access import open_log_file
from .logs import online_refresh_log_file
from .install_coordination import ONLINE_INSTALL_LOCK, install_receipt_transaction
from .task_import_coordination import (
    ONLINE_TASK_IMPORT_LOCK, TASK_IMPORT_IDENTITIES, task_import_active_ids,
    task_import_receipt_transaction,
)
from .source_coordination import task_link_receipt_transaction
from .refresh_coordination import (
    ONLINE_REFRESH_LOCK, REFRESH_IDENTITIES, refresh_active, refresh_active_ids,
    refresh_action_busy,
)
from ..storage import mutate_json, storage_transaction, write_json
from ..utils import now_str

DEFAULT_ONLINE_SCRIPT_SOURCE = "https://cdn.jsdelivr.net/gh/liyw0205/fls-scripts@main/index.json"
ONLINE_SCRIPT_CACHE_FILE = DATA_DIR / "online_scripts_cache.json"
ONLINE_TASK_LINK_REQUESTS_FILE = DATA_DIR / "online_task_link_requests.json"
ONLINE_TASK_LINK_ACTIVE = set()
ONLINE_TASK_IMPORT_REQUESTS_FILE = DATA_DIR / "online_task_import_requests.json"
ONLINE_TASK_IMPORT_ACTIVE = set()

ONLINE_INSTALL_RUNNING = {}
ONLINE_INSTALL_STOPPING = set()
ONLINE_INSTALL_RETRYING = set()
ONLINE_INSTALL_JOBS_FILE = DATA_DIR / "online_install_jobs.json"
ONLINE_INSTALL_LIMIT = 100
ONLINE_INSTALL_HISTORY_OFFSET_LIMIT = 1_000_000
ONLINE_INSTALL_STATUSES = (
    "准备中", "运行中", "停止中", "停止失败", "超时（停止失败）", "部分完成", "已完成", "失败",
    "超时", "已停止", "启动失败", "结果未知",
)
ONLINE_INSTALL_TIMEOUT_SECONDS = 1800
ONLINE_INSTALL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
ONLINE_REFRESH_STATE_FILE = DATA_DIR / "online_script_refresh.json"
ONLINE_REFRESH_HISTORY_FILE = DATA_DIR / "online_script_refresh_requests.json"
ONLINE_REFRESH_TASK_FAILURES_DIR = DATA_DIR / "online_script_refresh_failures"
ONLINE_REFRESH_TASK_FAILURE_INLINE_LIMIT = 100
ONLINE_REFRESH_TASK_FAILURE_PAGE_LIMIT = 100
ONLINE_REFRESH_TASK_FAILURE_RECORD_LIMIT = 5000
ONLINE_REFRESH_TASK_FAILURE_FILE_LIMIT = 512 * 1024
ONLINE_REFRESH_TASK_FAILURE_TOTAL_LIMIT = 32 * 1024 * 1024


class InstallHistoryLimitError(RuntimeError):
    pass


class TaskImportHistoryFull(RuntimeError):
    pass


class TaskImportReceiptMissing(RuntimeError):
    pass


def _task_import_snapshot(info):
    fields = (
        "request_id", "script_id", "expected_version", "selected_task_indexes",
        "enable_task", "state", "message", "scheduler_reload_error", "updated_at",
    )
    snapshot = {field: info.get(field, "") for field in fields}
    snapshot["archived"] = info.get("archived", False)
    snapshot["archived_at"] = info.get("archived_at", "")
    snapshot["task_count"] = info.get("task_count", 0)
    snapshot["publication_tracking"] = info.get("publication_tracking", False)
    snapshot["task_baseline_captured"] = info.get("task_baseline_captured", False)
    snapshot["task_baseline"] = info.get("task_baseline", "")
    snapshot["publication"] = info.get("publication")
    snapshot["confirmation"] = info.get("confirmation", "")
    snapshot["confirmation_source"] = info.get("confirmation_source", "")
    snapshot["retry_source"] = info.get("retry_source", "")
    snapshot["retry_source_captured"] = info.get("retry_source_captured", bool(snapshot["retry_source"]))
    selected = snapshot["selected_task_indexes"]
    if (
        not isinstance(snapshot["request_id"], str)
        or not re.fullmatch(r"[a-f0-9]{32}", snapshot["request_id"])
        or not isinstance(snapshot["script_id"], str)
        or not isinstance(snapshot["expected_version"], str)
        or not isinstance(selected, list)
        or any(not isinstance(value, str) for value in selected)
        or type(snapshot["enable_task"]) is not bool
        or snapshot["state"] not in ("prepared", "running", "failed", "scheduler_pending", "completed", "unknown")
        or type(snapshot["archived"]) is not bool
        or type(snapshot["task_count"]) is not int or snapshot["task_count"] < 0
        or type(snapshot["publication_tracking"]) is not bool
        or type(snapshot["task_baseline_captured"]) is not bool
        or not isinstance(snapshot["task_baseline"], str)
        or (snapshot["task_baseline"] and not re.fullmatch(r"[a-f0-9]{64}", snapshot["task_baseline"]))
        or (snapshot["task_baseline_captured"] and not snapshot["publication_tracking"])
        or not isinstance(snapshot["archived_at"], str)
        or (snapshot["archived"] and snapshot["state"] not in ("failed", "unknown", "scheduler_pending"))
        or any(not isinstance(snapshot[field], str) for field in ("message", "scheduler_reload_error", "updated_at"))
    ):
        raise RuntimeError("在线任务导入回执损坏，未覆盖原文件")
    publication = snapshot["publication"]
    if (snapshot["confirmation"] not in ("", "published", "not_published")
            or not isinstance(snapshot["confirmation_source"], str)
            or not isinstance(snapshot["retry_source"], str)
            or type(snapshot["retry_source_captured"]) is not bool
            or (snapshot["retry_source_captured"] and not snapshot["publication_tracking"])
            or (snapshot["retry_source"] and not re.fullmatch(r"[a-f0-9]{64}", snapshot["retry_source"]))
            or (snapshot["confirmation_source"] and not re.fullmatch(r"[a-f0-9]{64}", snapshot["confirmation_source"]))):
        raise RuntimeError("在线任务导入确认状态损坏，未覆盖原文件")
    if publication is not None:
        if (not isinstance(publication, dict)
                or type(publication.get("single_task")) is not bool
                or any(not isinstance(publication.get(field), str) or not re.fullmatch(r"[a-f0-9]{64}", publication[field])
                       for field in ("before", "after"))
                or not isinstance(publication.get("before_source"), str)
                or (publication["before_source"] and not re.fullmatch(r"[a-f0-9]{64}", publication["before_source"]))
                or any(not isinstance(publication.get(field), list) or not publication[field]
                       or any(not isinstance(value, str) or not value for value in publication[field])
                       or len(set(publication[field])) != len(publication[field]) for field in ("keys", "task_ids"))
                or len(publication["keys"]) != len(selected)
                or any(not any(key.startswith(f"{snapshot['script_id']}:{index}:") for key in publication["keys"])
                       for index in selected)):
            raise RuntimeError("在线任务导入写入证据损坏，未覆盖原文件")
    if snapshot["confirmation"]:
        baseline_evidence = snapshot["publication_tracking"] and snapshot["task_baseline_captured"]
        missing_before = publication["before_source"] == "" if publication else (
            baseline_evidence and snapshot["task_baseline"] == "")
        if (not publication and not (snapshot["confirmation"] == "not_published" and baseline_evidence)) or (
            not snapshot["confirmation_source"] and not (
                snapshot["confirmation"] == "not_published" and missing_before
            )
        ):
            raise RuntimeError("在线任务导入确认缺少写入证据，未覆盖原文件")
    return snapshot


def _task_import_recovery_info(value, active_ids):
    owner = TASK_IMPORT_IDENTITIES.owners.get(value["request_id"])
    own_recovery = owner is not None and getattr(owner, "recovery_thread", None) == threading.get_ident()
    record = {**value, "active": value["request_id"] in active_ids and not own_recovery}
    record["retry_allowed"] = record["state"] == "failed" and not record["active"] and not record.get("archived")
    if record["retry_allowed"] and record.get("confirmation") == "not_published":
        from .tasks import task_import_retry_matches

        try:
            record["confirmation_stale"] = not task_import_retry_matches(record)
        except Exception as exc:
            record["confirmation_check_error"] = str(exc)
        if record.get("confirmation_stale") or record.get("confirmation_check_error"):
            record["retry_allowed"] = False
    if record["state"] == "scheduler_pending" and record.get("confirmation") == "published":
        from .tasks import task_import_publication_matches

        try:
            if not task_import_publication_matches(record):
                record["confirmation_stale"] = True
        except Exception as exc:
            record["confirmation_check_error"] = str(exc)
    return record


def _task_import_needs_recovery(value, active_ids):
    return (value.get("request_id") in active_ids
            or (not value.get("archived") and value.get("state") != "completed"))


def _prune_task_import_requests(records, current_id, active_ids):
    protected = {key for key, value in records.items() if _task_import_needs_recovery(value, active_ids)}
    protected.add(current_id)
    capacity = 200 - len(active_ids - records.keys())
    if len(protected) > capacity:
        raise TaskImportHistoryFull("待恢复的导入请求已达上限，请先处理或归档原请求；未接受新的导入请求。")
    ordered = sorted(records, key=lambda key: str(records[key].get("updated_at") or ""), reverse=True)
    retained = protected | set([key for key in ordered if key not in protected][:capacity - len(protected)])
    return {key: records[key] for key in ordered if key in retained}


def _read_task_import_requests():
    if ONLINE_TASK_IMPORT_REQUESTS_FILE.is_symlink():
        raise RuntimeError("在线任务导入回执不能是符号链接，未覆盖原文件")
    try:
        raw = ONLINE_TASK_IMPORT_REQUESTS_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"在线任务导入回执损坏，未覆盖原文件：{exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("在线任务导入回执损坏，未覆盖原文件")
    for request_id, value in data.items():
        if request_id != str(request_id) or not isinstance(value, dict) or value.get("request_id") != request_id:
            raise RuntimeError("在线任务导入回执标识损坏，未覆盖原文件")
        _task_import_snapshot(value)
    return data


def _recover_stale_task_imports(data, active_ids, *, only_request_id=None):
    changed = False
    for request_id, value in data.items():
        if only_request_id is not None and request_id != only_request_id:
            continue
        state = value.get("state")
        if state in ("prepared", "running") and request_id not in active_ids:
            value = dict(value)
            value["state"] = "failed" if state == "prepared" else "unknown"
            value["message"] = (
                "导入准备阶段已中断，未写入任务，可继续原导入请求"
                + ("；原诊断：" + value["message"] if value.get("message") else "")
                if state == "prepared"
                else "面板重启或请求中断后无法确认任务是否已导入，请检查原导入结果"
                + ("；原诊断：" + value["message"] if value.get("message") else "")
            )
            value["updated_at"] = now_str()
            data[request_id] = _task_import_snapshot(value)
            changed = True
    return changed


def get_online_task_import_request(request_id, *, binding=None, recover=True):
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        return None
    with ONLINE_TASK_IMPORT_LOCK, task_import_receipt_transaction():
        data = _read_task_import_requests()
        value = data.get(request_id)
        active_ids = task_import_active_ids()
        if not value and request_id in active_ids:
            raise TaskImportReceiptMissing("原导入仍在处理中，但回执暂时缺失；请查询原请求，不能重新提交。")
        if value and binding and any(value.get(field) != expected for field, expected in binding.items()):
            return dict(value)
        if recover and _recover_stale_task_imports(data, active_ids, only_request_id=request_id):
            mutate_json(ONLINE_TASK_IMPORT_REQUESTS_FILE, {}, lambda _: data, strict=True)
        value = data.get(request_id)
        return _task_import_recovery_info(value, active_ids) if value else None


def list_online_task_import_requests(limit=50, script_id="", *, recovery=False, offset=0, with_pagination=False):
    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError("在线任务导入历史数量无效") from exc
    if not 1 <= limit <= 100:
        raise ValueError("在线任务导入历史数量必须在 1 到 100 之间")
    try:
        offset = int(offset)
    except (TypeError, ValueError) as exc:
        raise ValueError("在线任务导入历史起始位置无效") from exc
    if not 0 <= offset <= 200:
        raise ValueError("在线任务导入历史起始位置必须在 0 到 200 之间")
    script_id = str(script_id or "")
    if len(script_id) > 200 or any(unicodedata.category(char) == "Cc" for char in script_id):
        raise ValueError("在线任务导入历史脚本 ID 无效")
    script_id = script_id.strip()
    with ONLINE_TASK_IMPORT_LOCK, task_import_receipt_transaction():
        records = _read_task_import_requests()
        active_ids = task_import_active_ids()
        if _recover_stale_task_imports(records, active_ids):
            mutate_json(ONLINE_TASK_IMPORT_REQUESTS_FILE, {}, lambda _: records, strict=True)
        items = [_task_import_recovery_info(value, active_ids)
                 for value in records.values() if (not script_id or value.get("script_id") == script_id)
                 and (not recovery or _task_import_needs_recovery(value, active_ids))]
        items.sort(key=lambda value: str(value.get("updated_at") or ""), reverse=True)
        page = items[offset:offset + limit]
        if with_pagination:
            return {"items": page, "total": len(items), "offset": offset, "limit": limit,
                    "has_more": offset + limit < len(items)}
        return page


def persist_online_task_import_request(info):
    snapshot = _task_import_snapshot(info)
    # A task mutator saves its evidence while holding the storage lock. Taking
    # the import lock here would invert the archive/confirmation lock order.
    with task_import_receipt_transaction():
        if ONLINE_TASK_IMPORT_REQUESTS_FILE.is_symlink():
            raise RuntimeError("在线任务导入回执不能是符号链接，未覆盖原文件")

        def update(data):
            if not isinstance(data, dict):
                raise RuntimeError("在线任务导入回执损坏，未覆盖原文件")
            for request_id, value in data.items():
                if not isinstance(request_id, str) or not isinstance(value, dict) or value.get("request_id") != request_id:
                    raise RuntimeError("在线任务导入回执标识损坏，未覆盖原文件")
                _task_import_snapshot(value)
            data[snapshot["request_id"]] = snapshot
            return _prune_task_import_requests(data, snapshot["request_id"], task_import_active_ids())

        mutate_json(ONLINE_TASK_IMPORT_REQUESTS_FILE, {}, update, strict=True)


def claim_online_task_import_request(info):
    """Reserve an import request; only failed requests may be explicitly retried."""
    snapshot = _task_import_snapshot(info)
    observed = {}
    with ONLINE_TASK_IMPORT_LOCK, task_import_receipt_transaction():
        active_ids = task_import_active_ids()
        if ONLINE_TASK_IMPORT_REQUESTS_FILE.is_symlink():
            raise RuntimeError("在线任务导入回执不能是符号链接，未覆盖原文件")

        def update(data):
            data = dict(data) if isinstance(data, dict) else data
            if not isinstance(data, dict):
                raise RuntimeError("在线任务导入回执损坏，未覆盖原文件")
            for request_id, value in data.items():
                if not isinstance(request_id, str) or not isinstance(value, dict) or value.get("request_id") != request_id:
                    raise RuntimeError("在线任务导入回执标识损坏，未覆盖原文件")
                _task_import_snapshot(value)
            current = data.get(snapshot["request_id"])
            from ..online_task_actions import guard_legacy_submission, recorded_submission
            guard_legacy_submission(snapshot["request_id"])
            if current and recorded_submission(snapshot["request_id"]):
                observed["value"] = dict(current)
                return None
            if not current and snapshot["request_id"] in active_ids:
                raise TaskImportReceiptMissing("原导入仍在处理中，但回执暂时缺失；请查询原请求，不能重新提交。")
            if current and (current.get("state") != "failed" or current.get("archived")
                            or snapshot["request_id"] in active_ids):
                observed["value"] = {**current, "active": snapshot["request_id"] in active_ids}
                return None
            if current and any(current.get(field) != snapshot.get(field) for field in ("script_id", "expected_version", "selected_task_indexes", "enable_task")):
                observed["value"] = dict(current)
                return None
            if current and current.get("confirmation") == "not_published":
                recovery = _task_import_recovery_info(current, active_ids)
                if not recovery["retry_allowed"]:
                    observed["value"] = recovery
                    return None
                snapshot["retry_source"] = current["confirmation_source"]
                snapshot["retry_source_captured"] = True
            data[snapshot["request_id"]] = snapshot
            observed["value"] = None
            retained = _prune_task_import_requests(data, snapshot["request_id"], active_ids)
            owner = TASK_IMPORT_IDENTITIES.claim(snapshot["request_id"])
            owner.execution_thread = threading.get_ident()
            observed["owner"] = owner
            return retained

        try:
            mutate_json(ONLINE_TASK_IMPORT_REQUESTS_FILE, {}, update, strict=True)
        except BaseException:
            if "owner" in observed:
                observed["owner"].close()
            raise
        if observed.get("value") is None:
            ONLINE_TASK_IMPORT_ACTIVE.add(snapshot["request_id"])
            info.update(snapshot)
    return observed.get("value")

def _refresh_task_failure_digest(items):
    payload = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def online_refresh_task_link_request_id(request_id, script_id):
    if (not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id)
            or not isinstance(script_id, str) or not script_id):
        raise ValueError("在线脚本源失败项身份无效")
    return hashlib.sha256(f"{request_id}\0{script_id}".encode("utf-8")).hexdigest()[:32]


ONLINE_REFRESH_STATE = {
    "id": "",
    "request_id": "",
    "proxy_id": "",
    "running": False,
    "status": "",
    "message": "",
    "error": "",
    "cache_published": False,
    "task_link_failures": [],
    "task_link_failure_count": 0,
    "task_link_failure_digest": _refresh_task_failure_digest([]),
    "updated_at": "",
    "log_file": "",
    "retry_of": "",
    "expected_cache_fingerprint": "",
    "published_cache_fingerprint": "",
    "source_fingerprint": "",
    "confirmation": "",
    "confirmation_fingerprint": "",
}


def _refresh_snapshot(info):
    fields = (
        "id", "request_id", "proxy_id", "running", "status", "message", "error", "cache_published",
        "task_link_failures", "task_link_failure_count", "task_link_failure_digest",
        "updated_at", "log_file", "retry_of", "expected_cache_fingerprint",
        "published_cache_fingerprint", "source_fingerprint", "confirmation", "confirmation_fingerprint",
    )
    task_link_failures = info.get("task_link_failures", [])
    defaults = {
        "request_id": "",
        "proxy_id": "",
        "running": False,
        "cache_published": False,
        "task_link_failures": [],
        "task_link_failure_count": len(task_link_failures) if isinstance(task_link_failures, list) else 0,
        "task_link_failure_digest": _refresh_task_failure_digest(task_link_failures)
        if isinstance(task_link_failures, list) else _refresh_task_failure_digest([]),
        "retry_of": "",
        "expected_cache_fingerprint": "",
        "published_cache_fingerprint": "",
        "source_fingerprint": "",
        "confirmation": "",
        "confirmation_fingerprint": "",
    }
    return {
        field: info.get(field, defaults.get(field, ""))
        for field in fields
    }


def _validate_refresh_snapshot(info):
    snapshot = _refresh_snapshot(info)
    if (
        type(snapshot["running"]) is not bool
        or type(snapshot["cache_published"]) is not bool
        or any(not isinstance(snapshot[field], str) for field in ("id", "request_id", "proxy_id", "status", "message", "error", "updated_at", "log_file", "retry_of", "expected_cache_fingerprint", "published_cache_fingerprint", "source_fingerprint", "confirmation", "confirmation_fingerprint"))
        or (snapshot["request_id"] and not re.fullmatch(r"[a-f0-9]{32}", snapshot["request_id"]))
        or (snapshot["retry_of"] and not re.fullmatch(r"[a-f0-9]{32}", snapshot["retry_of"]))
        or (snapshot["expected_cache_fingerprint"] and not re.fullmatch(r"[a-f0-9]{64}", snapshot["expected_cache_fingerprint"]))
        or (snapshot["published_cache_fingerprint"] and not re.fullmatch(r"[a-f0-9]{64}", snapshot["published_cache_fingerprint"]))
        or (snapshot["source_fingerprint"] and not re.fullmatch(r"[a-f0-9]{64}", snapshot["source_fingerprint"]))
        or (snapshot["confirmation_fingerprint"] and not re.fullmatch(r"[a-f0-9]{64}", snapshot["confirmation_fingerprint"]))
        or snapshot["confirmation"] not in ("", "published", "not_published")
    ):
        raise RuntimeError("在线脚本源同步状态损坏，未覆盖原文件")
    if len(snapshot["proxy_id"]) > 200:
        raise RuntimeError("在线脚本源同步状态损坏，未覆盖原文件")
    failures = snapshot["task_link_failures"]
    if (not isinstance(failures, list)
        or not isinstance(snapshot["task_link_failure_count"], int)
        or isinstance(snapshot["task_link_failure_count"], bool)
        or snapshot["task_link_failure_count"] > ONLINE_REFRESH_TASK_FAILURE_RECORD_LIMIT
        or snapshot["task_link_failure_count"] < len(failures)
        or not isinstance(snapshot["task_link_failure_digest"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", snapshot["task_link_failure_digest"])):
        raise RuntimeError("在线脚本源同步失败明细摘要损坏，未覆盖原文件")
    if snapshot["task_link_failure_count"] > len(failures) and len(failures) != ONLINE_REFRESH_TASK_FAILURE_INLINE_LIMIT:
        raise RuntimeError("在线脚本源同步失败明细首屏不完整，未覆盖原文件")
    if snapshot["task_link_failure_count"] == len(failures) and snapshot["task_link_failure_digest"] != _refresh_task_failure_digest(failures):
        raise RuntimeError("在线脚本源同步失败明细摘要不一致，未覆盖原文件")
    if len(failures) > ONLINE_REFRESH_TASK_FAILURE_INLINE_LIMIT or any(
        not isinstance(item, dict)
        or not isinstance(item.get("script_id"), str)
        or not isinstance(item.get("name"), str)
        or not isinstance(item.get("task_link"), str)
        or not isinstance(item.get("error"), str)
        or ("proxy_id" in item and not isinstance(item.get("proxy_id"), str))
        or (item.get("task_link_request_id") and not re.fullmatch(r"[a-f0-9]{32}", item["task_link_request_id"]))
        for item in failures
    ):
        raise RuntimeError("在线脚本源同步状态损坏，未覆盖原文件")
    for item in failures:
        if any(len(item.get(field, "")) > 1000 for field in ("script_id", "name", "task_link", "error", "proxy_id")):
            raise RuntimeError("在线脚本源同步状态损坏，未覆盖原文件")
    return snapshot


class OnlineRefreshTaskFailureLimit(RuntimeError):
    pass


def _validate_online_refresh_task_failures(items):
    if not isinstance(items, list) or len(items) > ONLINE_REFRESH_TASK_FAILURE_RECORD_LIMIT:
        raise OnlineRefreshTaskFailureLimit(
            f"单次刷新失败源明细最多保存 {ONLINE_REFRESH_TASK_FAILURE_RECORD_LIMIT} 项，未发布缓存"
        )
    for item in items:
        if (
            not isinstance(item, dict)
            or any(not isinstance(item.get(field, ""), str) for field in ("script_id", "name", "task_link", "error", "proxy_id", "task_link_request_id"))
            or not item.get("script_id")
            or any(len(item.get(field, "")) > 1000 for field in ("script_id", "name", "task_link", "error", "proxy_id"))
            or (item.get("task_link_request_id") and not re.fullmatch(r"[a-f0-9]{32}", item["task_link_request_id"]))
        ):
            raise RuntimeError("在线脚本源同步失败明细结构损坏，未覆盖原文件")
    return [dict(item) for item in items]


def _online_refresh_task_failures_path(request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ValueError("在线脚本源刷新请求标识无效")
    return ONLINE_REFRESH_TASK_FAILURES_DIR / f"{request_id}.json"


def _online_refresh_task_recoveries_path(request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ValueError("在线脚本源刷新请求标识无效")
    return ONLINE_REFRESH_TASK_FAILURES_DIR / f"{request_id}.recovery.json"


def _online_refresh_task_recoveries_backup_path(request_id):
    return _online_refresh_task_recoveries_path(request_id).with_name(f"{request_id}.recovery.bak.json")


class _OnlineRefreshRecoveries(dict):
    def __init__(self, *args, generation=0, repaired=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.generation = generation
        self.repaired = repaired


def _read_online_refresh_task_failures_file(request_id):
    if ONLINE_REFRESH_TASK_FAILURES_DIR.is_symlink():
        raise RuntimeError("在线脚本源失败明细目录不能是符号链接")
    path = _online_refresh_task_failures_path(request_id)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise RuntimeError("在线脚本源失败明细必须是普通文件")
    try:
        if path.stat().st_size > ONLINE_REFRESH_TASK_FAILURE_FILE_LIMIT:
            raise RuntimeError("在线脚本源失败明细文件超过安全上限")
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"在线脚本源失败明细损坏：{exc}") from exc
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or value.get("request_id") != request_id
        or type(value.get("count")) is not int
        or not isinstance(value.get("digest"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", value["digest"])
    ):
        raise RuntimeError("在线脚本源失败明细结构损坏")
    items = _validate_online_refresh_task_failures(value.get("items"))
    if value["count"] != len(items) or value["digest"] != _refresh_task_failure_digest(items):
        raise RuntimeError("在线脚本源失败明细数量或摘要不一致")
    return {"request_id": request_id, "count": len(items), "digest": value["digest"], "items": items}


def _decode_online_refresh_task_recoveries_file(path, request_id):
    if not path.exists():
        return None
    if not path.is_file():
        raise RuntimeError("在线脚本源失败恢复状态必须是普通文件")
    try:
        if path.stat().st_size > ONLINE_REFRESH_TASK_FAILURE_FILE_LIMIT:
            raise RuntimeError("在线脚本源失败恢复状态文件超过安全上限")
        value = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"error": str(exc)}
    if (not isinstance(value, dict) or value.get("version") != 1
            or value.get("request_id") != request_id or not isinstance(value.get("items"), dict)
            or ("generation" in value and (type(value["generation"]) is not int or value["generation"] < 0))):
        return {"error": "在线脚本源失败恢复状态结构损坏"}
    result = {}
    for script_id, item in value["items"].items():
        if (not isinstance(script_id, str) or not script_id or len(script_id) > 200
                or not isinstance(item, dict) or item.get("state") != "completed"
                or item.get("request_id") != online_refresh_task_link_request_id(request_id, script_id)
                or not isinstance(item.get("proxy_id"), str) or len(item["proxy_id"]) > 200
                or type(item.get("added")) is not int or type(item.get("total")) is not int
                or item["added"] < 0 or item["total"] < 0
                or not isinstance(item.get("updated_at"), str)):
            return {"error": "在线脚本源失败恢复状态记录损坏"}
        result[script_id] = dict(item)
    return {"items": result, "generation": value.get("generation", 0)}


def _write_online_refresh_task_recoveries_file(request_id, recoveries, generation):
    if ONLINE_REFRESH_TASK_FAILURES_DIR.is_symlink():
        raise RuntimeError("在线脚本源失败明细目录不能是符号链接")
    ONLINE_REFRESH_TASK_FAILURES_DIR.mkdir(parents=True, exist_ok=True)
    primary = _online_refresh_task_recoveries_path(request_id)
    backup = _online_refresh_task_recoveries_backup_path(request_id)
    if any(path.is_symlink() or (path.exists() and not path.is_file()) for path in (primary, backup)):
        raise RuntimeError("在线脚本源失败恢复状态必须是普通文件")
    payload = json.dumps({
        "version": 1,
        "generation": generation,
        "request_id": request_id,
        "items": recoveries,
    }, ensure_ascii=False, separators=(",", ":")) + "\n"
    encoded_size = len(payload.encode("utf-8"))
    if encoded_size > ONLINE_REFRESH_TASK_FAILURE_FILE_LIMIT:
        raise OnlineRefreshTaskFailureLimit("在线脚本源失败恢复状态超过安全上限")
    total_size = 0
    for candidate in ONLINE_REFRESH_TASK_FAILURES_DIR.iterdir():
        if candidate.is_symlink() or not candidate.is_file():
            raise RuntimeError("在线脚本源失败明细目录包含非普通文件")
        match = re.fullmatch(r"([a-f0-9]{32})(?:\.recovery(?:\.bak)?|)\.json", candidate.name)
        if match and match.group(1) not in {request_id}:
            total_size += candidate.stat().st_size
        elif candidate not in (primary, backup):
            total_size += candidate.stat().st_size
    if total_size + encoded_size * 2 > ONLINE_REFRESH_TASK_FAILURE_TOTAL_LIMIT:
        raise OnlineRefreshTaskFailureLimit("在线脚本源失败明细存储已达安全上限")

    def publish(path):
        temp = path.with_name(
            f".{request_id}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.recovery.tmp"
        )
        try:
            temp.write_text(payload, encoding="utf-8")
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    publish(backup)
    publish(primary)


def _read_online_refresh_task_recoveries_file(request_id):
    if ONLINE_REFRESH_TASK_FAILURES_DIR.is_symlink():
        raise RuntimeError("在线脚本源失败明细目录不能是符号链接")
    primary = _online_refresh_task_recoveries_path(request_id)
    backup = _online_refresh_task_recoveries_backup_path(request_id)
    if primary.is_symlink() or backup.is_symlink():
        raise RuntimeError("在线脚本源失败恢复状态不能是符号链接")
    candidates = [
        _decode_online_refresh_task_recoveries_file(path, request_id)
        for path in (primary, backup)
    ]
    valid = [candidate for candidate in candidates if candidate and "items" in candidate]
    invalid = [candidate["error"] for candidate in candidates if candidate and "error" in candidate]
    if not valid:
        if invalid:
            raise RuntimeError("在线脚本源失败恢复状态副本均无效：" + "；".join(invalid))
        return _OnlineRefreshRecoveries()

    generation = max(candidate["generation"] for candidate in valid)
    newest = [candidate for candidate in valid if candidate["generation"] == generation]
    if any(candidate["items"] != newest[0]["items"] for candidate in newest[1:]):
        raise RuntimeError("在线脚本源失败恢复状态同代副本冲突")
    selected = newest[0]["items"]
    repaired = (
        len(valid) != 2 or len(invalid) > 0
        or any(candidate["generation"] != generation or candidate["items"] != selected for candidate in valid)
    )
    if repaired:
        _write_online_refresh_task_recoveries_file(request_id, selected, generation)
    return _OnlineRefreshRecoveries(selected, generation=generation, repaired=repaired)


def _online_refresh_failure_items_for_request_unlocked(request_id):
    stored = _read_online_refresh_task_failures_file(request_id)
    if stored:
        return stored["items"]
    current = _read_online_refresh_file()
    if current.get("request_id") == request_id:
        info = current
    else:
        info = _read_online_refresh_history_file().get(request_id)
    if not isinstance(info, dict):
        return []
    snapshot = _validate_refresh_snapshot(info)
    failures = snapshot["task_link_failures"]
    if snapshot["task_link_failure_count"] > len(failures):
        raise RuntimeError("原刷新失败源明细缺失，不能确认恢复绑定")
    return failures


def _write_online_refresh_task_failures_file(request_id, items, digest, retained_request_ids):
    if not items:
        return
    if ONLINE_REFRESH_TASK_FAILURES_DIR.is_symlink():
        raise RuntimeError("在线脚本源失败明细目录不能是符号链接")
    ONLINE_REFRESH_TASK_FAILURES_DIR.mkdir(parents=True, exist_ok=True)
    path = _online_refresh_task_failures_path(request_id)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise RuntimeError("在线脚本源失败明细必须是普通文件")
    payload = json.dumps({
        "version": 1,
        "request_id": request_id,
        "count": len(items),
        "digest": digest,
        "items": items,
    }, ensure_ascii=False, separators=(",", ":")) + "\n"
    encoded_size = len(payload.encode("utf-8"))
    if encoded_size > ONLINE_REFRESH_TASK_FAILURE_FILE_LIMIT:
        raise OnlineRefreshTaskFailureLimit("在线脚本源失败明细文件超过安全上限，未发布缓存")
    total_size = 0
    for candidate in ONLINE_REFRESH_TASK_FAILURES_DIR.iterdir():
        if candidate.is_symlink() or not candidate.is_file():
            raise RuntimeError("在线脚本源失败明细目录包含非普通文件")
        match = re.fullmatch(r"([a-f0-9]{32})(?:\.recovery(?:\.bak)?|)\.json", candidate.name)
        if match and match.group(1) not in retained_request_ids:
            continue
        if candidate != path:
            total_size += candidate.stat().st_size
    if total_size + encoded_size > ONLINE_REFRESH_TASK_FAILURE_TOTAL_LIMIT:
        raise OnlineRefreshTaskFailureLimit("在线脚本源失败明细存储已达安全上限，未发布缓存")
    temp = path.with_name(f".{request_id}.{threading.get_ident()}.tmp")
    try:
        temp.write_text(payload, encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _prune_online_refresh_task_failures_files(retained_request_ids):
    if not ONLINE_REFRESH_TASK_FAILURES_DIR.exists() and not ONLINE_REFRESH_TASK_FAILURES_DIR.is_symlink():
        return
    if ONLINE_REFRESH_TASK_FAILURES_DIR.is_symlink() or not ONLINE_REFRESH_TASK_FAILURES_DIR.is_dir():
        raise RuntimeError("在线脚本源失败明细目录结构损坏")
    for path in ONLINE_REFRESH_TASK_FAILURES_DIR.iterdir():
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("在线脚本源失败明细目录包含非普通文件")
        if (re.fullmatch(r"\.[a-f0-9]{32}\.[0-9]+\.tmp", path.name)
                or re.fullmatch(r"\.[a-f0-9]{32}\.[0-9]+(?:\.[0-9]+)?(?:\.[a-f0-9]{32})?\.recovery\.tmp", path.name)):
            path.unlink()
            continue
        match = re.fullmatch(r"([a-f0-9]{32})\.json", path.name)
        recovery_match = re.fullmatch(r"([a-f0-9]{32})\.recovery(?:\.bak)?\.json", path.name)
        if not match and not recovery_match:
            raise RuntimeError("在线脚本源失败明细目录包含未知文件")
        request_id = (match or recovery_match).group(1)
        if request_id not in retained_request_ids:
            path.unlink()


def _read_online_refresh_file():
    with storage_transaction():
        if ONLINE_REFRESH_STATE_FILE.is_symlink() or (ONLINE_REFRESH_STATE_FILE.exists() and not ONLINE_REFRESH_STATE_FILE.is_file()):
            raise RuntimeError("在线脚本源同步状态必须是普通文件，未覆盖原文件")
        try:
            raw = ONLINE_REFRESH_STATE_FILE.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"在线脚本源同步状态损坏，未覆盖原文件：{exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("在线脚本源同步状态损坏，未覆盖原文件：根节点必须是对象")
        return _validate_refresh_snapshot(data)


def _read_online_refresh_history_file():
    if ONLINE_REFRESH_HISTORY_FILE.is_symlink() or (ONLINE_REFRESH_HISTORY_FILE.exists() and not ONLINE_REFRESH_HISTORY_FILE.is_file()):
        raise RuntimeError("在线脚本源刷新历史必须是普通文件，未覆盖原文件")
    try:
        raw = ONLINE_REFRESH_HISTORY_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"在线脚本源刷新历史损坏，未覆盖原文件：{exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("在线脚本源刷新历史损坏，未覆盖原文件：根节点必须是对象")
    for request_id, value in data.items():
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise RuntimeError("在线脚本源刷新历史标识损坏，未覆盖原文件")
        if not isinstance(value, dict) or value.get("request_id") != request_id:
            raise RuntimeError("在线脚本源刷新历史标识不一致，未覆盖原文件")
        _validate_refresh_snapshot(value)
    return data


ONLINE_REFRESH_HISTORY_LIMIT = 200


class OnlineRefreshHistoryFull(RuntimeError):
    pass


class OnlineRefreshHistoryChanged(RuntimeError):
    def __init__(self, snapshot, total, request_missing=False):
        super().__init__("在线脚本源刷新历史在翻页期间发生变化，请重新读取第一页")
        self.snapshot = snapshot
        self.total = total
        self.request_missing = bool(request_missing)


class OnlineRefreshHistoryPageOutOfRange(ValueError):
    def __init__(self, total, snapshot):
        super().__init__("刷新历史页码超出当前保留范围")
        self.total = total
        self.snapshot = snapshot


def _prune_online_refresh_history(history, current_request_id):
    active_ids = refresh_active_ids()
    missing = active_ids - set(history)
    if len(history) + len(missing) > ONLINE_REFRESH_HISTORY_LIMIT and missing:
        raise OnlineRefreshHistoryFull("仍有活动刷新缺少回执，未裁剪历史或启动新的同步")
    neighbours = {request_id: set() for request_id in history}
    for request_id, info in history.items():
        parent = info.get("retry_of")
        if parent in neighbours:
            neighbours[request_id].add(parent)
            neighbours[parent].add(request_id)

    components = []
    unseen = set(history)
    while unseen:
        first = unseen.pop()
        component = {first}
        pending = [first]
        while pending:
            request_id = pending.pop()
            for adjacent in neighbours[request_id] & unseen:
                unseen.remove(adjacent)
                component.add(adjacent)
                pending.append(adjacent)
        components.append(component)

    current = next((component for component in components if current_request_id in component), None)
    if current is not None and len(current) > ONLINE_REFRESH_HISTORY_LIMIT:
        raise OnlineRefreshHistoryFull(
            "在线脚本源刷新重试链已达到 200 条历史上限；未启动此次重试。"
            "请检查原日志后，从刷新状态明确发起新的完整同步。"
        )

    def component_key(component):
        running = any(history[request_id].get("running") is True or request_id in active_ids for request_id in component)
        linked = any(history[request_id].get("retry_of") for request_id in component) or any(
            neighbours[request_id] for request_id in component
        )
        latest = max(str(history[request_id].get("updated_at") or "") for request_id in component)
        return (component is current, running, linked, latest)

    components.sort(key=component_key, reverse=True)
    retained = set()
    for component in components:
        if len(retained) + len(component) + len(missing) > ONLINE_REFRESH_HISTORY_LIMIT:
            if component is current or any(history[request_id].get("running") or request_id in active_ids for request_id in component):
                raise OnlineRefreshHistoryFull(
                    "在线脚本源刷新历史已满，仍有活动请求无法安全裁剪；未启动新的同步。"
                )
            continue
        retained.update(component)
    return {request_id: history[request_id] for request_id in history if request_id in retained}


class RefreshPublicationError(RuntimeError):
    def __init__(self, error, published_snapshot=None):
        super().__init__(str(error))
        self.published_snapshot = published_snapshot


def _publish_refresh_history(history):
    temp = ONLINE_REFRESH_HISTORY_FILE.with_name(
        f".{ONLINE_REFRESH_HISTORY_FILE.name}.{threading.get_ident()}.tmp"
    )
    try:
        temp.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, ONLINE_REFRESH_HISTORY_FILE)
    finally:
        temp.unlink(missing_ok=True)


def persist_online_refresh(info):
    if not isinstance(info, dict):
        raise RuntimeError("在线脚本源同步状态结构损坏，未覆盖原文件")
    with ONLINE_REFRESH_LOCK:
        if ONLINE_REFRESH_STATE_FILE.is_symlink():
            raise RuntimeError("在线脚本源同步状态文件不能是符号链接")
        if ONLINE_REFRESH_HISTORY_FILE.is_symlink():
            raise RuntimeError("在线脚本源刷新历史不能是符号链接")
        previous_snapshot = _read_online_refresh_file()
        history = _read_online_refresh_history_file()
        ONLINE_REFRESH_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        request_id = str(info.get("request_id") or "")
        failures = info.get("task_link_failures", [])
        if not isinstance(failures, list):
            raise RuntimeError("在线脚本源同步失败明细结构损坏，未覆盖原文件")
        declared_count = info.get("task_link_failure_count", len(failures))
        declared_digest = info.get("task_link_failure_digest", "")
        if type(declared_count) is not int or declared_count < 0:
            raise RuntimeError("在线脚本源同步失败明细数量损坏，未覆盖原文件")
        if declared_count > len(failures):
            if not re.fullmatch(r"[a-f0-9]{32}", request_id):
                raise RuntimeError("在线脚本源失败明细缺少刷新请求身份")
            stored_failures = _read_online_refresh_task_failures_file(request_id)
            if (
                not stored_failures
                or stored_failures["count"] != declared_count
                or stored_failures["digest"] != declared_digest
                or failures != stored_failures["items"][:ONLINE_REFRESH_TASK_FAILURE_INLINE_LIMIT]
            ):
                raise RuntimeError("在线脚本源失败明细未持久化或与状态摘要不一致")
            all_failures = stored_failures["items"]
        else:
            all_failures = _validate_online_refresh_task_failures(failures)
            if declared_count == len(all_failures) and declared_digest and declared_digest != _refresh_task_failure_digest(all_failures):
                raise RuntimeError("在线脚本源同步失败明细摘要不一致，未覆盖原文件")
        if declared_count < len(all_failures):
            # A worker may add its first failures while carrying an older empty summary in memory.
            declared_count = len(all_failures)
        if len(all_failures) > ONLINE_REFRESH_TASK_FAILURE_INLINE_LIMIT and not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise RuntimeError("在线脚本源失败明细超过首屏上限且缺少刷新请求身份")
        all_failures = _validate_online_refresh_task_failures(all_failures)
        failure_digest = _refresh_task_failure_digest(all_failures)
        snapshot_data = dict(info)
        snapshot_data.update({
            "task_link_failures": all_failures[:ONLINE_REFRESH_TASK_FAILURE_INLINE_LIMIT],
            "task_link_failure_count": len(all_failures),
            "task_link_failure_digest": failure_digest,
        })
        snapshot = _validate_refresh_snapshot(snapshot_data)

        previous_id = previous_snapshot.get("request_id")
        publish_history_first = bool(previous_id and history.get(previous_id) != previous_snapshot)
        for candidate in (previous_snapshot, snapshot):
            if candidate.get("request_id"):
                history[candidate["request_id"]] = candidate
        if snapshot["request_id"]:
            history = _prune_online_refresh_history(history, snapshot["request_id"])

        # Preserve any files reachable from the currently durable receipt set; remove only orphans.
        durable_ids = set(history)
        if previous_snapshot.get("request_id"):
            durable_ids.add(previous_snapshot["request_id"])
        memory_request_id = str(ONLINE_REFRESH_STATE.get("request_id") or "")
        if re.fullmatch(r"[a-f0-9]{32}", memory_request_id):
            durable_ids.add(memory_request_id)
        _prune_online_refresh_task_failures_files(durable_ids)

        if all_failures and re.fullmatch(r"[a-f0-9]{32}", request_id):
            _write_online_refresh_task_failures_file(
                request_id, all_failures, failure_digest, set(history) | {request_id},
            )
        temp = ONLINE_REFRESH_STATE_FILE.with_name(
            f".{ONLINE_REFRESH_STATE_FILE.name}.{threading.get_ident()}.tmp"
        )
        history_temp = ONLINE_REFRESH_HISTORY_FILE.with_name(
            f".{ONLINE_REFRESH_HISTORY_FILE.name}.{threading.get_ident()}.tmp"
        )
        try:
            try:
                if publish_history_first:
                    # Publish the bounded complete history before replacing its current-state pointer.
                    _publish_refresh_history(history)
                temp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
                history_temp.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(temp, ONLINE_REFRESH_STATE_FILE)
                os.replace(history_temp, ONLINE_REFRESH_HISTORY_FILE)
                _prune_online_refresh_task_failures_files(set(history))
            finally:
                temp.unlink(missing_ok=True)
                history_temp.unlink(missing_ok=True)
        except OnlineRefreshHistoryFull:
            raise
        except Exception as exc:
            try:
                published = snapshot if _read_online_refresh_file() == snapshot else None
            except Exception:
                published = None
            raise RefreshPublicationError(exc, published) from exc
    return snapshot


def update_online_refresh_state(_expected_id="", **updates):
    with ONLINE_REFRESH_LOCK:
        previous = dict(ONLINE_REFRESH_STATE)
        disk = _read_online_refresh_file()
        if _expected_id and disk.get("id") != _expected_id:
            raise RuntimeError("刷新身份已变化，未覆盖新的刷新回执")
        if disk and disk.get("id") == previous.get("id"):
            ONLINE_REFRESH_STATE.clear()
            ONLINE_REFRESH_STATE.update(disk)
            if previous.get("persistence_error"):
                ONLINE_REFRESH_STATE["persistence_error"] = previous["persistence_error"]
        ONLINE_REFRESH_STATE.update(updates)
        try:
            snapshot = persist_online_refresh(ONLINE_REFRESH_STATE)
        except Exception as exc:
            ONLINE_REFRESH_STATE.clear()
            ONLINE_REFRESH_STATE.update(getattr(exc, "published_snapshot", None) or previous)
            if getattr(exc, "published_snapshot", None):
                ONLINE_REFRESH_STATE["persistence_error"] = str(exc)
                ONLINE_REFRESH_STATE["_diagnostic_disk"] = dict(exc.published_snapshot)
            raise
        ONLINE_REFRESH_STATE.clear()
        ONLINE_REFRESH_STATE.update(snapshot)
        return dict(ONLINE_REFRESH_STATE)


def get_online_refresh_state():
    with ONLINE_REFRESH_LOCK:
        current = dict(ONLINE_REFRESH_STATE)
        if ONLINE_REFRESH_STATE_FILE.exists() or ONLINE_REFRESH_STATE_FILE.is_symlink():
            data = _read_online_refresh_file()
            if data:
                diagnostic = current if current.get("id") == data.get("id") else {}
                current = dict(data)
                if diagnostic.get("persistence_error") and _refresh_snapshot(diagnostic.get("_diagnostic_disk") or {}) == data:
                    current.update({key: diagnostic[key] for key in ("running", "status", "error", "message", "log_file", "persistence_error") if key in diagnostic})
                    current["_diagnostic_disk"] = data
                ONLINE_REFRESH_STATE.clear()
                ONLINE_REFRESH_STATE.update(current)
        active = refresh_active(current.get("request_id"))
        if current.get("running") and not refresh_action_busy(current.get("request_id")):
            current["running"] = False
            current["status"] = "结果未知"
            current["error"] = "面板重启后无法确认在线脚本源同步是否完成；保留旧缓存，请查看刷新日志后重试。"
            current["message"] = ""
            current["updated_at"] = now_str()
            if not current.get("log_file") and re.fullmatch(r"[a-f0-9]{32}", current.get("id", "")):
                recovered_log = online_refresh_log_file(current["id"])
                if recovered_log.is_file() and not recovered_log.is_symlink():
                    current["log_file"] = str(recovered_log)
            ONLINE_REFRESH_STATE.update(current)
            persist_online_refresh(current)
        if current.get("request_id"):
            disk = _read_online_refresh_file()
            history = _read_online_refresh_history_file()
            if history.get(current["request_id"]) != disk or _refresh_snapshot(current) != disk or current.get("persistence_error"):
                current["persistence_error"] = current.get("persistence_error") or "刷新当前状态与历史回执尚未一致，请修复回执后继续。"
                current["persistence_recovery"] = {
                    "action": f'/online-scripts/refresh-recover/{current["request_id"]}',
                    "api_action": f'/api/online-scripts/refresh-recover/{current["request_id"]}',
                    "label": "修复刷新回执",
                }
        return dict({key: value for key, value in current.items() if not key.startswith("_")}, active=active)


def _recover_online_refresh_history(history, current, request_id=""):
    recovered = dict(history)
    changed = False
    for key, info in history.items():
        if (request_id and key != request_id) or key == current.get("request_id") or not info.get("running"):
            continue
        if refresh_action_busy(key):
            continue
        reason = "原同步已不再是当前活动刷新，无法确认是否完成；请查看原日志并检查当前缓存，再明确重试。"
        recovered[key] = _validate_refresh_snapshot({
            **info, "running": False, "status": "结果未知", "message": "",
            "error": "；".join(filter(None, (info.get("error"), reason))), "updated_at": now_str(),
        })
        changed = True
    if changed:
        _publish_refresh_history(recovered)
    return recovered


def get_online_refresh_request(request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        return None
    with ONLINE_REFRESH_LOCK, storage_transaction():
        current = get_online_refresh_state()
        if current.get("request_id") == request_id:
            return current
        history = _recover_online_refresh_history(_read_online_refresh_history_file(), current, request_id)
        value = history.get(request_id)
        return dict(value, active=refresh_active(request_id)) if isinstance(value, dict) else None


def get_online_refresh_task_link_failures(request_id, offset=0, limit=ONLINE_REFRESH_TASK_FAILURE_PAGE_LIMIT):
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ValueError("在线脚本源刷新请求标识无效")
    try:
        offset = int(offset)
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError("失败源分页参数必须为整数") from exc
    if not 0 <= offset <= ONLINE_REFRESH_TASK_FAILURE_RECORD_LIMIT:
        raise ValueError("失败源分页起始位置超出范围")
    if not 1 <= limit <= ONLINE_REFRESH_TASK_FAILURE_PAGE_LIMIT:
        raise ValueError("失败源分页大小必须在 1 到 100 之间")
    with ONLINE_REFRESH_LOCK, task_link_receipt_transaction():
        info = get_online_refresh_request(request_id)
        if not info:
            raise LookupError("原刷新记录不存在或已清理，请返回刷新状态重新选择")
        snapshot = _validate_refresh_snapshot(info)
        failures = snapshot["task_link_failures"]
        total = snapshot["task_link_failure_count"]
        if total > len(failures):
            stored = _read_online_refresh_task_failures_file(request_id)
            if (
                not stored
                or stored["count"] != total
                or stored["digest"] != snapshot["task_link_failure_digest"]
                or failures != stored["items"][:ONLINE_REFRESH_TASK_FAILURE_INLINE_LIMIT]
            ):
                raise RuntimeError("原刷新失败源明细缺失或与状态摘要不一致")
            failures = stored["items"]
        elif _refresh_task_failure_digest(failures) != snapshot["task_link_failure_digest"]:
            raise RuntimeError("原刷新失败源明细摘要不一致")
        recoveries = _read_online_refresh_task_recoveries_file(request_id)
        items = []
        for failure in failures[offset:offset + limit]:
            item = dict(failure)
            item["task_link_request_id"] = item.get("task_link_request_id") or online_refresh_task_link_request_id(
                request_id, item["script_id"],
            )
            if item["script_id"] in recoveries:
                item["recovery"] = recoveries[item["script_id"]]
            items.append(item)
        return {
            "request_id": request_id,
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + limit < total,
            "digest": snapshot["task_link_failure_digest"],
            "maintenance": {
                "repaired": recoveries.repaired,
                "generation": recoveries.generation,
            },
        }


def get_online_refresh_task_link_failure(request_id, script_id):
    if not isinstance(script_id, str) or not script_id:
        raise ValueError("失败源脚本标识无效")
    with ONLINE_REFRESH_LOCK, task_link_receipt_transaction():
        info = get_online_refresh_request(request_id)
        if not info:
            raise LookupError("原刷新记录不存在或已清理，请返回刷新状态重新选择")
        snapshot = _validate_refresh_snapshot(info)
        failures = snapshot["task_link_failures"]
        if snapshot["task_link_failure_count"] > len(failures):
            stored = _read_online_refresh_task_failures_file(request_id)
            if (
                not stored
                or stored["count"] != snapshot["task_link_failure_count"]
                or stored["digest"] != snapshot["task_link_failure_digest"]
                or failures != stored["items"][:ONLINE_REFRESH_TASK_FAILURE_INLINE_LIMIT]
            ):
                raise RuntimeError("原刷新失败源明细缺失或与状态摘要不一致")
            failures = stored["items"]
        matches = [item for item in failures if item.get("script_id") == script_id]
        if len(matches) > 1:
            raise RuntimeError("原刷新失败源脚本标识重复，拒绝绑定重试")
        if not matches:
            return None
        failure = dict(matches[0])
        failure["task_link_request_id"] = failure.get("task_link_request_id") or online_refresh_task_link_request_id(
            request_id, script_id,
        )
        recovery = _read_online_refresh_task_recoveries_file(request_id).get(script_id)
        if recovery:
            failure["recovery"] = recovery
        return failure


def get_online_refresh_task_link_recovery(request_id, script_id):
    if (not isinstance(script_id, str) or not script_id or len(script_id) > 200
            or not re.fullmatch(r"[a-f0-9]{32}", request_id or "")):
        raise ValueError("在线脚本源失败项身份无效")
    with task_link_receipt_transaction():
        recoveries = _read_online_refresh_task_recoveries_file(request_id)
        recovery = recoveries.get(script_id)
        if not recovery:
            return None
        failures = _online_refresh_failure_items_for_request_unlocked(request_id)
        if not any(item.get("script_id") == script_id for item in failures):
            raise RuntimeError("恢复状态与原刷新失败项不一致")
        return recovery


def has_online_refresh_task_link_failure(request_id, script_id):
    if (not isinstance(script_id, str) or not script_id or len(script_id) > 200
            or not re.fullmatch(r"[a-f0-9]{32}", request_id or "")):
        raise ValueError("在线脚本源失败项身份无效")
    with task_link_receipt_transaction():
        return any(
            item.get("script_id") == script_id
            for item in _online_refresh_failure_items_for_request_unlocked(request_id)
        )


def persist_online_refresh_task_link_recovery(request_id, script_id, *, proxy_id, added, total):
    if (not isinstance(script_id, str) or not script_id or len(script_id) > 200
            or not re.fullmatch(r"[a-f0-9]{32}", request_id or "")
            or type(added) is not int or type(total) is not int or added < 0 or total < 0):
        raise ValueError("在线脚本源失败恢复结果无效")
    with task_link_receipt_transaction():
        failures = _online_refresh_failure_items_for_request_unlocked(request_id)
        if not failures or not any(item.get("script_id") == script_id for item in failures):
            raise LookupError("原刷新失败项不存在，不能保存恢复结果")
        origin = next(item for item in failures if item.get("script_id") == script_id)
        if str(origin.get("proxy_id") or "") != str(proxy_id or ""):
            raise RuntimeError("原刷新失败项代理绑定不一致，未保存恢复结果")
        task_request_id = origin.get("task_link_request_id") or online_refresh_task_link_request_id(
            request_id, script_id,
        )
        if task_request_id != online_refresh_task_link_request_id(request_id, script_id):
            raise RuntimeError("原刷新失败项请求身份不一致，未保存恢复结果")
        recoveries = _read_online_refresh_task_recoveries_file(request_id)
        item = {
            "request_id": task_request_id,
            "state": "completed",
            "proxy_id": str(proxy_id or ""),
            "added": added,
            "total": total,
            "updated_at": now_str(),
        }
        previous = recoveries.get(script_id)
        if previous:
            if any(previous.get(key) != item[key] for key in ("request_id", "proxy_id", "added", "total")):
                raise RuntimeError("原刷新失败项已有不同的恢复结果，拒绝覆盖")
            return previous
        recoveries[script_id] = item
        _write_online_refresh_task_recoveries_file(
            request_id, recoveries, recoveries.generation + 1,
        )
        return item


def get_online_refresh_history(limit=50, request_id=""):
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        raise ValueError("刷新历史条数必须为整数")
    if request_id and (not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id)):
        raise ValueError("刷新请求标识无效")
    with ONLINE_REFRESH_LOCK, storage_transaction():
        if request_id:
            saved_history = _read_online_refresh_history_file()
            saved_current = _read_online_refresh_file()
            if request_id not in saved_history and request_id not in (
                saved_current.get("request_id"), ONLINE_REFRESH_STATE.get("request_id"),
            ):
                raise LookupError("原刷新记录不存在或已清理，请返回刷新状态重新选择")
        current = get_online_refresh_state()
        history = _recover_online_refresh_history(_read_online_refresh_history_file(), current)
        if current.get("request_id"):
            history[current["request_id"]] = current
        ordered = sorted(
            history.values(),
            key=lambda value: (
                value.get("request_id") == request_id,
                str(value.get("updated_at") or ""),
                str(value.get("request_id") or ""),
            ),
            reverse=True,
        )
        return [dict(value, active=refresh_active(value.get("request_id"))) for value in ordered[:limit]]


def get_online_refresh_history_page(limit=8, offset=0, request_id="", snapshot=""):
    try:
        limit = int(limit)
        offset = int(offset)
    except (TypeError, ValueError) as exc:
        raise ValueError("刷新历史 limit 和 offset 必须为整数") from exc
    if not 1 <= limit <= ONLINE_REFRESH_HISTORY_LIMIT:
        raise ValueError(f"刷新历史 limit 必须在 1 到 {ONLINE_REFRESH_HISTORY_LIMIT} 之间")
    if not 0 <= offset <= ONLINE_REFRESH_HISTORY_LIMIT:
        raise ValueError(f"刷新历史 offset 必须在 0 到 {ONLINE_REFRESH_HISTORY_LIMIT} 之间")
    request_id = str(request_id or "").strip()
    if request_id and not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ValueError("刷新请求标识无效")
    snapshot = str(snapshot or "").strip()
    if snapshot and not re.fullmatch(r"[a-f0-9]{64}", snapshot):
        raise ValueError("刷新历史快照无效")
    if offset and not snapshot:
        raise ValueError("翻页必须提供第一页返回的刷新历史快照")

    items = get_online_refresh_history(ONLINE_REFRESH_HISTORY_LIMIT, request_id=request_id)
    selected = next((item for item in items if item.get("request_id") == request_id), None) if request_id else None
    if request_id and selected is None and not snapshot:
        raise LookupError("原刷新记录不存在或已清理，请返回刷新状态重新选择")
    if selected is not None:
        items = [selected] + [item for item in items if item.get("request_id") != request_id]

    current_snapshot = hashlib.sha256(
        json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if snapshot and snapshot != current_snapshot:
        raise OnlineRefreshHistoryChanged(current_snapshot, len(items), request_missing=bool(request_id and selected is None))
    total = len(items)
    if offset > total or (total and offset == total):
        raise OnlineRefreshHistoryPageOutOfRange(total, current_snapshot)
    page_items = items[offset:offset + limit]
    next_offset = offset + limit if offset + len(page_items) < total else None
    previous_offset = max(0, offset - limit) if offset else None
    return {
        "items": page_items,
        "offset": offset,
        "limit": limit,
        "total": total,
        "snapshot": current_snapshot,
        "previous_offset": previous_offset,
        "next_offset": next_offset,
    }


def recover_online_refresh_receipt(request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ValueError("刷新请求标识无效")
    with ONLINE_REFRESH_LOCK, storage_transaction():
        info = get_online_refresh_request(request_id)
        if not info:
            return None
        if refresh_action_busy(request_id):
            return {"_conflict": True, **info}
        if info.get("request_id") == ONLINE_REFRESH_STATE.get("request_id"):
            persist_online_refresh(info)
            ONLINE_REFRESH_STATE.clear()
            ONLINE_REFRESH_STATE.update(_refresh_snapshot(info))
            return get_online_refresh_state()
        return info


def confirm_online_refresh_result(request_id, cache_fingerprint, source_fingerprint):
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ValueError("刷新请求标识无效")
    if not re.fullmatch(r"[a-f0-9]{64}", str(cache_fingerprint or "")):
        raise ValueError("当前缓存指纹无效")
    if not re.fullmatch(r"[a-f0-9]{64}", str(source_fingerprint or "")):
        raise ValueError("在线脚本源版本指纹无效")
    with ONLINE_REFRESH_LOCK, storage_transaction():
        history = _read_online_refresh_history_file()
        current = get_online_refresh_state()
        record = dict(current if current.get("request_id") == request_id else history.get(request_id) or {})
        current_matches = ONLINE_REFRESH_STATE.get("request_id") == request_id
        if not record and current_matches:
            record = _validate_refresh_snapshot(ONLINE_REFRESH_STATE)
        if not record:
            return {"_missing": True}
        if record.get("confirmation"):
            if record.get("confirmation_fingerprint") != cache_fingerprint:
                return {"_conflict": True, **record}
            return {"_replayed": True, **record}
        orphaned = record.get("running") and record.get("request_id") != current.get("request_id")
        if refresh_action_busy(request_id) or (not orphaned and (record.get("running") or record.get("status") != "结果未知")):
            return {"_conflict": True, **record}
        if not record.get("source_fingerprint") or record.get("source_fingerprint") != source_fingerprint:
            return {"_conflict": True, **record}
        published_fingerprint = str(record.get("published_cache_fingerprint") or "")
        expected_fingerprint = str(record.get("expected_cache_fingerprint") or "")
        if published_fingerprint and cache_fingerprint == published_fingerprint:
            confirmation = "published"
            status = "已确认发布"
            message = "当前缓存指纹与刷新发布回执一致"
            cache_published = True
        elif not published_fingerprint and expected_fingerprint and cache_fingerprint == expected_fingerprint:
            confirmation = "not_published"
            status = "已确认未发布"
            message = "当前缓存仍与刷新前指纹一致，未发现缓存发布"
            cache_published = False
        else:
            return {"_conflict": True, **record}
        if orphaned:
            record = get_online_refresh_request(request_id)
        snapshot = _validate_refresh_snapshot({
            **record,
            "running": False,
            "status": status,
            "message": message,
            "cache_published": cache_published,
            "confirmation": confirmation,
            "confirmation_fingerprint": cache_fingerprint,
            "updated_at": now_str(),
        })
        if current_matches:
            update_online_refresh_state(**snapshot)
        else:
            if ONLINE_REFRESH_HISTORY_FILE.is_symlink():
                raise RuntimeError("在线脚本源刷新历史不能是符号链接，未覆盖原文件")

            def update(data):
                records = _read_online_refresh_history_file()
                if request_id not in records:
                    raise RuntimeError("刷新记录已被清理，不能确认结果")
                records[request_id] = snapshot
                return records

            mutate_json(ONLINE_REFRESH_HISTORY_FILE, {}, update, strict=True)
        return dict(snapshot)


def _existing_online_refresh_retry(history, original_request_id, proxy_id, request_id):
    existing = history.get(request_id)
    if not existing:
        return None
    if existing.get("retry_of") != original_request_id or str(existing.get("proxy_id") or "") != str(proxy_id or ""):
        return {"_binding_conflict": True, **dict(existing)}
    if existing.get("status") == "启动失败" and not existing.get("running") and not existing.get("cache_published"):
        return None
    return {"_replay": True, **dict(existing)}


def get_online_refresh_retry(original_request_id, proxy_id, request_id):
    if not isinstance(original_request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", original_request_id):
        raise ValueError("原刷新请求标识无效")
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ValueError("新的刷新请求标识无效")
    with ONLINE_REFRESH_LOCK, storage_transaction():
        history = _read_online_refresh_history_file()
        current = get_online_refresh_state()
        if current.get("request_id"):
            history[current["request_id"]] = current
        existing = _existing_online_refresh_retry(history, original_request_id, proxy_id, request_id)
        if existing and existing.get("_replay") and existing.get("running") and request_id != current.get("request_id"):
            return {"_replay": True, **get_online_refresh_request(request_id)}
        return existing


def claim_online_refresh_retry(original_request_id, proxy_id="", request_id="", cache_fingerprint="", source_fingerprint=""):
    """Atomically create one explicit retry for a failed refresh history record."""
    if not isinstance(original_request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", original_request_id):
        raise ValueError("原刷新请求标识无效")
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ValueError("新的刷新请求标识无效")
    if cache_fingerprint and not re.fullmatch(r"[a-f0-9]{64}", str(cache_fingerprint)):
        raise ValueError("刷新缓存指纹无效")
    with ONLINE_REFRESH_LOCK, storage_transaction():
        history = _read_online_refresh_history_file()
        current = get_online_refresh_state()
        if current.get("request_id"):
            history[current["request_id"]] = current
        existing = _existing_online_refresh_retry(history, original_request_id, proxy_id, request_id)
        if existing:
            if existing.get("_replay") and existing.get("running") and request_id != current.get("request_id"):
                return {"_replay": True, **get_online_refresh_request(request_id)}
            return existing
        if current.get("persistence_error"):
            if current.get("status") == "启动失败":
                current = recover_online_refresh_receipt(current["request_id"])
                history[current["request_id"]] = current
            else:
                raise RuntimeError("刷新当前状态与历史回执尚未一致，请先修复原刷新回执后再提交新的请求")
        original = history.get(original_request_id)
        if not original:
            return {"_missing": True}
        orphaned = original.get("running") and original.get("request_id") != current.get("request_id")
        if not orphaned and original.get("status") not in ("失败", "部分完成", "结果未知", "启动失败"):
            return {"_not_retryable": True, **dict(original)}
        if str(original.get("proxy_id") or "") != str(proxy_id or ""):
            return {"_binding_conflict": True, **dict(original)}
        expected_cache = str(original.get("published_cache_fingerprint") or original.get("expected_cache_fingerprint") or "")
        if not expected_cache or cache_fingerprint != expected_cache:
            return {"_stale": True, **dict(original)}
        if not original.get("source_fingerprint") or source_fingerprint != original.get("source_fingerprint"):
            return {"_stale": True, **dict(original)}
        if orphaned:
            original = get_online_refresh_request(original_request_id)
        current = dict(ONLINE_REFRESH_STATE)
        if current.get("running") or refresh_active_ids():
            return None
        info = {
            "id": uuid.uuid4().hex,
            "request_id": request_id,
            "proxy_id": str(proxy_id or ""),
            "running": True,
            "status": "运行中",
            "message": "正在重试在线脚本源同步，请稍候...",
            "error": "",
            "cache_published": False,
            "task_link_failures": [],
            "updated_at": now_str(),
            "log_file": "",
            "retry_of": original_request_id,
            "expected_cache_fingerprint": str(cache_fingerprint or ""),
            "published_cache_fingerprint": "",
            "source_fingerprint": str(source_fingerprint or ""),
            "confirmation": "",
            "confirmation_fingerprint": "",
        }
        owner = REFRESH_IDENTITIES.claim(request_id)
        try:
            persist_online_refresh(info)
        except OnlineRefreshHistoryFull:
            owner.close()
            raise
        except Exception as exc:
            _retain_unlaunched_refresh(exc)
            owner.close()
            raise
        ONLINE_REFRESH_STATE.clear()
        ONLINE_REFRESH_STATE.update(info)
        return dict(info)


def _retain_unlaunched_refresh(exc):
    published = getattr(exc, "published_snapshot", None)
    if published:
        diagnostic_disk = dict(published)
        error = f"刷新回执发布未确认，未启动抓取：{exc}。请先修复刷新回执。"
        if re.fullmatch(r"[a-f0-9]{32}", published.get("id", "")):
            log_path = online_refresh_log_file(published["id"])
            try:
                with open_log_file(log_path, "xb") as stream:
                    stream.write((error + "\n").encode("utf-8", errors="replace"))
                published["log_file"] = str(log_path)
            except Exception as log_error:
                error += f"；刷新诊断日志未能创建：{log_error}"
        ONLINE_REFRESH_STATE.clear()
        ONLINE_REFRESH_STATE.update(published)
        ONLINE_REFRESH_STATE.update(
            running=False, status="结果未知", message="",
            error=error,
            persistence_error=str(exc),
            _diagnostic_disk=diagnostic_disk,
        )


def get_online_refresh_submission(proxy_id, request_id):
    with ONLINE_REFRESH_LOCK, storage_transaction():
        current = _read_online_refresh_file()
        info = current if current.get("request_id") == request_id else _read_online_refresh_history_file().get(request_id)
        if not info and ONLINE_REFRESH_STATE.get("request_id") == request_id:
            info = dict(ONLINE_REFRESH_STATE)
        if not info:
            return None
        if str(info.get("proxy_id") or "") != str(proxy_id or ""):
            return {"_binding_conflict": True, **info}
        info = get_online_refresh_request(request_id)
        if info.get("running") or info.get("active"):
            return {"_running": True, **info}
        if info.get("status") in ("已完成", "部分完成"):
            return {"_replay": True, **info}
        if (
            info.get("status") == "启动失败"
            and info.get("request_id") == ONLINE_REFRESH_STATE.get("request_id")
            and not info.get("cache_published")
        ):
            return None
        return {"_unknown": True, **info}


def reserve_online_refresh(proxy_id="", request_id="", cache_fingerprint="", source_fingerprint=""):
    with ONLINE_REFRESH_LOCK:
        current = get_online_refresh_state()
        import uuid
        request_id = str(request_id or uuid.uuid4().hex)
        if not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise ValueError("在线脚本源刷新请求标识无效，请刷新页面后重试")
        existing = get_online_refresh_submission(proxy_id, request_id)
        if existing:
            return existing
        if current.get("running") or refresh_active_ids():
            return None
        if current.get("persistence_error"):
            if current.get("status") == "启动失败":
                current = recover_online_refresh_receipt(current["request_id"])
            else:
                raise RuntimeError("刷新当前状态与历史回执尚未一致，请先修复原刷新回执后再提交新的请求")
        previous = dict(ONLINE_REFRESH_STATE)
        info = {
            "id": uuid.uuid4().hex,
            "request_id": request_id,
            "proxy_id": str(proxy_id or ""),
            "running": True,
            "status": "运行中",
            "message": "正在后台同步在线脚本源，请稍候...",
            "error": "",
            "cache_published": False,
            "task_link_failures": [],
            "updated_at": now_str(),
            "log_file": "",
            "proxy_id": proxy_id,
            "expected_cache_fingerprint": str(cache_fingerprint or ""),
            "published_cache_fingerprint": "",
            "source_fingerprint": str(source_fingerprint or ""),
            "retry_of": "",
            "confirmation": "",
            "confirmation_fingerprint": "",
        }
        owner = REFRESH_IDENTITIES.claim(request_id)
        ONLINE_REFRESH_STATE.update(info)
        try:
            persist_online_refresh(info)
        except OnlineRefreshHistoryFull:
            ONLINE_REFRESH_STATE.clear()
            ONLINE_REFRESH_STATE.update(previous)
            owner.close()
            raise
        except Exception as exc:
            ONLINE_REFRESH_STATE.clear()
            ONLINE_REFRESH_STATE.update(previous)
            _retain_unlaunched_refresh(exc)
            owner.close()
            raise
        return dict(info)


def _install_snapshot(info):
    fields = (
        "id",
        "script_id",
        "script_name",
        "log_file",
        "proxy_id",
        "import_task",
        "enable_task",
        "selected_task_indexes",
        "selected_tasks",
        "script_fingerprint",
        "force",
        "retry_of",
        "retried_by",
        "running",
        "status",
        "phase",
        "download_progress",
        "target_path",
        "target_fingerprint",
        "tasks_fingerprint",
        "task_snapshot",
        "start_time",
        "returncode",
        "error",
        "stop_warning",
        "stop_requested",
        "stop_request_id",
        "scheduler_reload_pending",
        "scheduler_reload_error",
        "task_recovery",
        "updated_at",
    )
    return {field: info.get(field) for field in fields}


def _bounded_online_install_jobs(data, allow_protected_overflow=False):
    if len(data) <= ONLINE_INSTALL_LIMIT:
        return dict(data)

    roots = {install_id: install_id for install_id in data}

    def find(install_id):
        while roots[install_id] != install_id:
            roots[install_id] = roots[roots[install_id]]
            install_id = roots[install_id]
        return install_id

    def union(left, right):
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            roots[right_root] = left_root

    for install_id, info in data.items():
        for field in ("retry_of", "retried_by"):
            linked_id = info.get(field)
            if isinstance(linked_id, str) and linked_id in data and linked_id != install_id:
                union(install_id, linked_id)

    groups = {}
    for install_id in data:
        groups.setdefault(find(install_id), set()).add(install_id)

    def group_key(group):
        return max(
            (str(data[install_id].get("updated_at") or ""), install_id)
            for install_id in group
        )

    protected = []
    disposable = []
    for group in groups.values():
        jobs = [data[install_id] for install_id in group]
        if any(
            job.get("running")
            or job.get("status") in ("准备中", "运行中", "停止中", "结果未知")
            or job.get("phase") == "startup_receipt_failed"
            or bool(job.get("scheduler_reload_pending"))
            or bool((job.get("task_recovery") or {}).get("pending"))
            for job in jobs
        ):
            protected.append(group)
        else:
            disposable.append(group)

    protected_count = sum(len(group) for group in protected)
    if protected_count > ONLINE_INSTALL_LIMIT and not allow_protected_overflow:
        raise InstallHistoryLimitError(
            "待核对在线安装及其重试链超过历史保留上限，未写入新回执，也未启动下载或安装进程。"
        )

    retained_ids = set().union(*protected) if protected else set()
    for group in sorted(disposable, key=group_key, reverse=True):
        if len(retained_ids) + len(group) <= ONLINE_INSTALL_LIMIT:
            retained_ids.update(group)

    ordered = sorted(
        ((install_id, data[install_id]) for install_id in retained_ids),
        key=lambda pair: (str(pair[1].get("updated_at") or ""), pair[0]),
        reverse=True,
    )
    return dict(ordered)


def _validate_install_job_record(install_id, info):
    if not isinstance(install_id, str) or not isinstance(info, dict) or info.get("id") != install_id:
        raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：记录标识不一致")

    progress = info.get("download_progress")
    if progress is not None:
        if (
            not isinstance(progress, dict)
            or progress.get("state") not in ("pending", "downloading", "indeterminate", "complete", "cancelled", "failed")
            or progress.get("kind") not in ("raw", "git", "unknown")
            or type(progress.get("downloaded_bytes")) is not int
            or progress["downloaded_bytes"] < 0
            or (progress.get("total_bytes") is not None and (
                type(progress.get("total_bytes")) is not int
                or progress["total_bytes"] < progress["downloaded_bytes"]
            ))
            or not isinstance(progress.get("updated_at"), str)
        ):
            raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：下载进度结构无效")

    recovery = info.get("task_recovery")
    if recovery is None:
        return
    if not isinstance(recovery, dict):
        raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：任务恢复回执必须是对象")
    recovery_id = recovery.get("id")
    if not isinstance(recovery_id, str) or not re.fullmatch(r"[a-f0-9]{32}", recovery_id):
        raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：任务恢复回执标识无效")
    if not isinstance(recovery.get("pending"), bool):
        raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：任务恢复回执状态无效")
    if "task_baseline_captured" in recovery and not isinstance(recovery["task_baseline_captured"], bool):
        raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：任务恢复基线标记无效")
    task_baseline = recovery.get("task_baseline", "")
    if (
        not isinstance(task_baseline, str)
        or (task_baseline and not re.fullmatch(r"[a-f0-9]{64}", task_baseline))
        or (recovery.get("task_baseline_captured") and "task_baseline" not in recovery)
    ):
        raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：任务恢复基线无效")

    confirmation = recovery.get("confirmation", "")
    confirmation_source = recovery.get("confirmation_source", "")
    if (
        confirmation not in ("", "published", "not_published")
        or not isinstance(confirmation_source, str)
        or (confirmation_source and not re.fullmatch(r"[a-f0-9]{64}", confirmation_source))
        or (not confirmation and confirmation_source)
        or (confirmation and recovery["pending"])
    ):
        raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：任务确认回执无效")

    publication = recovery.get("publication")
    if publication is not None:
        if not isinstance(publication, dict):
            raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：任务发布回执必须是对象")
        if (
            not isinstance(publication.get("keys"), list)
            or not publication["keys"]
            or any(not isinstance(value, str) or not value for value in publication["keys"])
            or len(set(publication["keys"])) != len(publication["keys"])
            or not isinstance(publication.get("task_ids"), list)
            or not publication["task_ids"]
            or any(not isinstance(value, str) or not value for value in publication["task_ids"])
            or len(set(publication["task_ids"])) != len(publication["task_ids"])
            or not isinstance(publication.get("single_task"), bool)
            or any(
                not isinstance(publication.get(field), str)
                or not re.fullmatch(r"[a-f0-9]{64}", publication[field])
                for field in ("before", "after")
            )
            or not isinstance(publication.get("before_source"), str)
            or (publication["before_source"] and not re.fullmatch(r"[a-f0-9]{64}", publication["before_source"]))
        ):
            raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：任务发布回执结构无效")
    if confirmation == "published" and (not confirmation_source or publication is None):
        raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：任务恢复回执已发布确认缺少发布证据")
    if confirmation == "not_published" and not confirmation_source:
        has_empty_baseline = recovery.get("task_baseline_captured") and task_baseline == ""
        has_missing_before_source = isinstance(publication, dict) and publication.get("before_source") == ""
        if not (has_empty_baseline or has_missing_before_source):
            raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：任务恢复回执未发布确认缺少基线证据")


def _validate_install_jobs(data):
    if not isinstance(data, dict):
        raise RuntimeError("在线脚本安装记录损坏，未覆盖原文件：根节点必须是对象")
    for install_id, info in data.items():
        _validate_install_job_record(install_id, info)
    return data


def _read_install_jobs():
    """Read install history without treating corruption as an empty history."""
    with install_receipt_transaction():
        if ONLINE_INSTALL_JOBS_FILE.is_symlink():
            raise RuntimeError("在线脚本安装记录不能是符号链接，未读取外部文件")
        try:
            raw = ONLINE_INSTALL_JOBS_FILE.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"在线脚本安装记录损坏，未覆盖原文件：{exc}") from exc
        return _validate_install_jobs(data)


def persist_online_install(info):
    with ONLINE_INSTALL_LOCK:
        snapshot = _install_snapshot(info)
        install_id = str(snapshot.get("id") or "")
        if not install_id:
            return
        _validate_install_job_record(install_id, snapshot)
        if ONLINE_INSTALL_JOBS_FILE.is_symlink():
            raise RuntimeError("在线脚本安装记录不能是符号链接，未覆盖外部文件")

        def update(data):
            jobs = dict(_validate_install_jobs(data))
            retry_of = str(snapshot.get("retry_of") or "")
            if retry_of == install_id:
                raise RuntimeError("在线脚本安装重试记录不能引用自身，未覆盖原文件")
            existing = jobs.get(install_id)
            if existing:
                # A stale owner progress write must preserve another worker's stop.
                if existing.get("stop_requested") and snapshot.get("running"):
                    snapshot["stop_requested"] = True
                    if not info.get("_stop_submission"):
                        snapshot["stop_request_id"] = existing.get("stop_request_id")
                    info.update(stop_requested=True, stop_request_id=snapshot["stop_request_id"])
                    ONLINE_INSTALL_STOPPING.add(install_id)
                    if snapshot.get("status") in ("准备中", "运行中"):
                        snapshot["status"] = info["status"] = "停止中"
                if existing.get("retried_by") and not snapshot.get("retried_by"):
                    snapshot["retried_by"] = info["retried_by"] = existing["retried_by"]
            if existing and any(
                existing.get(field) != snapshot.get(field)
                for field in ("script_id", "retry_of")
            ):
                raise RuntimeError("在线脚本安装标识已绑定其他作业，未覆盖原文件")
            previous = jobs.get(retry_of)
            if retry_of:
                if not isinstance(previous, dict) or previous.get("script_id") != snapshot.get("script_id"):
                    raise RuntimeError("在线脚本原安装记录缺失或不匹配，未覆盖原文件")
                linked_id = str(previous.get("retried_by") or "")
                if linked_id and linked_id != install_id:
                    raise RuntimeError("在线脚本原安装已关联其他重试，未覆盖原文件")
                previous = dict(previous)
                previous["retried_by"] = install_id
                jobs[retry_of] = previous
            retry_child_id = str(snapshot.get("retried_by") or "")
            if retry_child_id:
                child = jobs.get(retry_child_id)
                if (
                    not isinstance(child, dict)
                    or child.get("retry_of") != install_id
                    or child.get("script_id") != snapshot.get("script_id")
                ):
                    raise RuntimeError("在线脚本重试关联损坏，未覆盖原文件")
            jobs.pop(install_id, None)
            jobs = {install_id: snapshot, **jobs}
            return _bounded_online_install_jobs(jobs, allow_protected_overflow=existing is not None)

        with install_receipt_transaction():
            mutate_json(ONLINE_INSTALL_JOBS_FILE, {}, update, strict=True)
        previous = ONLINE_INSTALL_RUNNING.get(str(snapshot.get("retry_of") or ""))
        if isinstance(previous, dict):
            previous["retried_by"] = install_id


def persist_online_install_task_recovery(install_id, recovery, **changes):
    # Task publication already holds the task/storage locks. Do not acquire
    # ONLINE_INSTALL_LOCK here: install readers use install -> storage order.
    with install_receipt_transaction():
        jobs = _read_install_jobs()
        current = jobs.get(install_id)
        if not current or (current.get("task_recovery") or {}).get("id") != recovery.get("id"):
            raise RuntimeError("原任务恢复认领已变化，未覆盖安装回执")
        updated = dict(current, **changes, task_recovery=dict(recovery))
        jobs[install_id] = _install_snapshot(updated)
        write_json(ONLINE_INSTALL_JOBS_FILE, jobs)
        return updated


def persist_online_install_scheduler_reload(install_id, expected_recovery, info):
    snapshot = _install_snapshot(info)
    if snapshot.get("id") != install_id or snapshot.get("task_recovery") != expected_recovery:
        raise RuntimeError("调度器重载回执身份无效，未覆盖原记录")

    with install_receipt_transaction():
        jobs = _read_install_jobs()
        current = jobs.get(install_id)
        if (
            not current
            or current.get("id") != install_id
            or current.get("script_id") != snapshot.get("script_id")
            or current.get("retry_of") != snapshot.get("retry_of")
            or current.get("task_recovery") != expected_recovery
            or not current.get("scheduler_reload_pending")
            or current.get("running")
        ):
            raise RuntimeError("原安装调度器恢复回执已变化，未覆盖原记录")
        jobs[install_id] = snapshot
        write_json(ONLINE_INSTALL_JOBS_FILE, jobs)

    return snapshot


def _load_persisted_online_install(install_id):
    jobs = _read_install_jobs()
    info = jobs.get(str(install_id or ""))
    return dict(info) if isinstance(info, dict) else None


def _load_persisted_online_installs():
    jobs = _read_install_jobs()
    return {
        str(install_id): dict(info)
        for install_id, info in jobs.items()
        if isinstance(info, dict)
    }


def online_install_retry_relation(info, jobs=None):
    install_id = str((info or {}).get("id") or "")
    if not ONLINE_INSTALL_ID_RE.fullmatch(install_id):
        return {"retry_parent_id": "", "retry_child_id": "", "retry_relation_error": "安装标识无效"}
    try:
        with ONLINE_INSTALL_LOCK:
            if jobs is None:
                jobs = _load_persisted_online_installs()
            else:
                jobs = dict(jobs)
            jobs.setdefault(install_id, dict(info))
    except Exception as exc:
        return {
            "retry_parent_id": "",
            "retry_child_id": "",
            "retry_relation_error": f"安装重试关系无法读取：{exc}",
        }

    def relation_error(message):
        return {
            "retry_parent_id": "",
            "retry_child_id": "",
            "retry_relation_error": message,
        }

    visited = {install_id}
    current_id = install_id
    while True:
        current = jobs.get(current_id)
        if not isinstance(current, dict):
            return relation_error("安装重试关系指向缺失记录")
        parent_id = current.get("retry_of") or ""
        if not parent_id:
            break
        if not isinstance(parent_id, str) or not ONLINE_INSTALL_ID_RE.fullmatch(parent_id):
            return relation_error("安装重试关联标识无效")
        if parent_id in visited:
            return relation_error("安装重试关系存在循环")
        parent = jobs.get(parent_id)
        if (
            not isinstance(parent, dict)
            or parent.get("retried_by") != current_id
            or parent.get("script_id") != current.get("script_id")
        ):
            return relation_error("安装重试父子关联缺失或不匹配，已禁用重试")
        visited.add(parent_id)
        current_id = parent_id

    current_id = install_id
    while True:
        current = jobs.get(current_id)
        if not isinstance(current, dict):
            return relation_error("安装重试关系指向缺失记录")
        child_id = current.get("retried_by") or ""
        if not child_id:
            break
        if not isinstance(child_id, str) or not ONLINE_INSTALL_ID_RE.fullmatch(child_id):
            return relation_error("安装重试关联标识无效")
        if child_id in visited:
            return relation_error("安装重试关系存在循环")
        child = jobs.get(child_id)
        if (
            not isinstance(child, dict)
            or child.get("retry_of") != current_id
            or child.get("script_id") != current.get("script_id")
        ):
            return relation_error("安装重试父子关联缺失或不匹配，已禁用重试")
        visited.add(child_id)
        current_id = child_id

    parent_id = str((info or {}).get("retry_of") or "")
    child_id = str((info or {}).get("retried_by") or "")
    return {"retry_parent_id": parent_id, "retry_child_id": child_id, "retry_relation_error": ""}


def get_online_install_job(install_id):
    """Return a live or persisted install, marking lost processes as unknown."""
    with ONLINE_INSTALL_LOCK:
        info = ONLINE_INSTALL_RUNNING.get(install_id)
        persisted = _load_persisted_online_install(install_id)
        with ONLINE_INSTALL_LOCK.probe(install_id) as active:
            worker_active = active
        if isinstance(info, dict) and persisted:
            owned = install_id in ONLINE_INSTALL_LOCK.owners
            if owned:
                if persisted.get("stop_requested"):
                    info.update(stop_requested=True, stop_request_id=persisted.get("stop_request_id"))
                    if info.get("running"):
                        ONLINE_INSTALL_STOPPING.add(install_id)
                        if info.get("status") in ("准备中", "运行中"):
                            info["status"] = "停止中"
                if persisted.get("retried_by"):
                    info["retried_by"] = persisted["retried_by"]
            elif (worker_active or not persisted.get("running") or (
                not info.get("recovery_persistence_error") and info.get("_startup_receipt_confirmed") is not False
            )):
                info.update(persisted)
                info.pop("recovery_persistence_error", None)
                info.pop("_startup_receipt_confirmed", None)
        if isinstance(info, dict):
            _validate_install_job_record(install_id, info)
            if info.get("recovery_persistence_error"):
                recovery_error = info.pop("recovery_persistence_error")
                try:
                    persist_online_install(info)
                except Exception:
                    try:
                        persisted = _load_persisted_online_install(install_id)
                        verified = (
                            bool(persisted)
                            and not persisted.get("recovery_persistence_error")
                            and _install_snapshot(persisted) == _install_snapshot(info)
                        )
                    except Exception:
                        verified = False
                    if not verified:
                        info["recovery_persistence_error"] = recovery_error
            if worker_active or not info.get("running"):
                return dict(info, _worker_active=worker_active)

        info = info if isinstance(info, dict) else persisted
        if not info:
            return None

        if worker_active:
            return dict(info, _worker_active=True)
        if info.get("running"):
            info["running"] = False
            info["status"] = "结果未知"
            info["returncode"] = None
            restart_error = (
                "面板重启后无法确认在线脚本安装进程是否完成，请查看安装日志和脚本目录；"
                "确认状态后再决定是否重试。"
            )
            info["error"] = "；".join(filter(None, (info.get("error"), restart_error)))
            info["updated_at"] = now_str()
            try:
                persist_online_install(info)
            except Exception as exc:
                try:
                    persisted = _load_persisted_online_install(install_id)
                    verified = bool(persisted) and _install_snapshot(persisted) == _install_snapshot(info)
                    verify_error = "" if verified else "回读状态与预期不一致"
                except Exception as read_error:
                    verified = False
                    verify_error = f"回读核验失败：{read_error}"
                if not verified:
                    info["recovery_persistence_error"] = verify_error or "安装恢复回执未能核对"
                    info["error"] += (
                        f"；保存恢复状态失败：{exc}；{verify_error}，"
                        "请修复文件权限或磁盘空间后重试。"
                    )

        return info


def active_online_install_for_script(script_id):
    script_id = str(script_id or "")
    with ONLINE_INSTALL_LOCK:
        jobs = _load_persisted_online_installs()
        for install_id, info in ONLINE_INSTALL_RUNNING.items():
            if info.get("running") or install_id not in jobs:
                jobs[install_id] = info
        for install_id, info in jobs.items():
            if info.get("script_id") != script_id:
                continue
            owner = ONLINE_INSTALL_LOCK.owners.get(install_id)
            if owner is not None and getattr(owner, "recovery_thread", None) == threading.get_ident():
                continue
            current = get_online_install_job(install_id) or info
            if current.get("running") or current.get("_worker_active"):
                return install_id, current
    return "", None


def latest_online_install_for_script(script_id):
    """Return the newest install record, including a process lost on restart."""
    script_id = str(script_id or "")
    if not script_id:
        return "", None

    with ONLINE_INSTALL_LOCK:
        jobs = _load_persisted_online_installs()
        for install_id, info in ONLINE_INSTALL_RUNNING.items():
            if isinstance(info, dict) and (info.get("running") or install_id not in jobs):
                jobs[str(install_id)] = get_online_install_job(install_id) or dict(info)

        matches = []
        for install_id, info in jobs.items():
            if str(info.get("script_id") or "") != script_id:
                continue
            info = get_online_install_job(install_id) or info
            matches.append((install_id, info))

        if not matches:
            return "", None

        def order(pair):
            try:
                started = float(pair[1].get("start_time") or 0)
            except (ValueError, TypeError):
                started = 0
            return started, str(pair[1].get("updated_at") or "")

        # Recovery changes updated_at, but must not promote an older attempt.
        matches.sort(key=order, reverse=True)
        install_id, info = matches[0]
        result = dict(info)
        result.update(online_install_retry_relation(result, jobs))
        return install_id, result


def _install_history_integer(value, label, minimum, maximum):
    raw = "" if value is None else str(value)
    if isinstance(value, bool) or not re.fullmatch(r"[0-9]+", raw):
        raise ValueError(f"在线脚本安装历史{label}无效")
    number = int(raw)
    if not minimum <= number <= maximum:
        raise ValueError(f"在线脚本安装历史{label}必须在 {minimum} 到 {maximum} 之间")
    return number


def list_online_install_jobs(limit=50, script_id="", status="", offset=0, *, include_snapshot=False):
    limit = _install_history_integer(limit, "数量", 1, ONLINE_INSTALL_LIMIT)
    offset = _install_history_integer(offset, "偏移", 0, ONLINE_INSTALL_HISTORY_OFFSET_LIMIT)
    script_id = str(script_id or "").strip()
    if len(script_id) > 200 or any(ord(char) < 32 for char in script_id):
        raise ValueError("在线脚本安装历史脚本 ID 无效")
    status = str(status or "").strip()
    if status and status not in ONLINE_INSTALL_STATUSES:
        raise ValueError("在线脚本安装历史状态无效")
    with ONLINE_INSTALL_LOCK:
        jobs = _load_persisted_online_installs()
        for install_id, info in ONLINE_INSTALL_RUNNING.items():
            # In-memory terminal records can outlive their retained receipts.
            if install_id in jobs and isinstance(info, dict) and info.get("running"):
                jobs[str(install_id)] = _install_snapshot(get_online_install_job(install_id) or info)
        for install_id, info in list(jobs.items()):
            if info.get("running") and install_id not in ONLINE_INSTALL_RUNNING:
                jobs[install_id] = get_online_install_job(install_id) or info
        items = [
            _install_snapshot(info)
            for info in jobs.values()
            if (not script_id or info.get("script_id") == script_id)
            and (not status or info.get("status") == status)
        ]

        def order(info):
            try:
                started = float(info.get("start_time") or 0)
            except (TypeError, ValueError, OverflowError):
                started = 0
            return started if math.isfinite(started) else 0, str(info.get("id") or "")

        items.sort(key=order, reverse=True)
        total = len(items)
        snapshot = hashlib.sha256(json.dumps(
            {"script_id": script_id, "status": status, "items": items},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
        ).encode("utf-8")).hexdigest()
        selected = items[offset:offset + limit]
        for info in selected:
            info.update(online_install_retry_relation(info, jobs))
        return (selected, total, snapshot) if include_snapshot else (selected, total)
