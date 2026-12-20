"""OAuth 2.0 connections for Google, Microsoft 365, Notion and Slack.

Flow (authorization code; PKCE where the provider supports it):

1. `start()` (an authenticated, CSRF-protected POST) creates a single-use
   `state` bound to the user AND the browser session that asked, plus a PKCE
   verifier, valid for 10 minutes, and returns the provider's consent URL.
2. The provider redirects the browser to `/api/integrations/oauth/<p>/callback`.
   `complete()` consumes the state (it must belong to the same session),
   exchanges the code server-side with the client secret, and stores the
   tokens Fernet-encrypted in `integrations.encrypted_token`.
3. `access_token()` refreshes expired tokens under a lock (one refresh even
   with several processes). A refused refresh marks the connection as needing
   reconnection; it is never retried in a loop.

Tokens never reach the browser. Client IDs/secrets are the owner's own app
registrations from server environment variables; without them a connector is
reported as "not configured", never as connected.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
from sqlalchemy import select

from jarvis.config import get_settings
from jarvis.db.models import Integration
from jarvis.db.session import db_session
from jarvis.logging import get_logger
from jarvis.realtime.coordination import coordinator
from jarvis.security.audit import audit
from jarvis.security.crypto import decrypt_secret, encrypt_secret

log = get_logger("oauth")

STATE_TTL_S = 600
HTTP_TIMEOUT = 20.0
OAUTH_PROVIDERS = ("google", "microsoft", "notion", "slack")


class ConnectorError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    authorize_url: str
    exchange_url: str
    scopes: tuple[str, ...]
    scope_separator: str = " "
    pkce: bool = True
    # How the client authenticates at the token endpoint, and how the body is encoded.
    client_auth: Literal["body", "basic"] = "body"
    exchange_encoding: Literal["form", "json"] = "form"
    extra_authorize: dict[str, str] = field(default_factory=dict)
    revoke_url: str | None = None

    def client(self) -> tuple[str, str] | None:
        s = get_settings()
        cid = getattr(s, f"{self.id}_oauth_client_id")
        secret = getattr(s, f"{self.id}_oauth_client_secret")
        if not cid or secret is None or not secret.get_secret_value():
            return None
        return cid, secret.get_secret_value()


def provider(pid: str) -> Provider:
    tenant = get_settings().microsoft_oauth_tenant
    table = {
        "google": Provider(
            id="google",
            name="Google",
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
            exchange_url="https://oauth2.googleapis.com/token",
            scopes=(
                "openid",
                "email",
                "https://www.googleapis.com/auth/calendar.events",
                "https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/gmail.compose",
            ),
            # offline + consent: Google only returns a refresh token on explicit consent.
            extra_authorize={"access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"},
            revoke_url="https://oauth2.googleapis.com/revoke",
        ),
        "microsoft": Provider(
            id="microsoft",
            name="Microsoft 365",
            authorize_url=f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
            exchange_url=f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
            scopes=("offline_access", "User.Read", "Calendars.ReadWrite", "Mail.ReadWrite"),
        ),
        "notion": Provider(
            id="notion",
            name="Notion",
            authorize_url="https://api.notion.com/v1/oauth/authorize",
            exchange_url="https://api.notion.com/v1/oauth/token",
            scopes=(),
            pkce=False,
            client_auth="basic",
            exchange_encoding="json",
            extra_authorize={"owner": "user"},
        ),
        "slack": Provider(
            id="slack",
            name="Slack",
            authorize_url="https://slack.com/oauth/v2/authorize",
            exchange_url="https://slack.com/api/oauth.v2.access",
            scopes=("channels:read", "chat:write"),
            scope_separator=",",
            pkce=False,
            revoke_url="https://slack.com/api/auth.revoke",
        ),
    }
    if pid not in table:
        raise ConnectorError(f"unknown connector {pid}", 404)
    return table[pid]


def configured(pid: str) -> bool:
    return provider(pid).client() is not None


def redirect_uri(pid: str) -> str:
    return f"{get_settings().jarvis_public_url.rstrip('/')}/api/integrations/oauth/{pid}/callback"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# --------------------------------------------------------------------------- flow


async def start(user_id: str, session_id: str, pid: str) -> str:
    p = provider(pid)
    client = p.client()
    if client is None:
        raise ConnectorError(f"{p.name} is not configured on this server (set its OAuth client in the environment)")
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64) if p.pkce else None
    await coordinator.put(
        f"oauth-state:{state}",
        {"user_id": user_id, "session_id": session_id, "provider": pid, "verifier": verifier},
        ttl_s=STATE_TTL_S,
    )
    params = {
        "client_id": client[0],
        "redirect_uri": redirect_uri(pid),
        "response_type": "code",
        "state": state,
        **p.extra_authorize,
    }
    if p.scopes:
        params["scope"] = p.scope_separator.join(p.scopes)
    if verifier:
        params["code_challenge"] = _b64url(hashlib.sha256(verifier.encode()).digest())
        params["code_challenge_method"] = "S256"
    return f"{p.authorize_url}?{urlencode(params)}"


async def _token_request(p: Provider, data: dict[str, str]) -> dict[str, Any]:
    client = p.client()
    if client is None:
        raise ConnectorError(f"{p.name} is not configured on this server")
    cid, secret = client
    headers = {"Accept": "application/json"}
    kwargs: dict[str, Any] = {}
    if p.client_auth == "basic":
        headers["Authorization"] = "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode()
    else:
        data = {**data, "client_id": cid, "client_secret": secret}
    if p.exchange_encoding == "json":
        kwargs["json"] = data
    else:
        kwargs["data"] = data
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as http:
        resp = await http.post(p.exchange_url, headers=headers, **kwargs)
    try:
        body = resp.json()
    except ValueError:
        body = {}
    # Slack reports errors as HTTP 200 with ok=false.
    if resp.status_code >= 400 or body.get("ok") is False or "access_token" not in body:
        reason = body.get("error_description") or body.get("error") or f"HTTP {resp.status_code}"
        raise ConnectorError(f"{p.name} refused the token request: {reason}", resp.status_code)
    return body


def _token_blob(body: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    blob: dict[str, Any] = {
        "access_token": body["access_token"],
        # Some providers omit the refresh token on refresh: keep the old one.
        "refresh_token": body.get("refresh_token") or (previous or {}).get("refresh_token"),
        "token_type": body.get("token_type", "Bearer"),
    }
    if body.get("expires_in"):
        blob["expires_at"] = int(time.time()) + int(body["expires_in"])
    return blob


async def _identify(pid: str, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Account label and non-secret details shown in the UI."""
    token = body["access_token"]
    if pid == "notion":
        return body.get("workspace_name") or "Notion workspace", {"workspace_id": body.get("workspace_id")}
    if pid == "slack":
        team = body.get("team") or {}
        return team.get("name") or "Slack workspace", {
            "team_id": team.get("id"),
            "bot_user_id": body.get("bot_user_id"),
        }
    url = {
        "google": "https://openidconnect.googleapis.com/v1/userinfo",
        "microsoft": "https://graph.microsoft.com/v1.0/me",
    }[pid]
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as http:
        resp = await http.get(url, headers={"Authorization": f"Bearer {token}"})
    if resp.status_code >= 400:
        raise ConnectorError(f"could not read the connected account ({resp.status_code})", resp.status_code)
    me = resp.json()
    label = me.get("email") or me.get("mail") or me.get("userPrincipalName") or "connected account"
    return label, {}


