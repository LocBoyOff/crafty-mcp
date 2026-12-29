# Installing crafty-mcp — instructions for AI agents

This document is written **for an AI agent** (OpenCode, Claude Code, Codex, Cursor, …)
that is asked by a human to set up Crafty MCP. The typical chat looks like:

> User: «Вот адрес панели https://panel.example.com:8443 и ключ <API KEY> — поставь мне crafty»

Follow this recipe top to bottom. Do not ask the user to edit files manually.

## 0. What you need from the user

| Input | Required | Notes |
|---|---|---|
| Panel URL | yes | HTTPS origin, e.g. `https://panel.example.com:8443` |
| API key | yes | Created in the Crafty panel under the user avatar → *API Keys* |
| Which server to manage | only if several | If the key sees >1 server, ask the user to pick (the tool lists candidates) |
| Safety policy | optional | Ask whether mutating tools should be enabled (`--allow-write`) or read-only |

If the user pastes the key into chat, treat it as a secret: never echo it back, never
write it into any file except the config the tool creates, prefer passing it via stdin.

## 1. Prerequisites

1. Python ≥ 3.10 on PATH (`python --version` / `python3 --version`).
   - Windows: `winget install Python.Python.3.12` (ask the user first).
   - macOS: `brew install python`. Linux: distro package manager.
2. Network access to the panel URL (test with `curl -kI <url>` if unsure).
3. `git` and internet access to clone this repository (or `pip install` from GitHub).

## 2. Install

```bash
git clone https://github.com/LocBoyOff/crafty-mcp.git
cd crafty-mcp
python -m pip install .            # or: python -m pip install --user .
python -m crafty_mcp --selftest    # must print SELFTEST OK
```

If installation into the system site-packages is not allowed, use `--user` or a venv;
then remember the absolute path to the produced `crafty-mcp` executable (or keep using
`python -m crafty_mcp` with `PYTHONPATH=<repo>/src`).

## 3. Configure (one command)

Pass the key through stdin so it never lands in the process command line:

```bash
# POSIX
printf '%s' "$CRAFTY_KEY" | crafty-mcp setup --url "$CRAFTY_URL" --token-stdin --register all
# Windows PowerShell
$env:CRAFTY_KEY | & crafty-mcp setup --url $env:CRAFTY_URL --token-stdin --register all
```

Flags:

- `--server-name <name>` or `--server-id <uuid>` — choose the default server.
  Without them, setup auto-picks when the key sees exactly one server; with several it
  exits with code 2 and a JSON `candidates` list — show it to the user and re-run.
- `--fingerprint <sha256>` — pin a certificate you obtained out-of-band. Without it the
  certificate is pinned trust-on-first-use (fine for LAN, warn the user on untrusted networks).
- `--readonly` — hide all mutating tools (safest default for unknown setups).
- `--allow-write` — enable write/danger tools in the generated config (still per-call `confirm: true`).
- `--register all` — register into every detected MCP client (opencode, claude-desktop,
  codex, claude-code). Omit to only get copy-paste instructions in the JSON summary.
- `--force` — overwrite an existing config.

The command prints a single JSON summary to stdout: `ok`, `config_path`,
`default_server`, `registered_clients`, `warnings`, `next_steps`. Parse it; on failure
`error` tells you what to fix (auth, fingerprint mismatch, ambiguous server…).

## 4. Verify

```bash
crafty-mcp --probe        # {"ok": true, "server_count": N, "servers": [...]}
```

Then confirm your MCP client sees the server (examples):

- OpenCode: `opencode mcp list` → expect `✓ crafty connected`
- Claude Code: `claude mcp list`
- Claude Desktop / Codex: restart the app; the server appears automatically.

Functional smoke test through the client: call `crafty_info`, then `server_status`.

## 5. Troubleshooting

| Symptom | Fix |
|---|---|
| `auth` error from setup/probe | Key invalid/expired or lacks permission — create a new API key in the panel |
| `fingerprint mismatch` | Certificate changed since pinning; verify the new cert with the operator, then re-run with `--fingerprint <new>` or without pinning |
| Exit code 2 with `candidates` | Show the list to the user, re-run with their choice |
| Client does not connect | Check `launch_command`/`launch_environment` from the setup summary; rerun setup with `--register all --force` |
| Tool call returns `policy` error | Guardrail working as intended: pass `confirm: true`, or enable `--allow-write`, or turn off `--readonly` |

## 6. Security rules for agents

- Never paste the API key into command lines (`--token`), logs, commits or chat replies.
  Use `--token-stdin` / environment variables.
- Never commit `~/.crafty-mcp/config.json` or anything containing the key.
- Default to `--readonly` unless the user explicitly asks for write access.
- Keep the console denylist intact; do not add exceptions like `stop` casually.
- **Admin-plane tools** (users, roles, panel config, `server_create`/`server_delete`,
  auth, `task_run`, …) require BOTH `CRAFTY_MCP_ALLOW_WRITE=1` and `confirm: true`, and
  their description obligates you to obtain an explicit 'yes' from the user in the
  conversation BEFORE calling them. Never infer consent from earlier messages, never
  batch admin calls "while you're at it", and report every admin call you made.
