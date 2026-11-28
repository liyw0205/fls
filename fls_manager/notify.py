import os
import re
import json
import time
import uuid
import html
import base64
import hmac
import hashlib
import smtplib
import threading
import urllib.parse
from email.mime.text import MIMEText
from email.header import Header
from email.utils import formataddr

from .config import config_transaction, load_config, save_config
from .paths import NOTIFY_HISTORY_FILE
from .storage import write_json, storage_transaction
from .data_access import directory_access
from .utils import now_str, LazyModule

requests = LazyModule("requests")


NOTIFY_LOG_MODES = {
    "full": "完整日志",
    "trimmed": "裁剪日志",
}

NOTIFY_HISTORY_LIMIT = 300
NOTIFY_CONTENT_LIMIT = 12000
NOTIFY_HISTORY_STATUSES = (
    "running",
    "succeeded",
    "failed",
    "unknown",
)
NOTIFY_RECOVERABLE_STATUSES = frozenset(("running", "unknown"))
NOTIFY_HISTORY_LOCK = threading.RLock()
NOTIFY_ACTIVE_DELIVERIES = set()
_NOTIFY_HISTORY_CACHE = None


def _notify_text(value, default=""):
    if value is None:
        return default
    return str(value)


def _trim_notify_history_rows(rows):
    protected = [row for row in rows if row.get("status") in NOTIFY_RECOVERABLE_STATUSES]
    if len(protected) > NOTIFY_HISTORY_LIMIT:
        raise RuntimeError("通知投递历史中的待核对记录超过安全容量，未覆盖原文件")

    protected_ids = {row["id"] for row in protected}
    terminal_slots = NOTIFY_HISTORY_LIMIT - len(protected)
    retained_terminal_ids = set()
    for row in rows:
        if row["id"] in protected_ids:
            continue
        if len(retained_terminal_ids) >= terminal_slots:
            break
        retained_terminal_ids.add(row["id"])

    return [row for row in rows if row["id"] in protected_ids or row["id"] in retained_terminal_ids]


def _notify_history_rows(raw):
    """Normalize persisted delivery rows and recover in-flight rows after restart."""
    rows = raw if isinstance(raw, list) else []
    normalized = []
    changed = not isinstance(raw, list)

    for row in rows:
        if not isinstance(row, dict):
            changed = True
            continue

        item = dict(row)
        delivery_id = _notify_text(item.get("id")).strip()
        if not delivery_id:
            changed = True
            continue

        status = _notify_text(item.get("status"), "unknown").strip()
        if status not in NOTIFY_HISTORY_STATUSES:
            status = "unknown"
            changed = True

        if status == "running" and delivery_id not in NOTIFY_ACTIVE_DELIVERIES:
            status = "unknown"
            previous = _notify_text(item.get("message")).strip()
            recovery = "面板重启后无法确认发送结果，请检查渠道并重试"
            item["message"] = f"{previous}；{recovery}" if previous else recovery
            changed = True

        try:
            attempt = max(1, int(item.get("attempt", 1) or 1))
        except Exception:
            attempt = 1
            changed = True

        content = _notify_text(item.get("content"))
        if len(content) > NOTIFY_CONTENT_LIMIT:
            content = content[:NOTIFY_CONTENT_LIMIT]
            item["content_truncated"] = True
            changed = True

        normalized_row = {
            "id": delivery_id,
            "item_id": _notify_text(item.get("item_id")).strip(),
            "item_name": _notify_text(item.get("item_name")).strip(),
            "channel": _notify_text(item.get("channel")).strip(),
            "title": _notify_text(item.get("title")),
            "content": content,
            "content_truncated": bool(item.get("content_truncated", False)),
            "source": _notify_text(item.get("source"), "manual").strip() or "manual",
            "status": status,
            "attempt": attempt,
            "message": _notify_text(item.get("message")),
            "created_at": _notify_text(item.get("created_at")),
            "updated_at": _notify_text(item.get("updated_at")),
            "retry_of": _notify_text(item.get("retry_of")),
        }
        if "retry_request_id" in item:
            normalized_row["retry_request_id"] = _notify_text(item["retry_request_id"])

        if normalized_row != row:
            changed = True
        normalized.append(normalized_row)

    limited = _trim_notify_history_rows(normalized)
    if limited != normalized:
        changed = True

    return limited, changed


def _notify_history_file_signature():
    try:
        stat = NOTIFY_HISTORY_FILE.stat()
    except FileNotFoundError:
        return (False, 0, 0, 0)
    return (True, stat.st_ino, stat.st_mtime_ns, stat.st_size)


def read_notify_history_rows():
    try:
        rows = json.loads(NOTIFY_HISTORY_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if (not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
        or not row["id"] or row["id"] != row["id"].strip() or any(ord(c) < 32 for c in row["id"])
        for row in rows) or len({row["id"] for row in rows}) != len(rows)):
        raise RuntimeError("通知投递记录损坏，未覆盖原文件")
    return rows


