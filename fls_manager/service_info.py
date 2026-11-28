"""Read bounded local source metadata without starting maintenance operations."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from datetime import datetime, timezone

from .directory_process import DirectoryProcess
from .paths import BASE_DIR
from .receipt_io import open_receipt
from .sensitive import mask_sensitive_text

HISTORY_LIMIT = 10
OUTPUT_LIMIT = 64 * 1024
SNAPSHOT_TIMEOUT = 8
HASH_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
LOG_FORMAT = "%H%x00%cI%x00%<(256,trunc)%s"
SOURCE_MESSAGES = {
    "ready": "",
    "git_missing": "服务端未安装 Git",
    "not_repository": "当前部署不包含 Git 源码仓库",
    "unavailable": "暂时无法读取源码信息，请稍后重试",
    "changed": "读取期间源码版本已变化，请重新读取",
}


class SourceInfoError(RuntimeError):
    pass


def capture_runtime_info():
    version, code = "", 0
    try:
        fd = open_receipt(BASE_DIR / "version.json")
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError("invalid version file")
            raw = source.read(16385)
        if len(raw) > 16384:
            raise ValueError("version file too large")
        data = json.loads(raw)
        if (isinstance(data, dict) and isinstance(data.get("version"), str)
                and re.fullmatch(r"[A-Za-z0-9._+\-]{1,64}", data["version"])
                and type(data.get("versionCode")) is int and 0 < data["versionCode"] < 2 ** 31):
            version, code = data["version"], data["versionCode"]
    except (OSError, ValueError, RuntimeError, RecursionError):
        pass
    return {
        "worker_id": uuid.uuid4().hex,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "python_version": sys.version.split()[0],
        "startup_version": version,
        "startup_version_code": code,
    }


def _read_git(args, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SourceInfoError("source read timed out")
    # Git repository overrides must not redirect inspection outside BASE_DIR.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", GIT_OPTIONAL_LOCKS="0")
    command = [
        "git", "--no-pager", "--no-replace-objects", "--no-optional-locks",
        "-c", "core.fsmonitor=false", "-c", "gc.auto=0",
        "-c", "maintenance.auto=false", "-c", "log.showSignature=false",
        "-c", "color.ui=false",
    ] + list(args)
    with tempfile.TemporaryDirectory(prefix="fls-source-info-") as workspace, tempfile.TemporaryFile() as output:
        process = DirectoryProcess(
            command, workspace=workspace, cwd=str(BASE_DIR), env=env,
            lease_path=BASE_DIR / ".backup_native_restore.lock",
            stdout=output, stderr=subprocess.DEVNULL,
        )
        try:
            process.start(timeout=min(2, remaining))
            while True:
                if os.fstat(output.fileno()).st_size > OUTPUT_LIMIT:
                    raise SourceInfoError("source output too large")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SourceInfoError("source read timed out")
                try:
                    code = process.wait(timeout=min(0.05, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
            output.seek(0)
            raw = output.read(OUTPUT_LIMIT + 1)
            if code != 0 or len(raw) > OUTPUT_LIMIT:
                raise SourceInfoError("source read failed")
            return raw.decode("utf-8", errors="replace")
        finally:
            process.stop()


def _commits(raw):
    rows = []
    for line in raw.splitlines():
        fields = line.split("\0")
        if len(fields) != 3 or not HASH_RE.fullmatch(fields[0]) or len(fields[1]) > 40:
            raise SourceInfoError("invalid source metadata")
        date = datetime.fromisoformat(fields[1])
        if date.tzinfo is None:
            raise SourceInfoError("invalid source timestamp")
        subject = "".join(char for char in fields[2] if not unicodedata.category(char).startswith("C"))
        rows.append({"sha": fields[0], "date": fields[1], "subject": mask_sensitive_text(subject.strip())[:256]})
    if len(rows) > HISTORY_LIMIT or len({row["sha"] for row in rows}) != len(rows):
        raise SourceInfoError("invalid source history")
    return rows


def source_snapshot():
    source = {"status": "ready", "message": "", "current": None, "commits": [], "history_limit": HISTORY_LIMIT}

    def unavailable(status):
        return {**source, "status": status, "message": SOURCE_MESSAGES[status]}

    if not shutil.which("git"):
        return unavailable("git_missing")
    if not (BASE_DIR / ".git").exists():
        return unavailable("not_repository")
    deadline = time.monotonic() + SNAPSHOT_TIMEOUT
    try:
        if _read_git(["rev-parse", "--show-prefix"], deadline).strip():
            return unavailable("not_repository")
        current_rows = _commits(_read_git(["log", "--no-notes", "--no-decorate", "--no-show-signature", "-1", f"--format={LOG_FORMAT}", "HEAD", "--"], deadline))
        if len(current_rows) != 1:
            raise SourceInfoError("missing source HEAD")
        commits = _commits(_read_git(["log", "--no-notes", "--no-decorate", "--no-show-signature", f"--max-count={HISTORY_LIMIT}", f"--format={LOG_FORMAT}", "--all", "--"], deadline))
        head = _read_git(["rev-parse", "--verify", "HEAD"], deadline).strip()
        if head != current_rows[0]["sha"]:
            return unavailable("changed")
        source.update(current=current_rows[0], commits=commits)
        return source
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return unavailable("unavailable")


def maintenance_info(runtime):
    from .instance_identity import current_instance
    from .panel_control import available

    return {
        "ok": True,
        "api_version": 1,
        "runtime": dict(runtime),
        "instance": current_instance(),
        "source": source_snapshot(),
        "capabilities": {
            "source_info": True, "source_history": True,
            "source_refresh": True, "source_update": True,
            "panel_control": available(), "virtual_time": False,
        },
    }
