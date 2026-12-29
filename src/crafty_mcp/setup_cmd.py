"""One-shot setup designed for AI agents (and humans who paste credentials).

Typical chat scenario: the user sends the panel URL and API key to an agent;
the agent runs something like:

    echo <key> | crafty-mcp setup --url https://panel.example.com --token-stdin --register all

The token is read from stdin so it never appears in the process command line.
Setup validates the connection, pins the TLS certificate fingerprint, picks
the default server, writes ~/.crafty-mcp/config.json and (optionally)
registers the MCP server in known MCP clients. A single machine-readable
JSON summary is printed to stdout for the agent to parse.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import shutil
import ssl
import subprocess
import sys
import time
from pathlib import Path

from .api import Api
from .config import Settings, load_settings
from .errors import CraftyError
from .transport import split_origin

# --------------------------------------------------------------------------- helpers


def fetch_fingerprint(url: str, timeout: float = 25.0) -> str:
    """Compute the SHA-256 fingerprint of the panel's TLS certificate.

    Tries normal CA verification first; falls back to an unverified read so
    panels with private/self-signed CAs can still be fingerprinted (this is
    trust-on-first-use: the operator should verify the value out-of-band).
    """
    origin = split_origin(url)

    def connect(verify: bool) -> http.client.HTTPSConnection:
        ctx = ssl.create_default_context()
        if not verify:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection(origin.hostname, origin.port or 443, context=ctx, timeout=timeout)
        conn.connect()
        return conn

    conn = None
    try:
        try:
            conn = connect(True)
        except ssl.SSLCertVerificationError:
            conn = connect(False)
        cert = conn.sock.getpeercert(binary_form=True)
        if not cert:
            raise CraftyError("Panel presented no TLS certificate")
        return hashlib.sha256(cert).hexdigest()
    finally:
        if conn is not None:
            conn.close()


def select_server(servers: list, server_id: str | None, server_name: str | None) -> tuple[dict | None, dict | None]:
    """Pick the default server. Returns (chosen_server, ambiguous_report)."""
    entries = [s for s in servers if isinstance(s, dict) and (s.get("server_id") or s.get("id"))]
    if server_id:
        for entry in entries:
            if str(entry.get("server_id") or entry.get("id")) == server_id:
                return entry, None
        return None, {"error": f"server_id {server_id!r} was not found among the accessible servers"}
    if server_name:
        matches = [e for e in entries if server_name.lower() in str(e.get("server_name", "")).lower()]
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            return None, {
                "error": f"server_name {server_name!r} matches several servers",
                "candidates": [{"id": e.get("server_id"), "name": e.get("server_name")} for e in matches],
            }
        return None, {"error": f"No accessible server name contains {server_name!r}"}
    if len(entries) == 1:
        return entries[0], None
    return None, {
        "error": "Several servers are accessible; specify --server-id or --server-name",
        "candidates": [{"id": e.get("server_id"), "name": e.get("server_name")} for e in entries],
    }


def launcher_command() -> tuple[list[str], dict]:
    """Command + env other MCP clients should use to start this server."""
    exe = shutil.which("crafty-mcp")
    if exe:
        return [exe], {}
    src_dir = Path(__file__).resolve().parent.parent  # .../crafty_mcp -> .../src
    if src_dir.name == "src":
        return [sys.executable, "-m", "crafty_mcp"], {"PYTHONPATH": str(src_dir)}
    return [sys.executable, "-m", "crafty_mcp"], {}


def _backup_then_write(path: Path, text: str) -> None:
    if path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, path.with_name(path.name + f".bak-crafty-{stamp}"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _merge_json(path: Path, container_keys: list[str], server_key: str, entry: dict) -> str:
    """Merge one MCP server entry into a client's JSON config at a nested
    container path (e.g. ["mcp", "servers"]). Returns status string."""
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except ValueError:
            return "skipped: existing config is not valid JSON; fix it manually"
        if not isinstance(data, dict):
            return "skipped: config root is not an object"
    container = data
    for key in container_keys:
        nxt = container.get(key)
        if nxt is None:
            nxt = {}
            container[key] = nxt
        elif not isinstance(nxt, dict):
            return f"skipped: '{key}' is not an object"
        container = nxt
    container[server_key] = entry
    _backup_then_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return f"registered in {path}"


def register_opencode(command: list[str], env: dict) -> str:
    path = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "opencode" / "opencode.json"
    entry = {"type": "local", "command": command, "enabled": True}
    if env:
        entry["environment"] = env
    return _merge_json(path, ["mcp", "servers"], "crafty", entry)


def register_claude_desktop(command: list[str], env: dict) -> str:
    appdata = os.environ.get("APPDATA")
    if appdata:
        path = Path(appdata) / "Claude" / "claude_desktop_config.json"
    elif sys.platform == "darwin":
        path = Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    else:
        path = (
            Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "Claude" / "claude_desktop_config.json"
        )
    entry = {"command": command[0], "args": command[1:]}
    if env:
        entry["env"] = env
    return _merge_json(path, ["mcpServers"], "crafty", entry)


def toml_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def codex_toml_block(command: list[str], env: dict) -> str:
    lines = [
        "",
        "[mcp_servers.crafty]",
        f"command = {toml_string(command[0])}",
        "args = [" + ", ".join(toml_string(a) for a in command[1:]) + "]",
    ]
    if env:
        inner = ", ".join(f"{toml_string(k)} = {toml_string(v)}" for k, v in sorted(env.items()))
        lines.append(f"env = {{ {inner} }}")
    return "\n".join(lines) + "\n"


def register_codex(command: list[str], env: dict) -> str:
    path = Path.home() / ".codex" / "config.toml"
    marker = "[mcp_servers.crafty]"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if marker in text:
        return "skipped: [mcp_servers.crafty] already present in ~/.codex/config.toml"
    _backup_then_write(path, text.rstrip("\n") + "\n" + codex_toml_block(command, env))
    return f"registered in {path}"


def register_claude_code(command: list[str], env: dict) -> str:
    cli = shutil.which("claude")
    if not cli:
        joined = " ".join(command + ([] if not env else []))
        return (
            "skipped: 'claude' CLI not found. Run manually: "
            f"claude mcp add crafty --scope user {' '.join(f'--env {k}={v}' for k, v in env.items())} -- {joined}"
        )
    args = [cli, "mcp", "add", "crafty", "--scope", "user"]
    args += [f"--env {k}={v}" for k, v in env.items()]
    args += ["--"] + command
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutError) as err:
        return f"failed: {err}"
    if proc.returncode != 0:
        return f"failed: {(proc.stderr or proc.stdout).strip()[:200]}"
    return "registered via claude CLI (user scope)"


REGISTERERS = {
    "opencode": lambda cmd, env: register_opencode(cmd, env),
    "claude-desktop": lambda cmd, env: register_claude_desktop(cmd, env),
    "codex": lambda cmd, env: register_codex(cmd, env),
    "claude-code": lambda cmd, env: register_claude_code(cmd, env),
}


# --------------------------------------------------------------------------- command


def cmd_setup(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="crafty-mcp setup",
        description="Validate credentials, pin the certificate, choose a default server, "
        "write the config file and optionally register MCP clients.",
    )
    parser.add_argument("--url", required=True, help="Panel origin, HTTPS only")
    token_group = parser.add_mutually_exclusive_group(required=True)
    token_group.add_argument("--token", help="API key on the command line (AVOID: visible in process lists)")
    token_group.add_argument(
        "--token-stdin", action="store_true", help="Read the API key from stdin (first line) — preferred for agents"
    )
    parser.add_argument("--server-id", help="Default server UUID")
    parser.add_argument("--server-name", help="Pick the default server by (partial) name")
    parser.add_argument("--fingerprint", help="Require this exact TLS certificate SHA-256 fingerprint")
    parser.add_argument("--no-pin", action="store_true", help="Do not pin the certificate")
    parser.add_argument("--readonly", action="store_true", help="Write config with read-only mode on")
    parser.add_argument("--allow-write", action="store_true", help="Write config with write access enabled")
    parser.add_argument("--dry-run", action="store_true", help="Write config with dry-run mode on")
    parser.add_argument("--config", help="Config file path (default ~/.crafty-mcp/config.json)")
    parser.add_argument("--force", action="store_true", help="Overwrite an existing config file")
    parser.add_argument(
        "--register",
        default="",
        help="Comma list: opencode,claude-desktop,codex,claude-code,all (default: none, print instructions)",
    )
    parser.add_argument("--skip-probe", action="store_true", help="Skip connectivity/auth check (not recommended)")
    args = parser.parse_args(argv)

    warnings: list[str] = []
    if args.token:
        token = args.token.strip()
        warnings.append(
            "The API key was passed as a command-line argument and may be visible in process "
            "lists/shell history. Prefer --token-stdin for future runs."
        )
    else:
        token = (sys.stdin.readline() or "").strip()
    if not token:
        print(json.dumps({"ok": False, "error": "empty token"}))
        return 1

    config_path = Path(args.config).expanduser() if args.config else Path.home() / ".crafty-mcp" / "config.json"
    if config_path.exists() and not args.force:
        print(
            json.dumps(
                {"ok": False, "error": f"{config_path} already exists; pass --force to overwrite"}, ensure_ascii=False
            )
        )
        return 1

    # 1) Certificate fingerprint (explicit value must match; otherwise TOFU pin).
    fingerprint = None
    if not args.no_pin:
        try:
            fingerprint = fetch_fingerprint(args.url)
        except CraftyError as err:
            print(json.dumps({"ok": False, "error": "certificate", "message": err.message}, ensure_ascii=False))
            return 1
        if args.fingerprint and fingerprint != args.fingerprint.strip().lower():
            print(
                json.dumps(
                    {"ok": False, "error": "fingerprint mismatch", "expected": args.fingerprint, "actual": fingerprint},
                    ensure_ascii=False,
                )
            )
            return 1
        if not args.fingerprint:
            warnings.append(
                "Certificate fingerprint pinned via trust-on-first-use; verify it out-of-band "
                "if this network is not trusted."
            )

    # 2) Probe: auth + server list (+ default server selection).
    chosen: dict | None = None
    if not args.skip_probe:
        try:
            probe = Settings(url=args.url, token=token, fingerprint=fingerprint)
            api = Api(probe)
            servers = api.list_servers()
            chosen, problem = select_server(servers, args.server_id, args.server_name)
            if problem:
                print(json.dumps({"ok": False, **problem}, ensure_ascii=False))
                return 2 if "candidates" in problem else 1
        except CraftyError as err:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": err.category,
                        "message": err.message,
                        **({"hint": err.hint} if err.hint else {}),
                    },
                    ensure_ascii=False,
                )
            )
            return 1

    # 3) Write config.
    home_state = Path.home() / ".crafty-mcp"
    config = {
        "url": args.url.rstrip("/"),
        "server_id": (chosen or {}).get("server_id") or args.server_id or "",
        "token": token,
        "certificate_sha256": fingerprint or "",
        "readonly": bool(args.readonly),
        "allow_write": bool(args.allow_write),
        "dry_run": bool(args.dry_run),
        "audit_log": str(home_state / "audit.log"),
        "backups_dir": str(home_state / "backups"),
    }
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(config_path, 0o600)
    else:
        warnings.append(
            "On Windows the config stores the API key in plaintext, protected only by your "
            "user account. Do not share this file."
        )

    # 4) Register MCP clients.
    command, env = launcher_command()
    requested = [c.strip().lower() for c in args.register.split(",") if c.strip()]
    registered: dict[str, str] = {}
    if "all" in requested:
        requested = list(REGISTERERS)
    for client in requested:
        registrator = REGISTERERS.get(client)
        if registrator is None:
            registered[client] = f"unknown client {client!r}; known: {sorted(REGISTERERS)}"
            continue
        try:
            registered[client] = registrator(command, env)
        except Exception as err:  # pragma: no cover - defensive
            registered[client] = f"failed: {err!r}"

    # 5) Machine-readable summary.
    summary = {
        "ok": True,
        "config_path": str(config_path),
        "url": config["url"],
        "default_server": {"id": config["server_id"], "name": (chosen or {}).get("server_name")},
        "certificate_pinned": bool(fingerprint),
        "policy": {"readonly": config["readonly"], "allow_write": config["allow_write"], "dry_run": config["dry_run"]},
        "registered_clients": registered,
        "launch_command": command,
        "launch_environment": env,
        "next_steps": [
            "Verify: crafty-mcp --probe",
            "Optional safety: re-run with --readonly to hide mutating tools",
            "Restart the MCP client (or reload config) so it picks up the new server",
        ],
        "warnings": warnings,
    }
    if not requested:
        summary["registration_hint"] = (
            "No clients registered. Re-run with --register all, or give the agent this launch command: "
            + json.dumps({"command": command, "env": env})
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def load_existing_settings(config_path: str | None = None) -> Settings:
    """Convenience for scripts/tests: load the saved config."""
    return load_settings(config_path=Path(config_path) if config_path else None)