def _invalidate_notify_history_cache():
    global _NOTIFY_HISTORY_CACHE
    _NOTIFY_HISTORY_CACHE = None


def _load_notify_history_rows():
    """Load normalized rows once per file/active-delivery state."""
    global _NOTIFY_HISTORY_CACHE
    signature = _notify_history_file_signature()
    active = frozenset(NOTIFY_ACTIVE_DELIVERIES)
    if (
        _NOTIFY_HISTORY_CACHE is not None
        and _NOTIFY_HISTORY_CACHE[0] == signature
        and _NOTIFY_HISTORY_CACHE[1] == active
    ):
        return _NOTIFY_HISTORY_CACHE[2]

    raw = read_notify_history_rows()
    rows, changed = _notify_history_rows(raw)
    if changed:
        write_json(NOTIFY_HISTORY_FILE, rows)
        signature = _notify_history_file_signature()

    _NOTIFY_HISTORY_CACHE = (signature, active, rows)
    return rows


def load_notify_history(limit=None, status=""):
    """Return newest delivery rows and persist restart recovery when needed."""
    with NOTIFY_HISTORY_LOCK, directory_access():
        rows = _load_notify_history_rows()

        status = _notify_text(status).strip()
        if status in NOTIFY_HISTORY_STATUSES:
            rows = [row for row in rows if row.get("status") == status]

        if limit is None:
            return [dict(row) for row in rows]

        try:
            limit = int(limit)
        except Exception:
            limit = 50

        return [dict(row) for row in rows[:max(1, min(100, limit))]]


def get_notify_delivery(delivery_id):
    delivery_id = _notify_text(delivery_id).strip()
    if not delivery_id:
        return None

    for row in load_notify_history():
        if row.get("id") == delivery_id:
            return row
    return None


def create_notify_delivery(item, title, content, source="manual", retry_of="", *, delivery_id=None):
    """Persist a running delivery before contacting the external channel."""
    item = item if isinstance(item, dict) else {}
    raw_content = _notify_text(content)
    stored_content = raw_content[:NOTIFY_CONTENT_LIMIT]
    now = now_str()
    row = {
        "id": delivery_id or uuid.uuid4().hex,
        "item_id": _notify_text(item.get("id")).strip(),
        "item_name": _notify_text(item.get("name"), "未命名通知").strip() or "未命名通知",
        "channel": _notify_text(item.get("channel")).strip(),
        "title": _notify_text(title),
        "content": stored_content,
        "content_truncated": len(stored_content) < len(raw_content),
        "source": _notify_text(source, "manual").strip() or "manual",
        "status": "running",
        "attempt": 1,
        "message": "发送中",
        "created_at": now,
        "updated_at": now,
        "retry_of": _notify_text(retry_of).strip(),
    }

    with NOTIFY_HISTORY_LOCK:
        raw = read_notify_history_rows()
        rows, _changed = _notify_history_rows(raw)
        if any(existing["id"] == row["id"] for existing in rows):
            raise ValueError("通知投递标识已存在")
        recoverable_count = sum(
            existing.get("status") in NOTIFY_RECOVERABLE_STATUSES for existing in rows
        )
        if recoverable_count >= NOTIFY_HISTORY_LIMIT:
            raise ValueError("待核对通知记录达到上限，未开始新投递")
        rows.insert(0, row)
        rows = _trim_notify_history_rows(rows)
        write_json(NOTIFY_HISTORY_FILE, rows)
        NOTIFY_ACTIVE_DELIVERIES.add(row["id"])
        _invalidate_notify_history_cache()

    return row["id"]


def finish_notify_delivery(delivery_id, ok, message):
    status = "succeeded" if ok else "failed"
    delivery_id = _notify_text(delivery_id).strip()

    with NOTIFY_HISTORY_LOCK:
        try:
            rows, _changed = _notify_history_rows(read_notify_history_rows())
            target = next((row for row in rows if row["id"] == delivery_id), None)
            if target is None:
                return False
            target.update(status=status, message=_notify_text(message), updated_at=now_str())
            write_json(NOTIFY_HISTORY_FILE, rows[:NOTIFY_HISTORY_LIMIT])
            return True
        finally:
            NOTIFY_ACTIVE_DELIVERIES.discard(delivery_id)
            _invalidate_notify_history_cache()


def _claim_notify_delivery(delivery_id):
    delivery_id = _notify_text(delivery_id).strip()
    with NOTIFY_HISTORY_LOCK:
        raw = read_notify_history_rows()
        rows, _changed = _notify_history_rows(raw)
        target = None
        for row in rows:
            if row.get("id") == delivery_id:
                target = row
                break

        if target is None:
            return None, "通知投递不存在"

        status = target.get("status")
        if status == "running":
            return None, "通知投递正在发送"
        if status == "succeeded":
            return None, "通知投递已成功，无需重试"

        try:
            target["attempt"] = max(1, int(target.get("attempt", 1) or 1)) + 1
        except Exception:
            target["attempt"] = 2
        target["status"] = "running"
        target["message"] = "重试发送中"
        target["updated_at"] = now_str()
        write_json(NOTIFY_HISTORY_FILE, rows[:NOTIFY_HISTORY_LIMIT])
        NOTIFY_ACTIVE_DELIVERIES.add(target["id"])
        _invalidate_notify_history_cache()
        return dict(target), ""


