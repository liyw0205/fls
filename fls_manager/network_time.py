"""Explicit header-only network samples; never adjusts an operating system clock."""

import time
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from .utils import LazyModule

requests = LazyModule("requests")
SOURCES = ("https://www.baidu.com", "https://www.qq.com",
           "https://www.aliyun.com", "https://www.cloudflare.com")


def _sample(method, url, remaining):
    timeout = min(2, remaining / 2)
    response = getattr(requests, method)(
        url, timeout=(timeout, timeout), allow_redirects=False, stream=True,
        headers={"User-Agent": "FLS-Manager", "Cache-Control": "no-cache"},
    )
    try:
        if method == "head" and response.status_code == 405:
            return None
        if not 200 <= response.status_code < 300:
            raise ValueError("invalid time response")
        value = response.headers.get("Date", "")
        if not value:
            return None
        if not isinstance(value, str) or len(value) > 128:
            raise ValueError("invalid time header")
        stamp = parsedate_to_datetime(value)
        if stamp.tzinfo is None:
            raise ValueError("network time has no timezone")
        return stamp.astimezone(timezone.utc)
    finally:
        response.close()


def fetch_network_utc_time():
    deadline = time.monotonic() + 12
    for url in SOURCES:
        try:
            for method in ("head", "get"):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("network time unavailable")
                sample = _sample(method, url, remaining)
                if sample is not None:
                    if time.monotonic() > deadline:
                        raise RuntimeError("network time unavailable")
                    return sample
        except (OSError, ValueError, TypeError, OverflowError, requests.RequestException):
            continue
    raise RuntimeError("network time unavailable")


def fetch_network_utc_time_supervised(*, timeout=18):
    from .directory_process import DirectoryProcess
    from .paths import BASE_DIR

    command = [sys.executable, "-c", (
        "from fls_manager.network_time import fetch_network_utc_time; "
        "print(fetch_network_utc_time().isoformat())"
    )]
    deadline = time.monotonic() + timeout
    try:
        with tempfile.TemporaryDirectory(prefix="fls-time-sample-") as workspace, tempfile.TemporaryFile() as output:
            process = DirectoryProcess(
                command, workspace=workspace, cwd=Path(__file__).resolve().parents[1],
                env=os.environ.copy(), lease_path=BASE_DIR / ".backup_native_restore.lock",
                stdout=output, stderr=subprocess.DEVNULL,
            )
            try:
                process.start(timeout=min(5, max(0.001, deadline - time.monotonic())))
                while True:
                    if time.monotonic() >= deadline or os.fstat(output.fileno()).st_size > 128:
                        raise RuntimeError("network time unavailable")
                    try:
                        code = process.wait(timeout=min(0.05, max(0.001, deadline - time.monotonic())))
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if code != 0 or time.monotonic() >= deadline:
                    raise RuntimeError("network time unavailable")
                output.seek(0)
                raw = output.read(129)
                if len(raw) > 128:
                    raise ValueError("invalid sample output")
                sample = datetime.fromisoformat(raw.decode("ascii").strip())
                if sample.tzinfo is None:
                    raise ValueError("invalid sample timezone")
                return sample.astimezone(timezone.utc)
            finally:
                process.stop()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise RuntimeError("network time unavailable") from None
