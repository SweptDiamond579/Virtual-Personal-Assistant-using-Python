"""Routing of desktop actions to a paired desktop companion.

The backend never executes desktop actions itself. It publishes a
`device.action.request` to the paired desktop's own WebSocket session; the Tauri
app validates the request against its LOCAL policy (Rust) and posts the result
back to `/api/devices/actions/{request_id}/result`. Only the session bound to
that device may submit the result.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from jarvis.realtime.coordination import coordinator
from jarvis.realtime.hub import hub


@dataclass
class PendingAction:
    request_id: str
    user_id: str
    device_id: str
    future: asyncio.Future[dict[str, Any]]


_pending: dict[str, PendingAction] = {}


class DeviceUnavailable(Exception):
    pass


async def online_desktop(user_id: str) -> str | None:
    devices = sorted(d for d in await hub.online_devices_all(user_id) if d)
    return devices[0] if devices else None


async def request_action(user_id: str, action: dict[str, Any], *, timeout_s: float = 30.0) -> dict[str, Any]:
    device_id = await online_desktop(user_id)
    if device_id is None:
        raise DeviceUnavailable("No paired desktop companion is online.")
    request_id = uuid.uuid4().hex
    fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    _pending[request_id] = PendingAction(request_id, user_id, device_id, fut)
    # The desktop may post its result to a different API process: record who may answer.
    await coordinator.put(
        f"device-request:{request_id}", {"user_id": user_id, "device_id": device_id}, ttl_s=timeout_s + 5
    )
    hub.publish(
        user_id,
        "device.action.request",
        {
            "request": {
                "request_id": request_id,
                "action": action,
                "expires_at": (datetime.now(UTC) + timedelta(seconds=timeout_s)).isoformat(),
            }
        },
        device_id=device_id,
    )
    try:
        return await asyncio.wait_for(fut, timeout=timeout_s)
    except TimeoutError as exc:
        raise DeviceUnavailable("The desktop companion did not respond in time.") from exc
    finally:
        _pending.pop(request_id, None)
        await coordinator.delete(f"device-request:{request_id}")


def _resolve_local(request_id: str, result: dict[str, Any]) -> None:
    pending = _pending.get(request_id)
    if pending is not None and not pending.future.done():
        pending.future.set_result(result)


async def submit_result(request_id: str, *, user_id: str, device_id: str | None, result: dict[str, Any]) -> bool:
    pending = _pending.get(request_id)
    if pending is not None:
        if pending.user_id != user_id or pending.device_id != device_id:
            return False
        _resolve_local(request_id, result)
        return True
    # Not waiting in this process: single-use hand-off to the process that is.
    meta = await coordinator.take(f"device-request:{request_id}")
    if meta is None or meta.get("user_id") != user_id or meta.get("device_id") != device_id:
        return False
    await coordinator.publish("device.result", {"request_id": request_id, "result": result})
    return True


def _on_remote_result(payload: dict[str, Any]) -> None:
    if isinstance(payload.get("request_id"), str) and isinstance(payload.get("result"), dict):
        _resolve_local(payload["request_id"], payload["result"])


coordinator.on("device.result", _on_remote_result)
