"""Move confirmed objects into a private transaction before deleting each one."""

import ctypes
import errno
import hashlib
import os
import stat
import uuid
from contextlib import ExitStack, contextmanager

from . import backup_commit
from .backup_lease import release_process_lease, try_process_lease
from .paths import BASE_DIR, SCRIPT_DIR
from .script_directory_delete import _capture, _identity, _metadata, _open_checked, _ScanBudget, _windows_open
from . import script_directory_delete_records as records
from .script_workspace import script_workspace_lease_path
from .utils import now_str


class DirectoryDeleteTransactionError(ValueError):
    def __init__(self, code="snapshot_conflict"):
        self.code = code
        super().__init__(code)


def job_directory(scope):
    try:
        path = records._path("scope", scope["job_id"])
        records._parents(path)
        return path.parent
    except (OSError, RuntimeError, ValueError):
        raise DirectoryDeleteTransactionError("storage_unavailable") from None


def next_entry(scope, checkpoint):
    if checkpoint["cursor"] >= scope["total"]:
        raise DirectoryDeleteTransactionError()
    return scope["snapshot"]["entries"][-checkpoint["cursor"] - 1]


def entry_path(scope, entry):
    relative = entry["path"][len(scope["path"]):].lstrip("/")
    return job_directory(scope) / "tree" / relative


def _save(checkpoint, key, **changes):
    updated = {**checkpoint, **changes, "updated_at": now_str()}
    records.write_checkpoint(updated, key)
    checkpoint.update(updated)


def _exclusive(lease):
    try:
        held, current = os.fstat(lease), script_workspace_lease_path().lstat()
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino) or not stat.S_ISREG(current.st_mode):
            raise ValueError("invalid workspace lease")
        probe = try_process_lease(script_workspace_lease_path(), create=False, shared=True)
        if probe is not None:
            release_process_lease(probe)
            raise ValueError("exclusive workspace lease required")
    except (OSError, RuntimeError, ValueError, TypeError):
        raise DirectoryDeleteTransactionError("storage_unavailable") from None


@contextmanager
def _pinned_directory(path):
    current = BASE_DIR
    with ExitStack() as resources:
        parent_fd = None
        identities = []
        for part in (None, *path.relative_to(BASE_DIR).parts):
            if part is not None:
                current /= part
            before = current.lstat() if parent_fd is None or os.name == "nt" else os.stat(
                current.name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISDIR(before.st_mode):
                raise DirectoryDeleteTransactionError()
            identity = _identity(before)
            fd = _windows_open(current, True) if os.name == "nt" else os.open(
                current if parent_fd is None else current.name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), dir_fd=parent_fd)
            resources.callback(os.close, fd)
            if _identity(os.fstat(fd)) != identity:
                raise DirectoryDeleteTransactionError()
            identities.append((current, fd, identity))
            parent_fd = fd
        yield parent_fd
        for current, fd, identity in identities:
            if _identity(current.lstat()) != identity or _identity(os.fstat(fd)) != identity:
                raise DirectoryDeleteTransactionError()


def _atomic_move(source, destination):
    with _pinned_directory(source.parent) as source_fd, _pinned_directory(destination.parent) as destination_fd:
        if os.name == "nt":
            from ctypes import wintypes

            api = ctypes.WinDLL("kernel32", use_last_error=True)
            api.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
            api.MoveFileExW.restype = wintypes.BOOL
            # No replacement and no COPY_ALLOWED. A move must remain on one volume.
            if not api.MoveFileExW(str(source), str(destination), 0x8):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
            if rename is None:
                raise OSError(errno.ENOSYS, "atomic no-replace move unavailable")
            rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            if rename(source_fd, os.fsencode(source.name), destination_fd, os.fsencode(destination.name), 1):
                code = ctypes.get_errno()
                raise OSError(code, os.strerror(code))
            os.fsync(source_fd)
            if destination.parent != source.parent:
                os.fsync(destination_fd)


def _probe_atomic_move(directory):
    source = directory / (".move-probe-" + uuid.uuid4().hex)
    destination = source.with_suffix(".moved")
    fd = os.open(source, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        _atomic_move(source, destination)
    except (OSError, RuntimeError, ValueError):
        raise DirectoryDeleteTransactionError("atomic_move_unavailable") from None
    finally:
        source.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)
        backup_commit._sync_directory(directory)


def _ancestors(scope):
    for row in scope["snapshot"]["ancestors"]:
        if _identity((SCRIPT_DIR / row["path"]).lstat()) != row["identity"]:
            raise DirectoryDeleteTransactionError()


def _same_entry(actual, expected):
    metadata, original = actual["metadata"], expected["metadata"]
    # Moving a name changes ctime; removing known children changes directory size/mtime.
    return (metadata[:4] == original[:4] if original[2] == stat.S_IFDIR else
            metadata[:6] == original[:6] and actual.get("sha256") == expected.get("sha256"))


def _hash(fd, size):
    digest, consumed = hashlib.sha256(), 0
    while True:
        chunk = os.read(fd, 128 * 1024)
        if not chunk:
            break
        consumed += len(chunk)
        if consumed > size:
            raise DirectoryDeleteTransactionError()
        digest.update(chunk)
    if consumed != size:
        raise DirectoryDeleteTransactionError()
    return digest.hexdigest()


def _verify_entry(path, expected, *, empty=False):
    directory = expected["metadata"][2] == stat.S_IFDIR
    with _pinned_directory(path.parent) as parent_fd:
        with _open_checked(path, directory=directory, parent_fd=None if os.name == "nt" else parent_fd) as (fd, info):
            actual = {"metadata": _metadata(info)}
            if not directory:
                actual["sha256"] = _hash(fd, info.st_size)
            elif empty:
                with os.scandir(path if os.name == "nt" else fd) as children:
                    if next(children, None) is not None:
                        raise DirectoryDeleteTransactionError()
            if not _same_entry(actual, expected):
                raise DirectoryDeleteTransactionError()


