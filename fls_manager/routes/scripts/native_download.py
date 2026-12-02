import os
import stat
from contextlib import ExitStack
from urllib.parse import quote

from flask import Response, request

from . import bp
from .native_files import _error, _path_target
from ...directory_jobs import directory_job


_DIRECTORY_FD = os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY")
_CHUNK_BYTES = 64 * 1024


def _open_download(target, relative):
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    with ExitStack() as parents:
        if _DIRECTORY_FD:
            from ...paths import SCRIPT_DIR

            directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory = os.open(SCRIPT_DIR.resolve(), directory_flags)
            parents.callback(os.close, directory)
            parts = relative.split("/")
            for part in parts[:-1]:
                directory = os.open(part, directory_flags, dir_fd=directory)
                parents.callback(os.close, directory)
            descriptor = os.open(parts[-1], flags, dir_fd=directory)
        else:
            descriptor = os.open(target, flags)
        try:
            metadata = os.fstat(descriptor)
            current = target.lstat()
            if (not stat.S_ISREG(metadata.st_mode)
                    or not os.path.samestat(metadata, current)
                    or getattr(current, "st_file_attributes", 0) & 0x400
                    or _path_target(relative)[0] != target):
                raise ValueError("不是普通文件或下载路径已变化")
            source = os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise
    return source, metadata


@bp.route("/api/scripts/download")
def api_script_download():
    resources = ExitStack()
    try:
        resources.enter_context(directory_job(scripts=True))
        try:
            target, relative = _path_target(request.args.get("path"))
            source, metadata = _open_download(target, relative)
        except FileNotFoundError:
            resources.close()
            return _error("脚本文件不存在", 404, "not_found")
        except (ValueError, IsADirectoryError, NotADirectoryError):
            resources.close()
            return _error("下载路径必须是 scripts 内的普通文件", 400, "invalid_path")
        except OSError:
            resources.close()
            return _error("脚本文件无法打开", 400, "file_unavailable")
        resources.enter_context(source)

        def generate():
            remaining = metadata.st_size
            try:
                while remaining:
                    chunk = source.read(min(remaining, _CHUNK_BYTES))
                    if not chunk:
                        raise OSError("Script file shortened during download")
                    remaining -= len(chunk)
                    yield chunk
            finally:
                resources.close()

        response = Response(generate(), mimetype="application/octet-stream")
        response.content_length = metadata.st_size
        name = "".join(char if ord(char) >= 32 and ord(char) != 127 else "_" for char in target.name)
        fallback = name.encode("ascii", "ignore").decode() or "script"
        response.headers.set("Content-Disposition", "attachment", filename=fallback)
        if name != fallback:
            response.headers["Content-Disposition"] += "; filename*=UTF-8''" + quote(name, safe="")
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        # HEAD and WSGI disconnects may close without ever starting the generator.
        response.call_on_close(resources.close)
        return response
    except BaseException:
        resources.close()
        raise
