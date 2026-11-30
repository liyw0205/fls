"""Capture a complete, bounded directory scope before deletion is enabled."""

import hashlib
import json
import os
import re
import stat
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path, PureWindowsPath

from . import backup_commit, models
from .action_receipts import _unique
from .paths import DATA_DIR, SCRIPT_DIR, SCRIPT_DEBUG_RUNS_FILE, SCRIPT_RENAME_FILE
from .receipt_io import open_receipt
from .script_files import script_file_target
from .task_file_coordination import TASK_FILES_LOCK


MAX_ENTRIES = 10_000
MAX_DEPTH = 64
MAX_BYTES = 512 * 1024 * 1024
MAX_PATH_BYTES = 2 * 1024 * 1024
MAX_RELATIVE_BYTES = 4096
MAX_SCAN_SECONDS = 15
MAX_REFERENCES = 200
MAX_TASKS = 10_000
MAX_TASK_TEXT_BYTES = 8 * 1024 * 1024
MAX_HISTORY_BYTES = 16 * 1024 * 1024
_FINISHED_JOBS = {"complete", "failed", "cancelled"}
_JOB_STATES = _FINISHED_JOBS | {"pending", "downloading", "processing", "cloning", "publishing",
                                      "cancelling", "unknown"}


class ScriptDirectoryDeleteError(ValueError):
    def __init__(self, code, status=409):
        self.code, self.status = code, status
        super().__init__(code)


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _metadata(info):
    if (not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)) or info.st_ino <= 0
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise ScriptDirectoryDeleteError("unsafe_entry")
    # Windows Python 3.12 stat uses birthtime for ctime, but fstat uses ChangeTime.
    created_or_changed = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    # Path stat infers execute bits from .exe/.bat/.cmd/.com; fstat has no filename.
    mode = info.st_mode & ~0o111 if os.name == "nt" and stat.S_ISREG(info.st_mode) else info.st_mode
    return [info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), mode,
            info.st_size, info.st_mtime_ns, created_or_changed]


def _identity(info):
    return _metadata(info)[:3]


