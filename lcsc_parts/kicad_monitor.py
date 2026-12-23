from __future__ import annotations

import threading
from typing import Any, Callable

from kipy.errors import ApiError
from kipy.proto.common import ApiStatusCode

from .bootstrap import log_crash

PING_INTERVAL_S = 2.0
MAX_FAILURES = 4


def find_kicad_process() -> Any:
    try:
        import psutil

        for parent in psutil.Process().parents():
            if parent.name().lower().startswith(("kicad", "pcbnew", "eeschema")):
                return parent
    except Exception as exc:
        log_crash(f"Monitor: could not inspect parent processes: {exc}")
    return None


def process_exited(process: Any) -> bool:
    try:
        return not process.is_running() or process.status() == "zombie"
    except Exception as exc:
        return type(exc).__name__ == "NoSuchProcess"


def is_alive(kicad: Any) -> bool:
    try:
        kicad.ping()
    except ApiError as exc:
        # An API error still means KiCad is running, unless the token changed.
        return exc.code != ApiStatusCode.AS_TOKEN_MISMATCH
    except Exception:
        return False
    return True


class KiCadMonitor:

    def __init__(
        self,
        kicad: Any,
        on_gone: Callable[[], None],
        interval: float = PING_INTERVAL_S,
        max_failures: int = MAX_FAILURES,
    ):
        self._kicad = kicad
        self._on_gone = on_gone
        self._interval = interval
        self._max_failures = max_failures
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="lcsc-kicad-monitor", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        process = find_kicad_process()
        if process is None:
            log_crash("Monitor started: KiCad process not found, using API ping only.")
        else:
            log_crash(f"Monitor started: watching KiCad process {process.pid} and the API.")
        failures = 0
        while not self._stop.wait(self._interval):
            if process is not None and process_exited(process):
                reason = "the KiCad process exited"
            else:
                failures = 0 if is_alive(self._kicad) else failures + 1
                if failures < self._max_failures:
                    continue
                reason = "the KiCad API stopped answering"
            if not self._stop.is_set():
                log_crash(f"Monitor: closing because {reason}.")
                self._on_gone()
            return
