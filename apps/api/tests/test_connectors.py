"""OAuth connectors (Google, Microsoft, Notion, Slack) and ICS feeds, against mocked provider APIs.

No live provider credentials exist in CI: these tests pin the exact HTTP
contract (URLs, parameters, bodies) and every security property of the flow.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from pydantic import SecretStr
from sqlalchemy import select

from jarvis.config import get_settings
from jarvis.db.models import Integration, Run
from jarvis.db.session import db_session
from jarvis.integrations.connectors import calendar, services
from jarvis.integrations.connectors.oauth import ConnectorError, access_token
from jarvis.orchestrator.executor import execute_tool_call
from jarvis.security.crypto import decrypt_secret, encrypt_secret
from tests.conftest import PASSWORD, AuthedClient, _client
from tests.test_orchestrator import pending_approval


@pytest.fixture
def oauth_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    s = get_settings()
    for pid in ("google", "microsoft", "notion", "slack"):
        monkeypatch.setattr(s, f"{pid}_oauth_client_id", f"{pid}-client-id")
        monkeypatch.setattr(s, f"{pid}_oauth_client_secret", SecretStr(f"{pid}-client-secret"))


async def connect(user_id: str, pid: str, *, expires_in: int = 3600, refresh: str | None = "refresh-1") -> None:
    blob = {"access_token": f"{pid}-access", "refresh_token": refresh, "expires_at": int(time.time()) + expires_in}
    async with db_session() as db:
        db.add(Integration(user_id=user_id, provider=pid, account_label=f"me@{pid}",
                           encrypted_token=encrypt_secret(json.dumps(blob))))  # fmt: skip
        await db.commit()


async def run_tool(user_id: str, tool: str, args: dict) -> object:
    async with db_session() as db:
        run = Run(user_id=user_id, kind="command", status="running", title="t")
        db.add(run)
        await db.commit()
    return await execute_tool_call(
        user_id=user_id,
        run_id=run.id,
        conversation_id=None,
        tool_name=tool,
        raw_args=args,
        origin="user",
        client_kind="web",
        tainted=False,
    )


# --------------------------------------------------------------------------- catalogue


async def test_catalogue_reports_configuration_honestly(owner: AuthedClient, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    items = {i["id"]: i for i in (await owner.get("/api/integrations")).json()}
    for pid in ("google", "microsoft", "notion", "slack"):
        assert items[pid]["implemented"] is True
        assert items[pid]["status"] == "not_configured"
        assert items[pid]["redirect_uri"].endswith(f"/api/integrations/oauth/{pid}/callback")
    assert items["ics"]["status"] == "not_connected"
    s = get_settings()
    monkeypatch.setattr(s, "slack_oauth_client_id", "x")
    monkeypatch.setattr(s, "slack_oauth_client_secret", SecretStr("y"))
    items = {i["id"]: i for i in (await owner.get("/api/integrations")).json()}
    assert items["slack"]["status"] == "not_connected"
    r = await owner.post("/api/integrations/oauth/google/start")
    assert r.status_code == 400 and "not configured" in r.json()["detail"]


# --------------------------------------------------------------------------- OAuth flow


@respx.mock
async def test_google_oauth_flow_with_pkce_and_encrypted_tokens(owner: AuthedClient, oauth_clients: None) -> None:
    url = (await owner.post("/api/integrations/oauth/google/start")).json()["url"]
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert q["client_id"] == "google-client-id" and q["code_challenge_method"] == "S256"
    assert q["access_type"] == "offline" and "gmail.compose" in q["scope"] and "gmail.send" not in q["scope"]
    assert q["redirect_uri"] == "http://localhost:8000/api/integrations/oauth/google/callback"

    token_route = respx.post("https://oauth2.googleapis.com/token").mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "ya29.secret",
                "refresh_token": "1//refresh",
                "expires_in": 3600,
                "scope": "openid email https://www.googleapis.com/auth/calendar.events",
            },  # fmt: skip
        )
    )
    respx.get("https://openidconnect.googleapis.com/v1/userinfo").mock(
        return_value=httpx.Response(200, json={"email": "tony@example.com"})
    )
    r = await owner.c.get(f"/api/integrations/oauth/google/callback?code=auth-code&state={q['state']}")
    assert r.status_code == 303 and r.headers["location"] == "/integrations/?connected=google"

    sent = parse_qs(token_route.calls.last.request.content.decode())
    verifier = sent["code_verifier"][0]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == q["code_challenge"]  # PKCE binds the code to this flow
    assert sent["client_secret"] == ["google-client-secret"] and sent["code"] == ["auth-code"]

    async with db_session() as db:
        row = (await db.execute(select(Integration).where(Integration.provider == "google"))).scalar_one()
    assert row.account_label == "tony@example.com"
    assert b"ya29.secret" not in row.encrypted_token  # encrypted at rest
    assert json.loads(decrypt_secret(row.encrypted_token))["refresh_token"] == "1//refresh"
    items = {i["id"]: i for i in (await owner.get("/api/integrations")).json()}
    assert items["google"]["status"] == "connected" and "ya29" not in json.dumps(items)

    # The state is single-use.
    r = await owner.c.get(f"/api/integrations/oauth/google/callback?code=again&state={q['state']}")
    assert "error=" in r.headers["location"] and token_route.call_count == 1


async def test_oauth_state_is_bound_to_the_starting_session(owner: AuthedClient, oauth_clients: None) -> None:
    url = (await owner.post("/api/integrations/oauth/slack/start")).json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    # Another session of the same user (e.g. a link opened elsewhere) cannot complete it.
    async with _client() as other:
        await other.post("/api/auth/login", json={"username": "tony", "password": PASSWORD})
        r = await other.get(f"/api/integrations/oauth/slack/callback?code=c&state={state}")
    assert "different%20session" in r.headers["location"] or "different+session" in r.headers["location"]
    # Unauthenticated callbacks go to the login page.
    async with _client() as anon:
        r = await anon.get(f"/api/integrations/oauth/slack/callback?code=c&state={state}")
    assert r.headers["location"] == "/login/"


async def test_denied_consent_burns_the_state(owner: AuthedClient, oauth_clients: None) -> None:
    url = (await owner.post("/api/integrations/oauth/notion/start")).json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    r = await owner.c.get(f"/api/integrations/oauth/notion/callback?error=access_denied&state={state}")
    assert "access_denied" in r.headers["location"]
    r = await owner.c.get(f"/api/integrations/oauth/notion/callback?code=c&state={state}")
    assert "expired" in r.headers["location"]


@respx.mock
async def test_notion_uses_basic_auth_json_and_slack_comma_scopes(owner: AuthedClient, oauth_clients: None) -> None:
    url = (await owner.post("/api/integrations/oauth/slack/start")).json()["url"]
    q = parse_qs(urlparse(url).query)
    assert q["scope"] == ["channels:read,chat:write"] and "code_challenge" not in q
    url = (await owner.post("/api/integrations/oauth/notion/start")).json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    route = respx.post("https://api.notion.com/v1/oauth/token").mock(
        return_value=httpx.Response(200, json={"access_token": "secret_n", "workspace_name": "Stark Labs"})
    )
    r = await owner.c.get(f"/api/integrations/oauth/notion/callback?code=c1&state={state}")
    assert r.headers["location"] == "/integrations/?connected=notion"
    req = route.calls.last.request
    assert (
        req.headers["authorization"] == "Basic " + base64.b64encode(b"notion-client-id:notion-client-secret").decode()
    )
    assert json.loads(req.content)["code"] == "c1"


@respx.mock
async def test_refresh_once_under_lock_and_mark_error_on_invalid_grant(
    owner: AuthedClient, oauth_clients: None
) -> None:
    await connect(owner.user_id, "microsoft", expires_in=-10)
    route = respx.post("https://login.microsoftonline.com/common/oauth2/v2.0/token").mock(
        return_value=httpx.Response(200, json={"access_token": "fresh", "expires_in": 3600})
    )
    tokens = await asyncio.gather(*[access_token(owner.user_id, "microsoft") for _ in range(5)])
    assert tokens == ["fresh"] * 5 and route.call_count == 1  # concurrent callers share one refresh
    async with db_session() as db:
        row = (await db.execute(select(Integration).where(Integration.provider == "microsoft"))).scalar_one()
    assert json.loads(decrypt_secret(row.encrypted_token))["refresh_token"] == "refresh-1"  # kept

    await connect(owner.user_id, "google", expires_in=-10)
    respx.post("https://oauth2.googleapis.com/token").mock(
        return_value=httpx.Response(400, json={"error": "invalid_grant"})
    )
    with pytest.raises(ConnectorError, match="invalid_grant"):
        await access_token(owner.user_id, "google")
    with pytest.raises(ConnectorError, match="reconnected"):
        await access_token(owner.user_id, "google")  # no retry loop: marked as needing reconnection
    items = {i["id"]: i for i in (await owner.get("/api/integrations")).json()}
    assert items["google"]["status"] == "error"


@respx.mock
async def test_disconnect_destroys_token_and_revokes_remotely(owner: AuthedClient, oauth_clients: None) -> None:
    await connect(owner.user_id, "google")
    revoke = respx.post("https://oauth2.googleapis.com/revoke").mock(return_value=httpx.Response(200))
    assert (await owner.delete("/api/integrations/oauth/google")).json() == {"revoked": 1}
    assert revoke.called
    async with db_session() as db:
        row = (await db.execute(select(Integration).where(Integration.provider == "google"))).scalar_one()
    assert row.encrypted_token is None and row.revoked_at is not None


# --------------------------------------------------------------------------- tools


async def test_tools_are_denied_until_connected(owner: AuthedClient) -> None:
    for tool, args in [
        ("calendar_upcoming", {}),
        ("mailbox_search", {"query": "x"}),
        ("notion_search", {}),
        ("slack_list_channels", {}),
    ]:
        out = await run_tool(owner.user_id, tool, args)
        assert out.decision == "deny", tool  # type: ignore[attr-defined]
        assert "connected" in out.result.summary  # type: ignore[attr-defined]


@respx.mock
async def test_calendar_upcoming_merges_google_and_ics(owner: AuthedClient, oauth_clients: None, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    await connect(owner.user_id, "google")
    soon = datetime.now(UTC) + timedelta(hours=3)
    g = respx.get("https://www.googleapis.com/calendar/v3/calendars/primary/events").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "g1",
                        "summary": "Board meeting",
                        "start": {"dateTime": soon.isoformat()},
                        "end": {"dateTime": (soon + timedelta(hours=1)).isoformat()},
                        "htmlLink": "https://cal/g1",
                    },
                    {"id": "g2", "status": "cancelled", "summary": "gone", "start": {"date": "2026-01-01"}, "end": {}},
                ]
            },
        )  # fmt: skip
    )
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y%m%dT090000Z")
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//t//EN\r\nBEGIN:VEVENT\r\nUID:standup\r\n"
        f"DTSTART:{tomorrow}\r\nDURATION:PT15M\r\nRRULE:FREQ=DAILY;COUNT=5\r\nSUMMARY:Standup\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()

    async def fake_fetch(url: str) -> bytes:
        assert url == "https://calendar.example.com/secret.ics"
        return ics

    monkeypatch.setattr(calendar, "_fetch_feed", fake_fetch)
    r = await owner.post(
        "/api/integrations/ics", json={"label": "Team", "url": "webcal://calendar.example.com/secret.ics"}
    )
    assert r.status_code == 200 and r.json()["upcoming_events"] == 5
    feeds = (await owner.get("/api/integrations/ics")).json()
    assert feeds[0]["host"] == "calendar.example.com" and "secret" not in json.dumps(feeds)  # URL never shown

    out = await run_tool(owner.user_id, "calendar_upcoming", {"days": 7})
    res = out.result  # type: ignore[attr-defined]
    assert res.ok and res.untrusted
    titles = [e["title"] for e in res.data["events"]]
    assert titles[0] == "Board meeting" and titles.count("Standup") == 5 and "gone" not in titles
    assert res.data["sources"] == ["google", "ics"]
    assert g.calls.last.request.url.params["singleEvents"] == "true"


@respx.mock
async def test_calendar_failures_are_reported_not_hidden(owner: AuthedClient, oauth_clients: None) -> None:
    await connect(owner.user_id, "google")
    respx.get("https://www.googleapis.com/calendar/v3/calendars/primary/events").mock(return_value=httpx.Response(503))
    out = await run_tool(owner.user_id, "calendar_upcoming", {})
    res = out.result  # type: ignore[attr-defined]
    assert res.ok is False and "google" in res.summary and "503" in res.summary


async def test_side_effect_connector_tools_require_approval(owner: AuthedClient, oauth_clients: None) -> None:
    await connect(owner.user_id, "slack")
    async with db_session() as db:
        run = Run(user_id=owner.user_id, kind="command", status="running", title="t")
        db.add(run)
        await db.commit()
    task = asyncio.create_task(
        execute_tool_call(
            user_id=owner.user_id,
            run_id=run.id,
            conversation_id=None,
            tool_name="slack_post_message",
            raw_args={"channel_id": "C0123456", "text": "Deploy finished"},
            origin="user",
            client_kind="web",
            tainted=False,
        )
    )
    approval = await pending_approval(run.id)
    assert approval.tool == "slack_post_message" and approval.risk == "high"
    await owner.post(f"/api/approvals/{approval.id}/decision", json={"approve": False})
    assert (await task).result.ok is False


def test_high_risk_connector_tools_cannot_default_to_auto() -> None:
    from jarvis.tools.base import registry

    for name in ("calendar_create_event", "slack_post_message", "mailbox_create_draft", "notion_create_page"):
        spec = registry.get(name)
        assert spec is not None and spec.side_effects and spec.default_policy == "ask"
    for name in ("calendar_upcoming", "mailbox_search", "notion_search", "slack_list_channels"):
        assert registry.get(name).untrusted_output  # type: ignore[union-attr]


@respx.mock
async def test_gmail_draft_never_sends(owner: AuthedClient, oauth_clients: None) -> None:
    await connect(owner.user_id, "google")
    create = respx.post("https://gmail.googleapis.com/gmail/v1/users/me/drafts").mock(
        return_value=httpx.Response(200, json={"id": "d1"})
    )
    respx.get("https://gmail.googleapis.com/gmail/v1/users/me/drafts/d1").mock(
        return_value=httpx.Response(
            200, json={"message": {"payload": {"headers": [{"name": "Subject", "value": "Q4"}]}}}
        )
    )
    send = respx.post(url__regex=r".*/send$").mock(return_value=httpx.Response(500))
    out = await services.gmail_create_draft(
        owner.user_id, {"to": ["pepper@example.com"], "cc": [], "subject": "Q4", "body": "Numbers attached."}
    )
    assert out["verified"] is True and not send.called
    raw = json.loads(create.calls.last.request.content)["message"]["raw"]
    msg = message_from_bytes(base64.urlsafe_b64decode(raw))
    assert msg["To"] == "pepper@example.com" and msg["Subject"] == "Q4"


@respx.mock
async def test_outlook_search_and_draft(owner: AuthedClient, oauth_clients: None) -> None:
    await connect(owner.user_id, "microsoft")
    search = respx.get("https://graph.microsoft.com/v1.0/me/messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": "m1",
                        "subject": "Invoice",
                        "from": {"emailAddress": {"address": "a@x.com"}},
                        "toRecipients": [{"emailAddress": {"address": "me@x.com"}}],
                        "bodyPreview": "Please pay",
                    }
                ]
            },
        )  # fmt: skip
    )
    msgs = await services.outlook_search(owner.user_id, 'invoice "q4"', 5)
    assert msgs[0]["from"] == "a@x.com" and msgs[0]["snippet"] == "Please pay"
    assert search.calls.last.request.url.params["$search"] == '"invoice q4"'  # quotes cannot break out
    respx.post("https://graph.microsoft.com/v1.0/me/messages").mock(return_value=httpx.Response(201, json={"id": "m2"}))
    respx.get("https://graph.microsoft.com/v1.0/me/messages/m2").mock(
        return_value=httpx.Response(200, json={"subject": "Hi", "isDraft": True})
    )
    out = await services.outlook_create_draft(owner.user_id, {"to": ["b@x.com"], "subject": "Hi", "body": "Hello"})
    assert out["verified"] is True


@respx.mock
async def test_create_event_verifies_and_invites_explicitly(owner: AuthedClient, oauth_clients: None) -> None:
    await connect(owner.user_id, "google")
    create = respx.post("https://www.googleapis.com/calendar/v3/calendars/primary/events").mock(
        return_value=httpx.Response(200, json={"id": "e1"})
    )
    respx.get("https://www.googleapis.com/calendar/v3/calendars/primary/events/e1").mock(
        return_value=httpx.Response(200, json={"id": "e1", "summary": "Lunch", "start": {"dateTime": "x"}, "end": {}})
    )
    start = datetime(2026, 12, 21, 12, tzinfo=UTC)
    ev = await services.google_create_event(
        owner.user_id, {"title": "Lunch", "start": start, "end": start + timedelta(hours=1), "attendees": []}
    )
    assert ev["verified"] and create.calls.last.request.url.params["sendUpdates"] == "none"


async def test_create_event_input_validation(owner: AuthedClient, oauth_clients: None) -> None:
    await connect(owner.user_id, "google")
    for args in (
        {"title": "x", "start": "2026-12-21T10:00:00", "end": "2026-12-21T11:00:00"},  # no time zone
        {"title": "x", "start": "2026-12-21T11:00:00Z", "end": "2026-12-21T10:00:00Z"},  # end before start
    ):
        out = await run_tool(owner.user_id, "calendar_create_event", args)
        res = out.result  # type: ignore[attr-defined]
        assert res.ok is False and res.summary.startswith("Invalid arguments")


@respx.mock
async def test_notion_and_slack_services(owner: AuthedClient, oauth_clients: None) -> None:
    await connect(owner.user_id, "notion")
    await connect(owner.user_id, "slack")
    page = respx.post("https://api.notion.com/v1/pages").mock(return_value=httpx.Response(200, json={"id": "p1"}))
    respx.get("https://api.notion.com/v1/pages/p1").mock(
        return_value=httpx.Response(
            200,
            json={
                "url": "https://notion.so/p1",
                "properties": {"title": {"type": "title", "title": [{"plain_text": "Plan"}]}},
            },
        )  # fmt: skip
    )
    out = await services.notion_create_page(owner.user_id, "a" * 32, "Plan", "one\n\n" + "x" * 4500)
    body = json.loads(page.calls.last.request.content)
    assert out["verified"] and len(body["children"]) == 4  # 1 + ceil(4500 / 2000)
    assert page.calls.last.request.headers["notion-version"] == "2022-06-28"

    respx.post("https://slack.com/api/chat.postMessage").mock(
        return_value=httpx.Response(200, json={"ok": False, "error": "not_in_channel"})
    )
    with pytest.raises(ConnectorError, match="invite it"):
        await services.slack_post(owner.user_id, "C0123456", "hi")


def test_ics_parsing_handles_all_day_and_floating_times() -> None:
    data = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//t//EN\r\n"
        b"BEGIN:VEVENT\r\nUID:a\r\nDTSTART;VALUE=DATE:20261224\r\nDTEND;VALUE=DATE:20261225\r\nSUMMARY:Holiday\r\nEND:VEVENT\r\n"
        b"BEGIN:VEVENT\r\nUID:b\r\nDTSTART:20261222T100000\r\nDTEND:20261222T110000\r\nSUMMARY:Floating\r\n"
        b"LOCATION:Lab\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    events = calendar.parse_ics(
        data, datetime(2026, 12, 20, tzinfo=UTC), datetime(2026, 12, 31, tzinfo=UTC), source="t"
    )
    by = {e["title"]: e for e in events}
    assert by["Holiday"]["all_day"] is True and by["Holiday"]["start"] == "2026-12-24"
    assert by["Floating"]["start"].endswith("+00:00") and by["Floating"]["location"] == "Lab"
    with pytest.raises(ConnectorError):
        calendar.parse_ics(
            b"not a calendar", datetime(2026, 1, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC), source="t"
        )


async def test_ics_feed_urls_go_through_the_ssrf_guard(owner: AuthedClient) -> None:
    r = await owner.post("/api/integrations/ics", json={"label": "x", "url": "http://169.254.169.254/latest.ics"})
    assert r.status_code == 400 and "blocked" in r.json()["detail"].lower()
    r = await owner.post("/api/integrations/ics", json={"label": "x", "url": "file:///etc/passwd.ics"})
    assert r.status_code == 400
