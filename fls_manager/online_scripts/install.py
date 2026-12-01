import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path

from ..paths import BASE_DIR, SCRIPT_DIR
from ..directory_jobs import directory_job, start_directory_job
from ..script_workspace import script_workspace_lease_path
from ..directory_process import DirectoryProcess
from ..log_access import open_log_file
from ..models import TaskSchedulerReloadError, load_tasks
from ..online_install_actions import mark_attempted, observe
from ..utils import now_str, LazyModule, prune_completed_records
from ..proxy import (
    requests_proxy_dict,
    apply_proxy_env,
    github_proxy_url,
    build_git_command_with_github_proxy,
    validate_proxy_id,
)
from .constants import (
    ONLINE_INSTALL_RUNNING,
    ONLINE_INSTALL_STOPPING,
    ONLINE_INSTALL_LOCK,
    ONLINE_INSTALL_TIMEOUT_SECONDS,
    active_online_install_for_script,
    get_online_install_job,
    persist_online_install,
    _install_snapshot,
    _load_persisted_online_install,
)
from .logs import append_log
from .tasks import import_task_if_needed, validate_online_task_import

requests = LazyModule("requests")


class InstallCommandError(RuntimeError):
    def __init__(self, message, returncode=None):
        super().__init__(message)
        self.returncode = returncode


class InstallTimeout(InstallCommandError):
    pass


class InstallStopped(InstallCommandError):
    pass


class InstallCommandUncertain(InstallCommandError):
    pass


def _persist_install_state(info):
    try:
        persist_online_install(info)
        info.pop("stop_receipt_confirmation_required", None)
        return True
    except Exception as e:
        try:
            persisted = _load_persisted_online_install(info.get("id"))
            if persisted and _install_snapshot(persisted) == _install_snapshot(info):
                info.pop("stop_receipt_confirmation_required", None)
                return True
        except Exception:
            pass
        detail = f"保存安装状态失败：{e}"
        info["persistence_error"] = detail
        info["error"] = "；".join(filter(None, (info.get("error"), detail)))
        print(detail, flush=True)
        return False


def _set_install_phase(info, phase, *, persist=True):
    """Persist a coarse stage before the next irreversible install action."""
    info["phase"] = phase
    info["updated_at"] = now_str()
    return _persist_install_state(info) if persist else True


def _require_install_phase(info, phase):
    if not _set_install_phase(info, phase):
        raise RuntimeError(f"安装阶段 {phase} 回执未能确认保存，未开始后续操作")


def _update_download_progress(install_id, state, kind, downloaded_bytes=0, total_bytes=None, *, force=False):
    downloaded_bytes = max(0, int(downloaded_bytes or 0))
    if total_bytes is not None:
        total_bytes = max(0, int(total_bytes))
        if downloaded_bytes > total_bytes:
            total_bytes = None
            if state == "downloading":
                state = "indeterminate"
    with ONLINE_INSTALL_LOCK:
        info = ONLINE_INSTALL_RUNNING.get(install_id)
        if not isinstance(info, dict):
            return
        info["download_progress"] = {
            "state": state,
            "kind": kind,
            "downloaded_bytes": downloaded_bytes,
            "total_bytes": total_bytes,
            "updated_at": now_str(),
        }
        current = time.monotonic()
        last_saved = float(info.get("_progress_saved_at") or 0)
        if not force and current - last_saved < 0.5:
            return
        info["_progress_saved_at"] = current
        try:
            persist_online_install(info)
            info.pop("download_progress_persistence_error", None)
        except Exception as exc:
            # Progress is observational; a write failure must not interrupt the install.
            info["download_progress_persistence_error"] = str(exc)[:300]


def _fingerprint_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 128), b""):
            digest.update(chunk)
    stat_result = os.stat(path)
    return {"kind": "file", "size": stat_result.st_size, "sha256": digest.hexdigest()}


