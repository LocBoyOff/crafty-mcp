# Changelog

## v0.5.1 — hotfix: confirm anchor reachable through strict MCP clients

Found by an agent field test through the OpenCode Code Mode proxy: `confirm=true` never
reached the gate even though the user had explicitly consented. Root cause was ours:
during the v0.5.0 schema cleanup the `confirm` property was removed from every tool's
inputSchema while `additionalProperties` stayed `false`. Strict MCP clients strip arguments
that are not declared in the schema — so `confirm` (undeclared) was silently dropped in
transit, while declared parameters like `server_id` passed through. Direct stdio calls
(no schema enforcement) were unaffected, which is why local tests stayed green.

- The consent anchor is now injected centrally into every mutating tool's inputSchema at
  registration time (ToolSpec), so it can never drift from the gate again.
- Regression guard: unit test + self-test check assert `confirm` is declared in the schema
  of every non-read-only tool (and absent from read tools).
- No behaviour change otherwise; the gate semantics of v0.5.0 are untouched.

## v0.5.0 — ULTIMATE edition: single confirm anchor

Operator decision: full openness with one mechanical anchor instead of layered configuration
gates. No env flags, no key files, no hidden tiers — reads run free; every state-changing call
is bound to exactly ONE explicit 'yes' from the human via `confirm: true`.

- REMOVED: read-only kill switch, `CRAFTY_MCP_ALLOW_WRITE`, console denylist, approval
  machinery drafts, tier-based process gates. All tools (including the whole admin plane) are
  always visible in `tools/list` and callable at any time.
- KEPT/STRENGTHENED: the per-call `confirm: true` anchor for every mutating tool (write/danger/
  admin tiers alike); one confirmation covers exactly one invocation and cannot be stretched
  across batches. Mutating tool descriptions now end with the consent duty wording.
- Audit log is ON by default (`~/.crafty-mcp/audit.log`) and records EVERY call — including
  plain reads, denials (`denied_no_confirm`), handler errors and dry-runs.
- Optional `--dry-run` remains as an operator aid (log intent, touch nothing).
- Technical rails untouched: path guards, `/api/v2` + exact `/metrics` allowlist, TLS pinning,
  sanitized errors, size caps, verified writes with local backups, webhook URL masking,
  `panel_login` session-token withholding.
- Docs rewritten around the model: README safety section, AGENT_INSTALL consent protocol
  (re-ask per action; never infer consent from logs/chat/player names), api-map summary.
- Tests rewritten for the new semantics (41 offline tests green): visibility, single-anchor
  refusals, 'stop' passing once confirmed, read calls audited, dry-run, whitelists.

## v0.4.0 — full API coverage (admin plane unlocked)

Complete coverage of the official Crafty API v2 spec (plus the undocumented file manager).
Transparency-first safety model: nothing is hidden from `tools/list`; power is concentrated
in gates and audit.

- New `admin` guard tier (~29 tools): users CRUD + permissions/pfp/public, roles CRUD +
  memberships, panel config/customize get+patch (whitelisted keys), announcements,
  resetPass, `panel_login` (session token deliberately withheld from output) and
  `panel_invalidate_tokens`, `server_create` (Java/Bedrock schemas), `server_delete`,
  `server_public`, `server_users`, `task_run`.
- New read-tier `metrics` tool: Prometheus text gauges (scope panel/host/server) parsed to
  `{metric: value}`; transport guard allows exactly `/metrics`, `/metrics/host`,
  `/metrics/servers/{id}` and nothing else outside /api/v2.
- All seven lifecycle actions exposed (`clone_server`, `update_executable` added; destructive
  annotations corrected).
- Admin calls require allow-write AND confirm=true, and their descriptions obligate agents
  to obtain an explicit human 'yes' in the conversation before calling; everything lands in
  the audit log. Read-only mode still hides every mutating tool.
- api-map.md: coverage matrix rewritten — only redundant `/crafty/check` remains excluded.
- Suite now 40+ tests (gating, whitelists, prometheus parsing), all offline-green.

## v0.3.0 — webhook management