def retry_notify_delivery(delivery_id):
    """Claim and synchronously retry one failed or unknown delivery."""
    row, error = _claim_notify_delivery(delivery_id)
    if row is None:
        return False, error, None

    try:
        from .notify_actions import notification_config
        cfg = notification_config()
        item = next((item for item in cfg.get("notify_items", []) if item["id"] == row.get("item_id")), None)
        if item is None:
            ok, message = False, "通知渠道已删除"
        elif not item.get("enabled", True):
            ok, message = False, "通知渠道已停用"
        else:
            ok, message = send_one(item, row.get("title", ""), row.get("content", ""))
    except Exception as exc:
        ok, message = False, str(exc)
    if not finish_notify_delivery(row.get("id"), ok, message):
        return False, "发送已执行，但投递记录不存在，请核对接收端", None
    return ok, message, get_notify_delivery(row.get("id"))


def normalize_notify_log_mode(value):
    value = str(value or "").strip()
    return value if value in NOTIFY_LOG_MODES else "full"


def notify_log_mode(item):
    item = item if isinstance(item, dict) else {}
    return normalize_notify_log_mode(item.get("log_mode"))


def notify_log_mode_name(item):
    return NOTIFY_LOG_MODES[notify_log_mode(item)]


NOTIFY_CHANNELS = {
    "bark": {
        "name": "Bark",
        "fields": [
            ("BARK_PUSH", "Bark 地址或设备码", "例如：https://api.day.app/xxxx 或 xxxx"),
            ("BARK_GROUP", "分组，可空", ""),
            ("BARK_SOUND", "声音，可空", ""),
            ("BARK_URL", "点击跳转 URL，可空", ""),
        ],
    },
    "serverj": {
        "name": "Server 酱",
        "fields": [
            ("PUSH_KEY", "SendKey", "Server 酱 SendKey"),
        ],
    },
    "pushplus": {
        "name": "PushPlus",
        "fields": [
            ("PUSH_PLUS_TOKEN", "Token", ""),
            ("PUSH_PLUS_USER", "群组编码，可空", ""),
            ("PUSH_PLUS_TEMPLATE", "模板", "html / markdown / txt，默认 html"),
        ],
    },
    "telegram": {
        "name": "Telegram Bot",
        "fields": [
            ("TG_BOT_TOKEN", "Bot Token", ""),
            ("TG_USER_ID", "User ID / Chat ID", ""),
            ("TG_API_HOST", "API Host，可空", "默认：https://api.telegram.org"),
        ],
    },
    "qywxbot": {
        "name": "企业微信机器人",
        "fields": [
            ("QYWX_KEY", "机器人 Key", ""),
            ("QYWX_ORIGIN", "企业微信 API 地址，可空", "默认：https://qyapi.weixin.qq.com"),
        ],
    },
    "dingding": {
        "name": "钉钉机器人",
        "fields": [
            ("DD_BOT_TOKEN", "Access Token", ""),
            ("DD_BOT_SECRET", "加签 Secret", ""),
        ],
    },
    "feishu": {
        "name": "飞书机器人",
        "fields": [
            ("FSKEY", "Webhook Key", ""),
            ("FSSECRET", "签名 Secret，可空", ""),
        ],
    },
    "smtp": {
        "name": "SMTP 邮件",
        "fields": [
            ("SMTP_SERVER", "SMTP 服务器", "例如：smtp.qq.com:465"),
            ("SMTP_SSL", "是否 SSL", "true / false"),
            ("SMTP_EMAIL", "邮箱", ""),
            ("SMTP_PASSWORD", "密码/授权码", ""),
            ("SMTP_NAME", "发件人名称", ""),
            ("SMTP_TO", "收件人，可空", "为空则发送给自己"),
        ],
    },
    "ntfy": {
        "name": "Ntfy",
        "fields": [
            ("NTFY_URL", "Ntfy 地址", "例如：https://ntfy.sh"),
            ("NTFY_TOPIC", "Topic", ""),
            ("NTFY_PRIORITY", "优先级", "1-5，默认 3"),
            ("NTFY_TOKEN", "Token，可空", ""),
        ],
    },
    "wxpusher": {
        "name": "WxPusher",
        "fields": [
            ("WXPUSHER_APP_TOKEN", "App Token", ""),
            ("WXPUSHER_TOPIC_IDS", "Topic IDs", "多个用英文分号 ; 分隔"),
            ("WXPUSHER_UIDS", "UIDs", "多个用英文分号 ; 分隔"),
        ],
    },
    "gotify": {
        "name": "Gotify",
        "fields": [
            ("GOTIFY_URL", "Gotify 地址", "例如：https://push.example.com"),
            ("GOTIFY_TOKEN", "应用 Token", ""),
            ("GOTIFY_PRIORITY", "优先级", "默认 0"),
        ],
    },
    "pushdeer": {
        "name": "PushDeer",
        "fields": [
            ("DEER_KEY", "PushDeer Key", ""),
            ("DEER_URL", "PushDeer URL，可空", "默认：https://api2.pushdeer.com/message/push"),
        ],
    },
    "webhook": {
        "name": "自定义 Webhook",
        "fields": [
            ("WEBHOOK_URL", "请求 URL", "支持 $title / $content"),
            ("WEBHOOK_METHOD", "请求方法", "POST / GET"),
            ("WEBHOOK_CONTENT_TYPE", "Content-Type", "application/json / text/plain / application/x-www-form-urlencoded"),
            ("WEBHOOK_HEADERS", "请求头", "每行一个：Key: Value"),
            ("WEBHOOK_BODY", "请求体", "支持 $title / $content"),
        ],
    },
}


