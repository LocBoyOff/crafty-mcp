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
| DELETE | `/api/v2/servers/{serverID}` | delete server | admin-tier tool `server_delete` (per-call 'yes' + `confirm: true`; irreversible) |
| POST | `/api/v2/servers/{serverID}/action/{action}` | lifecycle action | enum: `clone_server, start_server, stop_server, restart_server, kill_server, backup_server, update_executable`. All seven are exposed as tools (`server_start/stop/restart/kill/backup/clone/update_executable`, danger tier). clone requires a stopped server upstream; `update_executable` is absent from some builds and will surface a clean panel error there |
| POST | `/api/v2/servers/{serverID}/stdin` | console command | body is `text/plain`, no leading slash. Equivalent of typing into the server console |
| GET | `/api/v2/servers/{serverID}/stats` | live stats | `running`, `online`, `version`, CPU/memory fields; includes an icon blob that crafty-mcp strips |
| GET | `/api/v2/servers/{serverID}/logs` | console log lines | returns `data: [strings]`; the panel UI HTML-escapes them |
| GET | `/api/v2/servers/{serverID}/tasks` | scheduled tasks | **Upstream stub**: in current Crafty builds the handler is `# TODO: create and read` with a mismatched `get(server_id, task_id)` signature, so listing always answers HTTP 500 (Tornado TypeError). crafty-mcp detects this and explains it instead of dumping the traceback |
| POST | `/api/v2/servers/{serverID}/tasks` | create schedule | fields: `name, enabled, action, interval, interval_type, command, cron_string, one_time, delay, parent` |
| PATCH | `/api/v2/servers/{serverID}/tasks/{TaskID}` | modify schedule | implemented upstream (`task_patch_schema`) |
| DELETE | `/api/v2/servers/{serverID}/tasks/{TaskID}` | delete schedule | implemented upstream |
| POST | `/api/v2/servers/{serverID}/tasks/{TaskID}/run` | trigger a task immediately | ✅ admin-tier tool `task_run` (optional `cascade` to reaction tasks) |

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

## Coverage matrix vs the official OpenAPI spec (audited December 2026, v0.5.0)

The public spec defines 26 paths / 47 method-operations. **Every operation is implemented**;
the safety model (ULTIMATE edition) hides nothing from `tools/list` — reads run free, and every
mutating call is bound to one explicit user 'yes' via `confirm: true` plus an audit-log entry.
Tier legend: R = read, W = write, D = danger/lifecycle, A = admin plane (all mutating tiers
share the same single confirm anchor).

| Operation | Status in crafty-mcp |
|---|---|
| GET `/servers` | ✅ R `server_list` |
| POST `/servers` | ✅ A `server_create` (body mirrors CreateJavaServer/CreateBedrockServer schemas) |
| GET `/servers/{serverID}` | ✅ R `server_get` |
| PATCH `/servers/{serverID}` | ⚠️ D `server_patch`, whitelisted fields only (`server_name`) |
| DELETE `/servers/{serverID}` | ✅ A `server_delete` (irreversible; extra warning text) |
| POST `/servers/{serverID}/action/{action}` | ✅ all 7 actions as D-tier tools: start/stop/restart/kill/backup/clone/update_executable |
| POST `/servers/{serverID}/stdin` | ✅ D `console_send` (per-call confirm anchor + audit) |
| GET `/servers/{serverID}/stats` | ✅ R `server_status` |
| GET `/servers/{serverID}/logs` | ✅ R `logs_tail` |
| GET `/servers/{serverID}/public` | ✅ A `server_public` |
| GET `/servers/{serverID}/users` | ✅ A `server_users` |
| POST `/servers/{serverID}/tasks` | ✅ W `task_create` |
| GET `/servers/{serverID}/tasks` | ⚠️ upstream stub (always HTTP 500); R `tasks_list` detects it and explains instead of dumping the traceback |
| PATCH `/servers/{serverID}/tasks/{TaskID}` | ✅ W `task_update` (field whitelist mirrors the upstream patch schema) |
| DELETE `/servers/{serverID}/tasks/{TaskID}` | ✅ W `task_delete` |
| POST `/servers/{serverID}/tasks/{TaskID}/run` | ✅ A `task_run` (optional cascade) |
| GET+POST `/servers/{serverID}/webhook` | ✅ R `webhook_list` / W `webhook_create` (client-side schema pre-validation; webhook URLs may embed secret tokens, so responses echo only scheme+host) |
| PATCH+DELETE+GET `/servers/{serverID}/webhook/{webhookID}` | ✅ W `webhook_update` / `webhook_delete`. NOTE: the public spec prints these paths with a singular `/server/...` prefix — that route does not exist (verified 404); the real routes use the plural `/servers/...` like everything else |
| POST `/auth/login` | ✅ A `panel_login` (session token deliberately withheld from output; API-key auth preferred) |
| POST `/auth/invalidate_tokens` | ✅ A `panel_invalidate_tokens` (may end other sessions) |
| GET `/crafty/check` | ❌ only deliberate exclusion — returns bare `{"status":"ok"}`, already covered by `--probe` |
| GET+PATCH `/crafty/config` | ✅ A `panel_config_get` / `panel_config_patch` (whitelisted keys; affects every server on the panel) |
| GET+PATCH `/crafty/config/customize` | ✅ A `panel_customize_get` / `panel_customize_patch` (opacity/photo, 1 MB cap) |
| GET+POST `/crafty/announcements` | ✅ A `announcements_get` / `announcement_dismiss` (POST clears a notification by id) |
| GET `/crafty/resetPass` | ✅ A `panel_reset_pass` (semantics build-dependent; verify state afterwards) |
| GET+POST `/roles`, item ops, `/roles/{roleID}/servers`, `/roles/{roleID}/users` | ✅ A `roles_list`, `role_get/create/update/delete`, `role_servers`, `role_users` |
| GET+POST `/users`, item ops, `/permissions`, `/pfp`, `/public` | ✅ A `users_list`, `user_get/create/update/delete`, `user_permissions`, `user_pfp`, `user_public` |
| GET `/metrics`, `/metrics/host`, `/metrics/servers/{serverID}` | ✅ R `metrics` (scope=panel/host/server). Prometheus text outside `/api/v2/` — the transport guard allows exactly these three paths; parsed to `{metric: value}` |

Plus the **undocumented file-manager API** (verified live, see table above): fully implemented
— list, read (paginated/base64), write (verified + backup), create, rename, move, copy,
delete, upload, download.

Summary: full spec coverage (one redundant endpoint excluded on purpose). The safety model is
transparency-first with a single mechanical anchor: nothing is hidden; reads are free; every
mutation requires an explicit per-call 'yes' from the human expressed as `confirm: true`
(one confirmation covers exactly one call), and everything lands in the default-on audit log.
