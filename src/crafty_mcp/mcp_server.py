"""MCP protocol server (stdio, JSON-RPC 2.0) over the Crafty domain API.

Implements the subset of the Model Context Protocol needed by OpenCode,
Claude Code / Claude Desktop, Codex and other MCP clients:
  * initialize / notifications/initialized / ping
  * tools/list (read-only filtering) + tools/call (gates, audit, dry-run)
  * resources/list + resources/read (crafty:// URIs)

The stdio transport is newline-delimited JSON: one message per line, no
embedded newlines. No third-party dependencies are required.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from typing import Any

from . import __version__
from .api import SERVER_ACTIONS, Api
from .config import Settings
from .errors import CraftyError, ValidationError
from .guardrails import Guardrails

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-06-18"

SERVER_ID_PROP = {"type": "string", "description": "Target Crafty server id (UUID). Defaults to the configured server."}
CONFIRM_PROP = {
    "type": "boolean",
    "description": "Consent anchor: set to true ONLY after the user explicitly agreed to THIS exact "
                   "action. One confirmation covers exactly one call.",
}


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


class ToolSpec:
    __slots__ = ("name", "description", "input_schema", "annotations", "tier", "handler")

    def __init__(
        self,
        name: str,
        description: str,
        input_schema: dict,
        annotations: dict,
        tier: str,
        handler: Callable[[dict], dict],
    ):
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self.annotations = annotations
        self.tier = tier
        self.handler = handler
        # CRITICAL: the consent anchor must be DECLARED in the schema. Strict MCP
        # clients strip arguments not present in inputSchema (additionalProperties
        # is false), which silently ate confirm=true and broke the gate end-to-end.
        if tier != "read":
            props = self.input_schema.setdefault("properties", {})
            if "confirm" not in props:
                props["confirm"] = CONFIRM_PROP

    def listing(self) -> dict:
        description = self.description
        if self.tier != "read":
            description += (" Before calling, obtain an explicit 'yes' from the user for THIS action, then "
                            "pass confirm=true. One confirmation covers exactly one call.")
        return {
            "name": self.name,
            "description": description,
            "inputSchema": self.input_schema,
            "annotations": self.annotations,
        }


READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
MUTATING = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True}


class CraftyMcp:
    def __init__(self, settings: Settings, api: Api | None = None):
        self.settings = settings
        self.api = api or Api(settings)
        self.guardrails = Guardrails(settings)
        self._tools: dict[str, ToolSpec] = {}
        self._register_tools()
        self._server_cache: tuple[float, list] | None = None

    # -- tool registration -----------------------------------------------------------

    def _register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def _server_props(self) -> dict:
        return {"server_id": SERVER_ID_PROP}

    def _register_tools(self) -> None:
        api = self.api

        # ---- read tools ----
        self._register(
            ToolSpec(
                "server_list",
                "List all Crafty servers visible to the configured API key. Returns server ids and names.",
                _schema({}),
                READ_ONLY,
                "read",
                lambda args: {"servers": api.list_servers()},
            )
        )
        self._register(
            ToolSpec(
                "server_status",
                "Live status of a Crafty server: running flag, version, online/players, CPU/memory stats. Example: {}",
                _schema(self._server_props()),
                READ_ONLY,
                "read",
                lambda args: api.stats(args.get("server_id")),
            )
        )
        self._register(
            ToolSpec(
                "server_get",
                "Full metadata record of one server (config, ports, world info) as stored by the panel.",
                _schema(self._server_props()),
                READ_ONLY,
                "read",
                lambda args: api.get_server(args.get("server_id")),
            )
        )
        self._register(
            ToolSpec(
                "logs_tail",
                "Read the last N lines of a server's console log. Use filter (regex) to search. "
                "Never floods: max 5000 lines.",
                _schema(
                    {
                        "lines": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 50},
                        "filter": {"type": "string", "description": "Optional regex applied to each line."},
                        "html_unescape": {
                            "type": "boolean",
                            "default": True,
                            "description": "Unescape HTML entities as the panel UI does.",
                        },
                        **self._server_props(),
                    },
                    ["lines"],
                ),
                READ_ONLY,
                "read",
                lambda args: api.logs_tail(
                    int(args.get("lines", 50)),
                    line_filter=args.get("filter"),
                    html_unescape=bool(args.get("html_unescape", True)),
                    server_id=args.get("server_id"),
                ),
            )
        )
        self._register(
            ToolSpec(
                "files_ls",
                "List a directory inside a server's files (relative POSIX paths, e.g. 'plugins' or '.' for root).",
                _schema({"path": {"type": "string", "default": "."}, **self._server_props()}),
                READ_ONLY,
                "read",
                lambda args: api.files_ls(args.get("path", "."), server_id=args.get("server_id")),
            )
        )
        self._register(
            ToolSpec(
                "file_read",
                "Read a text file from the server with pagination (offset/max_bytes). "
                "Use encoding='base64' for binary-safe transfer.",
                _schema(
                    {
                        "path": {"type": "string"},
                        "offset": {"type": "integer", "minimum": 0, "default": 0},
                        "max_bytes": {"type": "integer", "minimum": 1, "maximum": 10485760, "default": 2000000},
                        "encoding": {"type": "string", "enum": ["text", "base64"], "default": "text"},
                        **self._server_props(),
                    },
                    ["path"],
                ),
                READ_ONLY,
                "read",
                lambda args: api.file_read(
                    args["path"],
                    offset=int(args.get("offset", 0)),
                    max_bytes=args.get("max_bytes"),
                    encoding=args.get("encoding", "text"),
                    server_id=args.get("server_id"),
                ),
            )
        )
        self._register(
            ToolSpec(
                "tasks_list",
                "List scheduled tasks (schedules) of a server. NOTE: some Crafty builds do not "
                "implement this endpoint (upstream stub -> HTTP 500); single-task create/delete "
                "still work.",
                _schema(self._server_props()),
                READ_ONLY,
                "read",
                lambda args: api.tasks_list(args.get("server_id")),
            )
        )
        self._register(
            ToolSpec(
                "crafty_info",
                "Server self-description: package version, panel host, policy flags "
                "(dry_run, audit path). No secrets included.",
                _schema({}),
                READ_ONLY,
                "read",
                lambda args: {
                    "package": "crafty-mcp",
                    "version": __version__,
                    "panel_api_docs": "https://docs.craftycontrol.com/pages/developer-guide/api-reference/v2/",
                    "policy": self.settings.masked_summary(),
                    "tools": sorted(self._tools),
                },
            )
        )

        # ---- write tools ----
        self._register(
            ToolSpec(
                "file_write",
                "Create or overwrite a UTF-8 text file on the server. Keeps a local backup of the previous "
                "version and verifies the write by reading it back. Provide exactly one of content / content_b64.",
                _schema(
                    {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                        "content_b64": {"type": "string"},
                        **self._server_props(),
                    },
                    ["path"],
                ),
                MUTATING,
                "write",
                lambda args: api.file_write(
                    args["path"],
                    content=args.get("content"),
                    content_b64=args.get("content_b64"),
                    server_id=args.get("server_id"),
                ),
            )
        )
        self._register(
            ToolSpec(
                "file_make_directory",
                "Create a directory (or empty file when directory=false) inside the server files.",
                _schema(
                    {
                        "path": {"type": "string"},
                        "directory": {"type": "boolean", "default": True},
                        **self._server_props(),
                    },
                    ["path"],
                ),
                MUTATING,
                "write",
                lambda args: api.file_make(
                    args["path"], directory=bool(args.get("directory", True)), server_id=args.get("server_id")
                ),
            )
        )
        self._register(
            ToolSpec(
                "files_move",
                "Move/rename a file or directory inside the server files. target_dir must be an existing directory.",
                _schema(
                    {
                        "path": {"type": "string"},
                        "target_dir": {"type": "string"},
                        **self._server_props(),
                    },
                    ["path", "target_dir"],
                ),
                MUTATING,
                "write",
                lambda args: api.files_move_or_copy(
                    "move", args["path"], args["target_dir"], server_id=args.get("server_id")
                ),
            )
        )
        self._register(
            ToolSpec(
                "files_copy",
                "Copy a file or directory inside the server files.",
                _schema(
                    {
                        "path": {"type": "string"},
                        "target_dir": {"type": "string"},
                        **self._server_props(),
                    },
                    ["path", "target_dir"],
                ),
                MUTATING,
                "write",
                lambda args: api.files_move_or_copy(
                    "copy", args["path"], args["target_dir"], server_id=args.get("server_id")
                ),
            )
        )
        self._register(
            ToolSpec(
                "file_rename",
                "Rename a file inside the server files (new_name is a bare filename, not a path).",
                _schema(
                    {
                        "path": {"type": "string"},
                        "new_name": {"type": "string"},
                        **self._server_props(),
                    },
                    ["path", "new_name"],
                ),
                MUTATING,
                "write",
                lambda args: api.file_rename(args["path"], args["new_name"], server_id=args.get("server_id")),
            )
        )
        self._register(
            ToolSpec(
                "file_upload",
                "Upload an existing local file into a server directory. Refuses to overwrite unless "
                "overwrite=true. Size-capped.",
                _schema(
                    {
                        "local_path": {
                            "type": "string",
                            "description": "Absolute or relative path of a file on THIS machine.",
                        },
                        "remote_dir": {"type": "string", "default": "."},
                        "overwrite": {"type": "boolean", "default": False},
                        **self._server_props(),
                    },
                    ["local_path"],
                ),
                MUTATING,
                "write",
                lambda args: api.file_upload(
                    __import__("pathlib").Path(args["local_path"]),
                    args.get("remote_dir", "."),
                    overwrite=bool(args.get("overwrite", False)),
                    server_id=args.get("server_id"),
                ),
            )
        )
        self._register(
            ToolSpec(
                "task_create",
                "Schedule a recurring or one-time task on a server (e.g. action='custom_command' with "
                "command='say hi', or cron_string).",
                _schema(
                    {
                        "name": {"type": "string"},
                        "action": {
                            "type": "string",
                            "description": "Crafty scheduler action, e.g. custom_command, restart, "
                            "broadcast, start, stop.",
                        },
                        "enabled": {"type": "boolean", "default": True},
                        "interval": {"type": "integer", "minimum": 1, "default": 1},
                        "interval_type": {
                            "type": "string",
                            "default": "hours",
                            "description": "minutes|hours|days|weeks|months",
                        },
                        "command": {"type": "string"},
                        "cron_string": {
                            "type": "string",
                            "description": "5-6 field cron expression; alternative to interval.",
                        },
                        "one_time": {"type": "boolean", "default": False},
                        "delay": {"type": "integer", "default": 0},
                        **self._server_props(),
                    },
                    ["name", "action"],
                ),
                MUTATING,
                "write",
                lambda args: api.task_create(
                    name=args["name"],
                    action=args["action"],
                    enabled=bool(args.get("enabled", True)),
                    interval=int(args.get("interval", 1)),
                    interval_type=args.get("interval_type", "hours"),
                    command=args.get("command"),
                    cron_string=args.get("cron_string"),
                    one_time=bool(args.get("one_time", False)),
                    delay=int(args.get("delay", 0)),
                    server_id=args.get("server_id"),
                ),
            )
        )
        self._register(
            ToolSpec(
                "task_update",
                "Modify fields of an existing scheduled task (PATCH /tasks/{TaskID}). Allowed fields: "
                "name, enabled, action, action_id, interval, interval_type, start_time, command, "
                "one_time, cron_string, parent, delay. Unknown fields are rejected.",
                _schema(
                    {
                        "task_id": {"type": "string"},
                        "fields": {"type": "object", "description": "Subset of allowed task fields to change."},
                        **self._server_props(),
                    },
                    ["task_id", "fields"],
                ),
                MUTATING,
                "write",
                lambda args: api.task_update(
                    args["task_id"], args.get("fields") or {}, server_id=args.get("server_id")
                ),
            )
        )
        self._register(
            ToolSpec(
                "task_delete",
                "Delete a scheduled task by its id (see tasks_list).",
                _schema({"task_id": {"type": "string"}, **self._server_props()}, ["task_id"]),
                DESTRUCTIVE,
                "write",
                lambda args: api.task_delete(args["task_id"], server_id=args.get("server_id")),
            )
        )
        self._register(
            ToolSpec(
                "webhook_list",
                "List configured webhooks of a server (event notifications to Discord/Mattermost/Slack/Teams).",
                _schema(self._server_props()),
                READ_ONLY,
                "read",
                lambda args: api.webhooks_list(args.get("server_id")),
            )
        )
        self._register(
            ToolSpec(
                "webhook_create",
                "Create a webhook that sends server events to an external URL (Discord/Mattermost/Slack/Teams "
                "providers, or custom via body template). URLs may embed secret tokens — responses echo only "
                "scheme+host. trigger is a list of event names as used by the panel.",
                _schema(
                    {
                        "webhook_type": {"type": "string", "enum": ["Discord", "Mattermost", "Slack", "Teams"]},
                        "name": {"type": "string"},
                        "url": {"type": "string", "description": "Target https:// (or http://) endpoint."},
                        "bot_name": {"type": "string", "default": ""},
                        "trigger": {"type": "array", "items": {"type": "string"}},
                        "body": {"type": "string", "description": "Message template rendered per event."},
                        "color": {"type": "string", "default": "#005cd1"},
                        "enabled": {"type": "boolean", "default": True},
                        **self._server_props(),
                    },
                    ["webhook_type", "name", "url"],
                ),
                MUTATING,
                "write",
                lambda args: api.webhook_create(
                    webhook_type=args["webhook_type"],
                    name=args["name"],
                    url=args["url"],
                    bot_name=args.get("bot_name", ""),
                    trigger=args.get("trigger"),
                    body=args.get("body", ""),
                    color=args.get("color", "#005cd1"),
                    enabled=bool(args.get("enabled", True)),
                    server_id=args.get("server_id"),
                ),
            )
        )
        self._register(
            ToolSpec(
                "webhook_update",
                "Modify fields of an existing webhook. Allowed fields: webhook_type, name, url, bot_name, "
                "trigger, body, color, enabled. Unknown fields are rejected.",
                _schema(
                    {
                        "webhook_id": {"type": "string"},
                        "fields": {"type": "object", "description": "Subset of allowed webhook fields to change."},
                        **self._server_props(),
                    },
                    ["webhook_id", "fields"],
                ),
                MUTATING,
                "write",
                lambda args: api.webhook_update(
                    args["webhook_id"], args.get("fields") or {}, server_id=args.get("server_id")
                ),
            )
        )
        self._register(
            ToolSpec(
                "webhook_delete",
                "Delete a webhook by its id; event notifications stop immediately.",
                _schema({"webhook_id": {"type": "string"}, **self._server_props()}, ["webhook_id"]),
                DESTRUCTIVE,
                "write",
                lambda args: api.webhook_delete(args["webhook_id"], server_id=args.get("server_id")),
            )
        )

        # ---- danger tools ----
        self._register(
            ToolSpec(
                "console_send",
                "Send a raw console command to the running game server (no leading slash), e.g. 'say hi' or "
                "'list'. Accepted != executed; poll logs/status to verify. Commands like 'stop' really stop "
                "the server — get an explicit user 'yes' for THIS command first.",
                _schema({"command": {"type": "string"}, **self._server_props()}, ["command"]),
                MUTATING,
                "danger",
                lambda args: api.send_console(args["command"], server_id=args.get("server_id")),
            )
        )
        for action in SERVER_ACTIONS:
            verb = action.replace("_server", "")
            self._register(
                ToolSpec(
                    f"server_{verb}",
                    f"Send the '{action}' action to the panel-managed server. This changes server lifecycle state.",
                    _schema({**self._server_props()}, []),
                    DESTRUCTIVE if verb in ("kill", "backup", "update_executable") else MUTATING,
                    "danger",
                    (lambda a: lambda args: api.action(a, args.get("server_id")))(action),
                )
            )
        self._register(
            ToolSpec(
                "file_delete",
                "Delete a file or directory from the server files. Directory deletion is RECURSIVE and irreversible.",
                _schema({"path": {"type": "string"}, **self._server_props()}, ["path"]),
                DESTRUCTIVE,
                "danger",
                lambda args: api.file_delete(args["path"], server_id=args.get("server_id")),
            )
        )
        self._register(
            ToolSpec(
                "file_download",
                "Download a server file as base64 (size-capped). Returns content_b64 + sha256.",
                _schema(
                    {
                        "path": {"type": "string"},
                        "max_bytes": {"type": "integer", "minimum": 1},
                        **self._server_props(),
                    },
                    ["path"],
                ),
                READ_ONLY,
                "read",  # read semantics, but gated as write below via tier note
                lambda args: api.file_download(
                    args["path"], max_bytes=args.get("max_bytes"), server_id=args.get("server_id")
                ),
            )
        )
        self._register(
            ToolSpec(
                "server_patch",
                "Modify limited server settings (currently only server_name). Affects the server record on the panel.",
                _schema(
                    {
                        "fields": {"type": "object", "description": "Only {'server_name': '...'} is accepted."},
                        **self._server_props(),
                    },
                    ["fields"],
                ),
                MUTATING,
                "danger",
                lambda args: api.patch_server(args.get("server_id"), args.get("fields") or {}),
            )
        )

        # ---- admin plane -------------------------------------------------------------
        # Always visible (transparency first). Same single anchor as every mutating
        # tool: explicit user 'yes' for THIS call, then confirm=true. Every call
        # lands in the audit log.
        ADMIN_HINT = (
            "ADMIN tool: panel-wide power. Obtain an explicit 'yes' from the user for THIS "
            "action before calling; it never carries over to other calls."
        )

        def admin(name, description, props, required, handler, destructive=False):
            self._register(
                ToolSpec(
                    name,
                    f"{description} {ADMIN_HINT}",
                    _schema({**props, **self._server_props()}, required),
                    DESTRUCTIVE if destructive else MUTATING,
                    "admin",
                    handler,
                )
            )

        UID = {"user_id": {"type": "string"}}
        RID = {"role_id": {"type": "string"}}
        FLD = {
            "fields": {
                "type": "object",
                "description": "Field subset to send; unknown keys rejected where whitelists apply.",
            }
        }

        # users
        admin("users_list", "List panel users.", {}, [], lambda a: api.users_list())
        admin("user_get", "Fetch one user's full record.", UID, ["user_id"], lambda a: api.user_get(a["user_id"]))
        admin(
            "user_create",
            "Create a panel user ('username' required; plus password, lang, superuser, etc.).",
            FLD,
            ["fields"],
            lambda a: api.user_create(a["fields"]),
        )
        admin(
            "user_update",
            "Modify a user's record.",
            {**UID, **FLD},
            ["user_id", "fields"],
            lambda a: api.user_update(a["user_id"], a["fields"]),
        )
        admin(
            "user_delete",
            "Delete a user account (access revoked immediately).",
            UID,
            ["user_id"],
            lambda a: api.user_delete(a["user_id"]),
            destructive=True,
        )
        admin(
            "user_permissions",
            "Effective permission masks of a user across servers.",
            UID,
            ["user_id"],
            lambda a: api.user_permissions(a["user_id"]),
        )
        admin("user_public", "Public profile of a user.", UID, ["user_id"], lambda a: api.user_public(a["user_id"]))
        admin("user_pfp", "Profile-picture payload of a user.", UID, ["user_id"], lambda a: api.user_pfp(a["user_id"]))

        # roles
        admin("roles_list", "List panel roles.", {}, [], lambda a: api.roles_list())
        admin("role_get", "Fetch one role's record.", RID, ["role_id"], lambda a: api.role_get(a["role_id"]))
        admin(
            "role_create",
            "Create a role (allowed: name, server, manager, mfa_required, permissions).",
            FLD,
            ["fields"],
            lambda a: api.role_create(a["fields"]),
        )
        admin(
            "role_update",
            "Modify a role (same allowed fields as role_create).",
            {**RID, **FLD},
            ["role_id", "fields"],
            lambda a: api.role_update(a["role_id"], a["fields"]),
        )
        admin(
            "role_delete",
            "Delete a role (attached users lose those permissions).",
            RID,
            ["role_id"],
            lambda a: api.role_delete(a["role_id"]),
            destructive=True,
        )
        admin("role_servers", "Servers covered by a role.", RID, ["role_id"], lambda a: api.role_servers(a["role_id"]))
        admin("role_users", "Users attached to a role.", RID, ["role_id"], lambda a: api.role_users(a["role_id"]))

        # panel configuration
        admin("panel_config_get", "Read the whole-panel configuration.", {}, [], lambda a: api.panel_config_get())
        admin(
            "panel_config_patch",
            "Patch panel-wide settings (whitelisted keys only, e.g. max_log_lines, "
            "language, superMFA). Affects EVERY server on the panel.",
            FLD,
            ["fields"],
            lambda a: api.panel_config_patch(a["fields"]),
            destructive=True,
        )
        admin(
            "panel_customize_get", "Read panel appearance customization.", {}, [], lambda a: api.panel_customize_get()
        )
        admin(
            "panel_customize_patch",
            "Patch panel appearance (opacity, photo).",
            FLD,
            ["fields"],
            lambda a: api.panel_customize_patch(a["fields"]),
        )
        admin("announcements_get", "Read panel announcements feed.", {}, [], lambda a: api.announcements_get())
        admin(
            "announcement_dismiss",
            "Dismiss/clear an announcement by id.",
            {"announcement_id": {"type": "string"}},
            ["announcement_id"],
            lambda a: api.announcement_dismiss(a["announcement_id"]),
        )
        admin(
            "panel_reset_pass",
            "Invoke the panel password-reset utility (semantics depend on build; verify state afterwards).",
            {},
            [],
            lambda a: api.panel_reset_pass(),
            destructive=True,
        )

        # auth plane
        self._register(
            ToolSpec(
                "panel_login",
                "Exchange username/password for a panel session. The returned session token is "
                "WITHHELD from output on purpose — prefer the configured API key. " + ADMIN_HINT,
                _schema(
                    {
                        "username": {"type": "string"},
                        "password": {"type": "string"},
                        "totp": {"type": "string"},
                        "backup_code": {"type": "string"},
                    },
                    ["username", "password"],
                ),
                MUTATING,
                "admin",
                lambda a: api.auth_login(a["username"], a["password"], a.get("totp"), a.get("backup_code")),
            )
        )
        admin(
            "panel_invalidate_tokens",
            "Invalidate tokens of the authenticated identity (may end other sessions).",
            {},
            [],
            lambda a: api.auth_invalidate_tokens(),
            destructive=True,
        )

        # server lifecycle extras & misc admin
        admin(
            "server_create",
            "Create a new server. Body mirrors the CreateJavaServer/CreateBedrockServer "
            "schemas, e.g. {'name': 'x', 'create_type': 'minecraft_java', 'monitoring_type': "
            "'minecraft_java', 'minecraft_java_create_data': {'create_type': 'download_jar', "
            "'download_jar_create_data': {'category': 'mc_java_servers', 'type': 'paper', "
            "'version': '1.21.x', 'mem_min': 1, 'mem_max': 2, 'server_properties_port': 25565}}} "
            "('name' required; bedrock variant uses minecraft_bedrock_* keys and EULA acceptance).",
            FLD,
            ["fields"],
            lambda a: api.server_create(a["fields"]),
            destructive=True,
        )
        admin(
            "server_delete",
            "DELETE a server AND its files from the panel. IRREVERSIBLE.",
            {},
            [],
            lambda a: api.server_delete(a.get("server_id")),
            destructive=True,
        )
        admin(
            "task_run",
            "Trigger a scheduled task immediately (optional cascade to reaction tasks).",
            {"task_id": {"type": "string"}, "cascade": {"type": "boolean", "default": False}},
            ["task_id"],
            lambda a: api.task_run(a["task_id"], bool(a.get("cascade", False)), server_id=a.get("server_id")),
        )
        admin(
            "server_public",
            "Public status-page record of a server.",
            {},
            [],
            lambda a: api.server_public(a.get("server_id")),
        )
        admin(
            "server_users",
            "User ids that have access to this server.",
            {},
            [],
            lambda a: api.server_users(a.get("server_id")),
        )

        # metrics are observation-only -> read tier (paths live outside /api/v2)
        self._register(
            ToolSpec(
                "metrics",
                "Prometheus-style gauges from the panel: scope='host' (machine CPU/memory), "
                "scope='server' (per-server CPU/memory/version via /metrics/servers/{id}), "
                "scope='panel' (panel process counters incl. GC).",
                _schema(
                    {
                        "scope": {"type": "string", "enum": ["host", "server", "panel"], "default": "host"},
                        **self._server_props(),
                    }
                ),
                READ_ONLY,
                "read",
                lambda a: api.metrics(a.get("scope", "host"), server_id=a.get("server_id")),
            )
        )

    # -- tiers mapping for guardrails -----------------------------------------------

    @property
    def tiers(self) -> dict:
        return {name: spec.tier for name, spec in self._tools.items()}

    # -- MCP methods -------------------------------------------------------------------

    def tools_list(self) -> dict:
        names = self.guardrails.filter_tool_names(sorted(self._tools), self.tiers)
        return {"tools": [self._tools[n].listing() for n in names]}

    def call_tool(self, name: str, arguments: dict | None) -> dict:
        spec = self._tools.get(name)
        if spec is None:
            raise KeyError(name)
        args = arguments if isinstance(arguments, dict) else {}
        started = time.monotonic()

        # ULTIMATE edition: the single anchor — mutating calls must carry
        # confirm:true, set by the agent only after an explicit 'yes' from the
        # user for THIS call. Read calls run free.
        try:
            self.guardrails.check_confirm(name, spec.tier, args)
        except CraftyError as err:
            self.guardrails.audit(name, spec.tier, args, "denied_no_confirm", err.message)
            raise

        if self.settings.dry_run and spec.tier != "read":
            self.guardrails.audit(name, spec.tier, args, "dry_run")
            return {
                "dry_run": True,
                "tool": name,
                "would_execute": True,
                "note": "CRAFTY_MCP_DRY_RUN=1: nothing was sent to the panel.",
            }

        try:
            result = spec.handler(args)
        except CraftyError as err:
            self.guardrails.audit(name, spec.tier, args, "error", err.message)
            raise
        self.guardrails.audit(name, spec.tier, args, "ok")
        return {"result": result, "duration_ms": round((time.monotonic() - started) * 1000, 1)}

    def resources_list(self) -> dict:
        resources = [
            {
                "uri": "crafty://info",
                "name": "crafty-mcp info",
                "mimeType": "application/json",
                "description": "Package version and policy summary.",
            }
        ]
        for sid in self._discover_server_ids():
            resources.append(
                {
                    "uri": f"crafty://servers/{sid}/status",
                    "name": f"Server {sid} status",
                    "mimeType": "application/json",
                    "description": "Live status snapshot of the server.",
                }
            )
        return {"resources": resources}

    def _discover_server_ids(self) -> list:
        now = time.monotonic()
        if self._server_cache and now - self._server_cache[0] < 60:
            return self._server_cache[1]
        ids: list = []
        try:
            for entry in self.api.list_servers():
                if isinstance(entry, dict) and entry.get("server_id"):
                    ids.append(str(entry["server_id"]))
        except CraftyError:
            ids = []
        if self.settings.server_id and self.settings.server_id not in ids:
            ids.insert(0, self.settings.server_id)
        self._server_cache = (now, ids)
        return ids

    def resource_read(self, uri: str) -> dict:
        if uri == "crafty://info":
            return {"package": "crafty-mcp", "version": __version__, "policy": self.settings.masked_summary()}
        parts = uri.split("/")
        # crafty://servers/{id}/status  or  .../logs
        if len(parts) >= 5 and parts[3] == "servers":
            sid, kind = parts[4], parts[5] if len(parts) > 5 else "status"
            if kind == "status":
                return {"uri": uri, "status": self.api.stats(sid)}
            if kind == "logs":
                return {"uri": uri, "logs": self.api.logs_tail(100, server_id=sid)}
        raise ValidationError(f"Unknown resource URI: {uri}")

    # -- JSON-RPC plumbing -----------------------------------------------------------------

    def handle_message(self, message: Any) -> dict | None:
        """Process one decoded JSON-RPC message; return the response dict or None."""
        if not isinstance(message, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        msg_id = message.get("id")
        method = message.get("method")
        is_request = "id" in message and method is not None
        params = message.get("params") or {}

        if not isinstance(method, str):
            return self._error(msg_id, -32600, "Invalid Request") if is_request else None

        try:
            if method == "initialize":
                requested = params.get("protocolVersion")
                version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
                return self._result(
                    msg_id,
                    {
                        "protocolVersion": version,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                        },
                        "serverInfo": {
                            "name": "crafty-mcp",
                            "title": "Crafty Controller MCP",
                            "version": __version__,
                        },
                        "instructions": "Manage Crafty Controller (Minecraft) servers: status, console, "
                        "logs, files, schedules, webhooks and the panel admin plane. "
                        "Read tools run freely. Mutating tools require confirm=true: ask the user "
                        "for an explicit 'yes' for THAT specific action first — one confirmation "
                        "covers exactly one call.",
                    },
                )
            if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
                return None
            if method == "ping":
                return self._result(msg_id, {}) if is_request else None
            if method == "tools/list":
                return self._result(msg_id, self.tools_list())
            if method == "tools/call":
                name = params.get("name")
                if not isinstance(name, str):
                    return self._error(msg_id, -32602, "Invalid params: tool name required")
                try:
                    payload = self.call_tool(name, params.get("arguments"))
                except KeyError:
                    return self._error(msg_id, -32602, f"Unknown tool: {name}")
                except CraftyError as err:
                    return self._result(
                        msg_id,
                        {
                            "isError": True,
                            "content": [{"type": "text", "text": json.dumps(err.as_payload(), ensure_ascii=False)}],
                        },
                    )
                except Exception as err:  # pragma: no cover - unexpected
                    print(f"[crafty-mcp] internal error in {name}: {err!r}", file=sys.stderr)
                    return self._result(
                        msg_id,
                        {
                            "isError": True,
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps({"error": "internal", "message": "Unexpected server error"}),
                                }
                            ],
                        },
                    )
                text = json.dumps(payload, ensure_ascii=False, default=str)
                return self._result(
                    msg_id,
                    {"content": [{"type": "text", "text": text}], "structuredContent": payload, "isError": False},
                )
            if method == "resources/list":
                try:
                    return self._result(msg_id, self.resources_list())
                except CraftyError as err:
                    return self._result(msg_id, {"resources": [], "note": err.message})
            if method == "resources/read":
                uri = params.get("uri")
                if not isinstance(uri, str):
                    return self._error(msg_id, -32602, "Invalid params: uri required")
                try:
                    contents = self.resource_read(uri)
                except CraftyError as err:
                    return self._error(msg_id, -32602, err.message)
                return self._result(
                    msg_id,
                    {
                        "contents": [
                            {
                                "uri": uri,
                                "mimeType": "application/json",
                                "text": json.dumps(contents, ensure_ascii=False, default=str),
                            }
                        ]
                    },
                )
            if method.startswith("notifications/"):
                return None
            if is_request:
                return self._error(msg_id, -32601, f"Method not found: {method}")
            return None
        except Exception as err:  # pragma: no cover - defensive
            print(f"[crafty-mcp] protocol error: {err!r}", file=sys.stderr)
            if is_request:
                return self._error(msg_id, -32603, "Internal error")
            return None

    @staticmethod
    def _result(msg_id, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def _error(msg_id, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}
