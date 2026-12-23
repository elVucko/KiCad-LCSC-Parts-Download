"""Cross-platform lock preventing multiple LCSC plugin windows."""
from __future__ import annotations

import errno
import os
import tempfile
from pathlib import Path

from . import PLUGIN_IDENTIFIER


class PluginInstanceLock:
    """Hold an OS file lock for the lifetime of the plugin process."""

    def __init__(self) -> None:
        suffix = ""
        if os.name != "nt" and hasattr(os, "getuid"):
            suffix = f"-{os.getuid()}"
        self.path = Path(tempfile.gettempdir()) / f"{PLUGIN_IDENTIFIER}{suffix}.lock"
        self._handle = None

    def acquire(self) -> bool:
        if self._handle is not None:
            return True

        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(
                exc, "winerror", None
            ) in (33, 36):
                return False
            raise

        self._handle = handle
        return True

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()