def _publish_new_file(temp_file, target):
    link = getattr(os, "link", None)
    if callable(link):
        try:
            link(temp_file, target)
            return
        except (OSError, NotImplementedError) as exc:
            if isinstance(exc, NotImplementedError):
                pass
            else:
                unsupported = {errno.ENOSYS, errno.EPERM}
                unsupported.update(
                    value for value in (getattr(errno, "ENOTSUP", None), getattr(errno, "EOPNOTSUPP", None))
                    if value is not None
                )
                if exc.errno not in unsupported:
                    raise

    # Some Android Python builds omit os.link. Reserve the destination exclusively,
    # then atomically replace that reservation with the completed temporary file.
    mode = stat.S_IMODE(temp_file.stat().st_mode)
    fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    reservation = os.fstat(fd)
    os.close(fd)
    try:
        os.replace(temp_file, target)
    except Exception:
        try:
            current = os.stat(target, follow_symlinks=False)
            if (current.st_dev, current.st_ino) == (reservation.st_dev, reservation.st_ino):
                os.unlink(target)
        except OSError:
            pass
        raise


def _fingerprint_path(path):
    path = os.fspath(path)
    if os.path.islink(path):
        return {"kind": "symlink", "target": os.readlink(path)}
    if os.path.isfile(path):
        return _fingerprint_file(path)
    if os.path.isdir(path):
        entries = []
        root = os.path.abspath(path)
        for current, dirs, files in os.walk(root, followlinks=False):
            dirs.sort()
            files.sort()
            for name in dirs + files:
                child = os.path.join(current, name)
                relative = os.path.relpath(child, root).replace(os.sep, "/")
                stat_result = os.lstat(child)
                kind = "symlink" if os.path.islink(child) else "dir" if os.path.isdir(child) else "file"
                entries.append((relative, kind, stat_result.st_size, stat_result.st_mtime_ns))
        digest = hashlib.sha256(json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        return {"kind": "directory", "entries": len(entries), "sha256": digest}
    return {"kind": "missing"}


def _task_snapshot_for_install(info):
    selected = set(str(value) for value in (info.get("selected_task_indexes") or []))
    if not info.get("import_task") or not selected:
        return []
    script_id = str(info.get("script_id") or "")
    tasks = []
    for task in load_tasks():
        if str(task.get("online_script_id") or "") != script_id:
            continue
        key = str(task.get("online_script_task_key") or "")
        if key.count(":") >= 2 and key.split(":", 2)[1] in selected:
            tasks.append(task)
    return tasks


def _task_snapshot_fingerprint(snapshot):
    payload = json.dumps(snapshot or [], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def capture_install_outputs(info, target=None):
    """Record the files/tasks created by this install for later recovery checks."""
    if target is None:
        target = info.get("target_path")
    if not target:
        return _persist_install_state(info)
    info["target_path"] = str(target)
    info["target_fingerprint"] = _fingerprint_path(target)
    if info.get("import_task"):
        snapshot = _task_snapshot_for_install(info)
        info["task_snapshot"] = snapshot
        info["tasks_fingerprint"] = _task_snapshot_fingerprint(snapshot)
    info["updated_at"] = now_str()
    return _persist_install_state(info)


def verify_install_outputs(info):
    """Compare durable install evidence with current files without mutating them."""
    result = {"checked": False, "changed": False, "target": "not_recorded", "tasks": "not_recorded"}
    expected_target = info.get("target_fingerprint")
    target_path = str(info.get("target_path") or "")
    if expected_target and target_path:
        try:
            target = Path(os.path.abspath(target_path))
            # Resolve parent aliases while fingerprinting a leaf symlink itself.
            target = target.parent.resolve() / target.name
            try:
                target.relative_to(SCRIPT_DIR.resolve())
            except ValueError as exc:
                raise RuntimeError("目标路径超出 scripts 目录") from exc
            result["target"] = "unchanged" if _fingerprint_path(target) == expected_target else "changed"
        except Exception as exc:
            result["target"] = "unreadable"
            result["target_error"] = str(exc)
        result["checked"] = True
    expected_tasks = info.get("tasks_fingerprint")
    if expected_tasks:
        try:
            actual = _task_snapshot_for_install(info)
            result["tasks"] = "unchanged" if _task_snapshot_fingerprint(actual) == expected_tasks else "changed"
        except Exception as exc:
            result["tasks"] = "unreadable"
            result["tasks_error"] = str(exc)
        result["checked"] = True
    result["changed"] = result["target"] in ("changed", "unreadable") or result["tasks"] in ("changed", "unreadable")
    return result


def get_running_install_by_script_id(script_id):
    return active_online_install_for_script(script_id)


def online_install_should_stop(install_id):
    with ONLINE_INSTALL_LOCK:
        if install_id:
            get_online_install_job(install_id)
        return install_id in ONLINE_INSTALL_STOPPING


def terminate_install_process(proc):
    if not proc:
        return True, ""

    try:
        proc.stop(timeout=10)
        if proc.poll() is not None:
            return True, ""
    except Exception as exc:
        try:
            if proc.poll() is not None:
                return True, ""
        except Exception:
            pass
        return False, f"停止安装进程树失败：{exc}；无法确认安装进程已退出"
    return False, "无法确认安装进程已退出"


def _interrupt_install_command(install_id, proc, reason, retry=False):
    with ONLINE_INSTALL_LOCK:
        info = ONLINE_INSTALL_RUNNING.get(install_id)
        if not info or info.get("process") is not proc or not info.get("running"):
            return True, ""
        stop_lock = info.setdefault("stop_lock", threading.Lock())

    # Serialize signals per job, never blocking the worker's state lock while waiting.
    with stop_lock:
        with ONLINE_INSTALL_LOCK:
            if not info.get("running") or info.get("process") is not proc or proc.poll() is not None:
                return True, ""
            if info.get("command_interruption") and not retry:
                return False, info.get("error", "")
            info.setdefault("command_interruption", reason)
            reason = info["command_interruption"]
        ok, detail = terminate_install_process(proc)
        with ONLINE_INSTALL_LOCK:
            if info.get("running") and info.get("process") is proc and proc.poll() is None:
                info["status"] = "超时（停止失败）" if reason == "timeout" else "停止失败"
                info["error"] = (
                    f"安装命令超时，超过 {ONLINE_INSTALL_TIMEOUT_SECONDS} 秒；{detail}"
                    if reason == "timeout" else detail
                )
                info["updated_at"] = now_str()
                if not _persist_install_state(info):
                    info["stop_receipt_confirmation_required"] = True
        return ok, detail


def request_stop_online_install(install_id):
    with ONLINE_INSTALL_LOCK:
        snapshot = get_online_install_job(install_id)
        if not snapshot:
            return False, "安装记录不存在"
        if snapshot.get("status") == "结果未知":
            return False, "安装任务结果未知，面板重启后无法停止，请检查日志和脚本目录"
        info = ONLINE_INSTALL_RUNNING.get(install_id)
        local = info is not None
        if info is None and snapshot.get("_worker_active"):
            info = dict(snapshot)
        if not info or not info.get("running"):
            return False, "安装任务已结束"

        if local and info.get("stop_requested") and info.get("status") == "停止中":
            observe("unchanged", "already_requested", "not_applicable", "not_applicable", "stop_already_requested")
            return True, "已请求停止安装"

        previous_status = info.get("status")
        previous_error = info.get("error")
        previous_persistence_error = info.get("persistence_error")
        previous_stop = {key: info.get(key) for key in ("stop_requested", "stop_request_id")}
        info["status"] = "停止中"
        info["stop_requested"] = True
        info["stop_request_id"] = uuid.uuid4().hex
        info["error"] = ""
        info.pop("persistence_error", None)
        info["updated_at"] = now_str()
        info["_stop_submission"] = True
        try:
            mark_attempted()
            saved = _persist_install_state(info)
        finally:
            info.pop("_stop_submission", None)
        if not saved:
            detail = info.get("persistence_error") or "停止状态回执未能确认保存"
            info["status"] = previous_status
            info["error"] = previous_error or ""
            info.update(previous_stop)
            if previous_persistence_error:
                info["persistence_error"] = previous_persistence_error
            else:
                info.pop("persistence_error", None)
            raise RuntimeError(detail)
        observe("requested", "persisted", "not_applicable", "not_applicable", "stop_requested")
        info.pop("stop_receipt_confirmation_required", None)
        if local:
            ONLINE_INSTALL_STOPPING.add(install_id)
        proc = info.get("process") if local else None
        log_file = info.get("log_file")

    log_error = ""
    if log_file:
        try:
            append_log(log_file, "")
            append_log(log_file, f"===== 用户请求停止安装: {now_str()} =====")
        except Exception as e:
            detail = str(e).replace("\x00", "")[:500]
            log_error = f"停止请求日志写入失败：{detail}"
            with ONLINE_INSTALL_LOCK:
                info["stop_warning"] = log_error
                info["updated_at"] = now_str()
                try:
                    current = get_online_install_job(install_id) or info
                    persist_online_install(dict(current, stop_warning=log_error, updated_at=info["updated_at"]))
                except Exception as persist_error:
                    receipt_detail = str(persist_error).replace("\x00", "")[:300]
                    log_error += f"；停止诊断回执保存失败：{receipt_detail}"
                    info["stop_warning"] = log_error[:1000]

    if proc:
        info["_stop_attempted_id"] = info.get("stop_request_id")
        ok, detail = _interrupt_install_command(install_id, proc, "stop", retry=True)
        if not ok and proc.poll() is None:
            return False, "；".join(filter(None, (f"停止失败：{detail}", log_error)))

    return True, "；".join(filter(None, ("已请求停止安装", log_error)))


def online_script_target(item):
    link_name = str(
        item.get("link_name") or item.get("id") or "script"
    ).strip().strip("/")

    if not link_name or link_name in (".", ".."):
        raise RuntimeError("link_name 非法")

    target = (SCRIPT_DIR / link_name).resolve()
    base = SCRIPT_DIR.resolve()

    if target != base and not str(target).startswith(str(base) + os.sep):
        raise RuntimeError("目标路径非法")

    return target


def command_list_to_text(cmd):
    return " ".join(str(x) for x in cmd)


@directory_job(scripts=True)
def run_logged_command(cmd, cwd, log_file, env=None, shell=False, install_id=""):
    append_log(log_file, "")
    append_log(
        log_file,
        f"$ {cmd if isinstance(cmd, str) else command_list_to_text(cmd)}"
    )
    append_log(log_file, f"cwd: {cwd}")
    append_log(log_file, "------------------------------------------------------------")

    with tempfile.TemporaryDirectory(prefix="fls-online-install-") as workspace, open_log_file(log_file, "ab", buffering=0, legacy_root=True) as log_fp:
        proc = None
        gate_attempted = False
        try:
            with ONLINE_INSTALL_LOCK:
                if install_id and online_install_should_stop(install_id):
                    raise InstallStopped("安装已停止")
                proc = DirectoryProcess(
                    cmd, workspace=workspace, cwd=cwd, env=env or os.environ.copy(), shell=shell,
                    lease_path=BASE_DIR / ".backup_native_restore.lock", stdout=log_fp,
                    stderr=subprocess.STDOUT, stop_grace_seconds=1,
                    job_lease_path=(
                        ONLINE_INSTALL_LOCK.lease_path(install_id)
                        if install_id in ONLINE_INSTALL_LOCK.owners else None
                    ),
                    admission_lease_paths=[script_workspace_lease_path()],
                )
                gate_attempted = True
                proc.start()
                info = ONLINE_INSTALL_RUNNING.get(install_id)
                if info is not None:
                    info["process"] = proc
                    info.pop("command_interruption", None)
            deadline = time.monotonic() + ONLINE_INSTALL_TIMEOUT_SECONDS
            interruption_attempted = False
            while proc.poll() is None:
                stopping = install_id and online_install_should_stop(install_id)
                retry_stop = bool(
                    stopping and info is not None
                    and info.get("stop_request_id") != info.get("_stop_attempted_id")
                )
                if retry_stop or (not interruption_attempted and (stopping or time.monotonic() >= deadline)):
                    interruption_attempted = True
                    reason = "stop" if stopping else "timeout"
                    if info is not None:
                        with ONLINE_INSTALL_LOCK:
                            already_attempted = bool(info.get("command_interruption"))
                            if stopping:
                                info["_stop_attempted_id"] = info.get("stop_request_id")
                        if not already_attempted or retry_stop:
                            _interrupt_install_command(install_id, proc, reason, retry=retry_stop)
                    else:
                        terminate_install_process(proc)
                time.sleep(0.1)

            return_code = proc.wait(timeout=0)
        except InstallCommandError:
            raise
        except Exception as exc:
            if gate_attempted:
                raise InstallCommandUncertain(f"无法确认安装命令结果：{exc}") from exc
            raise
        finally:
            if proc is not None:
                try:
                    proc.stop()
                except Exception as exc:
                    raise InstallCommandUncertain(f"无法确认安装进程树清理结果：{exc}") from exc
        with ONLINE_INSTALL_LOCK:
            interruption = info.pop("command_interruption", "") if info is not None else ""
            if info is not None:
                info["process"] = None

    append_log(log_file, "------------------------------------------------------------")
    append_log(log_file, f"命令结束，退出码：{return_code}")

    if interruption == "timeout" or (info is None and interruption_attempted):
        raise InstallTimeout(f"安装命令超时，超过 {ONLINE_INSTALL_TIMEOUT_SECONDS} 秒", return_code)
    if interruption == "stop":
        raise InstallStopped("安装已停止", return_code)
    if return_code != 0:
        raise InstallCommandError(f"命令执行失败，退出码：{return_code}", return_code)


@directory_job(scripts=True)
def download_online_script_logged(item, proxy_id, log_file, force=False, install_id=""):
    validate_proxy_id(proxy_id)
    SCRIPT_DIR.mkdir(parents=True, exist_ok=True)

    script_type = item.get("type")
    link = item.get("link")
    target = online_script_target(item)

    append_log(log_file, "")
    append_log(log_file, "===== 下载在线脚本 =====")
    append_log(log_file, f"脚本类型: {script_type}")
    append_log(log_file, f"原始链接: {link}")
    append_log(log_file, f"保存目标: {target}")
    append_log(log_file, f"代理ID: {proxy_id or '不使用代理'}")
    append_log(log_file, f"允许覆盖/更新: {'是' if force else '否'}")
    append_log(log_file, "============================================================")

    if install_id and online_install_should_stop(install_id):
        raise InstallStopped("安装已停止")

    if target.exists() and not force:
        raise FileExistsError(f"目标已存在，为避免意外覆盖已停止：{target}")

    if script_type == "raw":
        if target.exists() and target.is_dir():
            raise RuntimeError(f"目标已存在且是文件夹，无法覆盖为文件：{target}")

        target.parent.mkdir(parents=True, exist_ok=True)

        real_url = github_proxy_url(link, proxy_id, verify=True)

        if real_url == link:
            append_log(log_file, "GitHub 代理不可用或未启用，使用原始下载地址")
        else:
            append_log(log_file, f"使用 GitHub 代理下载地址：{real_url}")

        append_log(log_file, f"开始下载文件：{real_url}")

        temp_file = target.with_name(f".fls-download-{uuid.uuid4().hex}.part")
        temp_created = False
        try:
            with closing(requests.get(
                real_url,
                timeout=60,
                stream=True,
                headers={"User-Agent": "Mozilla/5.0 FLS-Manager"},
                proxies=requests_proxy_dict(proxy_id),
            )) as r:
                r.raise_for_status()
                content_length = str(r.headers.get("Content-Length") or "").strip()
                total_bytes = int(content_length) if content_length.isdecimal() else None
                downloaded_bytes = 0
                progress_state = "downloading" if total_bytes is not None else "indeterminate"
                if install_id:
                    _update_download_progress(
                        install_id, progress_state, "raw", downloaded_bytes, total_bytes, force=True,
                    )
                with temp_file.open("xb") as f:
                    temp_created = True
                    for chunk in r.iter_content(chunk_size=1024 * 128):
                        if install_id and online_install_should_stop(install_id):
                            raise InstallStopped("安装已停止")
                        if chunk:
                            f.write(chunk)
                            downloaded_bytes += len(chunk)
                            if install_id:
                                current_total = total_bytes if total_bytes is None or downloaded_bytes <= total_bytes else None
                                current_state = "downloading" if current_total is not None else "indeterminate"
                                _update_download_progress(
                                    install_id, current_state, "raw", downloaded_bytes, current_total,
                                )
                    f.flush()
                    os.fsync(f.fileno())
                if install_id:
                    final_total = total_bytes if total_bytes is not None and downloaded_bytes == total_bytes else None
                    _update_download_progress(
                        install_id, "complete", "raw", downloaded_bytes, final_total, force=True,
                    )

            if target.exists():
                temp_file.chmod(stat.S_IMODE(target.stat().st_mode))
            if target.suffix.lower() in (".sh", ".bash"):
                temp_file.chmod(temp_file.stat().st_mode | 0o755)

            # Stop and publication have one ordering; link provides atomic no-overwrite.
            with ONLINE_INSTALL_LOCK:
                if install_id and online_install_should_stop(install_id):
                    raise InstallStopped("安装已停止")
                if force:
                    os.replace(temp_file, target)
                else:
                    _publish_new_file(temp_file, target)
        finally:
            if temp_created:
                try:
                    temp_file.unlink(missing_ok=True)
                except OSError as e:
                    append_log(log_file, f"清理临时下载文件失败：{temp_file}：{e}")

        append_log(log_file, f"文件下载完成：{target}")
        return target

    if script_type == "repo":
        git_bin = shutil.which("git")
        if not git_bin:
            raise RuntimeError("未安装 git，无法下载仓库")

        env = os.environ.copy()
        env = apply_proxy_env(env, proxy_id)
        if install_id:
            _update_download_progress(install_id, "indeterminate", "git", 0, None, force=True)

        if target.exists():
            if not (target / ".git").exists():
                raise RuntimeError(f"目标目录已存在且不是 git 仓库，请手动处理后重试：{target}")

            append_log(log_file, "目标 Git 仓库已存在，执行 git pull 更新")

            git_cmd = build_git_command_with_github_proxy(
                git_bin,
                proxy_id,
                ["pull"],
                verify=True,
            )

            if len(git_cmd) > 1:
                append_log(log_file, "GitHub 代理可用，使用 git 临时配置方式更新仓库")
            else:
                append_log(log_file, "GitHub 代理不可用或未启用，直接执行原始 git pull")

            run_logged_command(
                git_cmd,
                cwd=target,
                log_file=log_file,
                env=env,
                shell=False,
                install_id=install_id,
            )
        else:
            append_log(log_file, "目标目录不存在，执行 git clone")

            git_cmd = build_git_command_with_github_proxy(
                git_bin,
                proxy_id,
                ["clone", link, str(target)],
                verify=True,
            )

            if len(git_cmd) > 1:
                append_log(log_file, "GitHub 代理可用，使用 git 临时配置方式 clone 仓库")
            else:
                append_log(log_file, "GitHub 代理不可用或未启用，直接执行原始 git clone")

            run_logged_command(
                git_cmd,
                cwd=SCRIPT_DIR,
                log_file=log_file,
                env=env,
                shell=False,
                install_id=install_id,
            )

        append_log(log_file, f"仓库下载/更新完成：{target}")
        if install_id:
            _update_download_progress(install_id, "complete", "git", 0, None, force=True)
        return target

    raise RuntimeError("未知脚本类型")


@directory_job(scripts=True)
def install_worker(install_id, *args, **kwargs):
    with ONLINE_INSTALL_LOCK:
        owner = ONLINE_INSTALL_LOCK.owners.get(install_id)
        if owner is None:
            with ONLINE_INSTALL_LOCK.probe(install_id) as active:
                if active:
                    raise RuntimeError("在线安装仍由其他执行者持有")
            owner = ONLINE_INSTALL_LOCK.claim(install_id)
    try:
        return _install_worker_inner(install_id, *args, **kwargs)
    finally:
        if owner is not None:
            owner.close()


def _install_worker_inner(
    install_id,
    item,
    proxy_id="",
    import_task=False,
    force=False,
    enable_task=False,
    selected_task_indexes=None,
):
    with ONLINE_INSTALL_LOCK:
        info = ONLINE_INSTALL_RUNNING.get(install_id)
        if not isinstance(info, dict):
            return
        log_file = info["log_file"]

    try:
        with ONLINE_INSTALL_LOCK:
            if online_install_should_stop(install_id):
                raise InstallStopped("安装已停止")
            info.update(running=True, status="运行中", phase="starting", error="", updated_at=now_str())
            persist_online_install(info)

        append_log(log_file, "===== 在线脚本下载安装 =====")
        append_log(log_file, f"时间: {now_str()}")
        append_log(log_file, f"安装ID: {install_id}")
        append_log(log_file, f"脚本ID: {item.get('id')}")
        append_log(log_file, f"脚本名称: {item.get('name')}")
        append_log(log_file, f"类型: {item.get('type')}")
        append_log(log_file, f"链接: {item.get('link')}")
        append_log(log_file, f"保存名: {item.get('link_name')}")
        append_log(log_file, f"脚本目录: {SCRIPT_DIR}")
        append_log(log_file, f"代理ID: {proxy_id or '不使用代理'}")
        append_log(log_file, f"导入任务: {'是' if import_task else '否'}")
        append_log(log_file, f"导入后启用任务: {'是' if enable_task else '否'}")
        append_log(log_file, f"允许覆盖/更新: {'是' if force else '否'}")
        append_log(log_file, "============================================================")

        if import_task:
            _require_install_phase(info, "validating_tasks")
            validate_online_task_import(item, selected_task_indexes)

        _require_install_phase(info, "downloading")
        item_type = "raw" if item.get("type") == "raw" else "git" if item.get("type") == "repo" else "unknown"
        _update_download_progress(install_id, "pending", item_type, 0, None, force=True)
        target = download_online_script_logged(
            item=item,
            proxy_id=proxy_id,
            log_file=log_file,
            force=force,
            install_id=install_id,
        )
        if not capture_install_outputs(info, target):
            if import_task:
                info["phase"] = "importing_tasks"
            raise RuntimeError("下载产物回执未能确认保存，未导入任务或执行安装命令")

        if online_install_should_stop(install_id):
            raise InstallStopped("安装已停止")

        if import_task:
            _require_install_phase(info, "importing_tasks")
            append_log(log_file, "")
            append_log(log_file, "===== 导入任务 =====")
            try:
                import_task_if_needed(
                    item,
                    log_file=log_file,
                    enable_task=enable_task,
                    selected_task_indexes=selected_task_indexes,
                    raise_on_reload_error=True,
                )
                if not capture_install_outputs(info, target):
                    raise RuntimeError("任务导入产物回执未能确认保存，未执行安装命令")
            except TaskSchedulerReloadError as e:
                capture_install_outputs(info, target)
                with ONLINE_INSTALL_LOCK:
                    info.update(
                        phase="scheduler_reload_pending",
                        scheduler_reload_pending=True,
                        scheduler_reload_error=f"任务已保存，但调度器重载失败：{e}",
                        updated_at=now_str(),
                    )
                    if not _persist_install_state(info):
                        raise RuntimeError("调度器待恢复回执未能确认保存，未执行后续安装命令")

        if online_install_should_stop(install_id):
            raise InstallStopped("安装已停止")

        install_cmd = str(item.get("install") or "").strip()

        if install_cmd:
            _require_install_phase(info, "running_command")
            append_log(log_file, "")
            append_log(log_file, "===== 执行安装命令 =====")
            append_log(log_file, f"安装命令: {install_cmd}")
            append_log(log_file, f"工作目录: {SCRIPT_DIR}")

            env = os.environ.copy()
            env = apply_proxy_env(env, proxy_id)

            run_logged_command(
                ["sh", "-lc", install_cmd],
                cwd=SCRIPT_DIR,
                log_file=log_file,
                env=env,
                shell=False,
                install_id=install_id,
            )
        else:
            append_log(log_file, "")
            append_log(log_file, "该脚本未提供 install 命令，跳过安装步骤")

        capture_install_outputs(info, target)

        with ONLINE_INSTALL_LOCK:
            if online_install_should_stop(install_id):
                raise InstallStopped("安装已停止")
            info = ONLINE_INSTALL_RUNNING.get(install_id)
            if not isinstance(info, dict):
                return
            info.update({
                "running": False,
                "phase": "completed" if not info.get("scheduler_reload_pending") else "scheduler_reload_pending",
                "status": "部分完成" if info.get("scheduler_reload_pending") else "已完成",
                "returncode": 0,
                "error": "；".join(filter(None, (
                    info.get("scheduler_reload_error"), info.get("persistence_error"),
                ))),
                "process": None,
                "updated_at": now_str(),
            })
            persisted = _persist_install_state(info)
            if not persisted:
                info.update(
                    status="结果未知",
                    returncode=None,
                    error="；".join(filter(None, (
                        info.get("error"),
                        "安装副作用已执行，但终态尚未可靠保存，请查看日志后重试",
                    ))),
                )
                if not _persist_install_state(info):
                    info["recovery_persistence_error"] = info.get("persistence_error") or "安装恢复回执未能核对"

        append_log(log_file, "")
        result = (
            "结果未知"
            if info.get("status") == "结果未知"
            else "安装完成，调度器待重载"
            if info.get("scheduler_reload_pending")
            else "全部完成"
        )
        append_log(log_file, f"===== {result}: {now_str()} =====")

    except Exception as e:
        stopped = isinstance(e, InstallStopped)
        uncertain = isinstance(e, InstallCommandUncertain)

        with ONLINE_INSTALL_LOCK:
            info = ONLINE_INSTALL_RUNNING.get(install_id)
            if not isinstance(info, dict):
                return
            # Logging after a committed terminal result must not overwrite that result.
            if not info.get("running"):
                return
            progress = info.get("download_progress") or {}
            if (
                info.get("phase") == "downloading"
                and progress.get("state") in ("downloading", "indeterminate")
            ):
                progress = dict(progress)
                progress["state"] = "cancelled" if stopped else "failed"
                progress["updated_at"] = now_str()
                info["download_progress"] = progress
            info.update({
                "running": False,
                "phase": (
                    "unknown" if uncertain else info.get("phase") if not stopped and not isinstance(e, InstallTimeout)
                    and info.get("phase") == "importing_tasks"
                    else "stopped" if stopped else ("timeout" if isinstance(e, InstallTimeout) else "failed")
                ),
                "status": "结果未知" if uncertain else "已停止" if stopped else ("超时" if isinstance(e, InstallTimeout) else "失败"),
                "returncode": getattr(e, "returncode", None),
                "error": "；".join(dict.fromkeys(filter(None, (
                    str(e), info.get("error"), info.get("persistence_error"),
                )))),
                "process": None,
                "updated_at": now_str(),
            })
            persisted = _persist_install_state(info)
            if not persisted:
                info.update(
                    phase="unknown",
                    status="结果未知",
                    returncode=None,
                    error="；".join(filter(None, (
                        info.get("error"),
                        "安装结果已执行，但终态尚未可靠保存，请查看日志后重试",
                    ))),
                )
                if not _persist_install_state(info):
                    info["recovery_persistence_error"] = info.get("persistence_error") or "安装恢复回执未能核对"

        try:
            append_log(log_file, f"===== {info['status']}: {now_str()} =====")
            append_log(log_file, f"错误: {e}")
        except Exception as log_error:
            print(f"写入安装日志失败：{log_error}；原错误：{e}", flush=True)

    finally:
        with ONLINE_INSTALL_LOCK:
            ONLINE_INSTALL_STOPPING.discard(install_id)


def script_has_install(item):
    return bool(str(item.get("install") or "").strip())


def script_has_doc(item):
    return bool(str(item.get("doc_link") or "").strip())


def start_install_thread(
    install_id,
    item,
    proxy_id="",
    import_task=False,
    force=False,
    enable_task=False,
    selected_task_indexes=None,
):
    return start_directory_job(
        install_worker,
        args=(
            install_id,
            dict(item),
            proxy_id,
            import_task,
            force,
            enable_task,
            selected_task_indexes,
        ),
        name=f"fls-online-install-{install_id[:8]}",
        owner=ONLINE_INSTALL_LOCK.owners.get(install_id),
        scripts=True,
    )