def _windows_open(path, directory):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class AttributeTagInfo(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                               wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    api.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    api.GetFileInformationByHandleEx.restype = wintypes.BOOL
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    # Pin each ancestor against rename/replacement. Pin a file against writes while hashing it.
    share = 0x1 | (0x2 if directory else 0)
    handle = api.CreateFileW(str(path), 0x80000000, share, None, 3, 0x00200000 | 0x02000000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = AttributeTagInfo()
        if not api.GetFileInformationByHandleEx(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.attributes & 0x400:
            raise ScriptDirectoryDeleteError("unsafe_entry")
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        api.CloseHandle(handle)
        raise


@contextmanager
def _open_checked(path, *, directory, parent_fd=None):
    before = path.lstat() if parent_fd is None else os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
    expected = _metadata(before)
    if stat.S_ISDIR(before.st_mode) != directory:
        raise ScriptDirectoryDeleteError("snapshot_conflict")
    if os.name == "nt":
        fd = _windows_open(path, directory)
    else:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
        if directory:
            flags |= os.O_DIRECTORY
        fd = os.open(path if parent_fd is None else path.name, flags, dir_fd=parent_fd)
    try:
        if _metadata(os.fstat(fd)) != expected:
            raise ScriptDirectoryDeleteError("snapshot_conflict")
        yield fd, before
        current = path.lstat() if parent_fd is None else os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if _metadata(current) != expected or _metadata(os.fstat(fd)) != expected:
            raise ScriptDirectoryDeleteError("snapshot_conflict")
    finally:
        os.close(fd)


class _ScanBudget:
    def __init__(self, deadline=None):
        self.deadline = time.monotonic() + MAX_SCAN_SECONDS if deadline is None else deadline
        self.entries = self.bytes = self.path_bytes = 0

    def check(self):
        if time.monotonic() > self.deadline:
            raise ScriptDirectoryDeleteError("scope_too_large", 413)

    def add(self, relative, info, depth):
        self.check()
        size = len(relative.encode("utf-8"))
        self.entries += 1
        self.path_bytes += size
        if stat.S_ISREG(info.st_mode):
            self.bytes += info.st_size
        if (self.entries > MAX_ENTRIES or self.bytes > MAX_BYTES or depth > MAX_DEPTH
                or size > MAX_RELATIVE_BYTES or self.path_bytes > MAX_PATH_BYTES):
            raise ScriptDirectoryDeleteError("scope_too_large", 413)


def _capture(relative, budget, *, root=None):
    root = SCRIPT_DIR if root is None else root
    target = root / relative
    entries, ancestors = [], []
    initial_depth = len(Path(relative).parts) - 1
    if initial_depth > MAX_DEPTH:
        raise ScriptDirectoryDeleteError("scope_too_large", 413)

    def walk(path, parent_fd, depth):
        info = path.lstat() if parent_fd is None else os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        directory = stat.S_ISDIR(info.st_mode)
        budget.add(path.relative_to(root).as_posix(), info, depth)
        with _open_checked(path, directory=directory, parent_fd=parent_fd) as (fd, opened):
            row = {"path": path.relative_to(root).as_posix(), "metadata": _metadata(opened)}
            entries.append(row)
            if directory:
                with os.scandir(path if os.name == "nt" else fd) as children:
                    names = []
                    for child in children:
                        budget.check()
                        names.append(child.name)
                        if len(names) + len(entries) > MAX_ENTRIES:
                            raise ScriptDirectoryDeleteError("scope_too_large", 413)
                for name in sorted(names):
                    if any(ord(char) < 32 for char in name):
                        raise ScriptDirectoryDeleteError("unsafe_entry")
                    walk(path / name, None if os.name == "nt" else fd, depth + 1)
            else:
                digest = hashlib.sha256()
                consumed = 0
                while True:
                    budget.check()
                    chunk = os.read(fd, 128 * 1024)
                    if not chunk:
                        break
                    consumed += len(chunk)
                    if consumed > opened.st_size:
                        raise ScriptDirectoryDeleteError("snapshot_conflict")
                    digest.update(chunk)
                if consumed != opened.st_size:
                    raise ScriptDirectoryDeleteError("snapshot_conflict")
                row["sha256"] = digest.hexdigest()

    with ExitStack() as stack:
        parent_fd, info = stack.enter_context(_open_checked(root, directory=True))
        ancestors.append({"path": "", "identity": _identity(info)})
        current = root
        for part in Path(relative).parts[:-1]:
            current /= part
            parent_fd, info = stack.enter_context(_open_checked(
                current, directory=True, parent_fd=None if os.name == "nt" else parent_fd))
            ancestors.append({"path": current.relative_to(root).as_posix(), "identity": _identity(info)})
        walk(target, None if os.name == "nt" else parent_fd, initial_depth)
    return {"ancestors": ancestors, "entries": entries}


def _references(target, entries, budget):
    from .script_rename import _mapped_path, _mentions_path

    names = sorted({Path(entry["path"]).name for entry in entries}, key=lambda name: (-len(name), name))
    matcher = re.compile(r"(?<![\w./-])(?:" + "|".join(re.escape(name) for name in names) + r")(?=$|[/\s'\";&|()])")
    references, signatures = [], []
    tasks = _history(models.TASK_FILE, max_rows=MAX_TASKS)
    ids = set()
    text_bytes = 0
    for task in tasks:
        budget.check()
        if (not isinstance(task, dict) or not isinstance(task.get("id"), str)
                or not task["id"] or len(task["id"]) > 256 or task["id"] in ids
                or any(not isinstance(task.get(field, ""), str) for field in ("name", "command", "config_path"))):
            raise ScriptDirectoryDeleteError("history_unavailable", 503)
        ids.add(task["id"])
        command, config = str(task.get("command") or ""), str(task.get("config_path") or "")
        text_bytes += len(command.encode("utf-8")) + len(config.encode("utf-8"))
        if text_bytes > MAX_TASK_TEXT_BYTES:
            raise ScriptDirectoryDeleteError("scope_too_large", 413)
        fields = []
        if _mentions_path(command, target) or matcher.search(command):
            fields.append("command")
        if _mapped_path(config, target, target) is not None:
            fields.append("config_path")
        if not fields:
            continue
        task_id = task["id"]
        name = str(task.get("name") or "")
        references.append({"task_id": task_id, "task_name": name[:160], "fields": fields})
        signatures.append([task_id, name, command, config, fields])
        if len(references) > MAX_REFERENCES:
            raise ScriptDirectoryDeleteError("too_many_references", 413)
    return sorted(references, key=lambda row: row["task_id"]), hashlib.sha256(_encoded(sorted(signatures))).hexdigest()


def _history(path, *, max_rows=1000):
    try:
        parent = backup_commit._identity(DATA_DIR)
        if parent is None or parent["kind"] != stat.S_IFDIR:
            raise ValueError("invalid history directory")
        try:
            fd = open_receipt(path)
        except FileNotFoundError:
            raw = None
        else:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_HISTORY_BYTES
                        or getattr(info, "st_file_attributes", 0) & 0x400):
                    raise ValueError("invalid job history")
                raw = stream.read(MAX_HISTORY_BYTES + 1)
                if _metadata(os.fstat(stream.fileno())) != _metadata(info):
                    raise ValueError("history changed while reading")
                if _metadata(path.lstat()) != _metadata(info):
                    raise ValueError("history was replaced")
        backup_commit._expect(DATA_DIR, parent)
        if raw is None:
            return []
        if len(raw) > MAX_HISTORY_BYTES:
            raise ValueError("oversized job history")
        rows = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(rows, list):
            raise ValueError("invalid job history")
        if len(rows) > max_rows:
            raise ScriptDirectoryDeleteError("scope_too_large", 413)
        return rows
    except ScriptDirectoryDeleteError as exc:
        if exc.code == "scope_too_large":
            raise
        raise ScriptDirectoryDeleteError("history_unavailable", 503) from None
    except (OSError, RuntimeError, ValueError, RecursionError):
        raise ScriptDirectoryDeleteError("history_unavailable", 503) from None


def _overlaps(relative, other):
    if (not isinstance(other, str) or not other or len(other.encode("utf-8")) > MAX_RELATIVE_BYTES
            or any(ord(char) < 32 for char in other) or other.startswith(("/", "\\")) or Path(other).is_absolute()
            or PureWindowsPath(other).drive or ".." in other.replace("\\", "/").split("/")
            or Path(other).as_posix() != other):
        raise ScriptDirectoryDeleteError("history_unavailable", 503)
    parts, other_parts = Path(relative).parts, Path(other).parts
    if os.name == "nt":
        parts, other_parts = tuple(part.casefold() for part in parts), tuple(part.casefold() for part in other_parts)
    return parts == other_parts[:len(parts)] or other_parts == parts[:len(other_parts)]


def _assert_available(relative, references=()):
    from .script_rename import RENAME_TERMINAL, pending_script_rename
    from .task_runner import is_running
    from .routes.scripts.debug import SCRIPT_DEBUG_LOCK, SCRIPT_DEBUG_STATUSES, _debug_rows

    renames = _history(SCRIPT_RENAME_FILE)
    for row in renames:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not re.fullmatch(r"[a-f0-9]{32}", row["id"])):
            raise ScriptDirectoryDeleteError("history_unavailable", 503)
        if row.get("status") not in RENAME_TERMINAL:
            for field in ("source", "destination"):
                _overlaps(relative, row.get(field))
    if pending_script_rename(path=SCRIPT_DIR / relative, records=renames):
        raise ScriptDirectoryDeleteError("recovery_required")
    if any(is_running(row["task_id"]) for row in references):
        raise ScriptDirectoryDeleteError("script_busy")
    with SCRIPT_DEBUG_LOCK:
        raw = _history(SCRIPT_DEBUG_RUNS_FILE)
        ids = set()
        for row in raw:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                    or row["id"] in ids or row.get("status") not in SCRIPT_DEBUG_STATUSES):
                raise ScriptDirectoryDeleteError("history_unavailable", 503)
            ids.add(row["id"])
        debug_rows, _changed = _debug_rows(raw)
    for row in debug_rows:
        path = row.get("rel")
        if (row.get("active") or row.get("status") in ("starting", "running", "stopping", "unknown")):
            if not isinstance(path, str) or not path:
                raise ScriptDirectoryDeleteError("history_unavailable", 503)
            if _overlaps(relative, path):
                raise ScriptDirectoryDeleteError("script_busy")
    for name in ("script_pull_jobs", "script_repo_pull_jobs", "script_import_jobs"):
        for row in _history(DATA_DIR / (name + ".json")):
            if (not isinstance(row, dict) or row.get("status") not in _JOB_STATES
                    or not isinstance(row.get("path"), str) or not row["path"]):
                raise ScriptDirectoryDeleteError("history_unavailable", 503)
            if row["status"] not in _FINISHED_JOBS and _overlaps(relative, row["path"]):
                raise ScriptDirectoryDeleteError("script_job_conflict")