def get_config():
    return load_config()


def save_full_config(cfg):
    save_config(cfg)


def notify_items():
    with config_transaction():
        return _notify_items_locked()


def _notify_items_locked():
    cfg = get_config()
    items = cfg.get("notify_items")

    if not isinstance(items, list):
        items = []
        cfg["notify_items"] = items
        cfg.setdefault("notify_default_ids", [])
        save_full_config(cfg)

    changed = False

    cleaned = []
    for item in items:
        if not isinstance(item, dict):
            changed = True
            continue

        if item.get("channel") not in NOTIFY_CHANNELS:
            changed = True
            continue

        if not item.get("id"):
            item["id"] = uuid.uuid4().hex
            changed = True

        if "enabled" not in item:
            item["enabled"] = True
            changed = True

        log_mode = normalize_notify_log_mode(item.get("log_mode"))
        if item.get("log_mode") != log_mode:
            item["log_mode"] = log_mode
            changed = True

        if not isinstance(item.get("config"), dict):
            item["config"] = {}
            changed = True

        if not item.get("name"):
            item["name"] = channel_name(item.get("channel"))
            changed = True

        cleaned.append(item)

    if changed or cleaned != items:
        cfg["notify_items"] = cleaned
        save_full_config(cfg)

    return cleaned


def save_notify_items(items):
    with config_transaction():
        cfg = get_config()
        cfg["notify_items"] = items
        save_full_config(cfg)


def enabled_notify_items():
    return [x for x in notify_items() if x.get("enabled", True)]


def channel_name(channel):
    return NOTIFY_CHANNELS.get(channel, {}).get("name", channel)


def get_notify_item(item_id):
    for item in notify_items():
        if item.get("id") == item_id:
            return item
    return None


def default_notify_ids():
    cfg = get_config()
    ids = cfg.get("notify_default_ids")
    if not isinstance(ids, list):
        return []

    enabled = {x.get("id") for x in enabled_notify_items()}

    result = []
    for item_id in ids:
        if item_id in enabled and item_id not in result:
            result.append(item_id)

    return result


def save_default_notify_ids(ids):
    with config_transaction():
        enabled = {x.get("id") for x in enabled_notify_items()}

        result = []
        for item_id in ids or []:
            if item_id in enabled and item_id not in result:
                result.append(item_id)

        cfg = get_config()
        cfg["notify_default_ids"] = result
        save_full_config(cfg)


def unique_notify_name(channel, name="", exclude_id=""):
    base = str(name or "").strip()
    if not base:
        base = channel_name(channel)

    exists = {
        str(x.get("name", ""))
        for x in notify_items()
        if x.get("id") != exclude_id
    }

    if base not in exists:
        return base

    idx = 1
    while True:
        candidate = f"{base}-{idx}"
        if candidate not in exists:
            return candidate
        idx += 1


def split_content(content, limit=2000):
    text = str(content or "")

    if len(text) <= limit:
        return [text]

    parts = []
    seps = ["\n", "。", "，", ",", "；", ";"]

    while len(text) > limit:
        start = min(1800, max(0, len(text) - 1))
        end = min(limit, len(text))
        best = -1
        best_distance = 999999

        for i in range(start, end):
            if i < len(text) and text[i] in seps:
                distance = abs(i - limit)
                if distance < best_distance:
                    best = i
                    best_distance = distance

        cut = limit if best < 0 else best + 1
        parts.append(text[:cut].strip())
        text = text[cut:].lstrip()

    if text:
        parts.append(text)

    return parts or [""]


def notify_content_chunks(item, content):
    """Prepare channel-specific notification content within the 2000-character limit."""
    text = str(content or "")

    if notify_log_mode(item) != "trimmed" or len(text) <= 4000:
        return split_content(text, 2000)

    trimmed_count = len(text) - 3500
    return [
        text[:2000],
        text[-1500:] + f"\n已裁剪日志{trimmed_count}字符",
    ]


