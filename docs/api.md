<!-- codedocs:generated -->
# API

The server speaks JSON over HTTP on `BRIDGE_HOST:BRIDGE_PORT` (default
`http://127.0.0.1:8765`; `https://` when TLS is set). Every request must come from an
allowed IP, or it gets `403 {"detail":"forbidden"}`. Every `/v1` route also needs
`Authorization: Bearer <token>`, else `401`. Errors use FastAPI's
`{"detail": "..."}` shape; FastAPI answers `422` when a body fails model validation.
There is no OpenAPI page (`/docs` and `/openapi.json` are disabled).

## Endpoints

| Method | Path | Purpose | Handler |
|---|---|---|---|
| GET | `/health` | Status, Codex version, limits; no token needed | [`health` route](../codex_bridge/server.py#L829) |
| GET | `/v1/sessions` | Session records, newest first | [`sessions` route](../codex_bridge/server.py#L836) |
| POST | `/v1/workspaces` | Upload a `.tar.gz` as a new workspace | [`upload_workspace` route](../codex_bridge/server.py#L840) |
| GET | `/v1/workspaces/{id}/diff` | All changes since upload, as a patch | [`workspace_diff` route](../codex_bridge/server.py#L869) |
| DELETE | `/v1/workspaces/{id}` | Delete a workspace | [`delete_workspace` route](../codex_bridge/server.py#L876) |
| POST | `/v1/runs` | Run once, return the result | [`run` route](../codex_bridge/server.py#L883) |
| POST | `/v1/runs/stream` | Run once, stream NDJSON messages | [`run_stream` route](../codex_bridge/server.py#L891) |

## GET /health

```json
{"status": "ok", "codex_version": "codex-cli 0.179.0", "active_runs": 0,
 "max_concurrent": 1, "full_access_allowed": false, "max_upload_mb": 50}
```

The client reads `max_upload_mb` before packing a folder.

## GET /v1/sessions

A list of session records (fields in [Data model](data-model.md#sessionsjson)), sorted by
`last_used`, newest first. Feature: [Sessions and chat](features/sessions-and-chat.md).

## POST /v1/workspaces

Body: raw `.tar.gz` bytes (`Content-Type: application/gzip`). Returns
`{"workspace_id": "e093f0ffc162", "files": 3, "bytes": 1234}`.
Feature: [Workspaces and patches](features/workspaces-and-patches.md).

| Status | When |
|---|---|
| 400 | Not a gzip tar; absolute, drive-letter or `..` path; a name Windows cannot hold; two paths differing only by case |
| 413 | Over `BRIDGE_MAX_UPLOAD_MB` compressed, `BRIDGE_MAX_UPLOAD_FILES` files, or `BRIDGE_MAX_UNPACKED_MB` unpacked |

## GET /v1/workspaces/{id}/diff

Commits any loose changes, then returns `git diff --binary <baseline> HEAD` as
`text/x-diff` (empty when nothing changed). `404` for an unknown id.

## DELETE /v1/workspaces/{id}

Returns `{"deleted": "<id>"}`; `404` for an unknown id. Waits for a run in that workspace
to finish first.

## POST /v1/runs/stream

Request body ([`RunRequest`](../codex_bridge/server.py#L180)):

| Field | Type | Required | Notes |
|---|---|---|---|
| `prompt` | string | yes | Sent to Codex on stdin |
| `sandbox` | `read-only` / `workspace-write` / `danger-full-access` | no | Default `read-only`; full access 403 unless enabled |
| `session_id` | UUID string | no | Resume this Codex session |
| `workspace_id` | string | no | Run in an uploaded workspace |
| `workdir` | string | no | Server folder under the workspace root or `BRIDGE_ALLOWED_DIRS` |
| `model` | string | no | `[A-Za-z0-9._:-]{1,64}`, passed as `-m` |
| `timeout` | int ≥ 10 | no | Default `BRIDGE_TIMEOUT`, capped at `BRIDGE_MAX_TIMEOUT` |
| `output_schema` | object | no | JSON Schema, passed as `--output-schema` |
| `images` | list of `{name, data_b64}` | no | Decoded to temp files, passed as `-i` |

Response: `application/x-ndjson`, one message per line, in this order:

```json
{"type": "queued", "position": 0}
{"type": "started", "workdir": "C:\\cb\\scratch\\4f1c...", "workspace_id": null, "sandbox": "read-only"}
{"type": "event", "event": {"type": "thread.started", "thread_id": "0f8fad5b-..."}}
{"type": "result", "result": {"status": "completed", "session_id": "0f8fad5b-...", "message": "Hi!", "...": "..."}}
```

`result` ([`RunResult`](../codex_bridge/server.py#L193)) has `status` (`completed`,
`failed`, `timeout`, `cancelled`), `session_id`, `workspace_id`, `message` (last agent
message), `commands` (command, exit code, status), `file_changes`, `usage`, `error`,
`warnings` (non-fatal `error` events, such as Codex notices about deprecated config),
`duration_s`, `patch` and `diffstat` (workspaces only, `null` when nothing changed).

| Status | When |
|---|---|
| 400 | Bad `session_id`, `model` or image base64 |
| 403 | `danger-full-access` while disabled; `workdir` outside the allowed folders |
| 404 | Unknown `workspace_id`; `workdir` does not exist |
| 422 | Body fails the model (missing `prompt`, `timeout` < 10, unknown sandbox) |

These come back as normal HTTP errors, never inside the stream. Closing the connection
cancels the run. Feature: [Run a prompt](features/run-a-prompt.md).

```bash
curl -N -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"prompt": "say hi"}' http://127.0.0.1:8765/v1/runs/stream
```

## POST /v1/runs

Same body and errors as `/v1/runs/stream`; returns only the `RunResult` once the run
ends. It does not cancel when the client disconnects.

## CLI

### cbridge

Entry: [`main`](../codex_bridge/cli.py#L709); arguments in
[`build_parser`](../codex_bridge/cli.py#L646). Every command except `login` accepts
`--url` and `--token`.

| Command | What it does |
|---|---|
| `cbridge login --url U --token T [--ca-cert FILE]` | Saves the certificate (refusing a file that holds a private key), prints its fingerprint, saves `config.json`, then checks `/health` and the token |
| `cbridge health` | Prints status, Codex version, active runs, full-access flag, upload limit |
| `cbridge ask [PROMPT]` | Runs one prompt; flags below |
| `cbridge chat [ask flags]` | Interactive loop; `/new`, `/session`, `/diff`, `/exit` |
| `cbridge sessions` | Table of id, turns, status, last used, title |
| `cbridge diff [SESSION] [--apply] [-o FILE]` | Cumulative patch of the session's workspace (default: last session) |
| `cbridge clean WORKSPACE` | Deletes a server workspace |

`ask` flags: `-s/--sandbox`, `-u/--upload DIR`, `-C/--cd PATH`, `-r/--resume [ID]`,
`-f/--file PATH` (repeatable, text ≤ 256 KB), `-i/--image PATH` (repeatable), `-m/--model`,
`--schema FILE`, `--timeout SEC`, one of `--apply`/`--diff-only`/`--no-apply`, `--json`
(raw NDJSON on stdout, no prompts), `-q/--quiet`, `-v/--verbose` (reasoning lines).

| Exit code | Meaning |
|---|---|
| 0 | Completed |
| 1 | Run failed or timed out; `diff --apply` could not apply |
| 2 | Usage or config error, or a 4xx answer such as 400/403/404/413 |
| 3 | Server unreachable, TLS verification failed, IP refused, or token refused |
| 130 | Cancelled with Ctrl-C |

> ⚠️ **Unclear:** `cbridge login` saves `config.json` before it checks the server, so a login with a wrong token or URL still replaces the saved configuration.

### cbridge-server

Entry: [`main`](../codex_bridge/server.py#L950).

| Command | What it does |
|---|---|
| `cbridge-server` or `cbridge-server serve` | Checks settings, then serves; exit 2 with a message on an unsafe configuration |
| `cbridge-server init-tls --ip ADDR [--out DIR]` | Writes `cert.pem` and a locked `key.pem`, prints the fingerprint and the settings to use |

<!-- codedocs:footer:start -->

---
<sub>Generated by code-to-docs from `d3e2293` on 2026-12-20. Remove the <code>codedocs:generated</code> marker at the top to stop regeneration of this page.</sub>
<!-- codedocs:footer:end -->
