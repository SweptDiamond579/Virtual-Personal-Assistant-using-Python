"""Provider API calls for the OAuth connectors.

Every function returns plain, normalised dicts. Created resources are fetched
back after creation so tools can report verified outcomes. Nothing here sends
email: mail tools only create drafts (the OAuth scopes requested do not even
allow sending).
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any

from jarvis.integrations.connectors.oauth import ConnectorError, api_request

GOOGLE_CAL = "https://www.googleapis.com/calendar/v3"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
GRAPH = "https://graph.microsoft.com/v1.0"
NOTION = "https://api.notion.com/v1"
NOTION_HEADERS = {"Notion-Version": "2022-06-28"}
SLACK = "https://slack.com/api"


def _iso(dt: datetime) -> str:
    return dt.isoformat()


# --------------------------------------------------------------------------- Google


def _google_event(item: dict[str, Any]) -> dict[str, Any]:
    start, end = item.get("start") or {}, item.get("end") or {}
    return {
        "id": item.get("id"),
        "title": item.get("summary") or "(no title)",
        "start": start.get("dateTime") or start.get("date"),
        "end": end.get("dateTime") or end.get("date"),
        "all_day": "date" in start and "dateTime" not in start,
        "location": item.get("location"),
        "url": item.get("htmlLink"),
        "source": "google",
    }


async def google_upcoming(user_id: str, start: datetime, end: datetime, limit: int) -> list[dict[str, Any]]:
    body = await api_request(
        user_id,
        "google",
        "GET",
        f"{GOOGLE_CAL}/calendars/primary/events",
        params={
            "timeMin": _iso(start),
            "timeMax": _iso(end),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": limit,
        },
    )
    return [_google_event(i) for i in body.get("items", []) if i.get("status") != "cancelled"]


async def google_create_event(user_id: str, event: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "summary": event["title"],
        "start": {"dateTime": _iso(event["start"])},
        "end": {"dateTime": _iso(event["end"])},
    }
    if event.get("description"):
        payload["description"] = event["description"]
    if event.get("location"):
        payload["location"] = event["location"]
    attendees = event.get("attendees") or []
    if attendees:
        payload["attendees"] = [{"email": a} for a in attendees]
    created = await api_request(
        user_id,
        "google",
        "POST",
        f"{GOOGLE_CAL}/calendars/primary/events",
        params={"sendUpdates": "all" if attendees else "none"},
        json_body=payload,
    )
    fetched = await api_request(user_id, "google", "GET", f"{GOOGLE_CAL}/calendars/primary/events/{created['id']}")
    return {**_google_event(fetched), "verified": fetched.get("summary") == event["title"]}


def _header(headers: list[dict[str, str]], name: str) -> str | None:
    return next((h.get("value") for h in headers if h.get("name", "").lower() == name.lower()), None)


async def gmail_search(user_id: str, query: str, limit: int) -> list[dict[str, Any]]:
    listing = await api_request(user_id, "google", "GET", f"{GMAIL}/messages", params={"q": query, "maxResults": limit})
    out: list[dict[str, Any]] = []
    for ref in listing.get("messages", [])[:limit]:
        msg = await api_request(
            user_id,
            "google",
            "GET",
            f"{GMAIL}/messages/{ref['id']}",
            params={"format": "metadata", "metadataHeaders": ["From", "To", "Subject", "Date"]},
        )
        headers = (msg.get("payload") or {}).get("headers", [])
        out.append(
            {
                "id": msg.get("id"),
                "thread_id": msg.get("threadId"),
                "from": _header(headers, "From"),
                "to": _header(headers, "To"),
                "subject": _header(headers, "Subject"),
                "date": _header(headers, "Date"),
                "snippet": msg.get("snippet"),
                "source": "google",
            }
        )
    return out


async def gmail_create_draft(user_id: str, draft: dict[str, Any]) -> dict[str, Any]:
    msg = EmailMessage()
    msg["To"] = ", ".join(draft["to"])
    if draft.get("cc"):
        msg["Cc"] = ", ".join(draft["cc"])
    msg["Subject"] = draft["subject"]
    msg.set_content(draft["body"])
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    created = await api_request(user_id, "google", "POST", f"{GMAIL}/drafts", json_body={"message": {"raw": raw}})
    fetched = await api_request(
        user_id, "google", "GET", f"{GMAIL}/drafts/{created['id']}", params={"format": "metadata"}
    )
    headers = ((fetched.get("message") or {}).get("payload") or {}).get("headers", [])
    return {
        "id": created["id"],
        "subject": _header(headers, "Subject"),
        "source": "google",
        "verified": _header(headers, "Subject") == draft["subject"],
    }


# --------------------------------------------------------------------------- Microsoft Graph


def _graph_event(item: dict[str, Any]) -> dict[str, Any]:
    start, end = item.get("start") or {}, item.get("end") or {}
    return {
        "id": item.get("id"),
        "title": item.get("subject") or "(no title)",
        "start": start.get("dateTime"),
        "end": end.get("dateTime"),
        "timezone": start.get("timeZone"),
        "all_day": bool(item.get("isAllDay")),
        "location": (item.get("location") or {}).get("displayName") or None,
        "url": item.get("webLink"),
        "source": "microsoft",
    }


async def microsoft_upcoming(user_id: str, start: datetime, end: datetime, limit: int) -> list[dict[str, Any]]:
    body = await api_request(
        user_id,
        "microsoft",
        "GET",
        f"{GRAPH}/me/calendarView",
        params={
            "startDateTime": _iso(start),
            "endDateTime": _iso(end),
            "$top": limit,
            "$orderby": "start/dateTime",
            "$select": "id,subject,start,end,isAllDay,location,webLink,isCancelled",
        },
        headers={"Prefer": 'outlook.timezone="UTC"'},
    )
    return [_graph_event(i) for i in body.get("value", []) if not i.get("isCancelled")]


async def microsoft_create_event(user_id: str, event: dict[str, Any]) -> dict[str, Any]:
    def when(dt: datetime) -> dict[str, str]:
        return {"dateTime": dt.astimezone(UTC).replace(tzinfo=None).isoformat(), "timeZone": "UTC"}

    payload: dict[str, Any] = {"subject": event["title"], "start": when(event["start"]), "end": when(event["end"])}
    if event.get("description"):
        payload["body"] = {"contentType": "text", "content": event["description"]}
    if event.get("location"):
        payload["location"] = {"displayName": event["location"]}
    if event.get("attendees"):
        payload["attendees"] = [{"emailAddress": {"address": a}, "type": "required"} for a in event["attendees"]]
    created = await api_request(user_id, "microsoft", "POST", f"{GRAPH}/me/events", json_body=payload)
    fetched = await api_request(user_id, "microsoft", "GET", f"{GRAPH}/me/events/{created['id']}")
    return {**_graph_event(fetched), "verified": fetched.get("subject") == event["title"]}


async def outlook_search(user_id: str, query: str, limit: int) -> list[dict[str, Any]]:
    body = await api_request(
        user_id,
        "microsoft",
        "GET",
        f"{GRAPH}/me/messages",
        params={
            "$search": f'"{query.replace(chr(34), "")}"',
            "$top": limit,
            "$select": "id,subject,from,toRecipients,receivedDateTime,bodyPreview,webLink",
        },
    )
    out = []
    for m in body.get("value", []):
        sender = ((m.get("from") or {}).get("emailAddress") or {}).get("address")
        to = [((r.get("emailAddress") or {}).get("address")) for r in m.get("toRecipients", [])]
        out.append(
            {
                "id": m.get("id"),
                "from": sender,
                "to": ", ".join(t for t in to if t),
                "subject": m.get("subject"),
                "date": m.get("receivedDateTime"),
                "snippet": m.get("bodyPreview"),
                "url": m.get("webLink"),
                "source": "microsoft",
            }
        )
    return out


async def outlook_create_draft(user_id: str, draft: dict[str, Any]) -> dict[str, Any]:
    payload = {
        "subject": draft["subject"],
        "body": {"contentType": "Text", "content": draft["body"]},
        "toRecipients": [{"emailAddress": {"address": a}} for a in draft["to"]],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in draft.get("cc") or []],
    }
    # POST /me/messages creates the message in Drafts; it is never sent.
    created = await api_request(user_id, "microsoft", "POST", f"{GRAPH}/me/messages", json_body=payload)
    fetched = await api_request(
        user_id, "microsoft", "GET", f"{GRAPH}/me/messages/{created['id']}", params={"$select": "subject,isDraft"}
    )
    return {
        "id": created["id"],
        "subject": fetched.get("subject"),
        "source": "microsoft",
        "verified": bool(fetched.get("isDraft")) and fetched.get("subject") == draft["subject"],
    }


# --------------------------------------------------------------------------- Notion


def _notion_title(obj: dict[str, Any]) -> str:
    if obj.get("object") == "database":
        parts = obj.get("title") or []
    else:
        parts = next(
            (p.get("title") for p in (obj.get("properties") or {}).values() if p.get("type") == "title"),
            [],
        )
    return "".join(t.get("plain_text", "") for t in parts or []) or "(untitled)"


async def notion_search(user_id: str, query: str, limit: int) -> list[dict[str, Any]]:
    body = await api_request(
        user_id,
        "notion",
        "POST",
        f"{NOTION}/search",
        json_body={"query": query, "page_size": limit},
        headers=NOTION_HEADERS,
    )
    return [
        {
            "id": r.get("id"),
            "type": r.get("object"),
            "title": _notion_title(r),
            "url": r.get("url"),
            "last_edited": r.get("last_edited_time"),
        }
        for r in body.get("results", [])
    ]


def _paragraphs(content: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for para in [p.strip() for p in content.split("\n\n") if p.strip()]:
        for i in range(0, len(para), 2000):  # Notion's per-text-object limit
            blocks.append(
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text", "text": {"content": para[i : i + 2000]}}]},
                }
            )
    return blocks[:100]  # Notion's per-request block limit


async def notion_create_page(user_id: str, parent_page_id: str, title: str, content: str) -> dict[str, Any]:
    payload = {
        "parent": {"page_id": parent_page_id},
        "properties": {"title": {"title": [{"type": "text", "text": {"content": title}}]}},
        "children": _paragraphs(content),
    }
    created = await api_request(user_id, "notion", "POST", f"{NOTION}/pages", json_body=payload, headers=NOTION_HEADERS)
    fetched = await api_request(user_id, "notion", "GET", f"{NOTION}/pages/{created['id']}", headers=NOTION_HEADERS)
    return {
        "id": created["id"],
        "url": fetched.get("url"),
        "title": _notion_title(fetched),
        "verified": _notion_title(fetched) == title,
    }


# --------------------------------------------------------------------------- Slack


async def slack_channels(user_id: str, limit: int) -> list[dict[str, Any]]:
    body = await api_request(
        user_id,
        "slack",
        "GET",
        f"{SLACK}/conversations.list",
        params={"types": "public_channel", "exclude_archived": "true", "limit": limit},
    )
    return [
        {
            "id": c.get("id"),
            "name": c.get("name"),
            "is_member": bool(c.get("is_member")),
            "topic": (c.get("topic") or {}).get("value") or None,
            "members": c.get("num_members"),
        }
        for c in body.get("channels", [])
    ]


async def slack_post(user_id: str, channel: str, text: str) -> dict[str, Any]:
    try:
        posted = await api_request(
            user_id, "slack", "POST", f"{SLACK}/chat.postMessage", json_body={"channel": channel, "text": text}
        )
    except ConnectorError as exc:
        if "not_in_channel" in str(exc):
            raise ConnectorError("The JARVIS Slack app is not in that channel; invite it first (/invite).") from exc
        raise
    link = await api_request(
        user_id,
        "slack",
        "GET",
        f"{SLACK}/chat.getPermalink",
        params={"channel": posted["channel"], "message_ts": posted["ts"]},
    )
    return {"channel": posted["channel"], "ts": posted["ts"], "permalink": link.get("permalink"), "verified": True}
