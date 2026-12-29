"""Command-line entry point.

Usage:
  python -m crafty_mcp                     run the MCP stdio server
  python -m crafty_mcp --selftest          offline protocol/guardrail self-test (no network)
  python -m crafty_mcp --probe             connectivity + auth check against the panel
  python -m crafty_mcp --pin-cert URL      print the SHA-256 fingerprint of a panel certificate
  python -m crafty_mcp --version           print package version
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path


def _reconfigure_streams() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


def run_stdio(settings) -> int:
    from .config import Settings  # noqa: F401  (typing clarity)
    from .mcp_server import CraftyMcp

    server = CraftyMcp(settings)
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            responses = []
            if isinstance(message, list):  # batch: answer each element, skip nulls
                for item in message:
                    resp = server.handle_message(item)
                    if resp is not None:
                        responses.append(resp)
                response = responses if len(responses) > 1 else (responses[0] if responses else None)
            else:
                resp = server.handle_message(message)
                response = resp
        if response is not None:
            out.write(json.dumps(response, ensure_ascii=False) + "\n")
            out.flush()
    return 0


def cmd_pin_cert(url: str) -> int:
    import hashlib
    import http.client
    import ssl

    from .transport import split_origin

    origin = split_origin(url)

    def connect(verify: bool):
        ctx = ssl.create_default_context()
        if not verify:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection(origin.hostname, origin.port or 443, context=ctx, timeout=25)
        conn.connect()
        return conn

    try:
        conn = connect(True)
    except ssl.SSLCertVerificationError:
        # Expected for panels with a private/self-signed CA — that is exactly
        # what this command helps fingerprint.
        conn = connect(False)
    try:
        cert = conn.sock.getpeercert(binary_form=True)
    finally:
        conn.close()
    if not cert:
        print("No peer certificate presented.", file=sys.stderr)
        return 1
    print(hashlib.sha256(cert).hexdigest())
    return 0


def cmd_probe(settings) -> int:
    from .api import Api

    api = Api(settings)
    servers = api.list_servers()
    names = [s.get("server_name") or s.get("server_id") for s in servers if isinstance(s, dict)]
    print(
        json.dumps({"ok": True, "reachable": True, "server_count": len(servers), "servers": names}, ensure_ascii=False)
    )
    return 0


def cmd_selftest() -> int:
    """Offline verification of the protocol, guardrails and audit log."""
    from .config import Settings
    from .mcp_server import CraftyMcp

    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        status = "PASS" if condition else "FAIL"
        print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
        if not condition:
            failures.append(name)

    class FakeTransport:
        def __init__(self):
            self.calls = []
            self.written = None

        def request(self, method, path, *, json_body=None, raw_body=None, headers=None, **kw):
            self.calls.append((method, path))
            if path == "/api/v2/servers":
                return {
                    "status": "ok",
                    "data": [{"server_id": "cafebabedeadbeef0000000000000000", "server_name": "TestServer"}],
                }
            if path.endswith("/stats"):
                return {"status": "ok", "data": {"running": True, "online": True}}
            if path.endswith("/logs"):
                return {"status": "ok", "data": ["line1", "line2 &amp; 3"]}
            if path.endswith("/files"):
                if method == "POST":
                    content = self.written if self.written is not None else "hello\r\nworld"
                    return {
                        "status": "ok",
                        "data": {"content": content, "attributes": {"modified_epoch": 1, "size": 12}},
                    }
                if method == "PATCH":
                    self.written = (json_body or {}).get("contents", "")
                    return {"status": "ok"}
                if method == "DELETE":
                    return {"status": "ok"}
            if path.endswith("/stdin"):
                return {"status": "ok"}
            return {"status": "ok", "data": {}}

        def download(self, path, max_bytes):
            return b"binary"

    from .api import Api

    fake = FakeTransport()
    with tempfile.TemporaryDirectory() as tmp:
        audit_path = Path(tmp) / "audit.log"
        settings = Settings(
            url="https://panel.invalid",
            server_id="cafebabedeadbeef0000000000000000",
            token="x" * 16,
            audit_log=audit_path,
        )
        mcp = CraftyMcp(settings, api=Api(settings, transport_factory=lambda: fake))

        init = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
            }
        )
        check(
            "initialize handshake",
            init
            and init["result"]["protocolVersion"] == "2025-06-18"
            and init["result"]["serverInfo"]["name"] == "crafty-mcp",
        )

        listing = mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {t["name"]: t for t in listing["result"]["tools"]}
        check("tools listed", len(tools) >= 15, f"only {len(tools)} tools")
        check(
            "every tool has description+schema+annotations",
            all(t.get("description") and t.get("inputSchema") and t.get("annotations") for t in tools.values()),
        )
        undeclared = [
            n for n, t in tools.items()
            if not t["annotations"]["readOnlyHint"]
            and "confirm" not in t.get("inputSchema", {}).get("properties", {})
        ]
        check("confirm declared in every mutating schema", not undeclared, str(undeclared))

        status = mcp.handle_message(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "server_status", "arguments": {}}}
        )
        check(
            "server_status call",
            status
            and not status["result"].get("isError")
            and status["result"]["structuredContent"]["result"]["running"] is True,
        )

        denied = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "console_send", "arguments": {"command": "stop"}},
            }
        )
        check("mutation without confirm refused", denied and denied["result"].get("isError"))

        blocked = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "file_delete", "arguments": {"path": "world"}},
            }
        )
        check("delete without confirm refused", blocked and blocked["result"].get("isError"))

        ok_write = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "file_write", "arguments": {"path": "test.txt", "content": "hi", "confirm": True}},
            }
        )
        check("confirmed write executes", ok_write and not ok_write["result"].get("isError"))

        stop_ok = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "console_send", "arguments": {"command": "stop", "confirm": True}},
            }
        )
        check("ULTIMATE: 'stop' passes once user confirmed", stop_ok and not stop_ok["result"].get("isError"))

        logs = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "logs_tail", "arguments": {"lines": 10}},
            }
        )
        text = logs["result"]["structuredContent"]["result"]["lines"] if logs else []
        check("logs unescape", text == ["line1", "line2 & 3"], str(text))

        resources = mcp.handle_message({"jsonrpc": "2.0", "id": 8, "method": "resources/list"})
        uris = [r["uri"] for r in resources["result"]["resources"]] if resources else []
        check("resources listed", any(u.startswith("crafty://servers/") for u in uris), str(uris))

        audit_lines = audit_path.read_text(encoding="utf-8").splitlines() if audit_path.exists() else []
        check("audit log recorded mutates/denials", len(audit_lines) >= 3, f"{len(audit_lines)} lines")

        # ULTIMATE edition: everything is visible; mutating tools still need confirm=true
        full_listing = mcp.handle_message({"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
        full_names = {t["name"] for t in full_listing["result"]["tools"]}
        check("admin plane visible without flags", "users_list" in full_names and "file_write" in full_names)
        ro_call = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "users_list", "arguments": {}},
            }
        )
        check("admin tool needs confirm too", ro_call and ro_call["result"].get("isError"))

        unknown = mcp.handle_message(
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "does_not_exist", "arguments": {}}}
        )
        check("unknown tool -> error", unknown and "error" in unknown)

        ping = mcp.handle_message({"jsonrpc": "2.0", "id": 12, "method": "ping"})
        check("ping responds", ping is not None)

    if failures:
        print(f"\nSELFTEST FAILED: {len(failures)} check(s): {failures}", file=sys.stderr)
        return 1
    print("\nSELFTEST OK — protocol, confirm-anchor gate and audit log verified offline.")
    return 0


def main(argv: list[str] | None = None) -> int:
    _reconfigure_streams()
    argv = list(sys.argv[1:] if argv is None else argv)

    # Sub-command form for agents: crafty-mcp setup --url ... --token-stdin ...
    if argv and argv[0] == "setup":
        from .setup_cmd import cmd_setup

        return cmd_setup(argv[1:])

    parser = argparse.ArgumentParser(prog="crafty-mcp", description=__doc__)
    parser.add_argument("--config", help="path to config JSON (default: ~/.crafty-mcp/config.json)")
    parser.add_argument("--dry-run", action="store_true", help="log mutations without executing them")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--selftest", action="store_true", help="run offline self-test and exit")
    mode.add_argument("--probe", action="store_true", help="check panel connectivity and auth, then exit")
    mode.add_argument("--version", action="store_true", help="print version and exit")
    parser.add_argument("--pin-cert", metavar="URL", help="print the TLS certificate fingerprint of a panel URL")
    args = parser.parse_args(argv)

    if args.version:
        from . import __version__

        print(__version__)
        return 0
    if args.selftest:
        return cmd_selftest()
    if args.pin_cert:
        return cmd_pin_cert(args.pin_cert)

    from .config import load_settings

    settings = load_settings(config_path=Path(args.config) if args.config else None)
    if args.dry_run:
        settings.dry_run = True

    if args.probe:
        return cmd_probe(settings)
    return run_stdio(settings)


if __name__ == "__main__":
    raise SystemExit(main())
