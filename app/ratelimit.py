"""In-memory per-client rate limiting for the API routes.

Limits are per worker process: with N uvicorn workers a client can reach up to
N times the configured limit, and counters reset when the process restarts.
"""

import ipaddress
import math
import time
from collections import deque
from collections.abc import Callable, Mapping

WINDOW_SECONDS = 60.0
PRUNE_EVERY = 1000


class SlidingWindowLimiter:
    def __init__(self, limit_per_minute: int, clock: Callable[[], float] = time.monotonic):
        self.limit = limit_per_minute
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._calls = 0

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def check(self, key: str) -> float | None:
        """Record a hit for `key`. Returns None when allowed, otherwise the
        number of seconds after which the client may retry."""
        if not self.enabled:
            return None
        now = self._clock()
        self._calls += 1
        if self._calls % PRUNE_EVERY == 0:
            self._prune(now)
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] >= WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= self.limit:
            return max(0.0, hits[0] + WINDOW_SECONDS - now)
        hits.append(now)
        return None

    def _prune(self, now: float) -> None:
        stale = [k for k, h in self._hits.items() if not h or now - h[-1] >= WINDOW_SECONDS]
        for k in stale:
            del self._hits[k]

    def reset(self) -> None:
        self._hits.clear()
        self._calls = 0

    def __len__(self) -> int:
        return len(self._hits)


def retry_after_header(seconds: float) -> str:
    return str(max(1, math.ceil(seconds)))


def forwarded_hosts(headers: Mapping[str, str]) -> list[str]:
    # A proxy may add its own X-Forwarded-For line instead of appending to the
    # client's: join all lines, in order, as uvicorn does.
    getlist = getattr(headers, "getlist", None)
    lines = getlist("x-forwarded-for") if getlist else [headers.get("x-forwarded-for", "")]
    raw = ", ".join(lines)
    return [h.strip() for h in raw.split(",") if h.strip()]


def client_key(
    headers: Mapping[str, str], peer: str | None, proxy_hops: int
) -> str:
    """Pick the address to rate-limit on.

    `proxy_hops` is the number of trusted reverse proxies in front of the app.
    Each appends the address it received the request from to X-Forwarded-For,
    so the entry `proxy_hops` from the right was written by our outermost proxy
    and cannot be forged by the client. Entries further left can.
    With `proxy_hops=0`, or a header shorter than expected, fall back to the
    peer address seen by the app.
    """
    hosts = forwarded_hosts(headers)
    if proxy_hops > 0 and len(hosts) >= proxy_hops:
        candidate = hosts[-proxy_hops]
    else:
        candidate = peer or "unknown"
    return normalize_client(candidate)


def normalize_client(value: str) -> str:
    """Group IPv6 clients by /64 (one subscriber usually owns a whole /64),
    keep IPv4 as is, and pass anything unparsable through unchanged."""
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return value
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network(f"{ip}/64", strict=False))
    return str(ip)
