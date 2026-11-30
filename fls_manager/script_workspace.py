"""Coordinate script writers with exclusive directory maintenance across workers."""

import os
import stat
from contextlib import contextmanager

from .backup_lease import release_process_lease, try_process_lease
from .data_access import PanelStorageBusy


def script_workspace_lease_path():
    from .paths import BASE_DIR

    return BASE_DIR / ".script_workspace.lock"


def acquire_script_workspace_lease(*, exclusive=False):
    path = script_workspace_lease_path()
    fd = None
    try:
        fd = try_process_lease(path, shared=not exclusive)
        if fd is None:
            raise PanelStorageBusy()
        held, current = os.fstat(fd), path.lstat()
        if (not stat.S_ISREG(current.st_mode) or held.st_nlink != 1 or current.st_nlink != 1
                or getattr(current, "st_file_attributes", 0) & 0x400
                or (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino)):
            raise PanelStorageBusy()
        result, fd = fd, None
        return result
    except (OSError, RuntimeError, ValueError) as exc:
        raise PanelStorageBusy() from exc
    finally:
        release_process_lease(fd)


@contextmanager
def script_workspace(*, exclusive=False):
    fd = acquire_script_workspace_lease(exclusive=exclusive)
    try:
        yield fd
    finally:
        release_process_lease(fd)


@contextmanager
def script_workspace_cleanup():
    """Defer legacy orphan cleanup while exclusive maintenance owns scripts."""
    try:
        fd = acquire_script_workspace_lease()
    except PanelStorageBusy:
        fd = None
    try:
        yield fd is not None
    finally:
        release_process_lease(fd)