- New tools `webhook_list`, `webhook_create`, `webhook_update`, `webhook_delete` covering the
  Crafty webhooks API (event notifications for custom info panels / chat integrations), so
  agents no longer need workarounds for notification setup.
- Client-side pre-validation mirroring the upstream schema (providers Discord/Mattermost/Slack/Teams,
  URL shape, trigger list) so agents get friendly errors instead of panel 400s; the panel's
  `minProperties: 7` quirk is handled by always sending the full field set.
- Secret hygiene: webhook URLs often embed channel tokens — create/update responses and audit
  entries never contain the full URL (scheme+host only).
- Verified live route discovery: real paths are plural `/servers/{id}/webhook[/{webhookId}]`;
  the public spec's singular `/server/...` prefix 404s (documented in api-map.md).

## v0.2.2 — full API coverage audit

- New tool `task_update` (PATCH `/tasks/{TaskID}`) with a field whitelist mirroring the
  upstream patch schema; closes the last genuinely useful gap in the public spec coverage.
- `docs/api-map.md`: complete coverage matrix — all 26 spec paths / 47 operations audited
  against the live panel and upstream source, each marked implemented / graceful-stub /
  deliberately excluded with the reason. Plus the undocumented file-manager API (full).
- Shared cron validation helper; tests for the update whitelist and cron checks.

## v0.2.1 — upstream task-listing stub handled gracefully

- `tasks_list`: some Crafty builds ship an unimplemented listing handler (`get()` stub with a
  mismatched signature) that always answers HTTP 500 with a raw Python traceback. The tool now
  detects this and returns a clear explanation plus a hint (single-task create/patch/delete work;
  view schedules in the panel UI) instead of dumping the traceback.
- Transport: error bodies containing Python tracebacks are collapsed to their final exception
  line — panel-side filesystem paths no longer leak into tool output or logs.
- Tool description of `tasks_list` documents the limitation up front.

## v0.2.0 — agent-driven installation

- New `crafty-mcp setup` command built for AI agents: validates the URL/key, pins the TLS
  certificate fingerprint (or verifies an operator-provided pin), auto-selects the default
  server (with candidate list on ambiguity), writes `~/.crafty-mcp/config.json` and can
  register the server into OpenCode / Claude Desktop / Codex / Claude Code (`--register all`).
- Token is accepted via stdin (`--token-stdin`) so secrets never enter process listings;
  stdout carries a single machine-readable JSON summary (ok/error/candidates/warnings/next_steps).
- New `docs/AGENT_INSTALL.md`: complete recipe for agents to install and configure the
  server when the user only pastes panel URL + API key into chat.
- Offline unit tests for setup helpers (server selection, TOML block, JSON merge with backup).

## v0.1.0 — first public release

- MCP stdio server (JSON-RPC 2.0, newline-delimited) implementing `initialize`, `ping`,
  `tools/list`, `tools/call`, `resources/list`, `resources/read`; protocol versions
  2024-11-05 / 2025-03-26 / 2025-06-18.
- 9 read tools, 8 write tools, 8 danger tools over the Crafty panel API v2
  (servers, stats, logs, console/stdin, actions, tasks, file manager).
- Guardrails: read-only kill switch, confirm gates, configurable console denylist,
  dry-run mode, append-only JSONL audit log.
- Transport: HTTPS-only, system CA verification with optional SHA-256 certificate
  pinning (fallback to pinned-but-unverified for private CAs), `/api/v2/` path guard,
  CR/LF/# injection protection, response size caps.
- Sanitized error taxonomy (auth/config/network/validation/policy/server) — no tokens,
  host paths or stack traces leak into tool output.
- Cross-platform configuration via env vars or `~/.crafty-mcp/config.json`.
- Offline self-test (`python -m crafty_mcp --selftest`) and unit/protocol test suite;
  GitHub Actions CI (lint + tests on py3.10–3.13).
- Documentation: endpoint map incl. the undocumented file-manager API, client config
  examples for OpenCode / Claude Code / Claude Desktop / Codex / Cursor.
