"""Offline tests for the agent-oriented setup flow helpers."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from crafty_mcp.setup_cmd import (  # noqa: E402
    _merge_json,
    codex_toml_block,
    launcher_command,
    select_server,
    toml_string,
)

SERVERS = [
    {"server_id": "id-one", "server_name": "Alpha"},
    {"server_id": "id-two", "server_name": "Beta Test"},
]


class SelectServerTests(unittest.TestCase):
    def test_single_server_auto(self):
        chosen, problem = select_server([SERVERS[0]], None, None)
        self.assertIsNone(problem)
        self.assertEqual(chosen["server_id"], "id-one")

    def test_explicit_id(self):
        chosen, problem = select_server(SERVERS, "id-two", None)
        self.assertEqual(chosen["server_id"], "id-two")
        self.assertIsNone(problem)

    def test_unknown_id_reports(self):
        chosen, problem = select_server(SERVERS, "nope", None)
        self.assertIsNone(chosen)
        self.assertIn("error", problem)

    def test_name_match_case_insensitive(self):
        chosen, problem = select_server(SERVERS, None, "beta")
        self.assertEqual(chosen["server_id"], "id-two")
        self.assertIsNone(problem)

    def test_ambiguous_returns_candidates(self):
        servers = SERVERS + [{"server_id": "id-three", "server_name": "alpha clone"}]
        chosen, problem = select_server(servers, None, "alpha")
        self.assertIsNone(chosen)
        self.assertEqual(len(problem["candidates"]), 2)

    def test_multiple_servers_needs_choice(self):
        chosen, problem = select_server(SERVERS, None, None)
        self.assertIsNone(chosen)
        self.assertEqual(len(problem["candidates"]), 2)


class CodexTomlTests(unittest.TestCase):
    def test_block_format(self):
        block = codex_toml_block(["C:\\py\\python.exe", "-m", "crafty_mcp"], {"PYTHONPATH": "C:\\src"})
        self.assertIn("[mcp_servers.crafty]", block)
        self.assertIn('command = "C:\\\\py\\\\python.exe"', block)
        self.assertIn('args = ["-m", "crafty_mcp"]', block)
        self.assertIn('"PYTHONPATH" = "C:\\\\src"', block)

    def test_toml_string_escapes(self):
        self.assertEqual(toml_string('a"b\\c'), '"a\\"b\\\\c"')


class MergeJsonTests(unittest.TestCase):
    def test_merge_preserves_other_keys_and_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cfg.json"
            path.write_text(json.dumps({"keep": 1, "mcp": {"servers": {"old": {"type": "remote"}}}}), encoding="utf-8")
            status = _merge_json(path, ["mcp", "servers"], "crafty", {"type": "local", "command": ["x"]})
            self.assertIn("registered", status)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["keep"], 1)
            self.assertIn("old", data["mcp"]["servers"])
            self.assertEqual(data["mcp"]["servers"]["crafty"]["command"], ["x"])
            backups = [p.name for p in Path(tmp).iterdir() if ".bak-crafty-" in p.name]
            self.assertEqual(len(backups), 1)

    def test_merge_creates_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "new.json"
            _merge_json(path, ["mcpServers"], "crafty", {"command": "c"})
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["mcpServers"]["crafty"]["command"], "c")

    def test_invalid_json_is_skipped_not_destroyed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            status = _merge_json(path, ["mcp", "servers"], "crafty", {})
            self.assertTrue(status.startswith("skipped"))
            self.assertEqual(path.read_text(encoding="utf-8"), "{not json")


class LauncherTests(unittest.TestCase):
    def test_launcher_is_list_of_strings(self):
        command, env = launcher_command()
        self.assertIsInstance(command, list)
        self.assertTrue(command)
        self.assertIsInstance(env, dict)


if __name__ == "__main__":
    unittest.main(verbosity=2)
