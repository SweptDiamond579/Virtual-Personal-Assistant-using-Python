# Engineering decisions

**D-001 — Preserve the original project in `legacy/`.** The repository held a 2021 Windows voice assistant. It is kept verbatim for provenance; its useful features (weather, Wikipedia, email) were re-implemented as permission-checked tools.

**D-002 — One API process per owner.** FastAPI serves the static web export, REST, WebSocket and the scheduler. Simplest secure deployment (one origin: no CORS, same-site cookies). In-memory hub/rate limiter are acceptable for one owner; Redis is the documented path for multi-worker deployments.

**D-003 — Next.js static export in production, dev server in development.** The UI is client-rendered with no server data needs, so `output: "export"` is served by FastAPI and loaded by Tauri. `distDir` overrides are dev-only because Next uses `distDir` as the export directory.

**D-004 — Claude integration follows current API rules.** Official `anthropic` SDK (2.x, httpx2), default `claude-opus-5-5`, thinking omitted (adaptive; disabling returns 400), depth via `output_config.effort`, no forced `tool_choice`, streaming with `eager_input_streaming` and self-validation, stop on `refusal`/`max_tokens` before running tools, server-side refusal fallback (`fallbacks: "default"`) on supporting models, automatic prompt caching. Because thinking blocks are bound to the conversation prefix, history is append-only, the system prompt is static, the tool set never changes within a conversation, and runs in a conversation are serialised.

**D-005 — Provider-neutral history blocks.** Messages store neutral blocks (`text`, `tool_call`, `tool_result`, `opaque`). Opaque blocks (e.g. Claude thinking with signatures) replay only to the provider that produced them.

**D-006 — One orchestrator, no specialist agents yet.** Specialists add cost and coordination overhead; they will be added only where measurable value is shown (ROADMAP). All delegated work would use the same executor and could not widen permissions.

**D-007 — Policy decides, not the model.** Risk levels, default policies and approval gates live in code; agents cannot alter them. High-risk tools cannot default to auto. Taint tracking escalates side effects after untrusted input.

**D-008 — Desktop actions are relayed, enforced in Rust.** The backend never executes desktop actions; it routes requests to the paired desktop's session, whose Tauri layer validates them against a local, user-edited policy file. Capabilities are scoped to localhost origins only.

**D-009 — PostgreSQL + pgvector as the system of record.** Jobs use `FOR UPDATE SKIP LOCKED` leases in Postgres, so the scheduler is already safe with several processes. Redis is optional and holds only ephemeral coordination state (D-015).

**D-010 — Offline-first voice defaults.** PocketSphinx STT and eSpeak NG TTS run locally (no audio leaves the server); WAV playback through Web Audio lets the core react to real speech amplitude. Cloud Whisper/TTS via OpenAI-compatible endpoints and browser engines are opt-in.

**D-011 — Local hashing embedder by default.** Neural embedding models could not be downloaded in the build environment; feature hashing gives deterministic lexical retrieval with pgvector pre-selection. Swappable later (embedder name stored per memory).

**D-012 — Scripted provider as a labelled test double.** Enables deterministic E2E tests of the whole stack. Enabled only by explicit configuration and badged in the UI as "Scripted test provider".

**D-013 — Model routing heuristic.** With routing `auto`, short requests without complexity keywords use the fast model at low effort (user-requested cost control); everything else uses the primary model. Configurable to `fixed`.

**D-014 — Zustand v5 selectors.** Selectors that derive arrays must use `useShallow`; unstable references caused infinite render loops (found in browser testing).

**D-015 — Optional Redis for multi-process coordination.** A single API process needs nothing beyond Postgres. Setting `JARVIS_REDIS_URL` lets several processes serve one owner: realtime events, approval decisions, run cancellation, emergency-stop changes and desktop results go over one pub/sub channel; desktop presence, single-use WebSocket tickets and pending desktop requests are short-lived keys; per-conversation run serialisation uses a lease lock that is renewed while held and released only by its holder; the rate limiter's sliding window is a shared sorted set, falling back to the in-process window (never failing open) if Redis is briefly unreachable. Each process records the runs it executes and keeps a heartbeat key, so a restarting process fails only runs whose owner is dead, never a live sibling's work. A configured but unreachable Redis is a startup error rather than a silent split-brain. Redis persistence is disabled: nothing in it is durable state.

**D-016 — Signed desktop results (Ed25519 device keys).** The desktop companion generates an Ed25519 key on first run (`<app data>/device-key.json`, mode 0600, never sent anywhere) and registers only the public key at pairing; pairing without a valid key is refused. Rust signs every action outcome (success, refusal or timeout) after the local policy ran, over `"jarvis.desktop.action-result.v1\n" + payload`, where `payload` is the exact JSON string the backend receives, so no canonical JSON is needed on either side. The backend accepts a result only from the paired desktop session, with a signature from that device's key, for that request id, within ±120 s, once (pending requests are single-use); rejections are audited. Script in the webview, or anything else holding the desktop session cookie, therefore cannot forge results. A shared test vector, computed independently with Python `cryptography`, is asserted by both the Rust and the Python suites. Desktops paired before this change must be paired again.
