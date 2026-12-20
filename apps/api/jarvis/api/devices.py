"""Desktop companion pairing, device management and action results."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from jarvis.db.models import (
    AuthSession,
    Device,
)
from jarvis.db.session import get_db
from jarvis.realtime.hub import hub
from jarvis.security.audit import audit
from jarvis.security.auth import SessionContext, client_ip, current_session
from jarvis.security.crypto import new_token, token_hash
from jarvis.security.device_signing import (
    KEY_ALG,
    MAX_PAYLOAD_BYTES,
    SignatureError,
    parse_public_key,
    verify_result,
)
from jarvis.security.ratelimit import limiter
from jarvis.services import devices as device_service

router = APIRouter(prefix="/api", tags=["devices"])

# --------------------------------------------------------------------------- devices


@router.post("/devices/pairing")
async def start_pairing(ctx: SessionContext = Depends(current_session), db: AsyncSession = Depends(get_db)) -> dict:
    code = new_token(6).replace("-", "").replace("_", "")[:8].upper()
    d = Device(
        user_id=ctx.user.id,
        name="Pending desktop",
        pairing_code_hash=token_hash(code),
        pairing_expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db.add(d)
    await audit("device.pairing_started", actor=ctx.actor, db=db)
    await db.commit()
    return {"code": code, "expires_in": 600}


class PairBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=6, max_length=12)
    name: str = Field(min_length=1, max_length=120)
    # The desktop's Ed25519 public key (base64, 32 bytes). Results it reports must be signed with it.
    public_key: str = Field(min_length=40, max_length=64)
    key_alg: Literal["ed25519"] = "ed25519"


@router.post("/devices/pair")
async def pair(
    body: PairBody, ctx: SessionContext = Depends(current_session), db: AsyncSession = Depends(get_db)
) -> dict:
    if not await limiter.hit(f"pair:{ctx.user.id}", limit=10, window_s=600):
        raise HTTPException(429, "too many attempts")
    try:
        _, key_id = parse_public_key(body.public_key)
    except SignatureError as exc:
        raise HTTPException(422, f"invalid device key: {exc}") from exc
    d = await db.execute(
        select(Device).where(
            Device.user_id == ctx.user.id, Device.pairing_code_hash == token_hash(body.code.strip().upper())
        )
    )
    device = d.scalars().first()
    if device is None or device.pairing_expires_at is None or device.pairing_expires_at < datetime.now(UTC):
        await audit("device.pair_failed", actor=ctx.actor, outcome="denied", db=db)
        await db.commit()
        raise HTTPException(403, "invalid or expired pairing code")
    device.name, device.paired_at, device.pairing_code_hash = body.name, datetime.now(UTC), None
    device.pairing_expires_at = None
    device.capabilities = {
        **(device.capabilities or {}),
        "public_key": body.public_key,
        "key_id": key_id,
        "key_alg": KEY_ALG,
    }
    sess = await db.get(AuthSession, ctx.session.id)
    assert sess is not None
    sess.client_kind, sess.device_id = "desktop", device.id
    await audit(
        "device.paired", actor=ctx.actor, target=device.id, details={"name": body.name, "key_id": key_id}, db=db
    )
    await db.commit()
    return {"device_id": device.id, "key_id": key_id}


@router.get("/devices")
async def list_devices(ctx: SessionContext = Depends(current_session), db: AsyncSession = Depends(get_db)) -> list:
    online = await hub.online_devices_all(ctx.user.id)
    rows = (
        (
            await db.execute(
                select(Device).where(
                    Device.user_id == ctx.user.id, Device.paired_at.is_not(None), Device.revoked_at.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": d.id,
            "name": d.name,
            "paired_at": d.paired_at,
            "online": d.id in online,
            "key_id": (d.capabilities or {}).get("key_id"),
        }
        for d in rows
    ]


@router.delete("/devices/{device_id}")
async def revoke_device(
    device_id: str, ctx: SessionContext = Depends(current_session), db: AsyncSession = Depends(get_db)
) -> dict:
    d = await db.get(Device, device_id)
    if d is None or d.user_id != ctx.user.id:
        raise HTTPException(404, "device not found")
    d.revoked_at = datetime.now(UTC)
    await db.execute(update(AuthSession).where(AuthSession.device_id == device_id).values(revoked_at=datetime.now(UTC)))
    await audit("device.revoked", actor=ctx.actor, target=device_id, db=db)
    await db.commit()
    return {"ok": True}


class ActionResult(BaseModel):
    """A result signed by the desktop's device key, relayed unchanged by the web UI."""

    model_config = ConfigDict(extra="forbid")

    payload: str = Field(min_length=2, max_length=MAX_PAYLOAD_BYTES)
    signature: str = Field(min_length=80, max_length=100)
    key_id: str = Field(min_length=16, max_length=16)


@router.post("/devices/actions/{request_id}/result")
async def action_result(
    request_id: str,
    body: ActionResult,
    request: Request,
    ctx: SessionContext = Depends(current_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if ctx.client_kind != "desktop" or not ctx.session.device_id:
        raise HTTPException(403, "only a paired desktop session may report action results")
    device = await db.get(Device, ctx.session.device_id)
    public_key = (device.capabilities or {}).get("public_key") if device else None
    if device is None or device.revoked_at is not None or not public_key:
        raise HTTPException(403, "this desktop has no registered device key; pair it again")
    try:
        verified = verify_result(
            public_key_b64=public_key,
            request_id=request_id,
            payload=body.payload,
            signature_b64=body.signature,
            key_id=body.key_id,
        )
    except SignatureError as exc:
        await audit(
            "device.result_rejected",
            actor=ctx.actor,
            target=request_id,
            outcome="denied",
            ip=client_ip(request),
            details={"device_id": device.id, "reason": str(exc)},
            db=db,
        )
        await db.commit()
        raise HTTPException(403, f"result rejected: {exc}") from exc
    accepted = await device_service.submit_result(
        request_id, user_id=ctx.user.id, device_id=device.id, result={**verified, "signed_by": body.key_id}
    )
    if not accepted:
        raise HTTPException(404, "unknown or expired action request")
    device.last_seen_at = datetime.now(UTC)
    await audit(
        "device.result_accepted",
        actor=ctx.actor,
        target=request_id,
        details={"device_id": device.id, "key_id": body.key_id, "ok": verified["ok"]},
        db=db,
    )
    await db.commit()
    return {"ok": True}
