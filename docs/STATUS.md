# Status — JARVIS OS beta (2026-12-20)

Legend: ✅ verified working · 🟡 implemented, partially verified or limited · ⛔ not implemented / deferred.
"Verified" means exercised by an automated test or an observed run in this environment — not just written.
Third-party services without credentials here (Claude, Google, Microsoft, Notion, Slack, SMTP, Web Push services)
are verified against their recorded/mocked HTTP contracts only, and are marked 🟡.

## Mandatory verification checklist
| # | Requirement | Status | Evidence |
|---|---|---|---|
| 1 | Dashboard starts | ✅ | E2E against the production build (FastAPI serving the static export) |
| 2 | Navigation works | ✅ | E2E visits all 10 workspaces; mobile bottom nav tested |
| 3 | Three.js scene renders without critical errors | ✅ | E2E reads `__JARVIS_CORE_STATS__`; zero unexpected console errors across the whole E2E session |
| 4 | State transitions follow real events | ✅ | Unit-tested `deriveCoreState`; E2E observes Listening (live mic), Awaiting approval, Complete |
| 5 | AI conversation with valid credentials | 🟡 | **No Anthropic key was available in the build environment.** The Anthropic adapter is verified against recorded SSE wire formats (streaming text, tool use, thinking-block preservation, refusal, max_tokens, fallback beta, error mapping). A live call needs `ANTHROPIC_API_KEY`. The full loop is verified end to end with the labelled scripted test provider. |
| 6 | Conversation history persists | ✅ | pytest (persisted, listed, replayed); console restores the latest conversation on load |
| 7 | Voice capture and output | ✅ / 🟡 | Mic → 16 kHz WAV → offline PocketSphinx → message (E2E, fake audio device); eSpeak NG WAV (pytest); sentence-streamed spoken replies with barge-in (unit). PocketSphinx accuracy is low; use a Whisper-compatible endpoint for quality. Not tested on physical devices. |
| 8 | Tool permissions enforced | ✅ | Policy unit tests; approve/deny/taint/emergency/client-kind tests; E2E |
| 9 | Real tool action with verified result | ✅ | `files_write` after approval with SHA-256 re-read (pytest + E2E); notes re-read; connector writes fetch the created resource back (mocked APIs) |
| 10 | Unauthorised actions denied | ✅ | Unknown tools, extra arguments, unavailable desktop/connectors, emergency stop, wrong approver kind, forged desktop results (pytest + E2E) |
| 11 | Desktop and mobile usable | ✅ / 🟡 | Mobile viewport E2E. Desktop app compiled and its Rust/command layer tested here; Windows/macOS installers configured but not built or signed |
| 12 | Credentials not exposed | ✅ | E2E: HttpOnly session, no secret in page HTML. pytest: tokens and ICS URLs encrypted at rest, never returned by the API |
| 13 | Critical tests pass | ✅ | Backend 173 passed + 1 live-network test (skipped offline); the same suite again with Redis coordination enabled; web unit 48; E2E 16; desktop 67 (policy 61 + app 6). See CI on the branch for the latest run |