def parse_headers(headers):
    parsed = {}

    for raw in str(headers or "").splitlines():
        line = raw.strip()
        if not line or ":" not in line:
            continue
        k, v = line.split(":", 1)
        parsed[k.strip()] = v.strip()

    return parsed


def cfg_value(config, name, default=""):
    v = config.get(name, default)
    if v is None:
        v = ""
    return str(v).strip()


def send_one(item, title, content, *, transport=None, smtp_module=None):
    if not item:
        return False, "通知不存在"

    if not item.get("enabled", True):
        return False, "通知已禁用"

    channel = item.get("channel")
    if channel not in NOTIFY_CHANNELS:
        return False, "未知通知渠道"

    c = item.get("config", {}) or {}
    http = transport if transport is not None else requests
    smtp = smtp_module if smtp_module is not None else smtplib
    title = str(title or "")
    content = str(content or "")

    def _cfg(name, default=""):
        return cfg_value(c, name, default)

    def _json(resp):
        try:
            return resp.json()
        except Exception:
            return {
                "status_code": getattr(resp, "status_code", ""),
                "text": getattr(resp, "text", "")[:500],
            }

    try:
        if channel == "bark":
            push = _cfg("BARK_PUSH")
            if not push:
                return False, "BARK_PUSH 为空"

            url = push if push.startswith("http") else "https://api.day.app/" + push
            data = {
                "title": title,
                "body": content,
            }

            if _cfg("BARK_GROUP"):
                data["group"] = _cfg("BARK_GROUP")
            if _cfg("BARK_SOUND"):
                data["sound"] = _cfg("BARK_SOUND")
            if _cfg("BARK_URL"):
                data["url"] = _cfg("BARK_URL")

            r = http.post(url, json=data, timeout=15)
            js = _json(r)
            return js.get("code") == 200, str(js)

        if channel == "serverj":
            key = _cfg("PUSH_KEY")
            if not key:
                return False, "PUSH_KEY 为空"

            m = re.match(r"sctp(\d+)t", key)
            if m:
                url = f"https://{m.group(1)}.push.ft07.com/send/{key}.send"
            else:
                url = f"https://sctapi.ftqq.com/{key}.send"

            r = http.post(
                url,
                data={"text": title, "desp": content.replace("\n", "\n\n")},
                timeout=15,
            )
            js = _json(r)
            return js.get("errno") == 0 or js.get("code") == 0, str(js)

        if channel == "pushplus":
            token = _cfg("PUSH_PLUS_TOKEN")
            if not token:
                return False, "PUSH_PLUS_TOKEN 为空"

            data = {
                "token": token,
                "title": title,
                "content": content,
                "topic": _cfg("PUSH_PLUS_USER"),
                "template": _cfg("PUSH_PLUS_TEMPLATE", "html") or "html",
            }

            r = http.post("https://www.pushplus.plus/send", json=data, timeout=15)
            js = _json(r)
            return js.get("code") == 200, str(js)

        if channel == "telegram":
            bot = _cfg("TG_BOT_TOKEN")
            uid = _cfg("TG_USER_ID")
            if not bot or not uid:
                return False, "TG_BOT_TOKEN 或 TG_USER_ID 为空"

            api_host = _cfg("TG_API_HOST").rstrip("/") or "https://api.telegram.org"
            url = f"{api_host}/bot{bot}/sendMessage"

            text = f"{title}\n\n{content}" if title else content

            r = http.post(
                url,
                data={
                    "chat_id": uid,
                    "text": text,
                    "disable_web_page_preview": "true",
                },
                timeout=20,
            )
            js = _json(r)
            return bool(js.get("ok")), str(js)

        if channel == "qywxbot":
            key = _cfg("QYWX_KEY")
            if not key:
                return False, "QYWX_KEY 为空"

            origin = _cfg("QYWX_ORIGIN").rstrip("/") or "https://qyapi.weixin.qq.com"
            url = f"{origin}/cgi-bin/webhook/send?key={key}"
            text = f"{title}\n\n{content}" if title else content

            r = http.post(
                url,
                json={"msgtype": "text", "text": {"content": text}},
                timeout=15,
            )
            js = _json(r)
            return js.get("errcode") == 0, str(js)

        if channel == "dingding":
            token = _cfg("DD_BOT_TOKEN")
            secret = _cfg("DD_BOT_SECRET")

            if not token or not secret:
                return False, "DD_BOT_TOKEN 或 DD_BOT_SECRET 为空"

            timestamp = str(round(time.time() * 1000))
            string_to_sign = f"{timestamp}\n{secret}"
            hmac_code = hmac.new(
                secret.encode("utf-8"),
                string_to_sign.encode("utf-8"),
                digestmod=hashlib.sha256,
            ).digest()
            sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
            url = f"https://oapi.dingtalk.com/robot/send?access_token={token}&timestamp={timestamp}&sign={sign}"
            text = f"{title}\n\n{content}" if title else content

            r = http.post(
                url,
                json={"msgtype": "text", "text": {"content": text}},
                timeout=15,
            )
            js = _json(r)
            return not js.get("errcode"), str(js)

        if channel == "feishu":
            key = _cfg("FSKEY")
            if not key:
                return False, "FSKEY 为空"

            url = f"https://open.feishu.cn/open-apis/bot/v2/hook/{key}"
            text = f"{title}\n\n{content}" if title else content
            data = {"msg_type": "text", "content": {"text": text}}

            secret = _cfg("FSSECRET")
            if secret:
                timestamp = str(int(time.time()))
                string_to_sign = f"{timestamp}\n{secret}"
                hmac_code = hmac.new(
                    string_to_sign.encode("utf-8"),
                    digestmod=hashlib.sha256,
                ).digest()
                data["timestamp"] = timestamp
                data["sign"] = base64.b64encode(hmac_code).decode("utf-8")

            r = http.post(url, json=data, timeout=15)
            js = _json(r)
            return js.get("StatusCode") == 0 or js.get("code") == 0, str(js)

        if channel == "smtp":
            server = _cfg("SMTP_SERVER")
            email_addr = _cfg("SMTP_EMAIL")
            password = _cfg("SMTP_PASSWORD")
            name = _cfg("SMTP_NAME") or email_addr
            to_addr = _cfg("SMTP_TO") or email_addr

            if not server or not email_addr or not password:
                return False, "SMTP 配置不完整"

            msg = MIMEText(content, "plain", "utf-8")
            msg["From"] = formataddr((Header(name, "utf-8").encode(), email_addr))
            msg["To"] = to_addr
            msg["Subject"] = Header(title, "utf-8")

            if ":" in server:
                host, port = server.rsplit(":", 1)
                port = int(port)
            else:
                host = server
                port = 465 if _cfg("SMTP_SSL", "false").lower() == "true" else 25

            if _cfg("SMTP_SSL", "false").lower() == "true":
                smtp_obj = smtp.SMTP_SSL(host, port, timeout=20)
            else:
                smtp_obj = smtp.SMTP(host, port, timeout=20)

            try:
                smtp_obj.login(email_addr, password)
                smtp_obj.sendmail(email_addr, [to_addr], msg.as_bytes())
            finally:
                smtp_obj.close()

            return True, "ok"

        if channel == "ntfy":
            url = _cfg("NTFY_URL").rstrip("/")
            topic = _cfg("NTFY_TOPIC")

            if not url or not topic:
                return False, "NTFY_URL 或 NTFY_TOPIC 为空"

            headers = {
                "Title": title,
                "Priority": _cfg("NTFY_PRIORITY", "3") or "3",
            }

            if _cfg("NTFY_TOKEN"):
                headers["Authorization"] = "Bearer " + _cfg("NTFY_TOKEN")

            r = http.post(
                f"{url}/{topic}",
                data=content.encode("utf-8"),
                headers=headers,
                timeout=15,
            )

            return r.status_code in (200, 201, 202), r.text[:500]

        if channel == "wxpusher":
            app_token = _cfg("WXPUSHER_APP_TOKEN")
            if not app_token:
                return False, "WXPUSHER_APP_TOKEN 为空"

            topic_ids = []
            if _cfg("WXPUSHER_TOPIC_IDS"):
                topic_ids = [
                    int(x.strip())
                    for x in _cfg("WXPUSHER_TOPIC_IDS").split(";")
                    if x.strip()
                ]

            uids = []
            if _cfg("WXPUSHER_UIDS"):
                uids = [
                    x.strip()
                    for x in _cfg("WXPUSHER_UIDS").split(";")
                    if x.strip()
                ]

            if not topic_ids and not uids:
                return False, "WXPUSHER_TOPIC_IDS 和 WXPUSHER_UIDS 至少填写一个"

            data = {
                "appToken": app_token,
                "content": f"<h2>{html.escape(title)}</h2><pre style='white-space:pre-wrap'>{html.escape(content)}</pre>",
                "summary": title[:96],
                "contentType": 2,
                "topicIds": topic_ids,
                "uids": uids,
                "verifyPayType": 0,
            }

            r = http.post(
                "https://wxpusher.zjiecode.com/api/send/message",
                json=data,
                timeout=15,
            )
            js = _json(r)
            return js.get("code") == 1000, str(js)

        if channel == "gotify":
            url = _cfg("GOTIFY_URL").rstrip("/")
            token = _cfg("GOTIFY_TOKEN")

            if not url or not token:
                return False, "GOTIFY_URL 或 GOTIFY_TOKEN 为空"

            r = http.post(
                f"{url}/message",
                params={"token": token},
                data={
                    "title": title,
                    "message": content,
                    "priority": _cfg("GOTIFY_PRIORITY", "0") or "0",
                },
                timeout=15,
            )
            js = _json(r)
            return bool(js.get("id")), str(js)

        if channel == "pushdeer":
            key = _cfg("DEER_KEY")
            if not key:
                return False, "DEER_KEY 为空"

            url = _cfg("DEER_URL") or "https://api2.pushdeer.com/message/push"
            r = http.post(
                url,
                data={
                    "pushkey": key,
                    "text": title,
                    "desp": content,
                    "type": "markdown",
                },
                timeout=15,
            )
            js = _json(r)
            ok = False
            try:
                ok = len(js.get("content", {}).get("result", [])) > 0
            except Exception:
                ok = js.get("code") == 0
            return ok, str(js)

        if channel == "webhook":
            url = _cfg("WEBHOOK_URL")
            method = (_cfg("WEBHOOK_METHOD") or "POST").upper()
            content_type = _cfg("WEBHOOK_CONTENT_TYPE") or "application/json"

            if not url:
                return False, "WEBHOOK_URL 为空"

            url = url.replace("$title", urllib.parse.quote_plus(title))
            url = url.replace("$content", urllib.parse.quote_plus(content))

            headers = parse_headers(c.get("WEBHOOK_HEADERS", ""))
            if content_type:
                headers.setdefault("Content-Type", content_type)

            raw_body = str(c.get("WEBHOOK_BODY", "") or "")
            raw_body = raw_body.replace("$title", title).replace("$content", content)

            data = None
            if raw_body:
                data = raw_body.encode("utf-8")
            elif method == "POST":
                if content_type == "application/json":
                    data = json.dumps(
                        {"title": title, "content": content},
                        ensure_ascii=False
                    ).encode("utf-8")
                else:
                    data = f"title={urllib.parse.quote_plus(title)}&content={urllib.parse.quote_plus(content)}".encode("utf-8")

            r = http.request(
                method=method,
                url=url,
                headers=headers,
                data=data,
                timeout=15,
            )

            return 200 <= r.status_code < 300, f"{r.status_code} {r.text[:500]}"

        return False, "未知渠道"

    except Exception as e:
        return False, str(e)


