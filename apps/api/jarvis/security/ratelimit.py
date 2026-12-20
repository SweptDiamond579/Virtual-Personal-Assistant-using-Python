"""Sliding-window rate limiter.

In-process by default. With Redis coordination enabled, the window is a sorted
set shared by every API process, so limits hold across processes. If Redis is
briefly unavailable the limiter falls back to the in-process window rather than
failing open: limits stay enforced per process.
"""

from __future__ import annotations

import secrets
import time
from collections import defaultdict, deque

from jarvis.logging import get_logger
from jarvis.realtime.coordination import PREFIX, coordinator

log = get_logger("ratelimit")

# Atomically trim the window, check the count and record the hit.
_HIT_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
redis.call('zremrangebyscore', key, '-inf', now - window_ms)
if redis.call('zcard', key) >= limit then return 0 end
redis.call('zadd', key, now, ARGV[4])
redis.call('pexpire', key, window_ms)
return 1
"""


class RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def _hit_local(self, key: str, *, limit: int, window_s: float) -> bool:
        now = time.monotonic()
        q = self._hits[key]
        while q and now - q[0] > window_s:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True

    async def hit(self, key: str, *, limit: int, window_s: float) -> bool:
        """Record a hit. Returns False when the key is over its limit."""
        r = coordinator.redis
        if r is not None:
            try:
                now_ms = int(time.time() * 1000)
                member = f"{now_ms}-{secrets.token_hex(4)}"
                ok = await r.eval(_HIT_LUA, 1, PREFIX + f"rl:{key}", now_ms, int(window_s * 1000), limit, member)
                return bool(ok)
            except Exception as exc:
                log.warning("redis rate limit unavailable; using in-process window", error=str(exc))
        return self._hit_local(key, limit=limit, window_s=window_s)

    async def reset(self, key: str) -> None:
        self._hits.pop(key, None)
        r = coordinator.redis
        if r is not None:
            try:
                await r.delete(PREFIX + f"rl:{key}")
            except Exception as exc:
                log.warning("redis rate limit reset failed", error=str(exc))

    def clear(self) -> None:
        self._hits.clear()


limiter = RateLimiter()
