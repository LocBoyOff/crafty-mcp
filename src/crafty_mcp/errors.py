"""Sanitized error taxonomy.

Messages raised here are safe to show to an AI agent: they never contain the
API token, local filesystem paths of the host machine, or stack traces.
"""

from __future__ import annotations


class CraftyError(Exception):
    """Base class for all expected failures."""

    category = "internal"
    hint: str | None = None

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message[:500]

    def as_payload(self) -> dict:
        payload = {"error": self.category, "message": self.message}
        if self.hint:
            payload["hint"] = self.hint
        return payload


class ConfigError(CraftyError):
    """Missing or invalid local configuration (URL, token, server id)."""

    category = "config"
    hint = "Set CRAFTY_URL / CRAFTY_SERVER_ID / CRAFTY_TOKEN or point CRAFTY_MCP_CONFIG at a config file."


class AuthError(CraftyError):
    """The panel rejected the API key or its permissions are insufficient."""

    category = "auth"
    hint = "Check that the API key is valid, not expired, and has permission for this operation."


class NetworkError(CraftyError):
    """TLS, DNS, timeout or connectivity problem reaching the panel."""

    category = "network"
    hint = "Verify the panel URL is reachable and the certificate fingerprint (if pinned) still matches."


class ValidationError(CraftyError):
    """Bad tool arguments or a path/command refused by a safety guard."""

    category = "validation"


class PolicyError(CraftyError):
    """A guardrail (read-only mode, confirm gate, denylist) refused the call."""

    category = "policy"


class ServerError(CraftyError):
    """The panel itself reported an error (HTTP >= 400 or status:error body)."""

    category = "server"


def excerpt(value, limit: int = 400) -> str:
    """Compact, length-capped rendering of an arbitrary JSON value."""
    import json

    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:  # pragma: no cover - defensive
        text = str(value)
    text = " ".join(text.split())
    return text[:limit]
