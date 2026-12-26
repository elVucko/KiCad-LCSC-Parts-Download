from __future__ import annotations

import threading
import time
import urllib.parse

MIN_SECONDS_BETWEEN_REQUESTS = {
    "api.mouser.com": 2.1,
    "api.digikey.com": 0.55,
    "api.element14.com": 0.55,
    "wmsc.lcsc.com": 1.0,
    "www.lcsc.com": 1.0,
    "cart.jlcpcb.com": 1.0,
}
MAX_RETRY_WAIT = 60

_lock = threading.Lock()
_next_slot: dict[str, float] = {}
_blocked_until: dict[str, float] = {}


def host_of(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or ""


def wait_turn(host: str) -> bool:
    with _lock:
        now = time.monotonic()
        if _blocked_until.get(host, 0) > now:
            return False
        start = max(now, _next_slot.get(host, 0))
        _next_slot[host] = start + MIN_SECONDS_BETWEEN_REQUESTS.get(host, 0)
    time.sleep(start - now)
    return True


def retry_after(headers) -> float:
    try:
        return max(float(headers.get("Retry-After")), 1.0)
    except (AttributeError, TypeError, ValueError):
        return MAX_RETRY_WAIT


def block(host: str, seconds: float) -> None:
    with _lock:
        _blocked_until[host] = time.monotonic() + seconds
