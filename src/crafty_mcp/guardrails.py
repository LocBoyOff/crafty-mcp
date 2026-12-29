"""Audit logging + the single ULTIMATE-edition gate.

There are deliberately no configuration-gated feature levels: every tool is
visible and callable at any time. Accountability comes from three cheap things:

  * ONE mechanical anchor — mutating calls (write/danger/admin tiers) must carry
    `confirm: true`, which the agent sets only after an explicit 'yes' from the
    user for THAT specific call. One confirmation covers exactly one invocation,
    so a single chat 'yes' cannot be stretched across a batch;
  * an append-only JSONL audit log, ON by default (~/.crafty-mcp/audit.log):
    every call leaves a trace (timestamp, tool, tier, server id, args hash,
    outcome including denials and errors);
  * technical rails that prevent corruption rather than restrict freedom:
    path guards, size caps, verified writes with local backups, TLS pinning,
    sanitized error messages.

Tier labels (read/write/danger/admin) survive purely as metadata for MCP
annotations and audit entries.
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone

from .errors import PolicyError


class Guardrails:
    def __init__(self, settings):
        self.settings = settings

    def filter_tool_names(self, names, tiers: dict | None = None) -> list:
        """ULTIMATE edition: nothing is hidden."""
        return list(names)

    # -- the single gate -------------------------------------------------------------

    def check_confirm(self, tool: str, tier: str, args: dict) -> None:
        """Mutating tools require confirm=true bound to ONE call."""
        if tier == "read":
            return
        if not bool(args.get("confirm")):
            raise PolicyError(
                f"'{tool}' changes state. Ask the user for an explicit 'yes' for THIS action, "
                "then repeat the call with confirm=true. One confirmation covers exactly one call."
            )

    # -- audit -----------------------------------------------------------------------

    def audit(self, tool: str, tier: str, args: dict, outcome: str, detail: str | None = None) -> None:
        path = self.settings.audit_log
        if path is None:
            return
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tool": tool,
            "tier": tier,
            "server_id": args.get("server_id"),
            "confirm": bool(args.get("confirm")),
            "outcome": outcome,
            "args_sha256": hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:16],
        }
        if detail:
            entry["detail"] = detail[:200]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as err:  # never fail a tool call because of logging
            print(f"[crafty-mcp] audit log write failed: {err}", file=sys.stderr)
