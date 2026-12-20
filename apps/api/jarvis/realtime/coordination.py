"""Cross-process coordination (optional Redis backend).

A single API process keeps all coordination state in memory. When
`JARVIS_REDIS_URL` is set, several API processes can serve one owner: this
module carries the state that must be shared between them.

- **Pub/sub fan-out**: realtime events, approval decisions, run cancellation,
  emergency-stop changes and desktop action results reach every process.
- **Presence**: which desktop devices are connected, on any process.
- **Locks**: per-conversation run serialisation across processes (lease with
  renewal; released only by the holder).
- **Run ownership**: a process records the runs it executes, so a restarting
  process fails only runs whose owner is gone, never another live process's
  work (rule 8: interrupted runs are failed, not resumed).
- **Short-lived values**: single-use WebSocket tickets, pending desktop
  requests.

Every operation has an in-process fallback so the single-process deployment
needs no Redis.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from jarvis.logging import get_logger

log = get_logger("coordination")

Handler = Callable[[dict[str, Any]], Awaitable[None] | None]

PREFIX = "jarvis:"
CHANNEL = PREFIX + "bus"
HEARTBEAT_S = 10
INSTANCE_TTL_S = 30

# Release a lock only if we still hold it.
_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end
"""
# Extend a lock only if we still hold it.
_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end
"""


class Coordinator:
    def __init__(self) -> None:
        self.instance_id = uuid.uuid4().hex[:12]
        self._redis: Any = None
        self.url: str | None = None
        self._handlers: dict[str, list[Handler]] = {}
        self._listener: asyncio.Task[None] | None = None
        self._heartbeat: asyncio.Task[None] | None = None
        self._local_locks: dict[str, asyncio.Lock] = {}
        self._local_kv: dict[str, tuple[str, float]] = {}

    # ------------------------------------------------------------------ lifecycle
    @property
    def enabled(self) -> bool:
        return self._redis is not None

    async def start(self, url: str | None) -> None:
        if not url or self._redis is not None:
            return
        import redis.asyncio as aioredis

        client = aioredis.from_url(url, decode_responses=True, health_check_interval=30)
        await client.ping()  # fail fast: a configured but unreachable Redis is a startup error
        self._redis = client
        self.url = url
        await self._beat()
        pubsub = client.pubsub(ignore_subscribe_messages=True)
        await pubsub.subscribe(CHANNEL)
        self._listener = asyncio.create_task(self._listen(pubsub), name="coordination-listener")
        self._heartbeat = asyncio.create_task(self._heartbeat_loop(), name="coordination-heartbeat")
        log.info("redis coordination enabled", instance=self.instance_id)

    async def stop(self) -> None:
        for task in (self._listener, self._heartbeat):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._listener = self._heartbeat = None
        if self._redis is not None:
            with contextlib.suppress(Exception):
                await self._redis.delete(PREFIX + f"instance:{self.instance_id}")
                await self._redis.aclose()
        self._redis = None
        self.url = None

    async def _beat(self) -> None:
        await self._redis.set(PREFIX + f"instance:{self.instance_id}", str(time.time()), ex=INSTANCE_TTL_S)

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_S)
            try:
                await self._beat()
            except Exception as exc:  # keep beating through transient outages
                log.warning("redis heartbeat failed", error=str(exc))

    async def instance_alive(self, instance_id: str) -> bool:
        if instance_id == self.instance_id:
            return True
        if not self.enabled:
            return False
        return bool(await self._redis.exists(PREFIX + f"instance:{instance_id}"))

    # ------------------------------------------------------------------ pub/sub
    def on(self, topic: str, handler: Handler) -> None:
        """Register a handler for messages published by OTHER processes."""
        self._handlers.setdefault(topic, []).append(handler)

    async def publish(self, topic: str, payload: dict[str, Any]) -> None:
        if not self.enabled:
            return
        msg = json.dumps({"topic": topic, "origin": self.instance_id, "payload": payload}, default=str)
        try:
            await self._redis.publish(CHANNEL, msg)
        except Exception as exc:
            log.warning("redis publish failed", topic=topic, error=str(exc))

    def publish_nowait(self, topic: str, payload: dict[str, Any]) -> None:
        """Fire-and-forget publish from synchronous code (e.g. the event hub)."""
        if not self.enabled:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.publish(topic, payload))
        _background.add(task)
        task.add_done_callback(_background.discard)

    async def _listen(self, pubsub: Any) -> None:
        while True:
            try:
                async for raw in pubsub.listen():
                    if raw.get("type") != "message":
                        continue
                    await self._dispatch(raw["data"])
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await pubsub.aclose()
                raise
            except Exception as exc:
                log.warning("redis listener error; resubscribing", error=str(exc))
                await asyncio.sleep(1)
                with contextlib.suppress(Exception):
                    await pubsub.subscribe(CHANNEL)

    async def _dispatch(self, data: str) -> None:
        try:
            msg = json.loads(data)
        except ValueError:
            return
        if msg.get("origin") == self.instance_id:
            return
        for handler in self._handlers.get(msg.get("topic", ""), []):
            try:
                result = handler(msg.get("payload") or {})
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                log.exception("coordination handler failed", topic=msg.get("topic"))

    # ------------------------------------------------------------------ locks
    @contextlib.asynccontextmanager
    async def lock(self, name: str, *, lease_s: float = 30.0, poll_s: float = 0.1) -> AsyncIterator[None]:
        """Mutual exclusion across processes. Waits until acquired (cancellable)."""
        local = self._local_locks.setdefault(name, asyncio.Lock())
        async with local:  # serialise within this process first
            if not self.enabled:
                yield
                return
            key = PREFIX + f"lock:{name}"
            token = secrets.token_hex(16)
            lease_ms = int(lease_s * 1000)
            # Polling: the holder may live in another process, so there is no local event to await.
            while True:
                if await self._redis.set(key, token, nx=True, px=lease_ms):
                    break
                await asyncio.sleep(poll_s)
            renew = asyncio.create_task(self._renew(key, token, lease_ms), name=f"lock-renew-{name}")
            try:
                yield
            finally:
                renew.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await renew
                with contextlib.suppress(Exception):
                    await self._redis.eval(_RELEASE_LUA, 1, key, token)

    async def _renew(self, key: str, token: str, lease_ms: int) -> None:
        while True:
            await asyncio.sleep(lease_ms / 3000)
            try:
                if not await self._redis.eval(_RENEW_LUA, 1, key, token, lease_ms):
                    log.warning("lost a coordination lock lease", key=key)
                    return
            except Exception as exc:
                log.warning("lock renewal failed", key=key, error=str(exc))

    # ------------------------------------------------------------------ short-lived values
    async def put(self, key: str, value: dict[str, Any], *, ttl_s: float) -> None:
        if self.enabled:
            await self._redis.set(PREFIX + "kv:" + key, json.dumps(value), px=int(ttl_s * 1000))
            return
        now = time.monotonic()
        for k, (_, exp) in list(self._local_kv.items()):
            if exp < now:
                self._local_kv.pop(k, None)
        self._local_kv[key] = (json.dumps(value), now + ttl_s)

    async def get(self, key: str) -> dict[str, Any] | None:
        if self.enabled:
            raw = await self._redis.get(PREFIX + "kv:" + key)
        else:
            entry = self._local_kv.get(key)
            raw = entry[0] if entry and entry[1] >= time.monotonic() else None
        return json.loads(raw) if raw else None

    async def take(self, key: str) -> dict[str, Any] | None:
        """Atomically read and delete (single use)."""
        if self.enabled:
            raw = await self._redis.getdel(PREFIX + "kv:" + key)
        else:
            entry = self._local_kv.pop(key, None)
            raw = entry[0] if entry and entry[1] >= time.monotonic() else None
        return json.loads(raw) if raw else None

    async def delete(self, key: str) -> None:
        if self.enabled:
            await self._redis.delete(PREFIX + "kv:" + key)
        else:
            self._local_kv.pop(key, None)

    # ------------------------------------------------------------------ presence
    async def presence_add(self, user_id: str, session_id: str, device_id: str | None) -> None:
        if self.enabled:
            value = json.dumps({"device_id": device_id, "instance": self.instance_id})
            await self._redis.hset(PREFIX + f"presence:{user_id}", session_id, value)

    async def presence_remove(self, user_id: str, session_id: str) -> None:
        if self.enabled:
            with contextlib.suppress(Exception):
                await self._redis.hdel(PREFIX + f"presence:{user_id}", session_id)

    async def remote_devices(self, user_id: str) -> set[str]:
        """Devices connected to other live processes. Stale entries of dead processes are pruned."""
        if not self.enabled:
            return set()
        key = PREFIX + f"presence:{user_id}"
        entries = await self._redis.hgetall(key)
        devices: set[str] = set()
        for session_id, raw in entries.items():
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            instance = entry.get("instance", "")
            if instance == self.instance_id:
                continue  # local sessions are answered by the hub directly
            if not await self.instance_alive(instance):
                await self._redis.hdel(key, session_id)
                continue
            if entry.get("device_id"):
                devices.add(entry["device_id"])
        return devices

    # ------------------------------------------------------------------ run ownership
    async def claim_run(self, run_id: str) -> None:
        if self.enabled:
            with contextlib.suppress(Exception):
                await self._redis.hset(PREFIX + "run-owner", run_id, self.instance_id)

    async def release_run(self, run_id: str) -> None:
        if self.enabled:
            with contextlib.suppress(Exception):
                await self._redis.hdel(PREFIX + "run-owner", run_id)

    async def runs_owned_by_live_instances(self, run_ids: list[str]) -> set[str]:
        if not self.enabled or not run_ids:
            return set()
        owners = await self._redis.hmget(PREFIX + "run-owner", run_ids)
        live: set[str] = set()
        for run_id, owner in zip(run_ids, owners, strict=True):
            if owner and owner != self.instance_id and await self.instance_alive(owner):
                live.add(run_id)
        return live

    # ------------------------------------------------------------------ raw access (rate limiter)
    @property
    def redis(self) -> Any:
        return self._redis


_background: set[asyncio.Task[None]] = set()

coordinator = Coordinator()
