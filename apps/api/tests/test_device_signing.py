"""Signed desktop action results: pairing registers the device key, results must verify."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select

from jarvis.db.models import AuditLog
from jarvis.db.session import db_session
from jarvis.realtime.hub import Subscriber, hub
from jarvis.security.device_signing import SIGNING_CONTEXT, SignatureError, verify_result
from jarvis.services import devices as device_service
from tests.conftest import PASSWORD, AuthedClient, _client


class FakeDesktop:
    """Signs exactly like apps/desktop/src-tauri/crates/policy/src/identity.rs."""

    def __init__(self, seed: bytes | None = None) -> None:
        self.key = Ed25519PrivateKey.from_private_bytes(seed) if seed else Ed25519PrivateKey.generate()
        raw = self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.public_key = base64.b64encode(raw).decode()
        self.key_id = hashlib.sha256(raw).hexdigest()[:16]

    def payload(self, request_id: str, *, ok: bool = True, result: Any = None, error: str | None = None,
                signed_at_ms: int | None = None) -> str:  # fmt: skip
        body = {
            "error": error,
            "key_id": self.key_id,
            "ok": ok,
            "request_id": request_id,
            "result": result,
            "signed_at_ms": signed_at_ms if signed_at_ms is not None else int(time.time() * 1000),
            "v": 1,
        }
        return json.dumps(body, separators=(",", ":"), ensure_ascii=False)

    def sign(self, payload: str) -> dict[str, str]:
        sig = self.key.sign(SIGNING_CONTEXT + payload.encode())
        return {"payload": payload, "signature": base64.b64encode(sig).decode(), "key_id": self.key_id}


def test_cross_language_vector_matches_rust() -> None:
    # Same seed, payload and expected values as identity.rs::cross_language_vector.
    desk = FakeDesktop(bytes([7] * 32))
    assert desk.public_key == "6kpsY+KcUgq+9VB7Ey7F+ZVHdq6+vnuSQh7qaRRG0iw="
    assert desk.key_id == "fe812c12f3ab4ce6"
    payload = desk.payload("req-vector-1", result={"bytes": 12, "path": "notes/ü.txt"}, signed_at_ms=1766000000000)
    assert payload == (
        '{"error":null,"key_id":"fe812c12f3ab4ce6","ok":true,"request_id":"req-vector-1",'
        '"result":{"bytes":12,"path":"notes/ü.txt"},"signed_at_ms":1766000000000,"v":1}'
    )
    assert desk.sign(payload)["signature"] == (
        "0tMcVtjx0fbe4CHCTdbbYxgbfrUPG4h2DezvUYHaah6/v78qJWRZtYvnykDkgxklA11+0Gq17rm2lak++fitDA=="
    )
    out = verify_result(
        public_key_b64=desk.public_key,
        request_id="req-vector-1",
        payload=payload,
        signature_b64=desk.sign(payload)["signature"],
        key_id=desk.key_id,
        now_ms=1766000000000,
    )
    assert out == {"ok": True, "result": {"bytes": 12, "path": "notes/ü.txt"}, "error": None}


@pytest.mark.parametrize(
    "mutate, reason",
    [
        (lambda d, p: {**d.sign(p), "payload": p.replace('"ok":true', '"ok":false')}, "does not verify"),
        (lambda d, p: {**FakeDesktop().sign(p), "key_id": d.key_id}, "does not verify"),
        (lambda d, p: FakeDesktop().sign(p), "different device key"),
        (lambda d, p: d.sign(d.payload("other-request")), "different request"),
        (lambda d, p: d.sign(d.payload("r1", signed_at_ms=int(time.time() * 1000) - 600_000)), "outside the allowed"),
        (lambda d, p: {**d.sign(p), "signature": "!!!"}, "not valid base64"),
    ],
)
def test_forged_or_mismatched_results_are_rejected(mutate, reason) -> None:  # type: ignore[no-untyped-def]
    desk = FakeDesktop()
    env = mutate(desk, desk.payload("r1", result={"x": 1}))
    with pytest.raises(SignatureError, match=reason):
        verify_result(
            public_key_b64=desk.public_key,
            request_id="r1",
            payload=env["payload"],
            signature_b64=env["signature"],
            key_id=env["key_id"],
        )


async def _paired_desktop(owner: AuthedClient, desk: FakeDesktop) -> tuple[AuthedClient, str]:
    code = (await owner.post("/api/devices/pairing")).json()["code"]
    c = _client()
    r = await c.post("/api/auth/login", json={"username": "tony", "password": PASSWORD})
    assert r.status_code == 200, r.text
    desktop = AuthedClient(c, r.json()["csrf_token"], owner.user_id)
    r = await desktop.post(
        "/api/devices/pair", json={"code": code, "name": "Test desktop", "public_key": desk.public_key}
    )
    assert r.status_code == 200, r.text
    assert r.json()["key_id"] == desk.key_id
    return desktop, r.json()["device_id"]


async def _audit_actions() -> list[str]:
    async with db_session() as db:
        return list((await db.execute(select(AuditLog.action).order_by(AuditLog.id))).scalars().all())


async def test_pairing_requires_a_valid_device_key(owner: AuthedClient) -> None:
    code = (await owner.post("/api/devices/pairing")).json()["code"]
    r = await owner.post("/api/devices/pair", json={"code": code, "name": "x"})
    assert r.status_code == 422
    r = await owner.post("/api/devices/pair", json={"code": code, "name": "x", "public_key": "A" * 44})
    assert r.status_code == 422  # decodes to 33 bytes
    r = await owner.post(
        "/api/devices/pair", json={"code": code, "name": "x", "public_key": base64.b64encode(b"\x01" * 31).decode()}
    )
    assert r.status_code == 422


async def test_signed_result_round_trip_and_replay(owner: AuthedClient) -> None:
    desk = FakeDesktop()
    desktop, device_id = await _paired_desktop(owner, desk)
    devices = (await owner.get("/api/devices")).json()
    assert devices[0]["key_id"] == desk.key_id

    sub = Subscriber(user_id=owner.user_id, session_id="desk-session", client_kind="desktop", device_id=device_id)
    hub.subscribe(sub)
    try:
        pending = asyncio.create_task(device_service.request_action(owner.user_id, {"action": "status"}, timeout_s=5))
        request = (await asyncio.wait_for(sub.queue.get(), 2))["data"]["request"]
        rid = request["request_id"]
        url = f"/api/devices/actions/{rid}/result"

        # Forged by something holding the desktop session but not the key: rejected, audited, not delivered.
        forged = FakeDesktop().sign(desk.payload(rid, result={"fake": True}))
        assert (await desktop.post(url, json={**forged, "key_id": desk.key_id})).status_code == 403
        # The old unsigned shape is no longer accepted at all.
        assert (await desktop.post(url, json={"ok": True, "result": {}})).status_code == 422
        assert not pending.done()

        genuine = desk.sign(desk.payload(rid, result={"emergency_stop": False}))
        r = await desktop.post(url, json=genuine)
        assert r.status_code == 200, r.text
        result = await asyncio.wait_for(pending, 2)
        assert result == {"ok": True, "result": {"emergency_stop": False}, "error": None, "signed_by": desk.key_id}

        # Replaying the same valid envelope: the request is single-use.
        assert (await desktop.post(url, json=genuine)).status_code == 404
    finally:
        hub.unsubscribe(sub)
    actions = await _audit_actions()
    assert "device.result_rejected" in actions and "device.result_accepted" in actions


async def test_only_the_paired_desktop_session_may_report(owner: AuthedClient) -> None:
    desk = FakeDesktop()
    await _paired_desktop(owner, desk)
    env = desk.sign(desk.payload("abc"))
    # The owner's ordinary web session holds no device binding.
    assert (await owner.post("/api/devices/actions/abc/result", json=env)).status_code == 403


async def test_revoked_device_results_are_refused(owner: AuthedClient) -> None:
    desk = FakeDesktop()
    desktop, device_id = await _paired_desktop(owner, desk)
    assert (await owner.delete(f"/api/devices/{device_id}")).status_code == 200
    env = desk.sign(desk.payload("abc"))
    assert (await desktop.post("/api/devices/actions/abc/result", json=env)).status_code in (401, 403)