async def complete(pid: str, *, code: str, state: str, user_id: str, session_id: str) -> str:
    entry = await coordinator.take(f"oauth-state:{state}")
    if entry is None:
        raise ConnectorError("this sign-in link expired or was already used; start again", 400)
    if entry.get("user_id") != user_id or entry.get("session_id") != session_id or entry.get("provider") != pid:
        await audit("integration.oauth_state_mismatch", actor=f"user:{user_id}", target=pid, outcome="denied")
        raise ConnectorError("this sign-in was started from a different session", 403)
    p = provider(pid)
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(pid)}
    if entry.get("verifier"):
        data["code_verifier"] = entry["verifier"]
    body = await _token_request(p, data)
    label, details = await _identify(pid, body)
    granted = body.get("scope")
    scopes = granted.replace(",", " ").split() if isinstance(granted, str) and granted else list(p.scopes)
    async with db_session() as db:
        for row in await _active_rows(db, user_id, pid):
            row.revoked_at = datetime.now(UTC)
            row.encrypted_token = None
        db.add(
            Integration(
                user_id=user_id,
                provider=pid,
                account_label=label[:200],
                scopes=scopes,
                encrypted_token=encrypt_secret(json.dumps(_token_blob(body))),
                config=details,
                status="connected",
                last_checked_at=datetime.now(UTC),
            )
        )
        await audit("integration.connected", actor=f"user:{user_id}", target=pid, details={"account": label}, db=db)
        await db.commit()
    return label


async def _active_rows(db: Any, user_id: str, pid: str) -> list[Integration]:
    rows = await db.execute(
        select(Integration).where(
            Integration.user_id == user_id, Integration.provider == pid, Integration.revoked_at.is_(None)
        )
    )
    return list(rows.scalars().all())


async def connection(user_id: str, pid: str) -> Integration | None:
    async with db_session() as db:
        rows = await _active_rows(db, user_id, pid)
    return rows[0] if rows else None


