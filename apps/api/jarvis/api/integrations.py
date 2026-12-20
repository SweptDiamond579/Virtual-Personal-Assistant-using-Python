"""Integrations: catalogue, GitHub connection and development data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jarvis.config import get_settings
from jarvis.db.models import (
    Integration,
)
from jarvis.db.session import get_db
from jarvis.integrations import github
from jarvis.integrations.connectors import calendar, oauth
from jarvis.realtime.coordination import coordinator
from jarvis.security.audit import audit
from jarvis.security.auth import SESSION_COOKIE, SessionContext, current_session, load_session
from jarvis.security.crypto import encrypt_secret
from jarvis.security.ratelimit import limiter
from jarvis.services import devices as device_service

router = APIRouter(prefix="/api", tags=["integrations"])

# --------------------------------------------------------------------------- integrations


@router.get("/integrations")
async def integrations(ctx: SessionContext = Depends(current_session), db: AsyncSession = Depends(get_db)) -> list:
    from jarvis.integrations.smtp import smtp_configured

    gh = (
        (
            await db.execute(
                select(Integration).where(
                    Integration.user_id == ctx.user.id,
                    Integration.provider == "github",
                    Integration.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .first()
    )
    s = get_settings()
    desktop = await device_service.online_desktop(ctx.user.id)
    return [
        {
            "id": "github",
            "name": "GitHub",
            "implemented": True,
            "status": "connected" if gh else "public_mode",
            "account": gh.account_label if gh else None,
            "scopes": gh.scopes if gh else [],
            "connected_at": gh.created_at if gh else None,
            "auth": "Fine-grained personal access token (stored encrypted)",
            "capabilities": [
                "Repository overview",
                "Pull requests & issues",
                "CI workflow runs",
                "Create issues (approval)",
            ],
        },
        {
            "id": "smtp",
            "name": "Email (SMTP)",
            "implemented": True,
            "status": "connected" if smtp_configured() else "not_configured",
            "account": s.smtp_from if smtp_configured() else None,
            "auth": "Server environment (SMTP_* variables)",
            "capabilities": ["Draft emails", "Send drafts (approval)"],
        },
        {
            "id": "desktop",
            "name": "Desktop companion",
            "implemented": True,
            "status": "connected" if desktop else "not_connected",
            "account": desktop,
            "auth": "Pairing code + local Rust policy",
            "capabilities": ["Launch allow-listed apps", "Files in authorised folders"],
        },
        {
            "id": "anthropic",
            "name": "Anthropic Claude",
            "implemented": True,
            "status": "connected" if s.resolved_provider() == "anthropic" else "not_configured",
            "account": s.anthropic_model if s.resolved_provider() == "anthropic" else None,
            "auth": "ANTHROPIC_API_KEY (server environment)",
            "capabilities": ["Reasoning", "Tool use", "Streaming"],
        },
        *[await _oauth_entry(ctx.user.id, pid) for pid in oauth.OAUTH_PROVIDERS],
        await _ics_entry(ctx.user.id),
    ]


_OAUTH_CAPABILITIES = {
    "google": ["Calendar: upcoming events", "Calendar: create events (approval)", "Gmail: search",
               "Gmail: save drafts (approval, never sends)"],
    "microsoft": ["Outlook calendar: upcoming events", "Create events (approval)", "Outlook mail: search",
                  "Save drafts (approval, never sends)"],
    "notion": ["Search shared pages", "Create pages (approval)"],
    "slack": ["List public channels", "Post messages (approval)"],
}  # fmt: skip


async def _oauth_entry(user_id: str, pid: str) -> dict:
    p = oauth.provider(pid)
    row = await oauth.connection(user_id, pid)
    if not oauth.configured(pid):
        status = "not_configured"
    elif row is None:
        status = "not_connected"
    else:
        status = "connected" if row.status == "connected" else "error"
    return {
        "id": pid,
        "name": {"google": "Google (Calendar, Gmail)"}.get(pid, p.name),
        "implemented": True,
        "oauth": True,
        "configured": oauth.configured(pid),
        "status": status,
        "account": row.account_label if row else None,
        "scopes": row.scopes if row else list(p.scopes),
        "connected_at": row.created_at if row else None,
        "last_error": row.last_error if row else None,
        "redirect_uri": oauth.redirect_uri(pid),
        "env": f"{pid.upper()}_OAUTH_CLIENT_ID / {pid.upper()}_OAUTH_CLIENT_SECRET",
        "auth": "OAuth 2.0 with your own app registration (tokens stored encrypted)",
        "capabilities": _OAUTH_CAPABILITIES[pid],
    }


async def _ics_entry(user_id: str) -> dict:
    feeds = await calendar.list_feeds(user_id)
    return {
        "id": "ics",
        "name": "Calendar feeds (ICS)",
        "implemented": True,
        "status": "connected" if feeds else "not_connected",
        "account": f"{len(feeds)} feed(s)" if feeds else None,
        "feeds": feeds,
        "auth": "Secret iCalendar URL (stored encrypted, fetched through the SSRF guard)",
        "capabilities": ["Upcoming events (read-only, recurring events expanded)"],
    }


@router.post("/integrations/oauth/{pid}/start")
async def oauth_start(pid: str, ctx: SessionContext = Depends(current_session)) -> dict:
    if pid not in oauth.OAUTH_PROVIDERS:
        raise HTTPException(404, "unknown connector")
    if not await limiter.hit(f"oauth-start:{ctx.user.id}", limit=20, window_s=600):
        raise HTTPException(429, "too many attempts")
    try:
        return {"url": await oauth.start(ctx.user.id, ctx.session.id, pid)}
    except oauth.ConnectorError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/integrations/oauth/{pid}/callback", include_in_schema=False)
async def oauth_callback(
    pid: str,
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    def back(**params: str) -> RedirectResponse:
        return RedirectResponse(f"/integrations/?{urlencode(params)}", status_code=303)

    ctx = await load_session(db, request.cookies.get(SESSION_COOKIE))
    if ctx is None:
        return RedirectResponse("/login/", status_code=303)
    if pid not in oauth.OAUTH_PROVIDERS:
        return back(error="unknown connector")
    if error or not code or not state:
        if state:
            await coordinator.take(f"oauth-state:{state}")  # burn it: a denied consent cannot be resumed
        return back(error=f"{pid}: {(error or 'missing authorization code')[:100]}")
    try:
        await oauth.complete(pid, code=code[:2048], state=state[:128], user_id=ctx.user.id, session_id=ctx.session.id)
    except oauth.ConnectorError as exc:
        return back(error=f"{pid}: {str(exc)[:200]}")
    return back(connected=pid)


@router.delete("/integrations/oauth/{pid}")
async def oauth_disconnect(pid: str, ctx: SessionContext = Depends(current_session)) -> dict:
    if pid not in oauth.OAUTH_PROVIDERS:
        raise HTTPException(404, "unknown connector")
    return {"revoked": await oauth.disconnect(ctx.user.id, pid)}


class FeedBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=12, max_length=2000)


@router.get("/integrations/ics")
async def ics_list(ctx: SessionContext = Depends(current_session)) -> list:
    return await calendar.list_feeds(ctx.user.id)


@router.post("/integrations/ics")
async def ics_add(body: FeedBody, ctx: SessionContext = Depends(current_session)) -> dict:
    if not await limiter.hit(f"ics-add:{ctx.user.id}", limit=10, window_s=600):
        raise HTTPException(429, "too many attempts")
    try:
        return await calendar.add_feed(ctx.user.id, body.label.strip(), body.url)
    except oauth.ConnectorError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/integrations/ics/{feed_id}")
async def ics_remove(feed_id: str, ctx: SessionContext = Depends(current_session)) -> dict:
    if not await calendar.remove_feed(ctx.user.id, feed_id):
        raise HTTPException(404, "feed not found")
    return {"ok": True}


@router.get("/calendar/upcoming")
async def calendar_upcoming(days: int = 7, ctx: SessionContext = Depends(current_session)) -> dict:
    now = datetime.now(UTC)
    return await calendar.upcoming(ctx.user.id, now, now + timedelta(days=max(1, min(days, 31))), 100)


class GitHubConnect(BaseModel):
    token: str = Field(min_length=20, max_length=400)


@router.post("/integrations/github")
async def connect_github(
    body: GitHubConnect, ctx: SessionContext = Depends(current_session), db: AsyncSession = Depends(get_db)
) -> dict:
    if not await limiter.hit(f"gh-connect:{ctx.user.id}", limit=10, window_s=300):
        raise HTTPException(429, "too many attempts")
    try:
        info = await github.validate_token(body.token.strip())
    except github.GitHubError as exc:
        raise HTTPException(400, f"GitHub rejected the token: {exc}") from exc
    rows = (
        (
            await db.execute(
                select(Integration).where(
                    Integration.user_id == ctx.user.id,
                    Integration.provider == "github",
                    Integration.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    for r in rows:
        r.revoked_at = datetime.now(UTC)
        r.encrypted_token = None
    db.add(
        Integration(
            user_id=ctx.user.id,
            provider="github",
            account_label=info["login"],
            encrypted_token=encrypt_secret(body.token.strip()),
            config={"name": info.get("name")},
            last_checked_at=datetime.now(UTC),
        )
    )
    await audit("integration.connected", actor=ctx.actor, target="github", details={"login": info["login"]}, db=db)
    await db.commit()
    return {"connected": True, "account": info["login"]}


@router.delete("/integrations/github")
async def disconnect_github(ctx: SessionContext = Depends(current_session), db: AsyncSession = Depends(get_db)) -> dict:
    rows = (
        (
            await db.execute(
                select(Integration).where(
                    Integration.user_id == ctx.user.id,
                    Integration.provider == "github",
                    Integration.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    for r in rows:
        r.revoked_at = datetime.now(UTC)
        r.encrypted_token = None  # destroy the credential, keep the audit trail
    await audit("integration.revoked", actor=ctx.actor, target="github", db=db)
    await db.commit()
    return {"revoked": len(rows)}


@router.get("/dev/repos/{owner}/{name}")
async def repo(owner: str, name: str, ctx: SessionContext = Depends(current_session)) -> dict:
    try:
        return await github.repo_overview(ctx.user.id, f"{owner}/{name}")
    except github.GitHubError as exc:
        raise HTTPException(exc.status or 400, str(exc)) from exc


@router.get("/dev/my-repos")
async def my_repos(ctx: SessionContext = Depends(current_session)) -> list:
    try:
        return await github.my_repos(ctx.user.id)
    except github.GitHubError as exc:
        raise HTTPException(400, str(exc)) from exc
