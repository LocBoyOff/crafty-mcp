# crafty-mcp

Dependency-free **MCP server** for the [Crafty Controller](https://craftycontrol.com/) panel
(API v2). Lets AI agents — OpenCode, Claude Code / Claude Desktop, Codex, Cursor and any
other MCP client — manage Minecraft servers safely: status, console, logs, schedules and
server files, with built-in guardrails.

- **Zero dependencies.** Pure Python stdlib (3.10+). No pip install needed to run from source.
- **Safe by default.** Read-only mode, confirm gates, console-command denylist, dry-run
  mode, append-only audit log.
- **Cross-platform.** Windows / Linux / macOS. Token comes from env or a local config file.
- **TLS-aware.** System CA verification by default, optional SHA-256 certificate pinning
  for panels with self-signed certs.

> ⚠️ Console and file tools can change or destroy live game-server state. Review the
> guardrail model below and keep `readonly` on until you trust your setup.

## Quick start

**Humans:** create an API key in the panel, then run one command and answer its prompts:

```bash
crafty-mcp setup --url https://panel.example.com --token-stdin --register all
```

**AI agents:** this project is designed to be installed *by an agent* on the user's
behalf — when the user pastes the panel URL and API key into chat, follow
[`docs/AGENT_INSTALL.md`](docs/AGENT_INSTALL.md). It is a step-by-step recipe with the
exact commands, the JSON contract of `crafty-mcp setup`, verification steps and security
rules (never put the key in argv, logs or commits).

Manual route (no setup command):

```bash
git clone https://github.com/<you>/crafty-mcp && cd crafty-mcp
export PYTHONPATH=src
python -m crafty_mcp --selftest    # offline protocol check, no network needed
python -m crafty_mcp --probe       # verify panel connectivity + API key
python -m crafty_mcp               # run the MCP stdio server
```

Or install it as a package/script:

```bash
pip install .
crafty-mcp --probe
```

### Configuration

Create an API key in the Crafty panel (top-right avatar → *API Keys*), then either:

**Environment variables**

| Variable | Meaning |
|---|---|
| `CRAFTY_URL` | panel origin, HTTPS only, e.g. `https://panel.example.com` |
| `CRAFTY_SERVER_ID` | default target server UUID |
| `CRAFTY_TOKEN` | the API key |
| `CRAFTY_FINGERPRINT` | optional SHA-256 pin of the panel TLS cert (`python -m crafty_mcp --pin-cert URL`) |
| `CRAFTY_MCP_READONLY` | `1` hides every mutating tool |
| `CRAFTY_MCP_ALLOW_WRITE` | `1` unlocks write/danger tools (confirm still required per call unless noted) |
| `CRAFTY_MCP_DRY_RUN` | `1` logs mutations without executing them |

**Config file** (`~/.crafty-mcp/config.json`, override with `CRAFTY_MCP_CONFIG`) — see
[`config.example.json`](config.example.json). It also holds limits, backups dir, audit-log
path and a custom console denylist. Env vars win over the file.

The token is **never** echoed in tool results, errors or the audit log (only a hash of the
arguments is stored).

## Connecting MCP clients

All clients launch the server as a subprocess over stdio. Example using source checkout:

**OpenCode** — `opencode.json`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "crafty": {
      "type": "local",
      "command": ["python", "-m", "crafty_mcp"],
      "environment": {
        "PYTHONPATH": "/path/to/crafty-mcp/src",
        "CRAFTY_URL": "https://panel.example.com",
        "CRAFTY_SERVER_ID": "your-server-uuid",
        "CRAFTY_TOKEN": "your-api-key",
        "CRAFTY_MCP_ALLOW_WRITE": "1"
      },
      "enabled": true
    }
  }
}
```

**Claude Code**:

```bash
claude mcp add crafty --env CRAFTY_URL=https://panel.example.com \
  --env CRAFTY_TOKEN=your-api-key --env PYTHONPATH=/path/to/crafty-mcp/src \
  -- python -m crafty_mcp
