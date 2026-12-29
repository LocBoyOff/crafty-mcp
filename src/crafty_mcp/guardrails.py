"""Guardrails: read-only kill switch, confirm gates, console denylist, audit log.

Tiers:
  read   — always allowed;
  write  — requires confirm=true in the call OR CRAFTY_MCP_ALLOW_WRITE=1;
  danger — requires BOTH allow-write AND confirm=true, plus (for console
           commands) the denylist check.

Every write/danger call appends one JSONL line to the audit log, including
calls that were denied or executed in dry-run mode.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone

from .errors import PolicyError

# Commands that are dangerous even on a hobby server: they stop/restart the
# game process or change access control. Case-insensitive, anchored at start.
DEFAULT_DENYLIST = (
    r"^\s*(stop|restart|reboot|end|abort)\b",
    r"^\s*(op|deop|ban|pardon|unban|whitelist|unwhitelist|allow|kick)\b",
    r"^\s*/",
)


def compile_denylist(patterns: list[str] | None) -> list[re.Pattern]:
    raw = list(patterns) if patterns else list(DEFAULT_DENYLIST)
    compiled = []
    for pattern in raw:
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error as err:
            raise PolicyError(f"Invalid denylist regex {pattern!r}: {err}") from err
    return compiled


def classify_console(command: str, denylist: list[re.Pattern]) -> str | None:
    """Return the matched denylist pattern text, or None if the command passes."""
    for rule in denylist:
        if rule.search(command):
            return rule.pattern
    return None


class Guardrails:
    def __init__(
        self, settings, readonly: bool | None = None, allow_write: bool | None = None,
        dry_run: bool | None = None,
    ):
        self.settings = settings
        self.readonly = settings.readonly if readonly is None else readonly
        self.allow_write = settings.allow_write if allow_write is None else allow_write
        self.dry_run = settings.dry_run if dry_run is None else dry_run
        self.denylist = compile_denylist(settings.denylist or None)

    # -- gating -------------------------------------------------------------------

    def filter_tool_names(self, names, tiers: dict) -> list:
        """Hide mutate tools in read-only mode. Admin-plane tools stay visible
        at all times (transparency first); they are gated by allow-write +
        confirm plus explicit user consent in the conversation."""
        if not self.readonly:
            return list(names)
        return [n for n in names if tiers.get(n) == "read"]

    def check(self, tool: str, tier: str, args: dict) -> None:
        if tier == "read":
            return
        if self.readonly:
            raise PolicyError(
                f"'{tool}' is disabled: the server runs in read-only mode (CRAFTY_MCP_READONLY=1 or config 'readonly')."
            )
        confirmed = bool(args.get("confirm"))
        if tier == "write":
            if not confirmed and not self.allow_write:
                raise PolicyError(
                    f"'{tool}' modifies server state. Retry with confirm=true "
                    "or start the server with CRAFTY_MCP_ALLOW_WRITE=1."
                )
        elif tier == "danger":
            if not self.allow_write:
                raise PolicyError(
                    f"'{tool}' is a dangerous operation. Start the server with CRAFTY_MCP_ALLOW_WRITE=1 to enable it."
                )
            if not confirmed:
                raise PolicyError(f"'{tool}' requires confirm=true.")
        elif tier == "admin":
            if not self.allow_write:
                raise PolicyError(
                    f"'{tool}' is an admin-plane operation (users/roles/panel config/server lifecycle "
                    "extremes). Start the server with CRAFTY_MCP_ALLOW_WRITE=1 to enable them."
                )
            if not confirmed:
                raise PolicyError(
                    f"'{tool}' requires confirm=true AND an explicit 'yes' from the user in the "
                    "conversation BEFORE the call. Never infer consent."
                )

    def check_console_command(self, command: str) -> None:
        matched = classify_console(command, self.denylist)
        if matched:
            raise PolicyError(
                f"Console command refused by the denylist (matched {matched!r}). "
                "Dangerous commands need an explicit operator decision; adjust the "
                "'denylist' config only if you understand the consequence."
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
            "dry_run": self.dry_run,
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
