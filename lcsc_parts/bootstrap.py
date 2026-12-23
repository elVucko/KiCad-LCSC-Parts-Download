"""Process-level safety nets for the LCSC plugin process.

KiCad 11 starts IPC plugin actions with redirected stdout/stderr pipes that are
only drained after the plugin process exits.  Any Python traceback, wxWidgets
debug message or C-library warning written to those pipes can fill the pipe
buffer and deadlock the plugin window ("Not Responding").

``install_stream_guards()`` therefore:

* replaces ``sys.stdout`` / ``sys.stderr`` with a silent sink,
* redirects OS-level file descriptors 1 and 2 to the null device so native
  code (wxWidgets, C extensions, easyeda2kicad) cannot write to KiCad's pipes,
* installs exception hooks that append unexpected errors to a small log file
  in the user's temporary folder instead of writing to stderr.
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

CRASH_LOG_NAME = "lcsc_parts_errors.log"
_MAX_LOG_BYTES = 256 * 1024

_installed = False


class _NullStream:
    """Minimal text stream that silently accepts all output."""

    encoding = "utf-8"
    errors = "replace"

    def write(self, text: object) -> int:
        if not isinstance(text, str):
            text = str(text)
        return len(text)

    def writelines(self, lines: object) -> None:
        for _ in lines:  # type: ignore[union-attr]
            pass

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def fileno(self) -> int:
        raise OSError("stream has been detached by LCSC")


def crash_log_path() -> Path:
    return Path(tempfile.gettempdir()) / CRASH_LOG_NAME


def log_crash(text: str) -> None:
    """Append *text* to the crash log; never raises and never uses stderr."""
    try:
        path = crash_log_path()
        try:
            if path.is_file() and path.stat().st_size > _MAX_LOG_BYTES:
                path.unlink()
        except OSError:
            pass
        with open(path, "a", encoding="utf-8", errors="replace") as handle:
            handle.write(time.strftime("[%Y-%m-%d %H:%M:%S] "))
            handle.write(str(text).rstrip("\n"))
            handle.write("\n")
    except Exception:
        pass


def _format_exception(exc_type: object, exc: object, tb: object) -> str:
    try:
        return "".join(traceback.format_exception(exc_type, exc, tb))  # type: ignore[arg-type]
    except Exception:
        try:
            return f"{exc_type!r}: {exc!r}\n"
        except Exception:
            return "Unknown exception\n"


def install_stream_guards() -> None:
    """Make the current process immune to stdout/stderr pipe deadlocks."""
    global _installed

    # Flush while the original streams are still valid, then detach them.
    for stream in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__):
        try:
            stream.flush()
        except Exception:
            pass

    sink = _NullStream()
    sys.stdout = sink  # type: ignore[assignment]
    sys.stderr = sink  # type: ignore[assignment]
    sys.__stdout__ = sink  # type: ignore[assignment]
    sys.__stderr__ = sink  # type: ignore[assignment]

    if not _installed:
        # Redirect the OS-level descriptors as well: native libraries write to
        # fd 1/2 directly and would otherwise block on KiCad's unread pipes.
        try:
            devnull_fd = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(devnull_fd, 1)
                os.dup2(devnull_fd, 2)
            finally:
                os.close(devnull_fd)
        except Exception:
            pass

        def _excepthook(exc_type: object, exc: object, tb: object) -> None:
            log_crash("Unhandled exception:\n" + _format_exception(exc_type, exc, tb))

        def _thread_excepthook(args: object) -> None:
            exc_type = getattr(args, "exc_type", None)
            exc = getattr(args, "exc_value", None)
            tb = getattr(args, "exc_traceback", None)
            name = getattr(getattr(args, "thread", None), "name", "thread")
            log_crash(
                f"Unhandled exception in worker thread {name!r}:\n"
                + _format_exception(exc_type, exc, tb)
            )

        def _unraisablehook(unraisable: object) -> None:
            try:
                log_crash(
                    "Unraisable exception: "
                    f"{getattr(unraisable, 'exc_type', None)!r}: "
                    f"{getattr(unraisable, 'exc_value', None)!r}"
                )
            except Exception:
                pass

        sys.excepthook = _excepthook
        try:
            threading.excepthook = _thread_excepthook  # type: ignore[assignment]
        except Exception:
            pass
        try:
            sys.unraisablehook = _unraisablehook  # type: ignore[assignment]
        except Exception:
            pass
        _installed = True
