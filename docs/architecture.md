<!-- codedocs:generated -->
# Architecture

codex-bridge is two small processes on two Windows machines: a FastAPI server that wraps
the owner's logged-in Codex CLI, and a command-line client. A run is one HTTP request; the
server queues it, starts one `codex exec --json` process, streams its JSONL events back as
NDJSON, and ends with a result that can carry a git patch. Files on the client change only
when the client applies that patch. There is no database: state lives in a JSON file and in
per-workspace git repositories on the server's disk.

## Components

```mermaid
flowchart LR
  cli["cbridge (cli.py)"] -->|"HTTPS or SSH tunnel"| guard["IPAllowlist"]
  guard --> app["FastAPI routes"]
  app --> bridge["Bridge run engine"]
  bridge --> job["Job Object (winproc.py)"]
  job --> codex["codex exec --json"]
  bridge --> git["git per workspace"]
  bridge --> store[("sessions.json")]
  codex --> home[("%USERPROFILE%/.codex login")]
```

| Component | Responsibility | Code |
|---|---|---|
| Client | Prompt building, streaming render, upload, patch apply, config | [`cli.py`](../codex_bridge/cli.py), [`render.py`](../codex_bridge/render.py), [`packing.py`](../codex_bridge/packing.py) |
| Network guard | Allow only listed peers, before anything else | [`netguard.py`](../codex_bridge/netguard.py) |
| HTTP layer | Routes, token check, access log, NDJSON streaming | [`create_app`](../codex_bridge/server.py#L815), [`NDJSONStream`](../codex_bridge/server.py#L737), [`AccessLog`](../codex_bridge/server.py#L783) |
| Run engine | Validation, folder choice, queue, Codex process loop, results | [`Bridge`](../codex_bridge/server.py#L300) |
| Process control | Kill-on-close Job Objects | [`winproc.py`](../codex_bridge/winproc.py) |
| Workspaces | Safe unpacking, git snapshots, patches | [`Bridge.create_workspace`](../codex_bridge/server.py#L592), [`vet_members`](../codex_bridge/server.py#L678) |
| TLS | Certificate generation and key checks | [`tls.py`](../codex_bridge/tls.py) |

## Main flow: an upload-and-edit run

```mermaid
sequenceDiagram
  participant C as cbridge
  participant S as server
  participant X as codex exec
  C->>S: POST /v1/workspaces (.tar.gz)
  S-->>C: workspace_id
  C->>S: POST /v1/runs/stream
  S->>S: pre-run commit
  S->>X: prompt on stdin
  X-->>S: JSONL events
  S-->>C: NDJSON events
  S->>S: after-run commit, diff
  S-->>C: result with patch
  C->>C: git apply --check, git apply
```

The client packs the folder and uploads it; the server unpacks it into a fresh git
repository. The run streams events while Codex works, then returns the patch between the
two commits, and the client applies it after asking. Details:
[Workspaces and patches](features/workspaces-and-patches.md),
[Apply changes locally](features/apply-changes-locally.md).

## Layers and boundaries

Server: `netguard` → routes in `create_app` → `Bridge` → `winproc` / git / `SessionStore`.
Routes stay thin: they parse input, set the ids the access log prints, and delegate.
`Bridge` never touches HTTP except to raise `HTTPException` for validation results.

Client and server share code only through [`packing.py`](../codex_bridge/packing.py)
(the skip list both use) and [`tls.py`](../codex_bridge/tls.py) (fingerprints). The
client depends on httpx alone; the server's dependencies are the `server` extra.

## Tech stack

| Concern | Technology | Configured in |
|---|---|---|
| HTTP server | FastAPI on uvicorn (Proactor event loop on Windows) | [`serve`](../codex_bridge/server.py#L906) |
| Request models | pydantic v2 | [`RunRequest`](../codex_bridge/server.py#L180) |
| HTTP client | httpx | [`Api`](../codex_bridge/cli.py#L130) |
| Certificates | cryptography (EC P-256) | [`init_tls`](../codex_bridge/tls.py#L164) |
| Process trees | Windows Job Objects through ctypes | [`winproc.py`](../codex_bridge/winproc.py) |
| Change tracking | git through subprocess | [`Bridge.git`](../codex_bridge/server.py#L569) |
| Packaging | setuptools, console scripts `cbridge`, `cbridge-server` | [`pyproject.toml`](../pyproject.toml) |
| Tests and CI | pytest on `windows-latest` | [`ci.yml`](../.github/workflows/ci.yml) |

## Cross-cutting concerns

- **Authentication:** one bearer token for every `/v1` route, compared in constant time;
  `/health` needs only an allowed IP. See [Network access and TLS](features/network-access.md).
- **Logging:** [`AccessLog`](../codex_bridge/server.py#L783) writes one line per request:
  method, path, status, duration, client IP, session id and workspace id. Prompts, file
  contents, patches and headers are never logged; uvicorn's own access log is off.
- **Errors:** validation problems are `HTTPException`s raised before a stream starts, so
  clients see normal status codes. Run failures are results with `status` and `error`,
  never 5xx. The client maps both to exit codes in [`Api.check`](../codex_bridge/cli.py#L160).
- **Concurrency:** an `asyncio.Semaphore(BRIDGE_MAX_CONCURRENT)` limits runs, and a
  per-folder `asyncio.Lock` keeps two runs (or a run and a diff) out of the same folder.
  Blocking git and tar work runs in `asyncio.to_thread`.
- **Secrets hygiene:** Codex and git run with every `BRIDGE_*` variable removed from their
  environment ([`_child_env`](../codex_bridge/server.py#L243)).

## Deployment and runtime

One server process per Windows user, started with `cbridge-server` as the same user who
ran `codex login` (Codex keeps its login in `%USERPROFILE%\.codex`). The README shows a
Task Scheduler task triggered at log on; a Windows service running as SYSTEM would not
find the login. The server is meant to serve exactly one person, so it is not built to
scale out: one process, in-memory queue and locks.

## Design decisions

- **One `codex exec` process per run, not a long-lived Codex.** Each run is isolated and
  killable; continuity comes from Codex's own `resume`.
- **Prompts go on stdin, never the command line.** npm's `codex.cmd` shim runs through
  `cmd.exe`, so only validated ids, model names and server-made paths are passed as
  arguments.
- **Start suspended, then join the job.** Otherwise `cmd.exe` could start node before the
  Job Object assignment and escape it.
- **Workspaces are git repositories.** Diffing commit to commit gives exact binary-safe
  patches, survives Codex's own commits, and gives a cumulative diff for free.
- **Patches, not sync.** The client's files change only through `git apply`, which checks
  first and is all-or-nothing.
- **In-app access control.** The allowlist lives in the app, so it holds even if the
  firewall rule is wrong; the firewall rule is an extra layer set up once by hand.

> 📝 **Needs input:** Whether a Windows service or other always-on deployment is wanted later; the current design assumes a logged-in user session.

## Related

- [Code map](code-map.md)
- [Data model](data-model.md)
- [API](api.md)

<!-- codedocs:footer:start -->

---
<sub>Generated by code-to-docs from a non-git tree on 2026-12-20. Remove the <code>codedocs:generated</code> marker at the top to stop regeneration of this page.</sub>
<!-- codedocs:footer:end -->
