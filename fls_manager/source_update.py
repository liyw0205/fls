"""Shared, supervised Git maintenance that preserves local work and evidence."""

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import nullcontext
from pathlib import Path

from .backup_lease import release_process_lease, try_process_lease
from .directory_process import DirectoryProcess
from .paths import BASE_DIR

OUTPUT_LIMIT = 1024 * 1024
HASH_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
TARGET_RE = re.compile(r"[0-9a-fA-F]{7,64}\Z")
ID_RE = re.compile(rb"[0-9a-f]{32}\Z")
SWITCH_AND_VERIFY = (
    "import json,subprocess,sys; "
    "switch,verify=json.loads(sys.argv[1]); "
    "code=subprocess.call(switch,stdout=subprocess.DEVNULL); "
    "sys.exit(code if code else subprocess.call(verify))"
)
MESSAGES = {
    "source_busy": "另一个源码维护操作仍在执行，请等待原操作结束",
    "source_restore_busy": "面板正在恢复数据，暂时不能维护源码",
    "source_guard_failed": "源码维护身份无法核对，已保留现场，请稍后重试",
    "invalid_source_target": "请选择有效的源码提交哈希",
    "source_not_repository": "当前部署不包含可维护的 Git 源码仓库",
    "source_read_failed": "读取源码状态失败，已保留本地文件",
    "source_dirty": "源码存在本地修改或未解决的冲突，请先保存并处理后再更新",
    "source_index_flags": "源码启用了忽略跟踪修改或稀疏检出，请先恢复普通检出再更新",
    "source_changed": "源码版本已变化，请重新读取并确认目标版本",
    "source_fetch_failed": "刷新远程源码失败，请检查服务端网络后重试",
    "source_target_missing": "无法唯一确定目标提交，请刷新源码记录后重新选择",
    "source_checkout_failed": "切换源码失败，可能存在本地文件冲突，请核对当前版本与原文件",
    "source_verify_failed": "无法确认源码切换结果，请重新读取当前版本，勿直接重复更新",
}


class SourceUpdateError(RuntimeError):
    def __init__(self, code):
        super().__init__(MESSAGES[code])
        self.code = code


class SourceOperation:
    def __init__(self, root):
        self.root = Path(root)
        self.active_path = self.root / ".source-maintenance-active.lock"
        self.gates = self.root / ".source-maintenance-gates"
        self.gate_path = self.gates / (uuid.uuid4().hex + ".lock")
        self.restore_fd = self.active_fd = self.gate_fd = None

    def __enter__(self):
        transaction = exclusive = None
        try:
            self.restore_fd = try_process_lease(self.root / ".backup_native_restore.lock", shared=True)
            if self.restore_fd is None:
                raise SourceUpdateError("source_restore_busy")
            transaction = try_process_lease(self.root / ".source-maintenance-admission.lock")
            if transaction is None:
                raise SourceUpdateError("source_busy")
            exclusive = try_process_lease(self.active_path)
            if exclusive is None:
                raise SourceUpdateError("source_busy")
            self.gates.mkdir(mode=0o700, exist_ok=True)
            info = self.gates.lstat()
            if (not stat.S_ISDIR(info.st_mode) or self.gates.is_symlink()
                    or (hasattr(self.gates, "is_junction") and self.gates.is_junction())):
                raise SourceUpdateError("source_guard_failed")
            os.lseek(exclusive, 1, os.SEEK_SET)
            previous = os.read(exclusive, 33)
            if previous:
                if not ID_RE.fullmatch(previous):
                    raise SourceUpdateError("source_guard_failed")
                previous_path = self.gates / (previous.decode("ascii") + ".lock")
                try:
                    retired = try_process_lease(previous_path, create=False)
                except FileNotFoundError:
                    retired = None
                else:
                    if retired is None:
                        raise SourceUpdateError("source_busy")
                    try:
                        os.lseek(retired, 1, os.SEEK_SET)
                        os.write(retired, b"0")
                        os.fsync(retired)
                    finally:
                        release_process_lease(retired)
                    previous_path.unlink()
            self.gate_fd = try_process_lease(self.gate_path, shared=True)
            if self.gate_fd is None:
                raise SourceUpdateError("source_guard_failed")
            os.lseek(self.gate_fd, 1, os.SEEK_SET)
            os.write(self.gate_fd, b"1")
            os.fsync(self.gate_fd)
            os.lseek(exclusive, 1, os.SEEK_SET)
            os.write(exclusive, self.gate_path.stem.encode("ascii"))
            os.ftruncate(exclusive, 33)
            os.fsync(exclusive)
            # Admission stays serialized while the exclusive probe becomes shared.
            release_process_lease(exclusive)
            exclusive = None
            self.active_fd = try_process_lease(self.active_path, create=False, shared=True)
            if self.active_fd is None:
                raise SourceUpdateError("source_guard_failed")
            return self
        except BaseException as error:
            self.__exit__(None, None, None)
            if isinstance(error, (OSError, ValueError, RuntimeError)) and not isinstance(error, SourceUpdateError):
                raise SourceUpdateError("source_guard_failed") from error
            raise
        finally:
            release_process_lease(exclusive)
            release_process_lease(transaction)

    def __exit__(self, *error):
        try:
            if self.gate_fd is not None:
                os.lseek(self.gate_fd, 1, os.SEEK_SET)
                os.write(self.gate_fd, b"0")
                os.fsync(self.gate_fd)
        finally:
            for name in ("gate_fd", "active_fd", "restore_fd"):
                fd = getattr(self, name)
                setattr(self, name, None)
                release_process_lease(fd)

    def run_git(self, args, *, timeout=15, failure="source_read_failed", verify_head=False):
        if self.active_fd is None or self.gate_fd is None:
            raise SourceUpdateError("source_guard_failed")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", GIT_OPTIONAL_LOCKS="0")
        try:
            with tempfile.TemporaryDirectory(prefix="fls-source-command-") as workspace:
                hooks = Path(workspace) / "hooks"
                hooks.mkdir()
                prefix = [
                    "git", "--no-pager", "--no-replace-objects", "--no-optional-locks",
                    "-c", "core.fsmonitor=false", "-c", "gc.auto=0",
                    "-c", "maintenance.auto=false", "-c", "submodule.recurse=false",
                    "-c", "color.ui=false", "-c", "log.showSignature=false",
                    "-c", f"core.hooksPath={hooks}",
                ]
                command = prefix + list(args)
                if verify_head:
                    # The selected revision may remove this supervisor module.
                    # Both Git commands must run under the guard loaded before checkout.
                    command = [sys.executable, "-c", SWITCH_AND_VERIFY, json.dumps([
                        command, prefix + ["rev-parse", "--verify", "HEAD"],
                    ])]
                with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                    process = DirectoryProcess(
                        command, workspace=workspace, cwd=self.root, env=env,
                        lease_path=self.root / ".backup_native_restore.lock",
                        job_lease_path=self.gate_path, admission_lease_paths=[self.active_path],
                        stdout=output, stderr=errors,
                    )
                    deadline = time.monotonic() + timeout
                    try:
                        process.start(timeout=min(timeout, 5))
                        while True:
                            if (os.fstat(output.fileno()).st_size + os.fstat(errors.fileno()).st_size > OUTPUT_LIMIT
                                    or time.monotonic() >= deadline):
                                raise SourceUpdateError(failure)
                            try:
                                code = process.wait(timeout=min(0.05, max(0.001, deadline - time.monotonic())))
                                break
                            except subprocess.TimeoutExpired:
                                continue
                        output.seek(0)
                        raw = output.read(OUTPUT_LIMIT + 1)
                        if code != 0 or len(raw) + os.fstat(errors.fileno()).st_size > OUTPUT_LIMIT:
                            raise SourceUpdateError(failure)
                        return raw
                    finally:
                        process.stop()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            if isinstance(error, SourceUpdateError):
                raise
            raise SourceUpdateError(failure) from error

    def head(self):
        raw = self.run_git(["rev-parse", "--verify", "HEAD"]).decode("ascii").strip()
        if not HASH_RE.fullmatch(raw):
            raise SourceUpdateError("source_read_failed")
        return raw

    def verify_repository(self):
        if not (self.root / ".git").exists():
            raise SourceUpdateError("source_not_repository")
        if self.run_git(["rev-parse", "--show-prefix"]).strip():
            raise SourceUpdateError("source_not_repository")

    def assert_clean(self):
        if self.run_git(["status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=none"]):
            raise SourceUpdateError("source_dirty")
        # Git normally hides these entries, including files checkout may overwrite.
        entries = self.run_git(["ls-files", "-v", "-z"]).split(b"\0")
        if any(entry and not entry.startswith(b"H ") for entry in entries):
            raise SourceUpdateError("source_index_flags")

    def fetch(self):
        self.run_git(
            ["fetch", "--all", "--prune", "--no-recurse-submodules"],
            timeout=120, failure="source_fetch_failed",
        )


