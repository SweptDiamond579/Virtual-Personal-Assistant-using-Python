"""Calendars: ICS feeds plus an aggregate view over every connected calendar.

ICS feed URLs are often secret (Google's "secret address", Outlook's published
calendar link), so they are stored encrypted like tokens and fetched through
the SSRF guard (public hosts only, IP pinning, size cap). Recurring events are
expanded with `recurring-ical-events`.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import recurring_ical_events
from icalendar import Calendar
from sqlalchemy import select

from jarvis.db.models import Integration
from jarvis.db.session import db_session
from jarvis.integrations.connectors import services
from jarvis.integrations.connectors.oauth import ConnectorError, connected_providers
from jarvis.security.audit import audit
from jarvis.security.crypto import decrypt_secret, encrypt_secret
from jarvis.security.ssrf import UnsafeURLError, safe_fetch

MAX_FEEDS = 10
MAX_ICS_BYTES = 5_000_000


def _when(value: Any) -> tuple[str, bool]:
    if isinstance(value, datetime):
        if value.tzinfo is None:  # floating time: interpret as UTC rather than guess a zone
            value = value.replace(tzinfo=UTC)
        return value.isoformat(), False
    if isinstance(value, date):
        return value.isoformat(), True
    return str(value), False


def parse_ics(data: bytes, start: datetime, end: datetime, *, source: str) -> list[dict[str, Any]]:
    try:
        cal = Calendar.from_ical(data)
    except ValueError as exc:
        raise ConnectorError(f"not a valid iCalendar feed: {exc}") from exc
    events = []
    for ev in recurring_ical_events.of(cal).between(start, end):
        dtstart = ev.get("DTSTART")
        dtend = ev.get("DTEND")
        if dtstart is None:
            continue
        s, all_day = _when(dtstart.dt)
        e, _ = _when(dtend.dt) if dtend is not None else (None, False)
        events.append(
            {
                "id": str(ev.get("UID", "")),
                "title": str(ev.get("SUMMARY", "(no title)")),
                "start": s,
                "end": e,
                "all_day": all_day,
                "location": str(ev["LOCATION"]) if ev.get("LOCATION") else None,
                "url": str(ev["URL"]) if ev.get("URL") else None,
                "source": source,
            }
        )
    return events


async def _fetch_feed(url: str) -> bytes:
    try:
        res = await safe_fetch(url, max_bytes=MAX_ICS_BYTES, timeout=20)
    except UnsafeURLError as exc:
        raise ConnectorError(f"blocked: {exc}") from exc
    except Exception as exc:
        raise ConnectorError(f"could not fetch the feed: {type(exc).__name__}") from exc
    if res.status >= 400:
        raise ConnectorError(f"the feed returned HTTP {res.status}")
    if res.truncated:
        raise ConnectorError("the feed is larger than 5 MB")
    return res.content


def _normalise_feed_url(url: str) -> str:
    url = url.strip()
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://") :]
    if not url.startswith(("https://", "http://")):
        raise ConnectorError("feed URL must start with https://, http:// or webcal://")
    return url


async def add_feed(user_id: str, label: str, url: str) -> dict[str, Any]:
    url = _normalise_feed_url(url)
    feeds = await list_feeds(user_id)
    if len(feeds) >= MAX_FEEDS:
        raise ConnectorError(f"at most {MAX_FEEDS} calendar feeds")
    data = await _fetch_feed(url)
    now = datetime.now(UTC)
    upcoming = parse_ics(data, now, now.replace(year=now.year + 1), source=f"ics:{label}")  # validates the feed
    async with db_session() as db:
        row = Integration(
            user_id=user_id,
            provider="ics",
            account_label=label[:200],
            encrypted_token=encrypt_secret(url),
            config={"host": url.split("/")[2]},
            last_checked_at=now,
        )
        db.add(row)
        await audit("integration.connected", actor=f"user:{user_id}", target="ics", details={"label": label}, db=db)
        await db.commit()
        await db.refresh(row)
    return {"id": row.id, "label": label, "upcoming_events": len(upcoming)}


async def list_feeds(user_id: str) -> list[dict[str, Any]]:
    async with db_session() as db:
        rows = (
            (
                await db.execute(
                    select(Integration).where(
                        Integration.user_id == user_id, Integration.provider == "ics", Integration.revoked_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
    # The URL itself is a secret: only the host is ever shown.
    return [
        {
            "id": r.id,
            "label": r.account_label,
            "host": (r.config or {}).get("host"),
            "status": r.status,
            "last_error": r.last_error,
            "added_at": r.created_at,
        }
        for r in rows
    ]


async def remove_feed(user_id: str, feed_id: str) -> bool:
    async with db_session() as db:
        row = await db.get(Integration, feed_id)
        if row is None or row.user_id != user_id or row.provider != "ics" or row.revoked_at is not None:
            return False
        row.revoked_at = datetime.now(UTC)
        row.encrypted_token = None
        await audit("integration.revoked", actor=f"user:{user_id}", target="ics", details={"label": row.account_label},
                    db=db)  # fmt: skip
        await db.commit()
    return True


async def _ics_upcoming(user_id: str, start: datetime, end: datetime) -> tuple[list[dict[str, Any]], list[str]]:
    events: list[dict[str, Any]] = []
    errors: list[str] = []
    async with db_session() as db:
        rows = (
            (
                await db.execute(
                    select(Integration).where(
                        Integration.user_id == user_id, Integration.provider == "ics", Integration.revoked_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            if row.encrypted_token is None:
                continue
            try:
                data = await _fetch_feed(decrypt_secret(row.encrypted_token))
                events += parse_ics(data, start, end, source=f"ics:{row.account_label}")
                row.status, row.last_error = "connected", None
            except ConnectorError as exc:
                errors.append(f"{row.account_label}: {exc}")
                row.status, row.last_error = "error", str(exc)[:500]
            row.last_checked_at = datetime.now(UTC)
        await db.commit()
    return events, errors


async def calendar_sources(user_id: str) -> set[str]:
    sources = {p for p in await connected_providers(user_id) if p in ("google", "microsoft")}
    if await list_feeds(user_id):
        sources.add("ics")
    return sources


def _sort_key(e: dict[str, Any]) -> str:
    start = e.get("start") or ""
    # All-day dates sort at the start of their day; timed events by their UTC instant.
    try:
        return datetime.fromisoformat(start).astimezone(UTC).isoformat() if "T" in start else start + "T00:00:00+00:00"
    except ValueError:
        return start


async def upcoming(user_id: str, start: datetime, end: datetime, limit: int) -> dict[str, Any]:
    """Events from every connected calendar. Failures are reported per source, never hidden."""
    providers = await connected_providers(user_id)
    events: list[dict[str, Any]] = []
    errors: list[str] = []
    sources: list[str] = []
    for pid, fn in (("google", services.google_upcoming), ("microsoft", services.microsoft_upcoming)):
        if pid in providers:
            sources.append(pid)
            try:
                events += await fn(user_id, start, end, limit)
            except ConnectorError as exc:
                errors.append(f"{pid}: {exc}")
    ics_events, ics_errors = await _ics_upcoming(user_id, start, end)
    if ics_events or ics_errors or await list_feeds(user_id):
        sources.append("ics")
    events += ics_events
    errors += ics_errors
    events.sort(key=_sort_key)
    return {"events": events[:limit], "sources": sources, "errors": errors, "truncated": len(events) > limit}
