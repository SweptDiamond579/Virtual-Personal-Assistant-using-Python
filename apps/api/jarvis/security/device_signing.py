"""Verification of signed desktop action results.

The desktop companion holds an Ed25519 key that never leaves its Rust process
(apps/desktop/src-tauri/crates/policy/src/identity.rs). The public key is
registered at pairing. Each result is `{payload, signature, key_id}` where the
signature covers `SIGNING_CONTEXT + payload` (the exact bytes received), so no
JSON canonicalisation is involved.

This proves a result was produced by the paired desktop's policy engine for
this request: script running in the webview, or anything else holding the
desktop session cookie, cannot forge one.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import time
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

SIGNING_CONTEXT = b"jarvis.desktop.action-result.v1\n"
KEY_ALG = "ed25519"
MAX_SKEW_MS = 120_000  # desktop and server clocks may differ slightly
MAX_PAYLOAD_BYTES = 4_000_000


class SignatureError(Exception):
    pass


def _b64(value: str, *, expected_len: int, what: str) -> bytes:
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SignatureError(f"{what} is not valid base64") from exc
    if len(raw) != expected_len:
        raise SignatureError(f"{what} must be {expected_len} bytes")
    return raw


def key_id_for(public_key: bytes) -> str:
    return hashlib.sha256(public_key).hexdigest()[:16]


def parse_public_key(public_key_b64: str) -> tuple[bytes, str]:
    """Validate a registered key. Returns (raw bytes, key id)."""
    raw = _b64(public_key_b64, expected_len=32, what="public key")
    try:
        Ed25519PublicKey.from_public_bytes(raw)
    except ValueError as exc:
        raise SignatureError("public key is not a valid Ed25519 key") from exc
    return raw, key_id_for(raw)


def verify_result(
    *,
    public_key_b64: str,
    request_id: str,
    payload: str,
    signature_b64: str,
    key_id: str,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Verify and decode a signed result. Returns `{ok, result, error}` or raises SignatureError."""
    raw_key, expected_key_id = parse_public_key(public_key_b64)
    if key_id != expected_key_id:
        raise SignatureError("result was signed by a different device key")
    data = payload.encode("utf-8")
    if len(data) > MAX_PAYLOAD_BYTES:
        raise SignatureError("payload too large")
    signature = _b64(signature_b64, expected_len=64, what="signature")
    try:
        Ed25519PublicKey.from_public_bytes(raw_key).verify(signature, SIGNING_CONTEXT + data)
    except InvalidSignature as exc:
        raise SignatureError("signature does not verify") from exc

    # Authentic from here on; still check it answers THIS request, recently.
    try:
        body = json.loads(payload)
    except ValueError as exc:
        raise SignatureError("payload is not JSON") from exc
    if not isinstance(body, dict) or body.get("v") != 1:
        raise SignatureError("unsupported payload version")
    if body.get("request_id") != request_id:
        raise SignatureError("result is for a different request")
    if body.get("key_id") != expected_key_id:
        raise SignatureError("payload names a different key")
    signed_at = body.get("signed_at_ms")
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    if not isinstance(signed_at, int) or isinstance(signed_at, bool) or abs(now - signed_at) > MAX_SKEW_MS:
        raise SignatureError("result timestamp is outside the allowed window")
    ok, error = body.get("ok"), body.get("error")
    if not isinstance(ok, bool) or not (error is None or isinstance(error, str)):
        raise SignatureError("malformed result fields")
    return {"ok": ok, "result": body.get("result"), "error": error[:2000] if error else None}