def refresh_source(*, progress=None, operation=None, expected_head=None):
    if expected_head is not None and (not isinstance(expected_head, str) or not HASH_RE.fullmatch(expected_head)):
        raise SourceUpdateError("invalid_source_target")
    progress = progress or (lambda stage: None)
    with (SourceOperation(BASE_DIR) if operation is None else nullcontext(operation)) as operation:
        operation.verify_repository()
        if expected_head is not None and operation.head() != expected_head:
            raise SourceUpdateError("source_changed")
        progress("fetching")
        operation.fetch()
        if expected_head is not None and operation.head() != expected_head:
            raise SourceUpdateError("source_changed")
        progress("refreshed")


def update_source(target, *, expected_head=None, progress=None, operation=None):
    if (not isinstance(target, str) or not TARGET_RE.fullmatch(target)
            or (expected_head is not None and (not isinstance(expected_head, str) or not HASH_RE.fullmatch(expected_head)))):
        raise SourceUpdateError("invalid_source_target")
    progress = progress or (lambda stage: None)
    with (SourceOperation(BASE_DIR) if operation is None else nullcontext(operation)) as operation:
        operation.verify_repository()
        progress("checking")
        before = operation.head()
        if expected_head is not None and before != expected_head:
            raise SourceUpdateError("source_changed")
        operation.assert_clean()
        progress("fetching")
        operation.fetch()
        progress("checking")
        if operation.head() != before:
            raise SourceUpdateError("source_changed")
        operation.assert_clean()
        resolved = operation.run_git(
            ["rev-parse", "--verify", target.lower() + "^{commit}"], failure="source_target_missing",
        ).decode("ascii").strip()
        if not HASH_RE.fullmatch(resolved):
            raise SourceUpdateError("source_target_missing")
        progress("switching")
        after = operation.run_git(
            ["checkout", "--detach", "--no-overwrite-ignore", resolved, "--"],
            timeout=120, failure="source_checkout_failed", verify_head=True,
        ).decode("ascii").strip()
        if after != resolved:
            raise SourceUpdateError("source_verify_failed")
        progress("verified")
        return {"before": before, "after": resolved, "runtime_applied": False}