## Capabilities
### ✅ Verified
- **Auth & sessions** — owner setup gated by a one-time token; login/logout; sessions list/revoke; password change; CSRF; rate limits; security headers; optional **TOTP second factor** (QR enrolment, replay protection, hashed single-use recovery codes).
- **Orchestrator** — streaming agent loop, step limit, daily budget, cancellation, restart recovery (never resumes in-flight work), per-conversation serialisation, usage/cost tracking, dangling tool-call repair.
- **Policy & approvals** — argument-bound, expiring, single-use approvals; desktop-only approval for high-risk desktop actions; taint escalation; emergency stop; web domain allow-list.
- **Multi-process coordination (optional Redis)** — event fan-out, presence, conversation locks, approvals, cancellation, emergency stop, desktop results, WebSocket tickets and rate limits shared across API processes; restart recovery spares runs owned by live siblings. Verified by 13 coordination tests, the full suite re-run with Redis enabled, and a two-process uvicorn smoke test (ticket from A used on B, run on A streamed to B, replay refused, login limit shared).
- **Specialist agents** — `delegate_task` runs research/development/productivity specialists through the same executor with structured reports.
- **Development tools** — `dev_run_checks` runs a registered project's checks in a scrubbed, resource-limited sandbox with process-group kill; `github_propose_change` opens a **draft** PR on a new branch via the Git Data API (workflow files refused); GitHub repo overview live-verified.
- **Memory** — proposals need approval, conflict detection + supersede, private memories never sent to the model, deletion; pluggable embedders (local hashing default, OpenAI-compatible) with re-embedding.
- **Scheduler & workflows** — one-off/cron jobs with leases (`SKIP LOCKED`), retries only for idempotent kinds, dependency workflows, templates, daily briefing, retention purge.
- **Network safety** — SSRF guard with **IP pinning** (resolved address pinned into the connection; per-redirect checks); headless browser routes every request through the pinned fetcher.
- **Desktop companion** — Rust policy crate (path sandboxing, symlink escape, size limits, read-only roots, app allow-list with fixed argv, emergency stop, JSONL audit); **Ed25519 device key** (0600, created once, corrupt files moved aside) and **signed action results** verified by the backend (key, request id, ±120 s, single use; forged/unsigned results rejected and audited). A cross-language vector computed with Python `cryptography` is asserted by both suites.
- **Dashboard** — 10 workspaces, command bar, notifications, approval dock, PWA, mobile layout; 3D core with 9 states, audio-reactive listening/speaking, adaptive quality, 2D fallback, reduced motion.
- **Evaluation harness** — CLI/API/UI eval runner (tool selection, injection refusal, cost). Scripted-provider baseline 4/11; Claude scores need an API key.

### 🟡 Implemented, verified against mocked/recorded APIs only
- **Anthropic live responses** — needs `ANTHROPIC_API_KEY`. OpenAI-compatible adapter verified against a recorded stream.
- **Connectors (OAuth 2.0)** — Google (Calendar, Gmail), Microsoft 365 (Outlook calendar & mail), Notion, Slack: PKCE where supported, session-bound single-use state, encrypted tokens, refresh under a lock, "needs reconnecting" state, remote revocation on disconnect. Tools: `calendar_upcoming`, `calendar_create_event`, `mailbox_search`, `mailbox_create_draft` (drafts only — the requested scopes cannot send), `notion_search`, `notion_create_page`, `slack_list_channels`, `slack_post_message`. 19 tests pin the HTTP contracts and security properties; each needs the owner's own OAuth app registration to go live. Without one the UI says "not configured" and shows the redirect URI to register.
- **ICS calendar feeds** — encrypted feed URLs, fetched through the SSRF guard, recurrence expanded; parsing and SSRF refusal verified (E2E + pytest); not fetched from a real calendar host here.
- **Web Push** — VAPID + aes128gcm payload encryption and endpoint allow-list verified against a mocked push service; delivery through a real browser push service not observed.
- **Email sending (SMTP)**, **GitHub writes** (issues, draft PRs) — implemented with approval; need real credentials to verify.
- **Weather, Wikipedia, public web fetch** — outbound internet to those hosts is blocked in the build sandbox; SSRF/policy behaviour and fixtures verified.
- **Desktop app on Windows/macOS** — configured, not built here; no code signing.
- **3D performance** — measured only under software rendering; 60 FPS on GPU hardware is a design target, **not measured**.
- **Semantic memory quality** — the default embedder is lexical (feature hashing); configure an OpenAI-compatible embedding endpoint for semantic recall.
- **Browser speech engines** — Web Speech options exist but cannot be verified headlessly.

### ⛔ Deferred
- Google Drive, OneDrive and Slack message reading (only listing channels and posting are implemented).
- Wake word and incremental (streaming) server STT.
- Multi-user accounts (the system is designed for one owner).
- Signed desktop installers and auto-update.

## Blockers needing the owner
1. `ANTHROPIC_API_KEY` (or an OpenAI-compatible endpoint) for real AI conversations.
2. Optional: OAuth app registrations (Google, Microsoft, Notion, Slack), SMTP credentials, a GitHub fine-grained token.
3. Code-signing certificates (Apple Developer ID, Windows) for distributable desktop installers.

## Next steps
See [ROADMAP.md](ROADMAP.md).
