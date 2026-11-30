import os
import shutil
import threading
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from .paths import BASE_DIR, CONFIG_FILE
from .backup_lease import release_process_lease, try_process_lease
from .data_access import directory_access, PanelStorageBusy
from .storage import read_json, write_json, storage_transaction
from .constants import DEFAULT_HOST, DEFAULT_PORT, LOG_CLEANUP_INTERVAL_MINUTES, LOG_MAX_SIZE_MB, LOG_KEEP_PER_TASK

DEFAULT_CONFIG = {
    "admin_token": "",
    # New installations use DeepSeek-inspired surfaces; legacy "default" maps to neumorphism.
    "theme": "deepseek",
    # 登录后安全验证
    # security_verify_type:
    #   code = 随机验证码
    #   totp = 2FA / TOTP
    "security_verify_enabled": False,
    "security_verify_type": "code",
    "totp_secret": "",
    "port": DEFAULT_PORT,
    "log_cleanup_minutes": LOG_CLEANUP_INTERVAL_MINUTES,
    "log_max_size_mb": LOG_MAX_SIZE_MB,
    "log_keep_per_task": LOG_KEEP_PER_TASK,

    # 任务超时时间，单位秒；0 表示关闭
    "task_timeout_seconds": 1800,

    # 全局随机延迟，单位秒；0 表示不启用；启用范围 1-120
    "random_delay_seconds": 0,

    # 面板虚拟时区，默认 UTC+8
    "timezone_offset_hours": 8,

    # 面板虚拟时间偏移秒数。
    # panel_now = 系统当前时间 + panel_time_offset_seconds
    # 用于校准 Cron。
    "panel_time_offset_seconds": 0,

    "online_script_source": "https://raw.githubusercontent.com/liyw0205/fls-scripts/main/index.json",

    "task_types": {
        "py": True,
        "sh": True,
        "js": bool(shutil.which("node")),
        "ts": bool(shutil.which("tsx") or shutil.which("ts-node")),
        "ps1": False,
        "bat": False,
        "php": bool(shutil.which("php")),
        "rb": bool(shutil.which("ruby")),
        "pl": bool(shutil.which("perl")),
        "lua": bool(shutil.which("lua")),
        "jar": bool(shutil.which("java")),
    },
}

THEME_OPTIONS = {
    "deepseek": "deepseek",
    "neumorphism": "新拟物派",
    "editorial": "编辑杂志风",
    "glassmorphism": "玻璃拟态",
}

_CONFIG_TRANSACTION = threading.local()


@contextmanager
def config_transaction():
    """Serialize configuration checks and publication across threads/workers."""
    with storage_transaction():
        if getattr(_CONFIG_TRANSACTION, "pid", None) == os.getpid():
            yield
            return
        lease = try_process_lease(BASE_DIR / ".panel_config.lock")
        if lease is None:
            raise PanelStorageBusy()
        try:
            _CONFIG_TRANSACTION.pid = os.getpid()
            yield
        finally:
            _CONFIG_TRANSACTION.pid = None
            release_process_lease(lease)


def _coerce_bool(value, default=False):
    if isinstance(value, bool):
        return value

    if isinstance(value, (int, float)):
        return bool(value)

    text = str(value or "").strip().lower()

    if text in ("1", "true", "yes", "on", "enabled", "enable"):
        return True

    if text in ("0", "false", "no", "off", "disabled", "disable", ""):
        return False

    return bool(default)


def _coerce_int(value, default=0, min_value=None, max_value=None):
    try:
        result = int(value)
    except Exception:
        result = int(default)

    if min_value is not None:
        result = max(int(min_value), result)

    if max_value is not None:
        result = min(int(max_value), result)

    return result


def _normalize_task_types(value):
    value = value if isinstance(value, dict) else {}
    result = {}

    for key, default in DEFAULT_CONFIG["task_types"].items():
        result[key] = _coerce_bool(value.get(key, default), default)

    return result


def normalize_config_data(cfg):
    if not isinstance(cfg, dict):
        cfg = {}

    merged = DEFAULT_CONFIG.copy()
    merged.update(cfg)

    merged["admin_token"] = str(merged.get("admin_token", "") or "").strip()
    theme = str(merged.get("theme", DEFAULT_CONFIG["theme"]) or DEFAULT_CONFIG["theme"]).strip().lower()
    if theme == "default":
        theme = "neumorphism"
    merged["theme"] = theme if theme in THEME_OPTIONS else DEFAULT_CONFIG["theme"]
    merged["security_verify_enabled"] = _coerce_bool(
        merged.get("security_verify_enabled", False),
        False,
    )

    security_type = str(merged.get("security_verify_type", "code") or "code").strip()
    if security_type not in ("code", "totp"):
        security_type = "code"
    merged["security_verify_type"] = security_type
    merged["totp_secret"] = str(merged.get("totp_secret", "") or "").strip()

    source = str(merged.get("online_script_source", "") or "").strip()
    merged["online_script_source"] = (
        source or DEFAULT_CONFIG["online_script_source"]
    )

    merged["port"] = _coerce_int(
        merged.get("port", DEFAULT_PORT),
        DEFAULT_PORT,
        1,
        65535,
    )
    merged["log_cleanup_minutes"] = _coerce_int(
        merged.get("log_cleanup_minutes", LOG_CLEANUP_INTERVAL_MINUTES),
        LOG_CLEANUP_INTERVAL_MINUTES,
        1,
        1440,
    )
    merged["log_max_size_mb"] = _coerce_int(
        merged.get("log_max_size_mb", LOG_MAX_SIZE_MB),
        LOG_MAX_SIZE_MB,
        1,
    )
    merged["log_keep_per_task"] = _coerce_int(
        merged.get("log_keep_per_task", LOG_KEEP_PER_TASK),
        LOG_KEEP_PER_TASK,
        1,
    )
    merged["task_timeout_seconds"] = _coerce_int(
        merged.get("task_timeout_seconds", 1800),
        1800,
        0,
    )
    merged["random_delay_seconds"] = _coerce_int(
        merged.get("random_delay_seconds", 0),
        0,
        0,
        120,
    )
    merged["timezone_offset_hours"] = _coerce_int(
        merged.get("timezone_offset_hours", 8),
        8,
        -23,
        23,
    )
    merged["panel_time_offset_seconds"] = _coerce_int(
        merged.get("panel_time_offset_seconds", 0),
        0,
    )
    merged["task_types"] = _normalize_task_types(merged.get("task_types"))

    return merged


