# Crafty Panel API v2 — endpoint map used by crafty-mcp

Sources:
- Official OpenAPI spec: https://docs.craftycontrol.com/pages/developer-guide/api-reference/v2/
  (raw spec: follow the "openapi-spec.yml" link on that page; not mirrored here — see LICENSE notes)
- Live behaviour of the file-manager and console endpoints, which the public spec does not
  document; verified against running panels.

All requests use `Authorization: Bearer <API key>` and return either
`{"status": "ok", "data": ...}` or `{"status": "error", "cause": ...}`.

## Servers

| Method | Path | Purpose | Notes |
|---|---|---|---|
| GET | `/api/v2/servers` | list servers visible to the key | returns `data: [...]` |
| GET | `/api/v2/servers/{serverID}` | full server record | requires access permission |
| PATCH | `/api/v2/servers/{serverID}` | modify server | spec documents `server_name`; crafty-mcp whitelists it only |
| DELETE | `/api/v2/servers/{serverID}` | delete server | NOT exposed by crafty-mcp (too destructive) |
| POST | `/api/v2/servers/{serverID}/action/{action}` | lifecycle action | enum: `clone_server, start_server, stop_server, restart_server, kill_server, backup_server, update_executable`. crafty-mcp exposes start/stop/restart/kill/backup; clone and update_executable are intentionally not exposed |
| POST | `/api/v2/servers/{serverID}/stdin` | console command | body is `text/plain`, no leading slash. Equivalent of typing into the server console |
| GET | `/api/v2/servers/{serverID}/stats` | live stats | `running`, `online`, `version`, CPU/memory fields; includes an icon blob that crafty-mcp strips |
| GET | `/api/v2/servers/{serverID}/logs` | console log lines | returns `data: [strings]`; the panel UI HTML-escapes them |
| GET | `/api/v2/servers/{serverID}/tasks` | scheduled tasks | **Upstream stub**: in current Crafty builds the handler is `# TODO: create and read` with a mismatched `get(server_id, task_id)` signature, so listing always answers HTTP 500 (Tornado TypeError). crafty-mcp detects this and explains it instead of dumping the traceback |
| POST | `/api/v2/servers/{serverID}/tasks` | create schedule | fields: `name, enabled, action, interval, interval_type, command, cron_string, one_time, delay, parent` |
| PATCH | `/api/v2/servers/{serverID}/tasks/{TaskID}` | modify schedule | implemented upstream (`task_patch_schema`) |
| DELETE | `/api/v2/servers/{serverID}/tasks/{TaskID}` | delete schedule | implemented upstream |
| POST | `/api/v2/servers/{serverID}/tasks/{TaskID}/run` | trigger a task immediately | exists upstream; NOT exposed by crafty-mcp (use with caution) |

## File manager (undocumented in the public spec, verified live)

Base: `/api/v2/servers/{serverID}/files`. All paths are relative POSIX paths inside the
server's directory; traversal outside is rejected both by the panel and by crafty-mcp.

| Method | Path / body | Purpose |
|---|---|---|
| POST | `{path}` body `{"path": "<rel>"}` | read text file content (`data.content`) or list a directory (`data` = name→attrs map) |
| PATCH | body `{"path", "contents", "modified_epoch"}` | write text file; `modified_epoch` enables optimistic concurrency |
| PUT | `/create` body `{"parent", "name", "directory"}` | create file (`directory:false`) or folder |
| PATCH | `/create` body `{"path", "new_name"}` | rename |
| POST | `/move` or `/copy` body `{"file_system_objects":[{"source_path","target_path"}]}` | move/copy into a target directory |
| DELETE | body `{"file_system_objects":[{"filename"}]}` | delete; **directories are removed recursively** |
| POST | `/upload` raw octet-stream + headers `fileName`, `location`, `fileId`, `fileSize` | upload binary file |
| GET | `/{url-encoded path}/download` | download raw bytes |

Caveats discovered in practice:
- the text reader normalizes CRLF; submit normalized content and verify by reading back;
- upload header values must be Latin-1 safe (non-ASCII names need rename afterwards);
- upload never overwrites implicitly.

## Not exposed by crafty-mcp (deliberately)

- auth/login, token invalidation, user/role management, webhooks, announcements,
  crafty config patching, server deletion, cloning, `update_executable`: these widen the
  blast radius beyond what an AI agent needs. Use the panel UI or a dedicated script.
