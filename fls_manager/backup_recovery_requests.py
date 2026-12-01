"""Limit busy-data authentication recovery to one signed, pending transaction."""

import hashlib
import hmac
import os
import re
import time
from contextlib import ExitStack
from functools import wraps

from flask import current_app, g, has_request_context, request

from . import backup_actions, backup_commit, backup_recovery_auth
from .backup_lease import check_restore_owner_lease, release_process_lease, try_process_lease
from .data_access import PanelStorageBusy, check_recovery_lease, directory_access, recovery_only_access
from .native_sessions import NATIVE_SESSION_COOKIE
from .paths import BASE_DIR

RECOVERY_HEADER = "X-FLS-Recovery-Restore"
_GET = frozenset({
    "about.native_installation_info",
    "backup.api_backup_native_capabilities",
    "backup.api_backup_native_restore_action_capabilities",
    "backup.api_backup_native_maintenance_action_capabilities",
    "backup.api_backup_native_restore",
    "backup.api_backup_native_restore_history",
    "backup.api_backup_native_directory_maintenance",
    "backup.api_backup_native_directory_maintenance_item",
    "backup.api_backup_native_restore_original_result",
    "backup.api_backup_native_maintenance_original_result",
})
_POST = frozenset({
    "backup.api_backup_native_recover_directories",
    "backup.api_backup_native_recover_orphan_directory",
    "backup.api_backup_native_finalize_orphan_directory",
})


def current():
    return getattr(g, "backup_recovery_request", None) if has_request_context() else None


def _target():
    endpoint = request.endpoint
    allowed = _GET if request.method == "GET" else _POST if request.method == "POST" else ()
    if endpoint not in allowed:
        raise ValueError("unsupported recovery request")
    if "token" in request.args:
        raise ValueError("query credentials cannot authorize native recovery")
    target = (request.view_args or {}).get("request_id")
    if endpoint in ("backup.api_backup_native_restore_original_result",
                    "backup.api_backup_native_maintenance_original_result"):
        maintenance = endpoint == "backup.api_backup_native_maintenance_original_result"
        read = backup_actions.maintenance_original_result if maintenance else backup_actions.restore_original_result
        receipt = read(target, current_app.secret_key)
        allowed = ("recover_directories", "finalize_directories") if maintenance else ("submit", "recover_directories")
        if receipt["action"] not in allowed:
            raise ValueError("unsupported recovery result")
        target = receipt["restore_id"]
    selected = request.headers.get(RECOVERY_HEADER)
    if target is None:
        target = selected
    elif selected is not None and selected != target:
        raise ValueError("recovery target mismatch")
    if not backup_actions.valid_id(target):
        raise ValueError("recovery target required")
    return target


def _validate(context):
    base, restore_id = context["base"], context["restore_id"]
    lock = base / ".backup_native_restore.lock"
    check_restore_owner_lease(lock, context["lease"])
    backup_commit._expect(lock, context["lock_identity"])
    check_recovery_lease(base)
    row = backup_recovery_auth.read_grant(base, restore_id, key=current_app.secret_key)
    if row != context["grant"] or not row["issued_at"] <= int(time.time()) < row["expires_at"]:
        raise ValueError("recovery grant expired or changed")
    cookie = request.cookies.get(NATIVE_SESSION_COOKIE, "")
    if (re.fullmatch(r"[A-Za-z0-9_-]{40,64}", cookie) is None
            or not hmac.compare_digest(hashlib.sha256(cookie.encode("ascii")).hexdigest(), row["session_hash"])):
        raise ValueError("recovery session mismatch")
    if request.method == "POST":
        csrf = request.headers.get("X-CSRF-Token", "")
        if (not 0 < len(csrf) <= 256 or not hmac.compare_digest(
                hashlib.sha256(csrf.encode("utf-8")).hexdigest(), row["csrf_digest"])):
            raise ValueError("recovery CSRF mismatch")
    installation = request.headers.get("X-FLS-Installation")
    if installation is not None and installation != row["installation_id"]:
        raise ValueError("recovery installation mismatch")
    transaction = backup_commit.read(base, restore_id)
    if (transaction is None or transaction["state"] != "prepared" or transaction["outcome"] != "pending"
            or not any(entry["target"] == "data" for entry in transaction["entries"])
            or not hmac.compare_digest(backup_recovery_auth.transaction_digest(transaction), row["journal_digest"])):
        raise ValueError("pending recovery transaction changed")
    for entry in transaction["entries"]:
        backup_commit._recovery_locations(base, entry)
    if _target() != restore_id:
        raise ValueError("recovery request changed")


def revalidate():
    context = current()
    if context is not None:
        try:
            _validate(context)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
            raise PanelStorageBusy() from None


def _establish():
    restore_id = _target()
    stack = ExitStack()
    try:
        base = BASE_DIR
        lock = base / ".backup_native_restore.lock"
        lease = try_process_lease(lock, create=False)
        if lease is None:
            raise ValueError("restore owner still active")
        stack.callback(release_process_lease, lease)
        identity = backup_recovery_auth._private(lock)
        held = os.fstat(lease)
        if (held.st_dev, held.st_ino) != (identity["device"], identity["inode"]):
            raise ValueError("recovery lease changed")
        stack.enter_context(directory_access(base, exclusive=True, recovery=True))
        context = {"base": base, "restore_id": restore_id, "lease": lease, "lock_identity": identity,
                   "grant": backup_recovery_auth.read_grant(base, restore_id, key=current_app.secret_key)}
        _validate(context)
        stack.enter_context(recovery_only_access())
        context["stack"] = stack
        g.backup_recovery_request = context
    except BaseException:
        stack.close()
        raise


def allow_pending_recovery(callback):
    @wraps(callback)
    def authenticate():
        if current() is not None:
            revalidate()
            return None
        try:
            return callback()
        except PanelStorageBusy:
            try:
                _establish()
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
                raise PanelStorageBusy() from None
            return None
    return authenticate


def release_request(_error=None):
    context = g.pop("backup_recovery_request", None)
    if context is not None:
        context["stack"].close()
