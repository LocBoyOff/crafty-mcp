"""Domain operations against the Crafty panel API v2.

This layer knows nothing about MCP or CLI: pure functions of (settings, args)
returning plain JSON-serializable dicts. Endpoint map documented in
docs/api-map.md (based on the official OpenAPI spec plus the file-manager
endpoints which the panel exposes but does not document publicly).
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from .config import Settings
from .errors import ConfigError, ServerError, ValidationError
from .transport import Transport

SERVER_ACTIONS = ("start_server", "stop_server", "restart_server", "kill_server", "backup_server",
                  "clone_server", "update_executable")


def remote_path(path: str, *, allow_root: bool = False) -> str:
    """Validate a server-relative POSIX path; refuse traversal tricks."""
    if not isinstance(path, str) or not path:
        raise ValidationError("A path is required")
    if "\\" in path or "\x00" in path or any(ord(c) < 32 for c in path):
        raise ValidationError("Use a relative POSIX path inside the server directory")
    value = PurePosixPath(path.replace("\\", "/"))
    if value.is_absolute() or ".." in value.parts:
        raise ValidationError("Path must stay inside the server directory")
    normalized = str(value)
    if not allow_root and normalized == ".":
        raise ValidationError("An explicit file or subdirectory name is required")
    return normalized


class Api:
    def __init__(self, settings: Settings, transport_factory=None):
        self.settings = settings
        # Injectable for tests / offline self-test.
        self._transport_factory = transport_factory or (
            lambda: Transport(
                settings.require_url(),
                settings.require_token(),
                fingerprint=settings.fingerprint,
                timeout=settings.http_timeout,
            )
        )

    def _transport(self) -> Transport:
        return self._transport_factory()

    def server_id(self, given: str | None = None) -> str:
        sid = (given or self.settings.server_id or "").strip()
        if not sid:
            raise ConfigError("No server id given and none configured as default")
        if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid):
            raise ValidationError("server_id looks malformed; pass a UUID from server_list")
        return sid

    def _base(self, server_id: str | None = None) -> str:
        return f"/api/v2/servers/{self.server_id(server_id)}"

    # -- servers -------------------------------------------------------------------

    def list_servers(self) -> list:
        data = self._transport().request("GET", "/api/v2/servers")
        if isinstance(data, dict) and "data" in data:
            data = data["data"]
        return data if isinstance(data, list) else []

    def get_server(self, server_id: str | None = None) -> dict:
        result = self._transport().request("GET", self._base(server_id))
        return result.get("data", result) if isinstance(result, dict) else {"data": result}

    def stats(self, server_id: str | None = None) -> dict:
        result = self._transport().request("GET", self._base(server_id) + "/stats")
        data = result.get("data", result) if isinstance(result, dict) else {}
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if "icon" not in k.lower()}
        return data if isinstance(data, dict) else {"raw": data}

    def patch_server(self, server_id: str | None, fields: dict) -> dict:
        allowed = {"server_name"}
        clean = {k: v for k, v in fields.items() if k in allowed}
        rejected = sorted(set(fields) - allowed)
        if not clean:
            raise ValidationError(f"No patchable fields given; allowed: {sorted(allowed)}")
        result = self._transport().request("PATCH", self._base(server_id), json_body=clean)
        out = {"patched": sorted(clean), "response": result}
        if rejected:
            out["rejected_fields"] = rejected
        return out

    def action(self, action: str, server_id: str | None = None) -> dict:
        if action not in SERVER_ACTIONS:
            raise ValidationError(f"Unknown action {action!r}; allowed: {list(SERVER_ACTIONS)}")
        result = self._transport().request("POST", f"{self._base(server_id)}/action/{action}")
        return {
            "action": action,
            "accepted": True,
            "hint": "Poll server_status until the state changes.",
            "response": result,
        }

    def send_console(self, command: str, server_id: str | None = None) -> dict:
        if not isinstance(command, str) or not command.strip():
            raise ValidationError("A non-empty console command is required")
        if command.lstrip().startswith("/"):
            raise ValidationError("Do not include the leading slash in console commands")
        if len(command) > 2048:
            raise ValidationError("Console command too long (max 2048 characters)")
        result = self._transport().request(
            "POST",
            self._base(server_id) + "/stdin",
            raw_body=command.encode("utf-8"),
            headers={"Content-Type": "text/plain"},
        )
        return {
            "accepted": True,
            "note": "The panel accepted the command; execution on the game server is not confirmed by this response.",
            "hint": "Poll server_status or logs_tail to verify the effect.",
            "response": result,
        }

    # -- logs ------------------------------------------------------------------------

    def logs_tail(
        self,
        lines: int = 50,
        *,
        line_filter: str | None = None,
        html_unescape: bool = True,
        server_id: str | None = None,
    ) -> dict:
        if not 1 <= lines <= 5000:
            raise ValidationError("lines must be between 1 and 5000")
        pattern = None
        if line_filter:
            try:
                pattern = re.compile(line_filter)
            except re.error as err:
                raise ValidationError(f"Invalid filter regex: {err}") from err
        result = self._transport().request("GET", self._base(server_id) + "/logs")
        data = result.get("data", []) if isinstance(result, dict) else []
        if not isinstance(data, list):
            data = []
        selected = data[-lines:]
        if pattern:
            selected = [ln for ln in selected if pattern.search(ln)]
        if html_unescape:
            selected = [html.unescape(ln) for ln in selected]
        return {
            "lines": selected,
            "count": len(selected),
            "available": len(data),
            "truncated": len(data) > len(selected),
        }

    # -- files -------------------------------------------------------------------------

    def files_ls(self, path: str = ".", server_id: str | None = None) -> dict:
        target = remote_path(path, allow_root=True)
        result = self._transport().request("POST", self._base(server_id) + "/files", json_body={"path": target})
        data = result.get("data", {}) if isinstance(result, dict) else {}
        entries = []
        if isinstance(data, dict):
            for name, info in data.items():
                if name == "root_path":
                    continue  # panel-internal record with an absolute host path; never expose it
                entry = {"name": name}
                if isinstance(info, dict):
                    entry["is_dir"] = bool(info.get("dir", False))
                    entry["size"] = info.get("size")
                    entry["modified"] = info.get("modified")
                    perms = info.get("permissions")
                    if isinstance(perms, dict):
                        entry["can_write"] = bool(perms.get("can_write", False))
                entries.append(entry)
        entries.sort(key=lambda e: (not e.get("is_dir", False), str(e.get("name", "")).lower()))
        return {"path": target, "entries": entries, "count": len(entries)}

    def _file_read_raw(self, path: str, server_id: str | None) -> dict:
        result = self._transport().request("POST", self._base(server_id) + "/files", json_body={"path": path})
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, dict) or "content" not in data:
            raise ServerError("Panel did not return file content; the path may be a directory or binary")
        return data

    def file_read(
        self,
        path: str,
        *,
        offset: int = 0,
        max_bytes: int | None = None,
        encoding: str = "text",
        server_id: str | None = None,
    ) -> dict:
        target = remote_path(path)
        limit = max_bytes or self.settings.max_read_bytes
        if not 1 <= limit <= 10 * 1024 * 1024:
            raise ValidationError("max_bytes must be between 1 and 10485760")
        if offset < 0:
            raise ValidationError("offset must be >= 0")
        data = self._file_read_raw(target, server_id)
        content = str(data.get("content", ""))
        raw = content.encode("utf-8")
        chunk = raw[offset : offset + limit]
        out = {
            "path": target,
            "encoding": encoding,
            "total_bytes": len(raw),
            "offset": offset,
            "truncated": offset + limit < len(raw),
            "next_offset": offset + len(chunk) if offset + len(chunk) < len(raw) else None,
            "attributes": data.get("attributes"),
        }
        if encoding == "base64":
            out["content_b64"] = base64.b64encode(chunk).decode("ascii")
        else:
            out["content"] = chunk.decode("utf-8", "replace")
        return out

    def file_write(
        self,
        path: str,
        *,
        content: str | None = None,
        content_b64: str | None = None,
        verify: bool = True,
        server_id: str | None = None,
    ) -> dict:
        target = remote_path(path)
        if (content is None) == (content_b64 is None):
            raise ValidationError("Provide exactly one of 'content' or 'content_b64'")
        try:
            new_text = content if content is not None else base64.b64decode(content_b64, validate=True).decode("utf-8")
        except Exception as err:
            raise ValidationError(f"content_b64 is not valid base64/UTF-8: {err}") from err

        old = self._file_read_raw(target, server_id)
        backup_path = None
        if self.settings.backups_dir is not None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            backup_dir = self.settings.backups_dir / self.server_id(server_id)
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = backup_dir / (stamp + "-" + PurePosixPath(target).name)
            backup_path.write_text(str(old.get("content", "")), encoding="utf-8")

        epoch = (old.get("attributes") or {}).get("modified_epoch")
        body = {"path": target, "contents": new_text}
        if epoch is not None:
            body["modified_epoch"] = epoch  # optimistic concurrency control
        result = self._transport().request("PATCH", self._base(server_id) + "/files", json_body=body)

        verified = None
        if verify:
            actual = str(self._file_read_raw(target, server_id).get("content", ""))
            verified = actual == new_text
            if not verified:
                raise ServerError("File content verification failed after write; a local backup was kept")
        return {
            "path": target,
            "written_bytes": len(new_text.encode("utf-8")),
            "sha256": hashlib.sha256(new_text.encode("utf-8")).hexdigest(),
            "verified": verified,
            "local_backup": str(backup_path) if backup_path else None,
            "response": result,
        }

    def file_make(self, path: str, *, directory: bool, server_id: str | None = None) -> dict:
        target = remote_path(path)
        p = PurePosixPath(target)
        result = self._transport().request(
            "PUT",
            self._base(server_id) + "/files/create",
            json_body={"parent": str(p.parent), "name": p.name, "directory": directory},
        )
        return {"created": target, "directory": directory, "response": result}

    def files_move_or_copy(self, operation: str, path: str, target_dir: str, server_id: str | None = None) -> dict:
        if operation not in ("move", "copy"):
            raise ValidationError("operation must be 'move' or 'copy'")
        source = remote_path(path)
        target = remote_path(target_dir, allow_root=True)
        listing = self.files_ls(target, server_id=server_id)
        names = {str(e.get("name")) for e in listing["entries"]}
        if PurePosixPath(source).name in names:
            raise ValidationError("Destination already exists")
        result = self._transport().request(
            "POST",
            self._base(server_id) + "/files/" + operation,
            json_body={"file_system_objects": [{"source_path": source, "target_path": target}]},
        )
        return {"operation": operation, "source": source, "target_dir": target, "response": result}

    def file_rename(self, path: str, new_name: str, server_id: str | None = None) -> dict:
        source = remote_path(path)
        name = remote_path(new_name)
        if "/" in name:
            raise ValidationError("Rename requires a bare filename, not a path")
        listing = self.files_ls(str(PurePosixPath(source).parent), server_id=server_id)
        if name in {str(e.get("name")) for e in listing["entries"]}:
            raise ValidationError("A file with the new name already exists")
        result = self._transport().request(
            "PATCH",
            self._base(server_id) + "/files/create",
            json_body={"path": source, "new_name": name},
        )
        return {"renamed": source, "new_name": name, "response": result}

    def file_delete(self, path: str, server_id: str | None = None) -> dict:
        target = remote_path(path)
        result = self._transport().request(
            "DELETE",
            self._base(server_id) + "/files",
            json_body={"file_system_objects": [{"filename": target}]},
        )
        return {
            "deleted": target,
            "warning": "Directory deletion is recursive on the panel side; contents are not recoverable.",
            "response": result,
        }

    def file_upload(
        self, local_path: Path, remote_dir: str, *, overwrite: bool = False, server_id: str | None = None
    ) -> dict:
        import uuid

        local = Path(local_path)
        if not local.is_file():
            raise ValidationError("local_path must be an existing file on this machine")
        size = local.stat().st_size
        if size > self.settings.max_upload_bytes:
            raise ValidationError(f"File exceeds the upload limit ({self.settings.max_upload_bytes} bytes)")
        directory = remote_path(remote_dir, allow_root=True)
        name = local.name
        if not overwrite:
            listing = self.files_ls(directory, server_id=server_id)
            if name in {str(e.get("name")) for e in listing["entries"]}:
                raise ValidationError("Remote file already exists; set overwrite=true or choose another name")
        payload = local.read_bytes()
        # Upload endpoint expects Latin-1-safe header values.
        name_header = name.encode("latin-1", "ignore").decode("latin-1") or "upload.bin"
        result = self._transport().request(
            "POST",
            self._base(server_id) + "/files/upload",
            raw_body=payload,
            headers={
                "Content-Type": "application/octet-stream",
                "fileName": name_header,
                "location": directory,
                "fileId": str(uuid.uuid4()),
                "fileSize": str(len(payload)),
            },
        )
        return {"uploaded": directory + "/" + name, "bytes": size, "overwrite": overwrite, "response": result}

    def file_download(self, path: str, *, max_bytes: int | None = None, server_id: str | None = None) -> dict:
        target = remote_path(path)
        limit = max_bytes or self.settings.max_download_bytes
        blob = self._transport().download(
            self._base(server_id) + "/files/" + quote(target, safe="") + "/download", limit
        )
        return {
            "path": target,
            "bytes": len(blob),
            "content_b64": base64.b64encode(blob).decode("ascii"),
            "sha256": hashlib.sha256(blob).hexdigest(),
        }

    # -- tasks -------------------------------------------------------------------------

    TASK_PATCH_FIELDS = (
        "name", "enabled", "action", "action_id", "interval", "interval_type",
        "start_time", "command", "one_time", "cron_string", "parent", "delay",
    )

    @staticmethod
    def _check_cron(cron_string: str) -> None:
        parts = str(cron_string).split()
        if not 5 <= len(parts) <= 6:
            raise ValidationError("cron_string must have 5 or 6 whitespace-separated fields")

    def tasks_list(self, server_id: str | None = None) -> dict:
        try:
            result = self._transport().request("GET", self._base(server_id) + "/tasks")
        except ServerError as err:
            if "internal error" in err.message or "Traceback" in err.message:
                friendly = ServerError(
                    "This Crafty build does not implement task listing — its API handler is an "
                    "upstream stub ('TODO: create and read') that always answers HTTP 500."
                )
                friendly.hint = ("Single-task operations do work: task_create (POST /tasks), task_update "
                                 "(PATCH /tasks/{TaskID}) and task_delete. View existing schedules "
                                 "in the panel UI.")
                raise friendly from None
            raise
        data = result.get("data", result) if isinstance(result, dict) else result
        return {"tasks": data}

    def task_update(self, task_id: str, fields: dict, server_id: str | None = None) -> dict:
        tid = str(task_id).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tid):
            raise ValidationError("task_id looks malformed")
        given = fields if isinstance(fields, dict) else {}
        clean = {k: v for k, v in given.items() if k in self.TASK_PATCH_FIELDS}
        rejected = sorted(set(given) - set(self.TASK_PATCH_FIELDS))
        if not clean:
            raise ValidationError(f"No patchable fields given; allowed: {list(self.TASK_PATCH_FIELDS)}")
        if clean.get("cron_string"):
            self._check_cron(clean["cron_string"])
        result = self._transport().request(
            "PATCH", f"{self._base(server_id)}/tasks/{tid}", json_body=clean
        )
        out = {"updated_task_id": tid, "patched": sorted(clean), "response": result}
        if rejected:
            out["rejected_fields"] = rejected
        return out

    def task_create(
        self,
        *,
        name: str,
        action: str,
        enabled: bool = True,
        interval: int = 1,
        interval_type: str = "hours",
        command: str | None = None,
        cron_string: str | None = None,
        one_time: bool = False,
        delay: int = 0,
        server_id: str | None = None,
    ) -> dict:
        if not name or not isinstance(name, str) or len(name) > 200:
            raise ValidationError("Task name must be a non-empty string up to 200 chars")
        if not action or not isinstance(action, str):
            raise ValidationError("Task action is required (e.g. custom_command, restart, broadcast)")
        if cron_string:
            self._check_cron(cron_string)
        body = {
            "name": name,
            "enabled": bool(enabled),
            "action": action,
            "interval": int(interval),
            "interval_type": interval_type,
            "one_time": bool(one_time),
            "delay": int(delay),
            "parent": None,
        }
        if command is not None:
            body["command"] = command
        if cron_string:
            body["cron_string"] = cron_string
        result = self._transport().request("POST", self._base(server_id) + "/tasks", json_body=body)
        return {"created": name, "request": body, "response": result}

    def task_delete(self, task_id: str, server_id: str | None = None) -> dict:
        tid = str(task_id).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tid):
            raise ValidationError("task_id looks malformed")
        result = self._transport().request("DELETE", f"{self._base(server_id)}/tasks/{tid}")
        return {"deleted_task_id": tid, "response": result}

    # -- webhooks ---------------------------------------------------------------------

    WEBHOOK_PROVIDERS = ("Discord", "Mattermost", "Slack", "Teams")
    WEBHOOK_FIELDS = ("webhook_type", "name", "url", "bot_name", "trigger", "body", "color", "enabled")

    @staticmethod
    def _validate_webhook_url(url) -> None:
        if not isinstance(url, str) or not url.strip():
            raise ValidationError("Webhook url must be a non-empty string")
        if not re.fullmatch(r"https?://[A-Za-z0-9._-]+(:\d{1,5})?(/[^\s]*)?", url.strip()):
            raise ValidationError("Webhook url must look like https://host[:port][/path]")

    @staticmethod
    def _mask_url(url: str) -> str:
        """Webhook URLs often embed secret tokens (e.g. chat-platform hooks).
        Never echo more than scheme+host into tool output or logs."""
        from urllib.parse import urlsplit

        parsed = urlsplit(url)
        host = f"{parsed.scheme}://{parsed.hostname}" if parsed.hostname else "<invalid url>"
        return host + ("/..." if parsed.path else "")

    def webhooks_list(self, server_id: str | None = None) -> dict:
        result = self._transport().request("GET", self._base(server_id) + "/webhook")
        data = result.get("data", result) if isinstance(result, dict) else result
        return {"webhooks": data}

    def webhook_create(self, *, webhook_type: str, name: str, url: str, bot_name: str = "",
                       trigger: list | None = None, body: str = "", color: str = "#005cd1",
                       enabled: bool = True, server_id: str | None = None) -> dict:
        if webhook_type not in self.WEBHOOK_PROVIDERS:
            raise ValidationError(f"webhook_type must be one of {list(self.WEBHOOK_PROVIDERS)}")
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ValidationError("Webhook name must be a non-empty string up to 200 chars")
        self._validate_webhook_url(url)
        if trigger is not None and (not isinstance(trigger, list) or any(not isinstance(t, str) for t in trigger)):
            raise ValidationError("trigger must be a list of event-name strings")
        if not isinstance(body, str):
            raise ValidationError("body template must be a string")
        payload = {
            "webhook_type": webhook_type,
            "name": name.strip(),
            "url": url.strip(),
            "bot_name": str(bot_name or ""),
            "trigger": trigger if trigger is not None else [],
            "body": body,
            "color": str(color),
            "enabled": bool(enabled),
        }
        result = self._transport().request("POST", self._base(server_id) + "/webhook", json_body=payload)
        return {
            "created": payload["name"],
            "provider": webhook_type,
            "url_host": self._mask_url(payload["url"]),  # never echo the full URL (may contain a token)
            "response": result,
        }

    def webhook_update(self, webhook_id: str, fields: dict, server_id: str | None = None) -> dict:
        wid = str(webhook_id).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", wid):
            raise ValidationError("webhook_id looks malformed")
        given = fields if isinstance(fields, dict) else {}
        clean = {k: v for k, v in given.items() if k in self.WEBHOOK_FIELDS}
        rejected = sorted(set(given) - set(self.WEBHOOK_FIELDS))
        if not clean:
            raise ValidationError(f"No patchable fields given; allowed: {list(self.WEBHOOK_FIELDS)}")
        if "webhook_type" in clean and clean["webhook_type"] not in self.WEBHOOK_PROVIDERS:
            raise ValidationError(f"webhook_type must be one of {list(self.WEBHOOK_PROVIDERS)}")
        if "url" in clean:
            self._validate_webhook_url(clean["url"])
        result = self._transport().request(
            "PATCH", f"{self._base(server_id)}/webhook/{wid}", json_body=clean
        )
        out = {"updated_webhook_id": wid, "patched": sorted(clean), "response": result}
        if rejected:
            out["rejected_fields"] = rejected
        return out

    def webhook_delete(self, webhook_id: str, server_id: str | None = None) -> dict:
        wid = str(webhook_id).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", wid):
            raise ValidationError("webhook_id looks malformed")
        result = self._transport().request("DELETE", f"{self._base(server_id)}/webhook/{wid}")
        return {
            "deleted_webhook_id": wid,
            "warning": "Event notifications for this webhook stop immediately.",
            "response": result,
        }

    # -- metrics (read tier; lives outside /api/v2) -----------------------------------

    ADMIN_MAX_BODY_BYTES = 8192

    @staticmethod
    def parse_prometheus(text: str) -> dict:
        """Minimal Prometheus text-format parser: metric_name -> last value.
        Handles optional {label} blocks like Mem_Usage{server_id="x"} 70.0."""
        out: dict = {}
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"^([A-Za-z_:][\w:]*)(?:\{[^}]*\})?\s+(-?[\d.eE+]+|NaN|[+-]?Inf)$", line)
            if not m:
                continue
            try:
                out[m.group(1)] = float(m.group(2))
            except ValueError:
                continue
        return out

    def metrics(self, scope: str = "host", server_id: str | None = None) -> dict:
        if scope not in ("panel", "host", "server"):
            raise ValidationError("scope must be one of: panel, host, server")
        path = {"panel": "/metrics", "host": "/metrics/host"}[scope] if scope != "server" \
            else f"/metrics/servers/{self.server_id(server_id)}"
        raw = self._transport().request("GET", path)
        if not isinstance(raw, str):
            raw = json.dumps(raw, default=str)
        return {"scope": scope, "metrics": self.parse_prometheus(raw)}

    # -- admin plane (each op additionally requires a human approval id) ---------------

    PANEL_CONFIG_KEYS = (
        "allow_nsfw_profile_pictures", "big_bucket_repo", "cookie_expire",
        "crafty_logs_delete_after_days", "delete_default_json", "dir_size_poll_freq_minutes",
        "disabled_language_files", "enable_otp_skew", "enable_user_self_delete", "history_max_age",
        "https_port", "language", "max_audit_entries", "max_log_lines", "max_login_attempts",
        "monitored_mounts", "reset_secrets_on_next_boot", "show_contribute_link", "show_errors",
        "status_update_frequency_seconds", "stream_size_GB", "superMFA", "virtual_terminal_lines",
    )

    @staticmethod
    def _validate_admin_fields(fields, allowed_keys=None, required=(), max_bytes=None):
        given = fields if isinstance(fields, dict) else {}
        if not given:
            raise ValidationError("A non-empty 'fields' object is required")
        clean = {k: v for k, v in given.items() if allowed_keys is None or k in allowed_keys}
        rejected = sorted(set(given) - set(clean))
        for key in required:
            if key not in clean:
                raise ValidationError(f"Required field missing: '{key}'")
        limit = max_bytes or Api.ADMIN_MAX_BODY_BYTES
        size = len(json.dumps(clean, ensure_ascii=False, default=str).encode("utf-8"))
        if size > limit:
            raise ValidationError(f"Request body too large ({size} > {limit} bytes)")
        return clean, rejected

    @staticmethod
    def _check_id(value, what: str) -> str:
        val = str(value).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", val):
            raise ValidationError(f"{what} looks malformed")
        return val

    # users
    def users_list(self) -> dict:
        result = self._transport().request("GET", "/api/v2/users")
        return {"users": result.get("data", result) if isinstance(result, dict) else result}

    def user_get(self, user_id) -> dict:
        uid = self._check_id(user_id, "user_id")
        result = self._transport().request("GET", f"/api/v2/users/{uid}")
        return {"user": result.get("data", result) if isinstance(result, dict) else result}

    def user_create(self, fields: dict) -> dict:
        clean, rejected = self._validate_admin_fields(fields, required=("username",))
        result = self._transport().request("POST", "/api/v2/users", json_body=clean)
        out = {"created": clean.get("username"), "response": result}
        if rejected:
            out["rejected_fields"] = rejected
        return out

    def user_update(self, user_id, fields: dict) -> dict:
        uid = self._check_id(user_id, "user_id")
        clean, rejected = self._validate_admin_fields(fields)
        result = self._transport().request("PATCH", f"/api/v2/users/{uid}", json_body=clean)
        out = {"updated_user_id": uid, "patched": sorted(clean), "response": result}
        if rejected:
            out["rejected_fields"] = rejected
        return out

    def user_delete(self, user_id) -> dict:
        uid = self._check_id(user_id, "user_id")
        result = self._transport().request("DELETE", f"/api/v2/users/{uid}")
        return {"deleted_user_id": uid, "warning": "User access is revoked immediately.", "response": result}

    def user_permissions(self, user_id) -> dict:
        uid = self._check_id(user_id, "user_id")
        result = self._transport().request("GET", f"/api/v2/users/{uid}/permissions")
        return {"permissions": result.get("data", result) if isinstance(result, dict) else result}

    def user_public(self, user_id) -> dict:
        uid = self._check_id(user_id, "user_id")
        result = self._transport().request("GET", f"/api/v2/users/{uid}/public")
        return {"user": result.get("data", result) if isinstance(result, dict) else result}

    def user_pfp(self, user_id) -> dict:
        uid = self._check_id(user_id, "user_id")
        result = self._transport().request("GET", f"/api/v2/users/{uid}/pfp")
        data = result.get("data", result) if isinstance(result, dict) else result
        return {"user_id": uid, "profile_picture": data}

    # roles
    def roles_list(self) -> dict:
        result = self._transport().request("GET", "/api/v2/roles")
        return {"roles": result.get("data", result) if isinstance(result, dict) else result}

    def role_get(self, role_id) -> dict:
        rid = self._check_id(role_id, "role_id")
        result = self._transport().request("GET", f"/api/v2/roles/{rid}")
        return {"role": result.get("data", result) if isinstance(result, dict) else result}

    def role_create(self, fields: dict) -> dict:
        allowed = {"name", "server", "manager", "mfa_required", "permissions"}
        clean, rejected = self._validate_admin_fields(fields, allowed_keys=allowed, required=("name",))
        result = self._transport().request("POST", "/api/v2/roles", json_body=clean)
        out = {"created": clean["name"], "response": result}
        if rejected:
            out["rejected_fields"] = rejected
        return out

    def role_update(self, role_id, fields: dict) -> dict:
        rid = self._check_id(role_id, "role_id")
        allowed = {"name", "server", "manager", "mfa_required", "permissions"}
        clean, rejected = self._validate_admin_fields(fields, allowed_keys=allowed)
        result = self._transport().request("PATCH", f"/api/v2/roles/{rid}", json_body=clean)
        out = {"updated_role_id": rid, "patched": sorted(clean), "response": result}
        if rejected:
            out["rejected_fields"] = rejected
        return out

    def role_delete(self, role_id) -> dict:
        rid = self._check_id(role_id, "role_id")
        result = self._transport().request("DELETE", f"/api/v2/roles/{rid}")
        return {"deleted_role_id": rid, "warning": "Users attached to this role lose those permissions.",
                "response": result}

    def role_servers(self, role_id) -> dict:
        rid = self._check_id(role_id, "role_id")
        result = self._transport().request("GET", f"/api/v2/roles/{rid}/servers")
        return {"servers": result.get("data", result) if isinstance(result, dict) else result}

    def role_users(self, role_id) -> dict:
        rid = self._check_id(role_id, "role_id")
        result = self._transport().request("GET", f"/api/v2/roles/{rid}/users")
        return {"users": result.get("data", result) if isinstance(result, dict) else result}

    # panel configuration
    def panel_config_get(self) -> dict:
        result = self._transport().request("GET", "/api/v2/crafty/config")
        return {"config": result.get("data", result) if isinstance(result, dict) else result}

    def panel_config_patch(self, fields: dict) -> dict:
        clean, rejected = self._validate_admin_fields(fields, allowed_keys=set(self.PANEL_CONFIG_KEYS))
        if not clean:
            raise ValidationError(f"No patchable fields; allowed: {list(self.PANEL_CONFIG_KEYS)}")
        result = self._transport().request("PATCH", "/api/v2/crafty/config", json_body=clean)
        out = {"patched": sorted(clean), "response": result}
        if rejected:
            out["rejected_fields"] = rejected
        return out

    def panel_customize_get(self) -> dict:
        result = self._transport().request("GET", "/api/v2/crafty/config/customize")
        return {"customize": result.get("data", result) if isinstance(result, dict) else result}

    def panel_customize_patch(self, fields: dict) -> dict:
        clean, rejected = self._validate_admin_fields(fields, allowed_keys={"opacity", "photo"},
                                                      max_bytes=1024 * 1024)
        result = self._transport().request("PATCH", "/api/v2/crafty/config/customize", json_body=clean)
        out = {"patched": sorted(clean), "response": result}
        if rejected:
            out["rejected_fields"] = rejected
        return out

    def announcements_get(self) -> dict:
        result = self._transport().request("GET", "/api/v2/crafty/announcements")
        return {"announcements": result.get("data", result) if isinstance(result, dict) else result}

    def announcement_dismiss(self, announcement_id) -> dict:
        aid = self._check_id(announcement_id, "announcement id")
        result = self._transport().request("POST", "/api/v2/crafty/announcements", json_body={"id": aid})
        return {"dismissed": aid, "response": result}

    def panel_reset_pass(self) -> dict:
        result = self._transport().request("GET", "/api/v2/crafty/resetPass")
        return {
            "warning": "Password-reset utility invoked. Semantics depend on the panel build; "
                       "check the panel UI/state afterwards.",
            "response": result,
        }

    # auth plane
    def auth_login(self, username: str, password: str, totp: str | None = None,
                   backup_code: str | None = None) -> dict:
        if not username or not password:
            raise ValidationError("username and password are required")
        body = {"username": username, "password": password}
        if totp:
            body["totp"] = totp
        if backup_code:
            body["backup_code"] = backup_code
        result = self._transport().request("POST", "/api/v2/auth/login", json_body=body)
        data = result.get("data", {}) if isinstance(result, dict) else {}
        # NEVER echo the session token; it would leak into agent transcripts.
        return {
            "authenticated": True,
            "user_id": data.get("user_id"),
            "page": data.get("page"),
            "token_withheld": "Session token received but intentionally not shown. "
                              "Prefer the configured API key for everything.",
        }

    def auth_invalidate_tokens(self) -> dict:
        result = self._transport().request("POST", "/api/v2/auth/invalidate_tokens")
        return {
            "warning": "Token invalidation requested; this may end other active sessions for the "
                       "authenticated identity.",
            "response": result,
        }

    # server lifecycle extras
    def server_create(self, fields: dict) -> dict:
        clean, rejected = self._validate_admin_fields(fields, required=("name",), max_bytes=16384)
        result = self._transport().request("POST", "/api/v2/servers", json_body=clean)
        data = result.get("data", {}) if isinstance(result, dict) else {}
        out = {
            "new_server_id": data.get("new_server_id"),
            "new_server_uuid": data.get("new_server_uuid"),
            "requested_name": clean.get("name"),
            "response": result,
        }
        if rejected:
            out["rejected_fields"] = rejected
        return out

    def server_delete(self, server_id_param: str | None = None) -> dict:
        sid = self.server_id(server_id_param)
        result = self._transport().request("DELETE", f"/api/v2/servers/{sid}")
        return {
            "deleted_server_id": sid,
            "warning": "The server AND its files/databases are removed from the panel. Irreversible.",
            "response": result,
        }

    def server_public(self, server_id: str | None = None) -> dict:
        result = self._transport().request("GET", self._base(server_id) + "/public")
        return {"public": result.get("data", result) if isinstance(result, dict) else result}

    def server_users(self, server_id: str | None = None) -> dict:
        result = self._transport().request("GET", self._base(server_id) + "/users")
        return {"user_ids": result.get("data", result) if isinstance(result, dict) else result}

    def task_run(self, task_id, cascade: bool = False, server_id: str | None = None) -> dict:
        tid = self._check_id(task_id, "task_id")
        result = self._transport().request(
            "POST", f"{self._base(server_id)}/tasks/{tid}/run", json_body={"cascade": bool(cascade)}
        )
        return {"ran_task_id": tid, "cascade": bool(cascade), "response": result}