def send_by_ids(title, content, ids=None, source="task"):
    if isinstance(ids, str):
        ids = [ids]
    elif ids is None:
        ids = []
    elif isinstance(ids, tuple):
        ids = list(ids)
    elif not isinstance(ids, list):
        return [{"id": "", "name": "通知选择", "ok": False, "status": "not_sent",
                 "msg": "通知选择格式无效，未发送"}]

    if not ids or any(item_id == "__none__" for item_id in ids):
        return []

    from .notify_actions import notification_config
    try:
        notification_config(allow_legacy=True)
    except RuntimeError as exc:
        return [{"id": "", "name": "通知配置", "ok": False, "status": "not_sent", "msg": str(exc)}]
    except PermissionError:
        return [{"id": "", "name": "通知配置", "ok": False, "status": "not_sent",
                 "msg": "通知配置不可读取，请检查文件权限；未发送"}]
    except Exception:
        return [{"id": "", "name": "通知配置", "ok": False, "status": "not_sent",
                 "msg": "通知配置 JSON 无效或不可读取；未发送"}]

    try:
        items = {item.get("id"): item for item in notify_items() if item.get("id")}
    except Exception:
        return [{"id": "", "name": "通知配置", "ok": False, "status": "not_sent",
                 "msg": "通知配置无法读取或迁移；未发送"}]
    results = []
    real_ids = []
    seen = set()
    for item_id in ids:
        if item_id in ("__default__", "__none__"):
            continue
        if not isinstance(item_id, str) or not item_id:
            results.append({"id": "", "name": "通知选择", "ok": False, "status": "not_sent",
                            "msg": "通知选择无效，未发送"})
            continue
        if item_id in seen:
            continue
        seen.add(item_id)
        item = items.get(item_id)
        if item is None:
            results.append({"id": item_id, "name": item_id, "ok": False, "status": "not_sent",
                            "msg": "通知不存在或已删除，未发送"})
        elif not item.get("enabled", True):
            results.append({"id": item_id, "name": item.get("name") or item_id, "ok": False,
                            "status": "not_sent", "msg": "通知已停用，未发送"})
        else:
            real_ids.append(item_id)

    if not real_ids and "__default__" in ids:
        configured_defaults = get_config().get("notify_default_ids", [])
        if not isinstance(configured_defaults, list):
            results.append({"id": "", "name": "默认通知", "ok": False, "status": "not_sent",
                            "msg": "默认通知选择无效，未发送"})
            configured_defaults = []
        seen_defaults = set()
        for item_id in configured_defaults:
            if not isinstance(item_id, str) or not item_id:
                results.append({"id": "", "name": "默认通知", "ok": False, "status": "not_sent",
                                "msg": "默认通知选择无效，未发送"})
                continue
            if item_id in seen_defaults:
                continue
            seen_defaults.add(item_id)
            item = items.get(item_id)
            if item is None:
                results.append({"id": item_id, "name": item_id, "ok": False, "status": "not_sent",
                                "msg": "默认通知不存在或已删除，未发送"})
            elif not item.get("enabled", True):
                results.append({"id": item_id, "name": item.get("name") or item_id, "ok": False,
                                "status": "not_sent", "msg": "默认通知已停用，未发送"})
            else:
                real_ids.append(item_id)

    if not real_ids:
        return results

    plans = []

    for item_id in real_ids:
        item = items[item_id]
        plans.append((item_id, item, notify_content_chunks(item, content)))

    # Keep normal notifications in their existing part-by-part send order.
    max_parts = max((len(chunks) for _, _, chunks in plans), default=0)
    for part_index in range(max_parts):
        for item_id, item, chunks in plans:
            if part_index >= len(chunks):
                continue

            if len(chunks) > 1:
                part_title = f"{title} [{part_index + 1}/{len(chunks)}]"
            else:
                part_title = title

            try:
                delivery_id = create_notify_delivery(
                    item,
                    part_title,
                    chunks[part_index],
                    source=source,
                )
            except Exception as exc:
                results.append({
                    "id": item_id,
                    "name": item.get("name", item_id),
                    "ok": False,
                    "msg": f"投递记录保存失败：{exc}",
                })
                continue

            try:
                ok, msg = send_one(item, part_title, chunks[part_index])
            except Exception as exc:
                ok, msg = False, str(exc)

            delivery_status = "succeeded" if ok else "failed"
            result_ok = ok
            try:
                persisted = finish_notify_delivery(delivery_id, ok, msg)
            except Exception as exc:
                persisted = False
                persist_error = str(exc)
            else:
                persist_error = "投递记录不存在"

            if not persisted:
                # A successful remote send is not a confirmed delivery until its
                # terminal state is readable from the durable history.
                NOTIFY_ACTIVE_DELIVERIES.discard(delivery_id)
                _invalidate_notify_history_cache()
                try:
                    actual = get_notify_delivery(delivery_id)
                except Exception as exc:
                    actual = None
                    persist_error = f"{persist_error}；查询投递记录失败：{exc}"
                if actual and actual.get("status") in ("succeeded", "failed"):
                    delivery_status = actual["status"]
                    result_ok = delivery_status == "succeeded"
                    msg = f"{msg}；投递结果已按历史记录确认"
                else:
                    delivery_status = "unknown"
                    result_ok = False
                    msg = f"{msg}；投递结果无法确认，已保留为未知，请查询后重试：{persist_error}"

            results.append({
                "id": item_id,
                "name": item.get("name", item_id),
                "ok": result_ok,
                "status": delivery_status,
                "msg": msg,
            })

            print(f"[Notify] {item.get('name')} {'发送成功' if result_ok else '发送失败/未知'}：{msg}")

    return results