def verify_remaining(scope, checkpoint):
    """Validate survivors without repairing a checkpoint or inferring a deletion."""
    _ancestors(scope)
    directory = job_directory(scope)
    tree, slot = directory / "tree", directory / "entry"
    source = SCRIPT_DIR / scope["path"]
    if checkpoint["phase"] in ("prepared", "root_handoff") and not os.path.lexists(tree):
        if os.path.lexists(slot):
            raise DirectoryDeleteTransactionError()
        actual = _capture(scope["path"], _ScanBudget())
        if any(actual[field] != scope["snapshot"][field] for field in ("ancestors", "entries")):
            raise DirectoryDeleteTransactionError()
        return "source"
    if os.path.lexists(source):
        raise DirectoryDeleteTransactionError()
    expected = {row["path"]: row for row in scope["snapshot"]["entries"][:scope["total"] - checkpoint["cursor"]]}
    actual = {}
    if os.path.lexists(tree):
        for row in _capture("tree", _ScanBudget(), root=directory)["entries"]:
            path = scope["path"] + row["path"][len("tree"):]
            actual[path] = row
    slot_exists = os.path.lexists(slot)
    if slot_exists:
        if checkpoint["phase"] not in ("entry_handoff", "entry_ready", "entry_delete"):
            raise DirectoryDeleteTransactionError()
        entry = next_entry(scope, checkpoint)
        if entry["path"] in actual:
            raise DirectoryDeleteTransactionError()
        _verify_entry(slot, entry, empty=True)
        actual[entry["path"]] = entry
    elif checkpoint["phase"] in ("entry_ready", "entry_delete"):
        raise DirectoryDeleteTransactionError("entry_unknown")
    if set(actual) != set(expected) or any(not _same_entry(actual[path], row) for path, row in expected.items()):
        raise DirectoryDeleteTransactionError()
    return "private"


def handoff_root(scope, checkpoint, key, lease):
    _exclusive(lease)
    placement = verify_remaining(scope, checkpoint)
    if checkpoint["phase"] not in ("prepared", "root_handoff"):
        return
    if placement == "source":
        directory = job_directory(scope)
        if (SCRIPT_DIR / scope["path"]).lstat().st_dev != directory.lstat().st_dev:
            raise DirectoryDeleteTransactionError("atomic_move_unavailable")
        _probe_atomic_move(directory)
        _save(checkpoint, key, phase="root_handoff")
        _atomic_move(SCRIPT_DIR / scope["path"], directory / "tree")
        verify_remaining(scope, checkpoint)
    backup_commit._sync_directory((SCRIPT_DIR / scope["path"]).parent)
    backup_commit._sync_directory(job_directory(scope))
    _save(checkpoint, key, phase="ready")


def _delete_slot(slot, entry):
    _verify_entry(slot, entry, empty=True)
    with _pinned_directory(slot.parent) as parent_fd:
        if os.name == "nt":
            _delete_windows_slot(slot, entry)
        elif entry["metadata"][2] == stat.S_IFDIR:
            os.rmdir(slot.name, dir_fd=parent_fd)
        else:
            os.unlink(slot.name, dir_fd=parent_fd)
        if os.name != "nt":
            os.fsync(parent_fd)


def _delete_windows_slot(slot, entry):
    import msvcrt
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                               wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    api.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    api.SetFileInformationByHandle.restype = wintypes.BOOL
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = api.CreateFileW(str(slot), 0x80000000 | 0x10000, 0x1, None, 3, 0x00200000 | 0x02000000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    fd = None
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        actual = {"metadata": _metadata(os.fstat(fd))}
        if entry["metadata"][2] == stat.S_IFREG:
            actual["sha256"] = _hash(fd, actual["metadata"][4])
        if not _same_entry(actual, entry):
            raise DirectoryDeleteTransactionError()
        flags = wintypes.DWORD(0x1 | 0x2 | 0x10)  # DELETE, POSIX_SEMANTICS, IGNORE_READONLY_ATTRIBUTE
        if not api.SetFileInformationByHandle(handle, 21, ctypes.byref(flags), ctypes.sizeof(flags)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if fd is not None:
            os.close(fd)
        else:
            api.CloseHandle(handle)


def delete_next(scope, checkpoint, key, lease):
    _exclusive(lease)
    _ancestors(scope)
    if checkpoint["phase"] not in ("ready", "entry_handoff", "entry_ready", "entry_delete"):
        raise DirectoryDeleteTransactionError()
    directory = job_directory(scope)
    if os.path.lexists(SCRIPT_DIR / scope["path"]):
        raise DirectoryDeleteTransactionError()
    entry = next_entry(scope, checkpoint)
    source, slot = entry_path(scope, entry), directory / "entry"
    if not os.path.lexists(slot):
        if checkpoint["phase"] in ("entry_ready", "entry_delete"):
            raise DirectoryDeleteTransactionError("entry_unknown")
        _verify_entry(source, entry, empty=True)
        _save(checkpoint, key, phase="entry_handoff")
        _atomic_move(source, slot)
    elif os.path.lexists(source):
        raise DirectoryDeleteTransactionError()
    _verify_entry(slot, entry, empty=True)
    backup_commit._sync_directory(source.parent)
    backup_commit._sync_directory(directory)
    _save(checkpoint, key, phase="entry_ready")
    _save(checkpoint, key, phase="entry_delete")
    _delete_slot(slot, entry)
    cursor = checkpoint["cursor"] + 1
    _save(checkpoint, key, cursor=cursor, phase="complete" if cursor == scope["total"] else "ready")
