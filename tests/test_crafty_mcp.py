"""Offline tests for crafty-mcp. Run: python -m unittest discover -s tests -v"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from crafty_mcp.api import Api, remote_path  # noqa: E402
from crafty_mcp.config import Settings, load_settings  # noqa: E402
from crafty_mcp.errors import ValidationError  # noqa: E402
from crafty_mcp.mcp_server import CraftyMcp  # noqa: E402


class FakeTransport:
    def __init__(self):
        self.calls = []
        self.written = None  # emulates the panel storing our last write

    def request(self, method, path, *, json_body=None, raw_body=None, headers=None, **kw):
        self.calls.append((method, path, json_body, raw_body))
        if path == "/api/v2/servers":
            return {"status": "ok", "data": [{"server_id": TEST_SERVER_ID, "server_name": "Fake"}]}
        if path.endswith("/stats"):
            return {"status": "ok", "data": {"running": True, "server_icon": "x"}}
        if path.endswith("/logs"):
            return {"status": "ok", "data": ["a", "b &amp; c", "d"]}
        if path.endswith("/files") and method == "POST":
            content = self.written if self.written is not None else "old text"
            return {"status": "ok", "data": {"content": content, "attributes": {"modified_epoch": 7}}}
        if path.endswith("/files") and method == "PATCH":
            self.written = (json_body or {}).get("contents", "")
            return {"status": "ok"}
        if path.endswith("/stdin"):
            return {"status": "ok"}
        if path.endswith("/action/start_server"):
            return {"status": "ok"}
        return {"status": "ok", "data": {}}

    def download(self, path, max_bytes):
        self.calls.append(("DOWNLOAD", path))
        return b"\x00\x01binary"


TEST_SERVER_ID = "cafebabedeadbeef0000000000000000"


def make_server(**overrides):
    tmp = tempfile.mkdtemp()
    defaults = dict(
        url="https://panel.invalid",
        server_id=TEST_SERVER_ID,
        token="t" * 16,
        audit_log=Path(tmp) / "audit.log",
    )
    defaults.update(overrides)
    settings = Settings(**defaults)
    fake = FakeTransport()
    api = Api(settings, transport_factory=lambda: fake)
    return CraftyMcp(settings, api=api), fake, settings


def call(mcp, tool, arguments=None, msg_id=1):
    resp = mcp.handle_message(
        {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": {"name": tool, "arguments": arguments or {}}}
    )
    return resp["result"]


class ProtocolTests(unittest.TestCase):
    def test_initialize_negotiation(self):
        mcp, _, _ = make_server()
        for version in ("2025-06-18", "2024-11-05"):
            resp = mcp.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": version}}
            )
            self.assertEqual(resp["result"]["protocolVersion"], version)
        resp = mcp.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1996-01-01"}}
        )
        self.assertEqual(resp["result"]["protocolVersion"], "2025-06-18")

    def test_unknown_method_and_notification(self):
        mcp, _, _ = make_server()
        resp = mcp.handle_message({"jsonrpc": "2.0", "id": 5, "method": "bogus/method"})
        self.assertEqual(resp["error"]["code"], -32601)
        self.assertIsNone(mcp.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_confirm_declared_in_every_mutating_schema(self):
        """Regression: strict MCP clients strip args missing from inputSchema;
        if 'confirm' is not declared, the gate can never be satisfied end-to-end."""
        mcp, _, _ = make_server()
        for tool in mcp.tools_list()["tools"]:
            mutating = not tool["annotations"]["readOnlyHint"]
            props = tool["inputSchema"].get("properties", {})
            if mutating:
                self.assertIn("confirm", props, tool["name"])
                self.assertFalse(tool["inputSchema"].get("additionalProperties", True), tool["name"])
            else:
                self.assertNotIn("confirm", props, tool["name"])

    def test_tools_have_schemas_and_annotations(self):
        mcp, _, _ = make_server()
        tools = mcp.tools_list()["tools"]
        self.assertGreaterEqual(len(tools), 15)
        for tool in tools:
            self.assertTrue(tool["description"])
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertIn("additionalProperties", schema)
            for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                self.assertIn(key, tool["annotations"])

    def test_read_tool_roundtrip(self):
        mcp, fake, _ = make_server()
        result = call(mcp, "server_status")
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["result"], {"running": True})
        self.assertTrue(any(p.endswith("/stats") for _, p, *_ in [(c[0], c[1]) for c in fake.calls]))

    def test_logs_unescape_and_filter(self):
        mcp, _, _ = make_server()
        result = call(mcp, "logs_tail", {"lines": 10})
        self.assertEqual(result["structuredContent"]["result"]["lines"], ["a", "b & c", "d"])
        result = call(mcp, "logs_tail", {"lines": 10, "filter": "^b"})
        self.assertEqual(result["structuredContent"]["result"]["lines"], ["b & c"])

    def test_invalid_regex_is_validation_error(self):
        mcp, _, _ = make_server()
        result = call(mcp, "logs_tail", {"lines": 10, "filter": "[invalid"})
        self.assertTrue(result["isError"])
        self.assertIn("validation", result["content"][0]["text"])


class GuardrailTests(unittest.TestCase):
    """ULTIMATE edition model: everything visible, reads free, mutations bound
    to ONE explicit user 'yes' via the confirm=true argument."""

    def test_everything_visible(self):
        mcp, _, _ = make_server()
        names = {t["name"] for t in mcp.tools_list()["tools"]}
        self.assertIn("server_status", names)
        self.assertIn("file_write", names)
        self.assertIn("users_list", names)      # admin plane visible by design
        self.assertIn("server_delete", names)

    def test_mutations_need_confirm_anchor(self):
        mcp, _, _ = make_server()
        result = call(mcp, "file_write", {"path": "x.txt", "content": "hi"})
        self.assertTrue(result["isError"])
        self.assertIn("confirm=true", result["content"][0]["text"])
        result = call(mcp, "file_write", {"path": "x.txt", "content": "hi", "confirm": True})
        self.assertFalse(result["isError"])

    def test_danger_tools_same_single_gate(self):
        mcp, _, _ = make_server()
        result = call(mcp, "server_start", {})
        self.assertTrue(result["isError"])
        result = call(mcp, "server_start", {"confirm": True})
        self.assertFalse(result["isError"])

    def test_stop_allowed_once_confirmed_no_denylist(self):
        mcp, fake, settings = make_server()
        refused = call(mcp, "console_send", {"command": "stop"})
        self.assertTrue(refused["isError"])
        accepted = call(mcp, "console_send", {"command": "stop", "confirm": True})
        self.assertFalse(accepted["isError"])
        self.assertTrue(any(c[1].endswith("/stdin") for c in fake.calls))
        entries = [json.loads(line) for line in settings.audit_log.read_text(encoding="utf-8").splitlines()]
        outcomes = {(e["tool"], e["outcome"]) for e in entries}
        self.assertIn(("console_send", "denied_no_confirm"), outcomes)
        self.assertIn(("console_send", "ok"), outcomes)

    def test_reads_run_free(self):
        mcp, _, _ = make_server()
        result = call(mcp, "server_status", {})   # no confirm needed
        self.assertFalse(result["isError"])
        result = call(mcp, "metrics", {"scope": "host"})
        self.assertFalse(result["isError"])

    def test_dry_run_does_not_call_panel(self):
        mcp, fake, settings = make_server(dry_run=True)
        before = len(fake.calls)
        result = call(mcp, "file_write", {"path": "x.txt", "content": "hi", "confirm": True})
        self.assertTrue(result["structuredContent"]["dry_run"])
        self.assertEqual(len(fake.calls), before)
        audit = settings.audit_log.read_text(encoding="utf-8")
        self.assertIn("dry_run", audit)

    def test_audit_records_successful_mutate(self):
        mcp, _, settings = make_server()
        call(mcp, "server_start", {"confirm": True})
        entries = [json.loads(line) for line in settings.audit_log.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(e["tool"] == "server_start" and e["outcome"] == "ok" for e in entries))

    def test_read_calls_are_audited_too(self):
        mcp, _, settings = make_server()
        call(mcp, "server_status", {})
        entries = [json.loads(line) for line in settings.audit_log.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(
            any(e["tool"] == "server_status" and e["tier"] == "read" and e["outcome"] == "ok" for e in entries)
        )


class ApiUnitTests(unittest.TestCase):
    def test_remote_path_traversal_refused(self):
        for bad in ("../etc/passwd", "/absolute/path", "a\\b", "a\x00b", "./../../x"):
            with self.assertRaises(ValidationError, msg=bad):
                remote_path(bad)
        self.assertEqual(remote_path("plugins/MyPlugin.jar"), "plugins/MyPlugin.jar")
        self.assertEqual(remote_path(".", allow_root=True), ".")

    def test_transport_path_guard(self):
        from crafty_mcp.transport import Transport

        t = Transport("https://panel.invalid", "token")
        with self.assertRaises(ValidationError):
            t._check_path("/api/../secret")
        with self.assertRaises(ValidationError):
            t._check_path("/api/v2/x\r\nInjection: 1")

    def test_origin_validation(self):
        from crafty_mcp.errors import ConfigError
        from crafty_mcp.transport import split_origin

        with self.assertRaises(ConfigError):
            split_origin("http://panel.example.com")
        with self.assertRaises(ConfigError):
            split_origin("https://user:pass@panel.example.com")

    def test_config_env_override(self):
        env = {
            "CRAFTY_URL": "https://env.example.com/",
            "CRAFTY_TOKEN": "envtoken",
            "CRAFTY_MCP_DRY_RUN": "1",
        }
        missing = Path(tempfile.mkdtemp()) / "nope.json"
        settings = load_settings(env=env, config_path=missing)
        self.assertEqual(settings.url, "https://env.example.com")
        self.assertTrue(settings.dry_run)
        self.assertEqual(settings.token, "envtoken")
        # ULTIMATE edition: audit trail is on by default
        self.assertIsNotNone(settings.audit_log)

    def test_file_download_base64(self):
        mcp, _, _ = make_server()
        result = call(mcp, "file_download", {"path": "plugins/x.jar"})
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["result"]["bytes"], 8)

    def test_file_upload_posts_raw_bytes(self):
        import tempfile
        from pathlib import Path as P

        mcp, fake, _ = make_server()
        with tempfile.TemporaryDirectory() as tmp:
            local = P(tmp) / "plugin.txt"
            local.write_bytes(b"data")
            result = mcp.api.file_upload(local, ".", overwrite=False)
        uploads = [c for c in fake.calls if c[1].endswith("/files/upload")]
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0][3], b"data")  # raw_body
        self.assertEqual(result["bytes"], 4)

    def test_traceback_bodies_are_sanitized(self):
        from crafty_mcp.transport import Transport

        dirty = ('Traceback (most recent call last):\n'
                 '  File "/var/opt/minecraft/crafty/.venv/lib/tornado/web.py", line 2002\n'
                 'TypeError: get() missing 1 required positional argument: \'task_id\'')
        clean = Transport.sanitize_error_body(dirty)
        self.assertNotIn("/var/opt", clean)
        self.assertIn("final exception", clean)
        self.assertIn("TypeError", clean)

    def test_admin_tools_visible_and_confirm_gated(self):
        mcp, _, _ = make_server()
        names = {t["name"] for t in mcp.tools_list()["tools"]}
        self.assertIn("users_list", names)          # admin plane is visible by design
        self.assertIn("server_delete", names)
        result = call(mcp, "users_list")            # no confirm -> refused
        self.assertTrue(result["isError"])
        self.assertIn("confirm", result["content"][0]["text"])
        result = call(mcp, "users_list", {"confirm": True})
        self.assertFalse(result["isError"])
        result = call(mcp, "roles_list", {})        # same single anchor for every tier
        self.assertTrue(result["isError"])

    def test_admin_tool_audited(self):
        mcp, _, settings = make_server()
        call(mcp, "user_get", {"user_id": "7", "confirm": True})
        entries = [json.loads(line) for line in settings.audit_log.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(e["tool"] == "user_get" and e["tier"] == "admin" and e["outcome"] == "ok" for e in entries))

    def test_metrics_parser_and_scope_paths(self):
        from crafty_mcp.api import Api

        sample = ("# HELP CPU_Usage The CPU usage\n# TYPE CPU_Usage gauge\nCPU_Usage 1.5\n"
                  'Mem_Usage{server_id="x"} 70.0\nbroken line\n')
        parsed = Api.parse_prometheus(sample)
        self.assertEqual(parsed["CPU_Usage"], 1.5)
        self.assertEqual(parsed["Mem_Usage"], 70.0)
        self.assertNotIn("broken", str(parsed))

        mcp, fake, _ = make_server()
        result = call(mcp, "metrics", {"scope": "host"})
        self.assertFalse(result["isError"])
        self.assertTrue(any(c[1] == "/metrics/host" for c in fake.calls))

    def test_panel_config_patch_whitelist(self):
        mcp, fake, _ = make_server()
        result = call(mcp, "panel_config_patch", {"fields": {"max_log_lines": 5000, "evil": 1}, "confirm": True})
        self.assertFalse(result["isError"])
        patches = [c for c in fake.calls if c[0] == "PATCH" and c[1].endswith("/crafty/config")]
        self.assertEqual(len(patches), 1)
        self.assertEqual(set(patches[0][2]), {"max_log_lines"})
        self.assertEqual(result["structuredContent"]["result"]["rejected_fields"], ["evil"])

    def test_tasks_list_stub_returns_friendly_error(self):
        from crafty_mcp.api import Api
        from crafty_mcp.errors import ServerError

        class StubbornTransport:
            def request(self, method, path, **kw):
                raise ServerError("Crafty HTTP 500: panel internal error (final exception): "
                                  "TypeError: get() missing 1 required positional argument: 'task_id'")

            def download(self, path, max_bytes):
                return b""

        settings = Settings(url="https://panel.invalid", server_id="cafebabedeadbeef0000000000000000", token="t" * 16)
        api = Api(settings, transport_factory=lambda: StubbornTransport())
        with self.assertRaises(ServerError) as ctx:
            api.tasks_list()
        self.assertIn("does not implement task listing", ctx.exception.message)
        self.assertIsNotNone(ctx.exception.hint)

    def test_task_update_whitelist_and_cron(self):
        from crafty_mcp.errors import ValidationError

        mcp, fake, _ = make_server()
        api = mcp.api
        result = api.task_update("42", {"enabled": False, "command": "say hi", "bogus_field": 1})
        patches = [c for c in fake.calls if c[0] == "PATCH" and c[1].endswith("/tasks/42")]
        self.assertEqual(len(patches), 1)
        sent = patches[0][2]
        self.assertEqual(set(sent), {"enabled", "command"})
        self.assertEqual(result["rejected_fields"], ["bogus_field"])

        with self.assertRaises(ValidationError):
            api.task_update("42", {"cron_string": "not a cron"})
        with self.assertRaises(ValidationError):
            api.task_update("42", {})
        with self.assertRaises(ValidationError):
            api.task_update("../etc", {"enabled": True})

    def test_webhook_create_validation_and_masking(self):
        from crafty_mcp.errors import ValidationError

        mcp, fake, _ = make_server()
        api = mcp.api
        # bad provider / url are refused before touching the panel
        with self.assertRaises(ValidationError):
            api.webhook_create(webhook_type="Telegram", name="x", url="https://ok.example.com/hook")
        with self.assertRaises(ValidationError):
            api.webhook_create(webhook_type="Discord", name="x", url="ftp://nope")
        result = api.webhook_create(webhook_type="Discord", name="alerts",
                                    url="https://discord.example.com/api/webhooks/TOKEN/xyz")
        posts = [c for c in fake.calls if c[0] == "POST" and c[1].endswith("/webhook")]
        self.assertEqual(len(posts), 1)
        sent = posts[0][2]
        self.assertEqual(set(sent), set(api.WEBHOOK_FIELDS))  # full schema body (panel wants >=7 props)
        self.assertNotIn("TOKEN", json.dumps(result))          # url token must not leak into output
        self.assertIn("url_host", result)

    def test_webhook_update_and_delete_routing(self):
        from crafty_mcp.errors import ValidationError

        mcp, fake, _ = make_server()
        api = mcp.api
        result = api.webhook_update("77", {"enabled": False, "nonsense": 1})
        patches = [c for c in fake.calls if c[0] == "PATCH" and c[1].endswith("/webhook/77")]
        self.assertEqual(len(patches), 1)
        self.assertEqual(set(patches[0][2]), {"enabled"})
        self.assertEqual(result["rejected_fields"], ["nonsense"])
        with self.assertRaises(ValidationError):
            api.webhook_update("../x", {"enabled": True})
        api.webhook_delete("77")
        deletes = [c for c in fake.calls if c[0] == "DELETE" and c[1].endswith("/webhook/77")]
        self.assertEqual(len(deletes), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
