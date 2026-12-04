"""Simple in-memory per-IP rate limiter. No external deps, no Redis."""
import time
from collections import defaultdict
from threading import Lock

from fastapi import Request

_store: dict[str, list[float]] = defaultdict(list)
_lock = Lock()


def client_ip(request: Request) -> str:
    """Real client IP behind Railway's proxy.

    Uses the LAST X-Forwarded-For entry: that's the one Railway's edge appends.
    Earlier entries come from the client and can be spoofed to dodge limits
    (2026-12-03 audit)."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def check(ip: str, action: str, max_attempts: int = 5, window_secs: int = 60) -> bool:
    """Return True if request is allowed, False if rate-limited."""
    now = time.monotonic()
    key = f"{action}:{ip}"
    with _lock:
        recent = [t for t in _store[key] if now - t < window_secs]
        if len(recent) >= max_attempts:
            _store[key] = recent
            return False
        recent.append(now)
        _store[key] = recent
        return True