def task_notify_ids(task):
    notify = task.get("notify")

    if isinstance(notify, dict):
        mode = notify.get("mode", "none")
        ids = notify.get("ids", [])

        if mode == "none":
            return ["__none__"]
        if mode == "default":
            return ["__default__"]
        if mode == "custom":
            return [x for x in ids if x]

    old_ids = task.get("notify_ids")
    if isinstance(old_ids, list) and old_ids:
        return old_ids

    return ["__none__"]


def extract_user_log_content(log_text):
    text = str(log_text or "")
    lines = text.splitlines()

    if not lines:
        return ""

    start_idx = 0
    if lines and lines[0].startswith("===== 启动任务:"):
        for idx, line in enumerate(lines):
            if line.strip().startswith("====") and idx > 0:
                start_idx = idx + 1
                break

    lines = lines[start_idx:]

    end_idx = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("===== 任务已结束:"):
            end_idx = idx
            break
        if stripped.startswith("===== 通知结果"):
            end_idx = idx
            break

    lines = lines[:end_idx]

    while lines and not lines[0].strip():
        lines.pop(0)

    while lines and not lines[-1].strip():
        lines.pop()

    return "\n".join(lines)


def notify_select_options(selected=None):
    selected = selected or []
    if isinstance(selected, str):
        selected = [selected]

    enabled = enabled_notify_items()

    options = ""
    for item in enabled:
        s = "selected" if item.get("id") in selected else ""
        options += f'<option value="{item.get("id")}" {s}>{html.escape(item.get("name", ""))} [{html.escape(channel_name(item.get("channel")))}]</option>'

    if not options:
        options = '<option value="" disabled>暂无已启用通知</option>'

    return options

# ============================================================
# 正式辅助函数：发送给所有已启用通知 / 系统失败通知
# ============================================================
def send_all_enabled(title, content, source="system"):
    ids = [x.get("id") for x in enabled_notify_items() if x.get("id")]
    return send_by_ids(title, content, ids, source=source)


def send_system_failure(action, message, extra=""):
    try:
        lines = [
            f"时间：{now_str()}",
            f"功能：{action}",
            "结果：失败",
            f"原因：{message}",
        ]

        if extra:
            lines.append("")
            lines.append(str(extra))

        return send_all_enabled(
            f"FLS 系统功能失败：{action}",
            "\n".join(lines),
            source="system",
        )
    except Exception as e:
        print(f"[Notify] 系统失败通知发送失败: {e}")
        return []
