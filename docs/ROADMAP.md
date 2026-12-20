# Roadmap

## Sprint (5-day target) — delivered in this beta
- [x] Day 1 — monorepo, design system, real Three.js core, responsive workspaces, typed state machine, backend/desktop scaffolds, test tooling
- [x] Day 2 — authenticated backend, provider abstraction, streaming conversations, persistence, memory retrieval, usage monitoring *(live Claude call pending an API key)*
- [x] Day 3 — push-to-talk, offline STT/TTS, audio-reactive core, tool registry, permissions, approvals, verified tool execution
- [x] Day 4 — bounded workflows, DB-backed scheduler, GitHub integration, Tauri desktop actions, PWA, task monitoring, notifications
- [x] Day 5 — E2E suite, security checks, CI, docs, mobile pass *(GPU performance profiling and signed installers outstanding)*

## Delivered since the sprint
- [x] Security hardening — IP-pinned SSRF transport; TOTP second factor; Ed25519 device keys with signed desktop results
- [x] Connectors — Google Calendar/Gmail, Microsoft 365, Notion, Slack (OAuth, minimal scopes, refresh, revocation) and ICS feeds; calendar view in Personal Assistant
- [x] Web Push for closed PWAs
- [x] Pluggable embedding providers with re-embedding
- [x] Specialist agents through the same executor
- [x] Evaluation harness (CLI, API, UI)
- [x] Development agent tooling — sandboxed project checks; draft PRs on new branches, never merged or deployed automatically
- [x] Streamed spoken replies with barge-in
- [x] Optional Redis coordination for multi-process deployments

## Next milestones
1. **Live AI verification** — run the E2E and eval suites against Claude with a real key; publish tool-selection accuracy, injection refusal rate and cost per task. Adopt specialist routing only where evals show gains.
2. **Live connector verification** — exercise each connector with real OAuth app registrations; add Google Drive / OneDrive file search and Slack message reading.
3. **Voice** — Whisper-compatible STT by default when configured; incremental transcription; optional on-device wake word with explicit opt-in.
4. **Self-improvement loop** — evaluation runs on feedback-flagged traces; the development agent proposes fixes as draft PRs with tests for human review.
5. **Distribution** — signed Windows/macOS desktop builds, auto-update, GPU performance profiling on reference hardware.
