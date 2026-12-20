# Security model

## Trust boundaries
| Boundary | Trusted side | Untrusted side | Enforcement |
|---|---|---|---|
| Browser ↔ API | API | Any HTTP client | Session cookie (HttpOnly, SameSite=Lax), CSRF header on every unsafe request, rate limits, Pydantic validation |
| WebSocket | API | Any WS client | Single-use 30 s ticket from an authenticated request; Origin allow-list |
| Model ↔ tools | Executor/policy | The model's tool calls | Schema validation (`extra="forbid"`), policy engine, approvals, timeouts, audit; no shell tool exists |
| External content ↔ model | System prompt | Web pages, repos, emails | `<untrusted_content>` fencing, run taint → approval for side effects, prompt rules |
| Server ↔ internet | API | Model- or user-chosen URLs (incl. ICS feeds) | SSRF guard: http(s) only, no credentials, standard ports, public IPs only, resolved address pinned into the connection, re-checked per redirect and per browser sub-request |
| Backend ↔ desktop | Desktop Rust policy | Backend requests | Rust validates every action against the local policy file; paths sandboxed; app allow-list with fixed argv |
| Desktop ↔ backend | Backend | Results posted with the desktop session | Ed25519 signature from the device key registered at pairing, bound to the request id, ±120 s, single use |
| API ↔ OAuth providers | API | Provider redirects | Single-use `state` bound to the starting session, PKCE (Google, Microsoft), server-side code exchange with the client secret |
| Remote client ↔ desktop privileges | Desktop session | Web/mobile sessions | High-risk desktop actions can only be approved from the paired desktop session |

## Authentication & sessions
- Single owner account created with a one-time `JARVIS_SETUP_TOKEN`; Argon2id hashes; constant-time failure path (no username enumeration).
- Sessions: 256-bit random token in an HttpOnly cookie, only its SHA-256 stored; expiry; revocation per session; password change revokes all other sessions.
- Optional TOTP second factor (RFC 6238, ±1 step, replay of a used code refused); 10 single-use recovery codes stored hashed.
- CSRF: per-session token, required in `X-CSRF-Token` for all non-GET requests.
- Rate limits: login (per IP and per username), setup, chat, commands, voice, GitHub connect, OAuth start, ICS feeds, pairing. With Redis configured the windows are shared by all API processes; if Redis is briefly unreachable each process keeps enforcing its own window (never fails open).
- Security headers: CSP for pages, `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer`, COOP, HSTS when secure cookies are on; API responses are `no-store`.

## Permission engine (`apps/api/jarvis/tools/policy.py`)
Evaluation order: emergency stop → unmet requirement → user deny → critical always asks → user override (`auto` honoured only up to medium risk) → tool default → taint escalation → web domain allow-list. Agents cannot modify policy: overrides, allow-list and budgets are only writable by authenticated, CSRF-protected user requests, and the registry refuses high-risk tools that default to `auto`.

## Approvals
Bound to the SHA-256 of the canonical tool name + arguments, expiring (default 10 min), single-use, optionally restricted to a client kind (`desktop`), audited. After approval the executor re-checks the binding and the emergency stop before running.

## Prompt injection & exfiltration
- Untrusted tool output is fenced and labelled; the static system prompt forbids following embedded instructions or putting user data into URLs.
- Taint tracking: once untrusted content enters a run, every side-effecting tool in that run requires approval.
- Network tools to domains outside the allow-list require approval, which shows the exact URL.
- Memory proposals that look like credentials are refused; private memories are never sent to the model.

## Credentials
- API keys: server environment only, never sent to the browser.
- Integration tokens (GitHub, OAuth access/refresh tokens) and secret ICS feed URLs: Fernet (AES-128-CBC + HMAC) with a key derived by HKDF-SHA256 from `JARVIS_SECRET_KEY`; destroyed on revocation (and revoked at Google/Slack); never returned by the API (ICS feeds show only their host).
- OAuth scopes are minimal and exclude sending mail (`gmail.compose`, `Mail.ReadWrite`; never `gmail.send`/`Mail.Send`). Reads from mail, calendars, Notion and Slack are untrusted output; writes need approval; inviting attendees and posting to Slack are high risk (never auto).
- Desktop device key: Ed25519 seed in `<app data>/device-key.json` (mode 0600), never leaves the Rust process; only the public key is sent, at pairing.
- Web Push: VAPID private key generated on the server; subscriptions only accepted for known push-service hosts.

## Emergency stop
Cancels all active runs and pending approvals, blocks side-effecting tools, defers scheduled jobs, and is mirrored to paired desktops' local kill switch. The desktop also has its own local stop (tray / UI) independent of the server.

## Audit
`audit_logs` records authentication, approvals, side-effecting and denied tool calls (with redacted arguments), policy and allow-list changes, memory changes, integrations, devices and emergency stops. The desktop keeps its own JSONL audit log.

## Known limitations (beta)
- **Proxy resolution:** when the server reaches the internet through an HTTP proxy, the proxy resolves hostnames, so IP pinning protects only direct connections; the URL checks still apply.
- **Redis is trusted infrastructure:** with `JARVIS_REDIS_URL` set, anyone who can write to that Redis can inject realtime events or approval wake-ups (decisions themselves are still read from Postgres). Bind it to localhost or a private network with authentication; it holds no durable or secret state (WebSocket tickets live 30 s).
- **Browser STT:** choosing the browser speech engine sends audio to the browser vendor (Google in Chrome); the default is the offline server engine.
- **No multi-user support:** the system is designed for one owner.
- **Desktops paired before signed results** must be paired again (results without a registered key are refused).
- **Desktop dependency notices:** `cargo audit` reports no vulnerabilities, but three informational notices in Tauri's dependency tree: `proc-macro-error` and `chrono` unmaintained (RUSTSEC-2024-0370, RUSTSEC-2026-0543) and `glib` 0.18 `VariantStrIter` unsoundness (RUSTSEC-2024-0429, an API JARVIS does not call). They clear when Tauri moves to newer releases.
