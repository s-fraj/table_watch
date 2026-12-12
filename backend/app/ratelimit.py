"""Small in-memory sliding-window limiter (per process). For several servers, put the limit at the proxy too."""
import os
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

_hits: dict[str, deque] = defaultdict(deque)


def reset() -> None:
    _hits.clear()


def client_ip(request: Request) -> str:
    if os.environ.get("TW_TRUSTED_PROXY") == "1":
        xff = request.headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[0].strip()
    return request.client.host if request.client else "?"


def hit(key: str, max_hits: int, per_s: float) -> None:
    """Count one attempt; raise 429 when the window is full."""
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] > per_s:
        q.popleft()
    if len(q) >= max_hits:
        raise HTTPException(429, "Too many attempts. Please wait a few minutes and try again.",
                            headers={"Retry-After": str(int(per_s))})
    q.append(now)