def capture_directory_delete_scope(relative):
    try:
        if (not isinstance(relative, str) or len(relative.encode("utf-8")) > MAX_RELATIVE_BYTES
                or any(ord(char) < 32 for char in relative)):
            raise ValueError("invalid relative path")
        target = script_file_target(relative)
        if relative != target.relative_to(SCRIPT_DIR.resolve()).as_posix():
            raise ValueError("noncanonical relative path")
    except (ValueError, UnicodeError):
        raise ScriptDirectoryDeleteError("invalid_path", 400) from None
    with models.TASKS_MUTATION_LOCK, TASK_FILES_LOCK:
        try:
            info = target.lstat()
        except FileNotFoundError:
            raise ScriptDirectoryDeleteError("not_found", 404) from None
        if not stat.S_ISDIR(info.st_mode):
            raise ScriptDirectoryDeleteError("not_directory", 400)
        budget = _ScanBudget()
        _assert_available(relative)
        try:
            snapshot = _capture(relative, budget)
            references, reference_revision = _references(target, snapshot["entries"], budget)
            current = _capture(relative, _ScanBudget(budget.deadline))
            if current != snapshot:
                raise ScriptDirectoryDeleteError("snapshot_conflict")
            if _references(target, snapshot["entries"], budget)[1] != reference_revision:
                raise ScriptDirectoryDeleteError("snapshot_conflict")
            _assert_available(relative, references)
            budget.check()
        except FileNotFoundError:
            raise ScriptDirectoryDeleteError("snapshot_conflict") from None
        except (OSError, UnicodeError):
            raise ScriptDirectoryDeleteError("preview_unavailable", 503) from None
        snapshot["reference_revision"] = reference_revision
        files = [row for row in snapshot["entries"] if row["metadata"][2] == stat.S_IFREG]
        preview = {"path": relative, "kind": "directory", "revision": hashlib.sha256(_encoded(snapshot)).hexdigest(),
                   "total_entries": len(snapshot["entries"]), "file_count": len(files),
                   "directory_count": len(snapshot["entries"]) - len(files),
                   "size_bytes": sum(row["metadata"][4] for row in files), "references": references}
        return preview, snapshot


def directory_delete_preview(relative):
    return capture_directory_delete_scope(relative)[0]
