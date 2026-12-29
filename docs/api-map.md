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

## Coverage matrix vs the official OpenAPI spec (audited December 2026)

The public spec defines 26 paths / 47 method-operations. Status of each:

| Operation | Status in crafty-mcp |
|---|---|
| GET `/servers` | ✅ tool `server_list` |
| POST `/servers` | ❌ deliberate — creating servers is an admin action with a large blast radius; use the panel UI |
| GET `/servers/{serverID}` | ✅ tool `server_get` |
| PATCH `/servers/{serverID}` | ⚠️ tool `server_patch`, whitelisted fields only (`server_name`); any other field is rejected |
| DELETE `/servers/{serverID}` | ❌ deliberate — irreversible destruction of a server |
| POST `/servers/{serverID}/action/{action}` | ✅ tools `server_start/stop/restart/kill/backup` (5 actions). ❌ deliberately not exposed: `clone_server` (spawns resources), `update_executable` (replaces the server jar — supply-chain risk) |
| POST `/servers/{serverID}/stdin` | ✅ tool `console_send` (+ denylist + audit) |
| GET `/servers/{serverID}/stats` | ✅ tool `server_status` |
| GET `/servers/{serverID}/logs` | ✅ tool `logs_tail` |
| GET `/servers/{serverID}/public` | ❌ deliberate — public status-page data, no value for agents |
| GET `/servers/{serverID}/users` | ❌ deliberate — user-management plane |
| POST `/servers/{serverID}/tasks` | ✅ tool `task_create` |
| GET `/servers/{serverID}/tasks` | ⚠️ upstream stub (always HTTP 500); tool detects it and explains instead of dumping the traceback |
| PATCH `/servers/{serverID}/tasks/{TaskID}` | ✅ tool `task_update` (field whitelist mirrors the upstream patch schema) |
| DELETE `/servers/{serverID}/tasks/{TaskID}` | ✅ tool `task_delete` |
| POST `/servers/{serverID}/tasks/{TaskID}/run` | ❌ deliberate — exists upstream but is not in the public spec; manually triggering tasks is too dangerous for agents |
| GET+POST `/servers/{serverID}/webhook` | ✅ tools `webhook_list` / `webhook_create` (client-side schema pre-validation; webhook URLs may embed secret tokens, so responses echo only scheme+host) |
| PATCH+DELETE+GET `/servers/{serverID}/webhook/{webhookID}` | ✅ tools `webhook_update` / `webhook_delete`. NOTE: the public spec prints these paths with a singular `/server/...` prefix — that route does not exist (verified 404); the real routes use the plural `/servers/...` like everything else |
| POST `/auth/login`, POST `/auth/invalidate_tokens` | ❌ deliberate — crafty-mcp authenticates with a pre-created API key from env/config; no interactive login flow |
| GET `/crafty/check` | ❌ not needed — returns bare `{"status":"ok"}`, already covered by `--probe` |
| GET+PATCH `/crafty/config`, `/crafty/config/customize` | ❌ deliberate — panel-wide configuration; one bad PATCH affects every server on the panel |
| GET+POST `/crafty/announcements`, GET `/crafty/resetPass` | ❌ deliberate — panel maintenance/admin plane |
| GET+POST `/roles`, GET+PATCH+DELETE `/roles/{roleID}`, `/roles/{roleID}/servers`, `/roles/{roleID}/users` | ❌ deliberate — role administration |
| GET+POST `/users`, GET+PATCH+DELETE `/users/{userID}`, `/users/{userID}/permissions`, `/users/{userID}/pfp`, `/users/{userID}/public` | ❌ deliberate — user administration |
| GET `/metrics`, `/metrics/host`, `/metrics/servers/{serverID}` | ❌ deliberate — Prometheus text exposition outside `/api/v2/` (would need a guard exception + text parser); the same CPU/memory numbers are available as JSON via `server_status` |

Plus the **undocumented file-manager API** (verified live, see table above): fully implemented
— list, read (paginated/base64), write (verified + backup), create, rename, move, copy,
delete, upload, download.

Summary: every operation an agent plausibly needs for managing game servers is implemented;
the remaining ones are user/role/panel/metrics administration that is intentionally left out
to keep the agent's blast radius small. The exclusion list above is the contract — if a future
release needs one of them, add it explicitly with its own guard tier.
