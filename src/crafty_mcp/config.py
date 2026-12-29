"""Configuration loading: JSON config file + environment overrides.

Resolution order (later wins):
  1. defaults
  2. config file (CRAFTY_MCP_CONFIG env, else ~/.crafty-mcp/config.json)
  3. environment variables: CRAFTY_URL, CRAFTY_SERVER_ID, CRAFTY_TOKEN,
     CRAFTY_FINGERPRINT, CRAFTY_MCP_READONLY, CRAFTY_MCP_ALLOW_WRITE,
     CRAFTY_MCP_DRY_RUN, CRAFTY_MCP_AUDIT_LOG

Cross-platform on purpose: the token comes from the environment or the local
config file. There is no platform-specific keychain requirement.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ConfigError

TRUTHY = {"1", "true", "yes", "on"}
FALSY = {"0", "false", "no", "off", ""}


def _bool(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in TRUTHY:
        return True
    if text in FALSY:
        return False
    raise ConfigError(f"Cannot interpret {value!r} as a boolean flag")


def _expand(path_text: str) -> Path:
    return Path(path_text).expanduser()


@dataclass
class Settings:
    url: str | None = None
    server_id: str | None = None
    token: str | None = None
    fingerprint: str | None = None  # optional SHA-256 pin of the panel TLS cert
    readonly: bool = False
    allow_write: bool = False
    dry_run: bool = False
    audit_log: Path | None = None
    backups_dir: Path | None = None
    http_timeout: float = 25.0
    max_read_bytes: int = 2_000_000
    max_download_bytes: int = 8 * 1024 * 1024
    max_upload_bytes: int = 64 * 1024 * 1024
    denylist: list[str] = field(default_factory=list)

    def require_url(self) -> str:
        if not self.url:
            raise ConfigError("No Crafty panel URL configured")
        return self.url

    def require_token(self) -> str:
        if not self.token:
            raise ConfigError("No Crafty API key configured (CRAFTY_TOKEN or config file 'token')")
        return self.token

    def masked_summary(self) -> dict:
        """Non-secret overview suitable for tool output and logs."""
        host = ""
        if self.url:
            from urllib.parse import urlsplit

            parsed = urlsplit(self.url)
            host = f"{parsed.hostname}:{parsed.port}" if parsed.port else (parsed.hostname or "")
        return {
            "panel_host": host or None,
            "default_server_id": self.server_id,
            "token_configured": bool(self.token),
            "certificate_pinned": bool(self.fingerprint),
            "readonly": self.readonly,
            "allow_write": self.allow_write,
            "dry_run": self.dry_run,
            "audit_log": str(self.audit_log) if self.audit_log else None,
        }


def default_config_path() -> Path:
    override = os.environ.get("CRAFTY_MCP_CONFIG")
    if override:
        return _expand(override)
    return Path.home() / ".crafty-mcp" / "config.json"


def load_settings(env: dict | None = None, config_path: Path | None = None) -> Settings:
    env = env if env is not None else dict(os.environ)
    settings = Settings()

    path = config_path or default_config_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            raise ConfigError(f"Config file {path} is not readable JSON: {err}") from err
        if not isinstance(data, dict):
            raise ConfigError("Config file must contain a JSON object")
        settings.url = data.get("url") or settings.url
        settings.server_id = data.get("server_id") or settings.server_id
        settings.token = data.get("token") or settings.token
        settings.fingerprint = (data.get("certificate_sha256") or data.get("fingerprint") or "").strip().lower() or None
        settings.readonly = _bool(data.get("readonly"), False)
        settings.allow_write = _bool(data.get("allow_write"), False)
        settings.dry_run = _bool(data.get("dry_run"), False)
        timeouts = data.get("timeouts") or {}
        if isinstance(timeouts, dict) and timeouts.get("http"):
            settings.http_timeout = float(timeouts["http"])
        limits = data.get("limits") or {}
        if isinstance(limits, dict):
            if limits.get("max_read_bytes"):
                settings.max_read_bytes = int(limits["max_read_bytes"])
            if limits.get("max_download_bytes"):
                settings.max_download_bytes = int(limits["max_download_bytes"])
            if limits.get("max_upload_bytes"):
                settings.max_upload_bytes = int(limits["max_upload_bytes"])
        if data.get("audit_log"):
            settings.audit_log = _expand(str(data["audit_log"]))
        if data.get("backups_dir"):
            settings.backups_dir = _expand(str(data["backups_dir"]))
        if isinstance(data.get("denylist"), list):
            settings.denylist = [str(p) for p in data["denylist"]]

    # Environment overrides (highest priority).
    if env.get("CRAFTY_URL"):
        settings.url = env["CRAFTY_URL"].strip().rstrip("/")
    if env.get("CRAFTY_SERVER_ID"):
        settings.server_id = env["CRAFTY_SERVER_ID"].strip()
    if env.get("CRAFTY_TOKEN"):
        settings.token = env["CRAFTY_TOKEN"].strip()
    if env.get("CRAFTY_FINGERPRINT"):
        settings.fingerprint = env["CRAFTY_FINGERPRINT"].strip().lower()
    if "CRAFTY_MCP_READONLY" in env:
        settings.readonly = _bool(env["CRAFTY_MCP_READONLY"], settings.readonly)
    if "CRAFTY_MCP_ALLOW_WRITE" in env:
        settings.allow_write = _bool(env["CRAFTY_MCP_ALLOW_WRITE"], settings.allow_write)
    if "CRAFTY_MCP_DRY_RUN" in env:
        settings.dry_run = _bool(env["CRAFTY_MCP_DRY_RUN"], settings.dry_run)
    if env.get("CRAFTY_MCP_AUDIT_LOG"):
        settings.audit_log = _expand(env["CRAFTY_MCP_AUDIT_LOG"])

    if settings.url:
        settings.url = settings.url.rstrip("/")
    if settings.fingerprint:
        settings.fingerprint = settings.fingerprint.replace(":", "").lower()
    return settings