def load_config():
    cfg = read_json(CONFIG_FILE, {})
    return normalize_config_data(cfg)


def load_auth_config():
    cfg = read_json(CONFIG_FILE, {}, allow_pending_scripts=True)
    return normalize_config_data(cfg)


def save_config(cfg):
    with config_transaction():
        base = load_config()
        base.update(cfg or {})
        write_json(CONFIG_FILE, normalize_config_data(base))

def get_host():
    return os.environ.get("FLS_HOST", DEFAULT_HOST)

def get_port():
    env_port = os.environ.get("FLS_PORT", "").strip()
    if env_port:
        return max(1, min(65535, int(env_port)))
    return int(load_config().get("port", DEFAULT_PORT))

def fls_get_admin_token():
    env_token = os.environ.get("FLS_TOKEN", "").strip()
    if env_token:
        return env_token
    return str(load_auth_config().get("admin_token", "") or "").strip()


def initial_setup_required():
    if os.environ.get("FLS_TOKEN", "").strip():
        return False
    cfg = read_json(CONFIG_FILE, {}, strict=True)
    if not isinstance(cfg, dict):
        raise RuntimeError("面板配置格式无效，未执行初始化")
    return not str(cfg.get("admin_token", "") or "").strip()


def initialize_admin_token(token):
    # The storage RLock alone cannot serialize Web/native initializers in workers.
    with directory_access(write=True):
        lease = try_process_lease(BASE_DIR / ".native_setup.lock")
        if lease is None:
            raise PanelStorageBusy()
        try:
            with config_transaction():
                if not initial_setup_required():
                    return False
                save_config({"admin_token": token})
                return True
        finally:
            release_process_lease(lease)

def task_type_enabled(suffix):
    suffix = str(suffix or "").lower().lstrip(".")
    return bool(load_config().get("task_types", {}).get(suffix, False))

def get_timezone_offset_hours():
    cfg = load_config()

    try:
        offset = int(cfg.get("timezone_offset_hours", 8))
    except Exception:
        offset = 8

    return max(-23, min(23, offset))


def get_panel_time_offset_seconds():
    cfg = load_config()

    try:
        return int(cfg.get("panel_time_offset_seconds", 0) or 0)
    except Exception:
        return 0


def get_panel_timezone():
    offset = get_timezone_offset_hours()

    return timezone(
        timedelta(hours=offset),
        name=f"UTC{offset:+d}",
    )


def get_panel_timezone_text():
    offset = get_timezone_offset_hours()
    return f"UTC{offset:+d}"


def panel_now():
    """
    返回 FLS 面板虚拟当前时间。

    不修改系统时间，不需要 root。
    """
    tz = get_panel_timezone()
    delta = get_panel_time_offset_seconds()

    return datetime.now(tz) + timedelta(seconds=delta)


def set_panel_time_calibration(offset_hours=8, virtual_now=None):
    """
    设置面板虚拟时区和虚拟当前时间。

    offset_hours:
        UTC 偏移，例如 8 表示 UTC+8。

    virtual_now:
        带 tzinfo 的 datetime。
        表示希望 FLS 面板当前时间是多少。

    如果 virtual_now 为空：
        只设置时区，不设置时间偏移。
    """
    try:
        offset_hours = int(offset_hours)
    except Exception:
        offset_hours = 8

    offset_hours = max(-23, min(23, offset_hours))
    tz = timezone(timedelta(hours=offset_hours), name=f"UTC{offset_hours:+d}")

    if virtual_now is None:
        delta_seconds = 0
    else:
        if virtual_now.tzinfo is None:
            virtual_now = virtual_now.replace(tzinfo=tz)

        virtual_now = virtual_now.astimezone(tz)
        real_now = datetime.now(tz)
        delta_seconds = int((virtual_now - real_now).total_seconds())

    save_config({
        "timezone_offset_hours": offset_hours,
        "panel_time_offset_seconds": delta_seconds,
    })

    return {
        "timezone_offset_hours": offset_hours,
        "panel_time_offset_seconds": delta_seconds,
        "timezone_text": f"UTC{offset_hours:+d}",
    }


def reset_panel_time_calibration(offset_hours=8):
    """
    重置面板时间偏移，仅保留时区。
    """
    return set_panel_time_calibration(
        offset_hours=offset_hours,
        virtual_now=None,
    )