```

**Claude Desktop** — `claude_desktop_config.json`: same `command`/`env` shape as OpenCode.

**Codex CLI** — `~/.codex/config.toml`:

```toml
[mcp_servers.crafty]
command = "python"
args = ["-m", "crafty_mcp"]
env = { "PYTHONPATH" = "/path/to/crafty-mcp/src", "CRAFTY_URL" = "https://panel.example.com", "CRAFTY_TOKEN" = "your-api-key" }
```

## Tools

Read tools (always available):

| Tool | Purpose |
|---|---|
| `server_list` | servers visible to the API key |
| `server_status` | running flag, version, online players, CPU/mem |
| `server_get` | full server record from the panel |
| `logs_tail` | last N console lines (≤5000), regex filter, HTML unescape |
| `files_ls` | directory listing inside server files |
| `file_read` | paginated text/binary-safe read (`offset`, `max_bytes`, base64) |
| `tasks_list` | scheduled tasks |
| `webhook_list` | configured webhooks (event notifications) |
| `file_download` | fetch a file as base64 (size-capped) |
| `metrics` | Prometheus gauges: scope `host`/`server`/`panel` — CPU, memory, version info |
| `crafty_info` | version + policy summary (no secrets) |

Write tools (need `confirm: true` in the call, or `CRAFTY_MCP_ALLOW_WRITE=1`):
`file_write` (verified write + local backup), `file_make_directory`, `files_move`,
`files_copy`, `file_rename`, `file_upload` (no implicit overwrite), `task_create`,
`task_update`, `task_delete`, `webhook_create`, `webhook_update`, `webhook_delete`
(webhook URLs may embed secret tokens — responses echo only scheme+host).

Danger tools (need `CRAFTY_MCP_ALLOW_WRITE=1` **and** `confirm: true`):
`console_send`, `server_start`, `server_stop`, `server_restart`, `server_kill`,
`server_backup`, `server_clone`, `server_update_executable`, `file_delete` (recursive!),
`server_patch` (whitelisted fields only).

Admin-plane tools (**full spec coverage**, same gates as danger plus one extra rule):
users (`users_list`, `user_get/create/update/delete`, `user_permissions`, `user_public`,
`user_pfp`), roles (`roles_list`, `role_get/create/update/delete`, `role_servers`,
`role_users`), panel config (`panel_config_get/patch`, `panel_customize_get/patch`,
`announcements_get`, `announcement_dismiss`, `panel_reset_pass`), auth
(`panel_login` — session token deliberately withheld, `panel_invalidate_tokens`), server
lifecycle extras (`server_create`, `server_delete`, `task_run`, `server_public`,
`server_users`). Every admin tool description starts with: obtain an explicit 'yes' from
the user in chat BEFORE calling. Consent is a conversation rule, not a hidden flag: the
tools are always visible, the agent must ask first, and the client's own permission
prompts (if any) add another layer.

### Guardrail model

1. **Read-only kill switch** — `CRAFTY_MCP_READONLY=1` removes mutate tools from
   `tools/list` entirely; direct calls are refused.
2. **Confirm gates** — per-call `confirm: true` or process-level allow-write.
3. **Console denylist** — commands like `stop`, `restart`, `op`, `ban`, `kick`, `whitelist`
   and anything starting with `/` are refused before reaching the panel. Configurable via
   `denylist` in the config file.
4. **Dry run** — `CRAFTY_MCP_DRY_RUN=1` records intent without touching the panel.
5. **Audit log** — every write/danger call appends a JSONL line (timestamp, tool, tier,
   args hash, confirm flag, outcome) under `audit_log`. Denied calls are logged too.
6. **Path guards** — server-file paths must stay inside the server directory; API paths
   must start with `/api/v2/`; CR/LF/`#` injection is rejected.
7. **Sanitized errors** — categories `auth/config/network/validation/policy/server`,
   no tokens, local paths or stack traces in tool output.
8. **Admin tier** — panel-wide operations (users, roles, config, server create/delete,
   auth) are always listed but refuse to run without allow-write AND `confirm: true`;
   their descriptions obligate the agent to get an explicit human 'yes' in the chat
   first. Each call appends to the audit log like all mutations.

## Resources

- `crafty://info` — package version + policy summary
- `crafty://servers/{id}/status` — live status snapshot
- `crafty://servers/{id}/logs` — last 100 console lines

## Development

```bash
python -m unittest discover -s tests -v   # unit + protocol tests (offline)
python -m crafty_mcp --selftest           # end-to-end offline self-test
ruff check src tests                      # lint (optional)
```

CI runs the same checks on every push (GitHub Actions).

## Docs

- [`docs/api-map.md`](docs/api-map.md) — exact Crafty API v2 endpoints used, incl. the
  undocumented file-manager API. Upstream OpenAPI spec:
  [docs.craftycontrol.com → API Reference (v2)](https://docs.craftycontrol.com/pages/developer-guide/api-reference/v2/).
- [`CHANGELOG.md`](CHANGELOG.md)

## License

MIT — see [LICENSE](LICENSE). Crafty Controller is a trademark of Arcadia Technology; this
project is independent and not affiliated with it.
