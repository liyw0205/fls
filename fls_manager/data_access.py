"""Coordinate live data connections with directory replacement across workers."""

import threading
from contextlib import contextmanager
from pathlib import Path

from .backup_lease import release_process_lease, try_process_lease


class PanelStorageBusy(RuntimeError):
    def __init__(self):
        super().__init__("面板正在恢复目录或仍有待处理现场，请稍后查询原请求")


_ACCESS = threading.local()


@contextmanager
def recovery_only_access():
    previous = getattr(_ACCESS, "recovery_only", False)
    _ACCESS.recovery_only = True
    try:
        yield
    finally:
        _ACCESS.recovery_only = previous


def check_recovery_lease(base):
    import os
    from .backup_commit import _expect

    base = Path(base).resolve()
    owner = getattr(_ACCESS, "held", {}).get(base)
    if owner is None or not owner["exclusive"]:
        raise PanelStorageBusy()
    identity = owner["identity"]
    info = os.fstat(owner["fd"])
    if info.st_nlink != 1 or (info.st_dev, info.st_ino) != (identity["device"], identity["inode"]):
        raise PanelStorageBusy()
    _expect(base / ".backup_data_io.lock", identity)


def _check_pending(base, write, allow_pending_scripts=False):
    from .backup_commit import assert_data_accessible

    try:
        assert_data_accessible(base, write=write, allow_pending_scripts=allow_pending_scripts)
    except (OSError, RuntimeError, ValueError) as exc:
        raise PanelStorageBusy() from exc


@contextmanager
def directory_access(base=None, *, exclusive=False, write=False, recovery=False, allow_pending_scripts=False):
    if getattr(_ACCESS, "recovery_only", False) and not recovery:
        raise PanelStorageBusy()
    if allow_pending_scripts and (write or exclusive):
        raise ValueError('pending script access must be read-only')
    if base is None:
        from .paths import BASE_DIR
        base = BASE_DIR
    base = Path(base).resolve()
    held = getattr(_ACCESS, "held", None)
    if held is None:
        held = _ACCESS.held = {}
    owner = held.get(base)
    if owner is not None:
        if exclusive and not owner["exclusive"]:
            raise PanelStorageBusy()
        if not owner["exclusive"]:
            _check_pending(base, write, allow_pending_scripts)
        yield
        return

    # Never wait while a caller may already hold a model lock.
    fd = try_process_lease(base / ".backup_data_io.lock", shared=not exclusive)
    if fd is None:
        raise PanelStorageBusy()
    try:
        if not (exclusive and recovery):
            _check_pending(base, write or exclusive, allow_pending_scripts)
        from .backup_commit import _identity
        held[base] = {"exclusive": exclusive, "fd": fd, "identity": _identity(base / ".backup_data_io.lock")}
        try:
            yield
        finally:
            held.pop(base, None)
    finally:
        release_process_lease(fd)
