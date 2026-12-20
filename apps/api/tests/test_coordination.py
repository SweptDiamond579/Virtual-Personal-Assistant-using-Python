"""Multi-process coordination over a real Redis.

The module-level `coordinator` plays "this process"; a second `Coordinator`
instance plays a sibling API process. Skipped when no Redis is reachable unless
REQUIRE_REDIS=1 (set in CI, so the suite cannot silently skip there).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator

import pytest

from jarvis.realtime.coordination import PREFIX, Coordinator, coordinator
from jarvis.realtime.hub import Subscriber, hub
from jarvis.security.ratelimit import limiter

REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")


async def _redis_available() -> bool:
    import redis.asyncio as aioredis

    client = aioredis.from_url(REDIS_URL)
    try:
        await client.ping()
        return True
    except Exception:
        return False
    finally:
        await client.aclose()


@pytest.fixture
async def coordinated() -> AsyncIterator[Coordinator]:
    if not await _redis_available():
        if os.environ.get("REQUIRE_REDIS") == "1":
            pytest.fail(f"REQUIRE_REDIS=1 but Redis is not reachable at {REDIS_URL}")
        pytest.skip("Redis not reachable")
    already = coordinator.enabled  # suite-wide coordination (TEST_WITH_REDIS) may be on
    await coordinator.start(REDIS_URL)
    await coordinator.redis.flushdb()
    await coordinator._beat()
    sibling = Coordinator()
    await sibling.start(coordinator.url)
    await asyncio.sleep(0.05)  # let both subscriptions settle
    try:
        yield sibling
    finally:
        await sibling.stop()
        if not already:
            await coordinator.stop()


async def _eventually(predicate, timeout: float = 3.0) -> bool:  # type: ignore[no-untyped-def]
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


async def test_events_reach_subscribers_on_other_processes(coordinated: Coordinator) -> None:
    sub = Subscriber(user_id="u1", session_id="s1", client_kind="web", device_id=None)
    hub.subscribe(sub)
    try:
        # A sibling process publishes the hub's wire format for user u1.
        event = {
            "type": "notification.created",
            "seq": 1,
            "ts": "",
            "run_id": None,
            "conversation_id": None,
            "data": {},
        }
        await coordinated.publish("event", {"user_id": "u1", "device_id": None, "event": event})
        assert await _eventually(lambda: not sub.queue.empty())
        assert sub.queue.get_nowait()["type"] == "notification.created"
        # Unknown event types and other users' events are not delivered.
        await coordinated.publish("event", {"user_id": "u1", "device_id": None, "event": {"type": "evil"}})
        await coordinated.publish("event", {"user_id": "u2", "device_id": None, "event": event})
        await asyncio.sleep(0.2)
        assert sub.queue.empty()
    finally:
        hub.unsubscribe(sub)


async def test_local_publish_is_relayed_but_not_echoed(coordinated: Coordinator) -> None:
    received: list[dict] = []
    coordinated.on("event", received.append)
    sub = Subscriber(user_id="u1", session_id="s1", client_kind="web", device_id=None)
    hub.subscribe(sub)
    try:
        hub.publish("u1", "notification.created", {"title": "hi"})
        assert await _eventually(lambda: len(received) == 1)
        assert received[0]["event"]["data"] == {"title": "hi"}
        await asyncio.sleep(0.2)
        assert sub.queue.qsize() == 1  # delivered once locally, never echoed back
    finally:
        hub.unsubscribe(sub)
        coordinated._handlers["event"].remove(received.append)


async def test_conversation_lock_is_exclusive_across_processes(coordinated: Coordinator) -> None:
    order: list[str] = []

    async def worker(c: Coordinator, name: str) -> None:
        async with c.lock("conversation:abc", lease_s=2):
            order.append(f"{name}-in")
            await asyncio.sleep(0.2)
            order.append(f"{name}-out")

    await asyncio.gather(worker(coordinator, "a"), worker(coordinated, "b"))
    # Never interleaved: each "in" is immediately followed by its own "out".
    assert order in (["a-in", "a-out", "b-in", "b-out"], ["b-in", "b-out", "a-in", "a-out"])


async def test_lock_lease_is_renewed_while_held(coordinated: Coordinator) -> None:
    acquired = asyncio.Event()

    async def holder() -> None:
        async with coordinator.lock("long", lease_s=0.3):
            acquired.set()
            await asyncio.sleep(1.0)  # > 3 leases: must be renewed, not stolen

    task = asyncio.create_task(holder())
    await acquired.wait()
    stolen = False

    async def thief() -> None:
        nonlocal stolen
        async with coordinated.lock("long", lease_s=0.3):
            stolen = not task.done()

    await asyncio.gather(task, thief())
    assert stolen is False


async def test_ws_tickets_are_single_use_across_processes(coordinated: Coordinator) -> None:
    from jarvis.security.auth import issue_ws_ticket, redeem_ws_ticket

    ticket = await issue_ws_ticket("session-1")
    # Redeemed by a different process: works exactly once.
    assert await coordinated.take(f"ws-ticket:{ticket}") == {"session_id": "session-1"}
    assert await redeem_ws_ticket(ticket) is None


async def test_presence_spans_processes_and_prunes_dead_ones(coordinated: Coordinator) -> None:
    await coordinated.presence_add("u1", "remote-session", "desk-1")
    assert await hub.online_devices_all("u1") == {"desk-1"}
    # The sibling dies without cleaning up: its heartbeat key expires.
    await coordinator.redis.delete(PREFIX + f"instance:{coordinated.instance_id}")
    assert await hub.online_devices_all("u1") == set()
    assert not await coordinator.redis.hexists(PREFIX + "presence:u1", "remote-session")


async def test_recovery_spares_runs_owned_by_live_processes(coordinated: Coordinator) -> None:
    await coordinated.claim_run("run-live")
    await coordinator.redis.hset(PREFIX + "run-owner", "run-dead", "gone-instance")
    live = await coordinator.runs_owned_by_live_instances(["run-live", "run-dead", "run-unowned"])
    assert live == {"run-live"}
    await coordinated.release_run("run-live")
    assert await coordinator.runs_owned_by_live_instances(["run-live"]) == set()


async def test_approval_decided_elsewhere_wakes_the_waiter(coordinated: Coordinator) -> None:
    from jarvis.services import approvals

    approvals._waiters["ap-1"] = ev = asyncio.Event()
    try:
        await coordinated.publish("approval.decided", {"approval_id": "ap-1"})
        assert await _eventually(ev.is_set)
    finally:
        approvals._waiters.pop("ap-1", None)


async def test_emergency_stop_propagates(coordinated: Coordinator) -> None:
    from jarvis.services import settings_store

    await coordinated.publish("emergency", {"user_id": "u9", "active": True})
    assert await _eventually(lambda: settings_store.emergency_stop_active("u9"))


async def test_device_result_routed_to_waiting_process(coordinated: Coordinator) -> None:
    from jarvis.services import devices

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    devices._pending["req-1"] = devices.PendingAction("req-1", "u1", "desk-1", fut)
    await coordinator.put("device-request:req-1", {"user_id": "u1", "device_id": "desk-1"}, ttl_s=10)
    try:
        # Simulate the sibling receiving the desktop's POST: same logic as submit_result there.
        meta = await coordinated.take("device-request:req-1")
        assert meta == {"user_id": "u1", "device_id": "desk-1"}
        await coordinated.publish("device.result", {"request_id": "req-1", "result": {"ok": True}})
        assert await asyncio.wait_for(fut, 3) == {"ok": True}
        # Single use: a replayed result has nothing left to claim.
        assert await coordinated.take("device-request:req-1") is None
    finally:
        devices._pending.pop("req-1", None)


async def test_device_result_from_wrong_device_rejected(coordinated: Coordinator) -> None:
    from jarvis.services import devices

    await coordinator.put("device-request:req-2", {"user_id": "u1", "device_id": "desk-1"}, ttl_s=10)
    assert not await devices.submit_result("req-2", user_id="u1", device_id="desk-OTHER", result={})


async def test_cancel_reaches_run_in_other_process(coordinated: Coordinator) -> None:
    from jarvis.orchestrator import engine

    started = asyncio.Event()

    async def body() -> None:
        started.set()
        await asyncio.sleep(30)

    task = asyncio.create_task(body())
    engine._tasks["run-x"] = task
    try:
        await started.wait()
        await coordinated.publish("run.cancel", {"run_id": "run-x"})
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    finally:
        engine._tasks.pop("run-x", None)


async def test_rate_limit_is_shared_across_processes(coordinated: Coordinator) -> None:
    assert await limiter.hit("login:ip:1.2.3.4", limit=2, window_s=60)
    assert await limiter.hit("login:ip:1.2.3.4", limit=2, window_s=60)
    limiter.clear()  # wipe the in-process window: Redis must still enforce the limit
    assert not await limiter.hit("login:ip:1.2.3.4", limit=2, window_s=60)
    await limiter.reset("login:ip:1.2.3.4")
    assert await limiter.hit("login:ip:1.2.3.4", limit=2, window_s=60)
