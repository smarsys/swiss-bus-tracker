import asyncio
import time
from typing import Any

PRUNE_EVERY_SETS = 256


class TTLCache:
    """Small in-process cache. Expired entries and their idle locks are pruned
    periodically, so keys chosen by clients cannot grow memory without bound."""

    def __init__(self, ttl_seconds: int = 20):
        self.ttl = ttl_seconds
        self._store: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._sets = 0

    def _make_key(self, *args: Any) -> str:
        return ":".join(str(a) for a in args)

    def get(self, key: str) -> Any | None:
        if key in self._store:
            ts, value = self._store[key]
            if time.time() - ts < self.ttl:
                return value
            del self._store[key]
        return None

    def set(self, key: str, value: Any) -> None:
        self._store[key] = (time.time(), value)
        self._sets += 1
        if self._sets % PRUNE_EVERY_SETS == 0:
            self.prune()

    def prune(self) -> None:
        now = time.time()
        for key in [k for k, (ts, _) in self._store.items() if now - ts >= self.ttl]:
            del self._store[key]
        for key in [k for k, lock in self._locks.items() if k not in self._store and not lock.locked()]:
            del self._locks[key]

    def get_lock(self, key: str) -> asyncio.Lock:
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    def clear(self) -> None:
        self._store.clear()
        self._locks.clear()

    def __len__(self) -> int:
        return len(self._store)