async def connected_providers(user_id: str) -> set[str]:
    async with db_session() as db:
        rows = await db.execute(
            select(Integration.provider).where(
                Integration.user_id == user_id,
                Integration.revoked_at.is_(None),
                Integration.status == "connected",
            )
        )
        return set(rows.scalars().all())


async def access_token(user_id: str, pid: str) -> str:
    row = await connection(user_id, pid)
    if row is None or row.encrypted_token is None:
        raise ConnectorError(f"{provider(pid).name} is not connected")
    if row.status != "connected":
        raise ConnectorError(f"{provider(pid).name} needs to be reconnected: {row.last_error or 'authorization lost'}")
    blob = json.loads(decrypt_secret(row.encrypted_token))
    if not _expired(blob):
        return str(blob["access_token"])
    async with coordinator.lock(f"oauth-refresh:{user_id}:{pid}", lease_s=30):
        # Another request (or process) may have refreshed while we waited.
        row = await connection(user_id, pid)
        if row is None or row.encrypted_token is None:
            raise ConnectorError(f"{provider(pid).name} is not connected")
        blob = json.loads(decrypt_secret(row.encrypted_token))
        if not _expired(blob):
            return str(blob["access_token"])
        if not blob.get("refresh_token"):
            await _mark_error(row.id, "the access token expired and no refresh token was issued")
            raise ConnectorError(f"{provider(pid).name} authorization expired; reconnect it")
        try:
            body = await _token_request(
                provider(pid), {"grant_type": "refresh_token", "refresh_token": blob["refresh_token"]}
            )
        except ConnectorError as exc:
            if exc.status is not None and 400 <= exc.status < 500:
                await _mark_error(row.id, str(exc))
            raise
        new_blob = _token_blob(body, blob)
        async with db_session() as db:
            fresh = await db.get(Integration, row.id)
            if fresh is not None:
                fresh.encrypted_token = encrypt_secret(json.dumps(new_blob))
                fresh.last_checked_at = datetime.now(UTC)
                await db.commit()
        return str(new_blob["access_token"])


def _expired(blob: dict[str, Any]) -> bool:
    exp = blob.get("expires_at")
    return isinstance(exp, int) and exp - 60 <= time.time()


async def _mark_error(integration_id: str, message: str) -> None:
    async with db_session() as db:
        row = await db.get(Integration, integration_id)
        if row is not None:
            row.status = "error"
            row.last_error = message[:500]
            await db.commit()


async def disconnect(user_id: str, pid: str) -> int:
    p = provider(pid)
    async with db_session() as db:
        rows = await _active_rows(db, user_id, pid)
        for row in rows:
            if p.revoke_url and row.encrypted_token is not None:
                await _revoke_remote(p, json.loads(decrypt_secret(row.encrypted_token)))
            row.revoked_at = datetime.now(UTC)
            row.encrypted_token = None  # destroy the credential, keep the audit trail
        await audit("integration.revoked", actor=f"user:{user_id}", target=pid, db=db)
        await db.commit()
    return len(rows)


async def _revoke_remote(p: Provider, blob: dict[str, Any]) -> None:
    """Best effort: also invalidate the grant at the provider."""
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            if p.id == "slack":
                await http.post(p.revoke_url or "", headers={"Authorization": f"Bearer {blob['access_token']}"})
            else:
                token = blob.get("refresh_token") or blob["access_token"]
                await http.post(p.revoke_url or "", data={"token": token})
    except httpx.HTTPError as exc:
        log.warning("remote token revocation failed", provider=p.id, error=str(exc))


# --------------------------------------------------------------------------- API helper


async def api_request(
    user_id: str,
    pid: str,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    headers: dict[str, str] | None = None,
) -> Any:
    token = await access_token(user_id, pid)
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as http:
        resp = await http.request(
            method,
            url,
            params=params,
            json=json_body,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json", **(headers or {})},
        )
    name = provider(pid).name
    if resp.status_code == 401:
        raise ConnectorError(f"{name} rejected the stored authorization; reconnect it", 401)
    if resp.status_code == 403:
        raise ConnectorError(f"{name} denied access (missing permission or scope)", 403)
    if resp.status_code == 404:
        raise ConnectorError(f"{name}: not found (or no access)", 404)
    if resp.status_code == 429:
        raise ConnectorError(f"{name} rate limit reached; try again later", 429)
    if resp.status_code >= 400:
        detail = resp.text[:300]
        raise ConnectorError(f"{name} error {resp.status_code}: {detail}", resp.status_code)
    if not resp.content:
        return {}
    body = resp.json()
    if pid == "slack" and isinstance(body, dict) and body.get("ok") is False:
        raise ConnectorError(f"Slack: {body.get('error', 'request failed')}", 400)
    return body
