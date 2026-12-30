# codex-bridge build spec
2026-12-20 · @Shiv
## Overview
codex-bridge lets one person drive their own logged-in Codex CLI on a server machine from a client CLI on another machine. It has two parts: a FastAPI server that wraps `codex exec --json`, and a Python client CLI called `cbridge`.
**Goals**
- Send prompts from the client and stream the agent’s progress back live.
- Upload a local folder, let Codex work on the server copy, and bring the changes back as a reviewable git patch.
- Hold multi-turn conversations by resuming Codex sessions.
- Keep the server safe by default: read-only sandbox, allowed folders only, one run at a time, timeouts.
**Non-goals**
- Serving more than one person. The bridge runs on the owner’s Codex login and must never be exposed to other users: one bearer token, reached only from the owner’s own machines, either by an SSH tunnel to localhost or by direct IP over TLS from an allowlist of addresses.
- An OpenAI-compatible chat-completions endpoint.
- Live two-way folder sync. Changes come back only as patches the client applies.
**Target environment:** Windows 10 or 11 on both machines, with every command run from PowerShell. The server needs Python 3.11+, Git for Windows, Node.js LTS and Codex CLI 0.179 or newer, running natively with the Windows sandbox (not WSL). The client needs Python 3.11+ and Git for Windows.
## Architecture
<embed {'id': '.20100', 'h': '983aaf58', 'caption': 'architecture · client, SSH tunnel, server, patch return', 'ref': 'node/773c1754-ffc7'}>
A run takes one HTTPS request, through the SSH tunnel or directly to the server’s IP from an allowlisted address. The server queues it, runs `codex exec` in the workspace, streams events back as they happen, and returns the patch with the final result. The client’s files change only when `cbridge` applies that patch.
## Project layout and dependencies
One Python package, installed on both machines with `pip install -e .`, provides two console commands: `cbridge-server` and `cbridge`.
```
codex-bridge/
  pyproject.toml          # package, deps, console scripts
  README.md               # Windows setup, firewall, TLS, usage examples
  .env.example            # every server env var with defaults
  codex_bridge/
    __init__.py
    server.py             # FastAPI app, run engine, workspaces, sessions
    netguard.py           # IP allowlist middleware
    tls.py                # cbridge-server init-tls: self-signed cert + fingerprint
    winproc.py            # Job Object: start and kill a process tree on Windows
    cli.py                # cbridge client
    packing.py            # client-side folder packing (tar.gz)
    render.py             # client-side event rendering
  tests/
    fake_codex.py         # stand-in codex that emits JSONL
    fake_codex.cmd        # @python "%~dp0fake_codex.py" %*  (mirrors npm's codex.cmd shim)
    test_server.py
    test_network.py
    test_cli.py
    test_e2e.py
```
| Part | Dependencies |
| Server | fastapi, uvicorn, pydantic v2, cryptography (certificate generation); git through subprocess; Job Objects through ctypes, no pywin32 |
| Client | httpx only |
| Dev | pytest, pytest-asyncio |
Declare the server deps as an optional extra (`pip install -e ``"``.[server]``"` in PowerShell) so the client machine installs only httpx. Install and run the server from PowerShell, not WSL, so it runs as a normal Windows process next to the native Codex CLI.
## Server configuration
All server settings come from environment variables, loaded once at startup. `BRIDGE_TOKEN` is the only required one.
| Variable | Default | Meaning |
| `BRIDGE_TOKEN` | none (required) | Bearer token, at least 24 characters. Refuse to start otherwise and print `python -c "import secrets; print(secrets.token_urlsafe(32))"`. |
| `BRIDGE_HOST` | `127.0.0.1` | Listen address. `127.0.0.1` for SSH-tunnel use; the server’s LAN address (for example `10.0.5.10`) for direct IP. A non-loopback address requires `BRIDGE_ALLOWED_IPS`, `BRIDGE_TLS_CERT` and `BRIDGE_TLS_KEY`. `0.0.0.0` and `::` are always refused. |
| `BRIDGE_PORT` | `8765` | Listen port. |
| `BRIDGE_ALLOWED_IPS` | empty | Comma-separated client IPs or CIDR ranges, IPv4 or IPv6 (for example `10.0.5.21,10.0.5.32/30`). Loopback is always allowed. |
| `BRIDGE_TLS_CERT` | empty | Server certificate (PEM), normally `%APPDATA%\codex-bridge\tls\cert.pem`. |
| `BRIDGE_TLS_KEY` | empty | Private key (PEM). Refuse to start if its ACL grants access to anyone other than the current user, SYSTEM and Administrators. |
| `CODEX_BIN` | auto | Path to Codex. Auto = `shutil.which("codex")`, which finds npm’s `codex.cmd` shim. Prefer a native `codex.exe` path when one is installed. Tests set it to `tests\fake_codex.cmd`. |
| `BRIDGE_WORKSPACE_ROOT` | `%USERPROFILE%\codex-bridge-workspaces` | Holds `workspaces`, `scratch`, `empty-hooks` and `sessions.json`. Use a short path such as `C:\cb` if repos have deep folders. |
| `BRIDGE_ALLOWED_DIRS` | empty | Extra server folders `workdir` may point into, separated by `;`. Compare paths case-insensitively. |
| `BRIDGE_MAX_CONCURRENT` | `1` | Runs allowed at once; the rest wait in a queue. |
| `BRIDGE_TIMEOUT` | `900` | Default run timeout in seconds. |
| `BRIDGE_MAX_TIMEOUT` | `3600` | Ceiling on any timeout a request asks for. |
| `BRIDGE_ALLOW_FULL_ACCESS` | `0` | Permit the `danger-full-access` sandbox. |
| `BRIDGE_MAX_UPLOAD_MB` | `50` | Largest compressed upload. |
| `BRIDGE_MAX_UNPACKED_MB` | `500` | Largest total size after unpacking. |
| `BRIDGE_MAX_UPLOAD_FILES` | `20000` | Most files in one upload. |
On startup, create the folders under the workspace root, cache the output of `codex --version` for `/health`, then run these checks and exit with a clear message if any fails:
1. The token is at least 24 characters.
2. A non-loopback host has a non-empty allowlist, every entry parses with `ipaddress.ip_network(entry, strict=False)`, and no entry is `0.0.0.0/0` or `::/0`.
3. A non-loopback host has both TLS files set and readable, and the key’s ACL check passes.
4. Print the listening URL, the allowlist and the certificate’s SHA-256 fingerprint.
Run uvicorn with `proxy_headers=False`, and pass `ssl_certfile` and `ssl_keyfile` whenever TLS is set.
**Running the server.** Run it as the same Windows user who ran `codex login`, because Codex keeps its login in `%USERPROFILE%\.codex`. To start it automatically, use a Task Scheduler task triggered “At log on” for that user, not a Windows service running as SYSTEM. Before the first start, run `codex` once interactively so Codex finishes its Windows sandbox setup.
## Server API
Every endpoint except `/health` requires `Authorization: Bearer <token>`, compared with `secrets.compare_digest`; a missing or wrong token returns 401. Before routing, every request, /health included, must come from an address on the IP allowlist, or it gets 403 (see Network access).
| Method and path | Body | Returns |
| `GET /health` | none | `status`, `codex_version`, `active_runs`, `max_concurrent`, `full_access_allowed`, `max_upload_mb` |
| `POST /v1/workspaces` | raw `.tar.gz` bytes (`Content-Type: application/gzip`) | `workspace_id`, `files`, `bytes` |
| `GET /v1/workspaces/{id}/diff` | none | Cumulative patch since upload, `text/x-diff` |
| `DELETE /v1/workspaces/{id}` | none | `{"deleted": id}` |
| `GET /v1/sessions` | none | Session records, newest first |
| `POST /v1/runs` | `RunRequest` | `RunResult` once the run ends |
| `POST /v1/runs/stream` | `RunRequest` | NDJSON stream of bridge messages, ending in a `result` |
**RunRequest**
| Field | Type | Default | Notes |
| `prompt` | string | required | Sent to Codex on stdin. |
| `sandbox` | `read-only` / `workspace-write` / `danger-full-access` | `read-only` | 403 for full access unless enabled. |
| `session_id` | string | none | Resume this Codex session. |
| `workspace_id` | string | none | Run in an uploaded workspace. |
| `workdir` | string | none | Server folder; must sit under the workspace root or an allowed dir, else 403. |
| `model` | string | none | Passed as `-m`. |
| `timeout` | int, at least 10 | `BRIDGE_TIMEOUT` | Capped at `BRIDGE_MAX_TIMEOUT`. |
| `output_schema` | JSON object | none | Written to a temp file, passed as `--output-schema`. |
| `images` | list of `{name, data_b64}` | empty | Decoded to temp files, passed as `-i`. |
**RunResult:** `status` (`completed`, `failed`, `timeout`, `cancelled`), `session_id`, `workspace_id`, `message` (the last agent message), `commands` (command, exit code, status), `file_changes`, `usage`, `error`, `warnings`, `duration_s`, `patch`, `diffstat`.
**Stream messages,** one JSON object per line, in this order:
1. `{"type":"queued","position":n}`
2. `{"type":"started","workdir":…,"workspace_id":…,"sandbox":…}`
3. `{"type":"event","event":<raw Codex event>}`, repeated
4. `{"type":"result","result":<RunResult>}`, always last
Validation errors (unknown workspace, bad workdir, disabled sandbox) must come back as normal HTTP errors, not inside the stream. To do this, pull the first message from the run generator before returning the `StreamingResponse`.
## Run engine
Each run is one `codex exec` process. The engine is a single async generator, `run_events(req)`, used by both run endpoints.
**Command line.** These were checked against `codex exec --help` for Codex CLI 0.179. `-s` and `-C` exist only at the `exec` level; `resume` takes the other flags itself.
```
# new session
codex exec -s <sandbox> -C <workdir> --json --skip-git-repo-check [-m M] [--output-schema F] [-i IMG]... -

# resume
codex exec -s <sandbox> -C <workdir> resume --json --skip-git-repo-check [-m M] [--output-schema F] [-i IMG]... <session_id> -
```
The trailing `-` tells Codex to read the prompt from stdin. Write the prompt, then close stdin: Codex waits for stdin to close before it starts, and stdin avoids argument-length limits and prompts that begin with `-`.
**Choosing the working folder,** in this order:
1. `workspace_id` maps to `workspaces/<id>`; 404 if it is not a valid workspace.
2. `workdir` is resolved with `realpath` and must sit under the workspace root or an allowed dir; 403 or 404 otherwise.
3. `session_id` with a stored record reuses that session’s folder.
4. Otherwise create a fresh `scratch/<random>` folder.
**Process handling**
- **Process tree (****winproc.py****).** Start Codex with `creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`, then assign it to a Job Object created with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` (through ctypes). Do this before writing the prompt: Codex waits for stdin to close before it starts any tool, so no child process can escape the job. Stopping a run = `TerminateJobObject`, which ends Codex and every shell it started. If the server itself crashes, Windows closes the job handle and kills the tree too. If job assignment fails, fall back to `taskkill /PID <pid> /T /F`.
- **Arguments through ****codex.cmd****.** npm’s shim runs through `cmd.exe`, so every argument must be safe there. A `session_id` must be a UUID (`^[0-9a-fA-F-]{36}$`), a `model` must match `^[A-Za-z0-9._:-]{1,64}$`, and all paths are generated by the server. Anything else gets 400 before Codex starts. The prompt never goes on the command line.
- **Windows sandbox.** The bridge’s `-s` flag sets the policy, and Codex’s native Windows sandbox enforces it. Its mode (`mxc`, `elevated` or `unelevated`) is configured in the server user’s `%USERPROFILE%\.codex\config.toml` under `[windows]`; the bridge does not change it.
- **I/O.** Use the default Proactor event loop, which Windows needs for subprocesses. Set the stdout reader limit to 16 MB, since one event can hold large command output. Drain stderr in a background task and keep the last 8 KB. Decode as UTF-8 regardless of the console code page, strip trailing `\r\n`, parse each line as JSON, skip lines that fail to parse, and forward each event as an `event` message.
**Turning events into a result**
| Codex event | Effect on RunResult |
| `thread.started` | Set `session_id` from `thread_id`; save the session record (workdir, workspace, title = first 80 characters of the prompt). |
| `item.completed`, item type `agent_message` | Append its `text`; `message` = the last one. |
| `item.completed`, item type `command_execution` | Append `command`, `exit_code`, `status` to `commands`. |
| `item.completed`, item type `file_change` | Extend `file_changes` with the item’s `changes`. |
| `item.completed`, item type `error` | Add to `warnings`. |
| `turn.completed` | Set `usage`. |
| `turn.failed` | Set `error` from the event’s message. |
| `error` | Add to `warnings`: Codex also emits it for notices it recovers from (deprecated config). The run fails only on a non-zero exit or `turn.failed`; then the last warning explains it if no `error` is set. |
The final status is `completed` on exit code 0 with no error, otherwise `failed`, using the last stderr line when no event gave an error.
**Queue, timeout and cancel**
- An `asyncio.Semaphore(BRIDGE_MAX_CONCURRENT)` gates runs, and a per-folder lock stops two runs from touching the same folder. Send `queued` before waiting on them.
- The timeout covers the whole run, measured from when the run gets a slot. When it expires, terminate the run’s Job Object and set `status=timeout`.
- If the client disconnects or the generator is closed (`CancelledError` or `GeneratorExit`), terminate the Job Object and set `status=cancelled`.
- Always end with a `result` message; after every turn, update the session record with its turn count and last status.
## Workspaces and patch flow
An uploaded folder becomes a git repository on the server, so every run’s changes come back as one exact patch.
**Upload, on the server (****POST /v1/workspaces****)**
1. Read the request body as a stream and stop with 413 once it passes `BRIDGE_MAX_UPLOAD_MB`.
2. Create `workspaces/<12-hex-id>/` and unpack the archive safely (rules below).
3. Run `git init`, write the `.bridge-baseline` marker file, and add it to `.git/info/exclude`. If the upload has no top-level `.gitignore`, also add the client's packing skip list to `.git/info/exclude` (see Ignored files).
4. Commit everything as `baseline (uploaded)` and store that commit hash in `.bridge-baseline`.
5. If anything fails, delete the folder and return 400.
**Safe unpacking**
- Convert `\` to `/` and strip leading `./`. Reject absolute paths, drive letters (`C:`), UNC paths and any `..` part with 400.
- Reject names Windows cannot hold: the characters `< > : " | ? *` or control characters, names ending in a dot or a space, and reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1` to `COM9`, `LPT1` to `LPT9`, with or without an extension). Return 400 naming the first bad path.
- Reject two paths that differ only by letter case, since NTFS treats them as one file. Return 400.
- Skip anything under `.git/`, so no hooks or config arrive from outside.
- Keep regular files and folders only; skip symlinks, hard links and special entries.
- Enforce `BRIDGE_MAX_UPLOAD_FILES` and `BRIDGE_MAX_UNPACKED_MB` using the sizes in the archive headers.
- Call `extractall(members=vetted, filter='data')`. Write file bytes exactly as stored, with no line-ending conversion.
- Deep repos can exceed Windows’ 260-character path limit. Enable long paths on the server once (admin: `LongPathsEnabled = 1` under `HKLM\SYSTEM\CurrentControlSet\Control\FileSystem`) or keep `BRIDGE_WORKSPACE_ROOT` short.
**Snapshots around each run in a workspace**
1. Before the run: `git add -A`, commit `pre-run snapshot` with `--allow-empty`, and record HEAD as `pre`.
2. Codex runs.
3. After the run: commit again as `after run (<status>)`. Set `patch = git diff --binary pre HEAD` and `diffstat = git diff --stat pre HEAD`; leave both null if nothing changed.
4. Diffing commit to commit means changes still come back if Codex makes its own commits.
Run every git command with `-c user.name=codex-bridge -c user.email=codex-bridge@localhost -c commit.gpgsign=false -c core.hooksPath=``<root>\empty-hooks -c core.autocrlf=false -c core.longpaths=true`, and use `--no-verify` on commits. `core.autocrlf=false` keeps every file byte for byte, so CRLF files produce patches that apply cleanly on the client. `empty-hooks` is an empty folder the server creates at startup, because Windows has no `/dev/null` for git to point at.
**Cumulative diff (****GET /v1/workspaces/{id}/diff****):** take the workspace lock, snapshot, then return `git diff --binary <baseline> HEAD`.
**Ignored files:** files that Codex creates and the uploaded `.gitignore` ignores (build output, caches) never show up in patches. This is intended. An upload with no top-level `.gitignore` instead ignores the same names the client skips when packing: `node_modules/`, `__pycache__/`, `.venv/`, `venv/`, `.mypy_cache/`, `.pytest_cache/`, `dist/`, `build/`, `Thumbs.db`, `desktop.ini` and `*.pyc`, at any depth. Without this, caches that Codex creates, for example by running tests, would come back in patches even though the client never uploads them. Server and client share one list (`packing.exclude_patterns()`), so they cannot drift apart.
## Client CLI (`cbridge`)
`cbridge` uses argparse and httpx. Progress goes to stderr and only the final answer goes to stdout, so it works in pipes.
**Config and state**
- Server URL and token are resolved in this order: flags (`--url`, `--token`), then environment (`CODEX_BRIDGE_URL`, `CODEX_BRIDGE_TOKEN`), then `%APPDATA%\codex-bridge\config.json`. The default URL is `http://127.0.0.1:8765` (SSH tunnel); for direct IP use `https://<server-ip>:8765`.
- `cbridge login --ca-cert FILE` copies the server certificate to `%APPDATA%\codex-bridge\server-cert.pem`. Every request then verifies against that file only (httpx `verify=`), never the Windows certificate store. There is no option to skip verification.
- Refuse an `http://` URL whose host is not loopback (exit 2).
- `%APPDATA%\codex-bridge\state.json` remembers the last session id, its workspace id, and the local folder it was uploaded from.
- `%APPDATA%` is readable only by the user’s own account by default; never widen its permissions.
**Commands**
| Command | Purpose |
| `cbridge login --url U --token T` [--ca-cert FILE] | Copy the certificate, show its SHA-256 fingerprint to compare with the server’s startup output, save the config, then call `/health` to check it works. |
| `cbridge health` | Show server status and Codex version. |
| `cbridge ask [PROMPT]` | Run one prompt and stream progress (flags below). |
| `cbridge chat [same flags as ask]` | Interactive conversation in one session; `/new`, `/session`, `/diff`, `/exit`. |
| `cbridge sessions` | Table of session id, title, turns, last status, last used. |
| `cbridge diff [SESSION] [--apply] [-o FILE]` | Fetch the cumulative patch for the session’s workspace (default: the last session). |
| `cbridge clean WORKSPACE` | Delete a server workspace. |
**ask**** flags**
| Flag | Meaning |
| `PROMPT` | Prompt text. If omitted or `-`, read it from stdin. If stdin is piped and a prompt is also given, append stdin as a `<stdin>` block. |
| `-s, --sandbox` | `read-only` (default), `workspace-write`, `danger-full-access`. |
| `-u, --upload DIR` | Pack and upload `DIR`, run in it, and switch the sandbox to `workspace-write` unless `-s` was given. |
| `-C, --cd PATH` | Server-side folder. |
| `-r, --resume [ID]` | Continue a session; with no id, the last one. The run reuses that session’s workspace automatically. |
| `-f, --file PATH` | Repeatable. Add a text file as `<file path="…">…</file>` in the prompt; max 256 KB each, binary files rejected. |
| `-i, --image PATH` | Repeatable. Send as base64. |
| `-m, --model` | Model name. |
| `--schema FILE` | JSON Schema for structured output. |
| `--timeout SEC` | Run timeout. |
| `--apply` / `--diff-only` / `--no-apply` | What to do with a returned patch (default: ask). |
| `--json` | Print raw NDJSON messages to stdout, with no rendering and no prompts. |
| `-q, --quiet` | Hide progress; print only the final message. |
**Packing (****packing.py****)**
- If the folder is a git work tree, take the file list from `git ls-files -co --exclude-standard -z`.
- Otherwise walk the folder, skipping `.git`, `node_modules`, `__pycache__`, `.venv`, `venv`, `.mypy_cache`, `.pytest_cache`, `dist`, `build`, `Thumbs.db`, `desktop.ini` and `*.pyc`.
- Skip symlinks and junctions. Build a `tar.gz` in memory with paths relative to the folder and `/` separators. Read files in binary mode so CRLF line endings survive. Fail before uploading if the archive passes the server’s `max_upload_mb` (read from `/health`).
**Progress rendering (****render.py****)** writes to stderr, with color only when stderr is a terminal (turn on virtual-terminal mode for the Windows console first) and `NO_COLOR` is unset:
- `item.started` command → `▸ $ <command>`; `item.completed` command → `  ✓` or `  ✗ exit N`.
- `file_change` → `  ✎ <path> (<kind>)`; `mcp_tool_call` → `  ⚙ server.tool`; `web_search` → `  search: <query>`.
- `reasoning` → first line, dimmed, only with `-v`.
- `queued` with position above 0 → `waiting for a free slot…`.
- At the end: `session <id> · <in> in (<cached> cached) / <out> out tokens · 12.3s`.
**Applying a patch**
1. Show the diffstat, then prompt `Apply to <dir>? [y/N/d]`, where `d` shows the full diff through `more` and asks again.
2. Write the patch to a temp file and run `git -c core.autocrlf=false apply --check --binary` in the local folder.
3. If the check passes, run `git -c core.autocrlf=false apply --binary`. If it fails and the folder is a git repo, try `--3way`. Otherwise save the patch as `codex-bridge-<session>.patch`, change nothing, and print how to apply it by hand.
4. With `--resume`, apply in the folder recorded in `state.json`.
**Ctrl-C and exit codes**
- Ctrl-C closes the HTTP stream, which makes the server kill the run. Print `cancelled` and exit 130.
- Other exit codes: 0 completed, 1 run failed or timed out, 2 usage or config error, 3 cannot reach the server, TLS verification failed (print the expected fingerprint), IP refused, or authentication failed.
## Security requirements
The bridge runs an agent that can execute commands as the owner, so every rule below is required, not optional.
- **Single user.** One token, no user accounts and no multi-user features: the bridge runs on one person’s Codex login. It is reached only from the owner’s own machines, by an SSH tunnel to localhost or by direct IP (see Network access).
- **Token.** At least 24 characters, compared in constant time. Over direct IP it travels only inside TLS. Never log it, never put it in a URL, and keep it only in `%APPDATA%`.
- **Network.** A non-loopback listener needs an allowlist with no catch-all range, and TLS. Proxy headers are ignored.
- **Sandbox.** `read-only` by default; `workspace-write` only when asked for; `danger-full-access` refused with 403 unless `BRIDGE_ALLOW_FULL_ACCESS=1`.
- **Paths.** Resolve every path before checking it against the allowed roots, comparing case-insensitively; this defeats junction, symlink and `..` tricks. Treat workspace ids as opaque and check them with `_is_workspace` (inside `workspaces`, has `.git` and `.bridge-baseline`).
- **Uploads.** Size, file-count and unpacked-size limits; Windows-invalid and case-colliding names rejected; no links or special entries; no `.git` from outside; git hooks disabled for every server git call.
- **Processes.** Each run in its own Job Object; validated arguments only; a hard timeout; killed when the client disconnects; at most `BRIDGE_MAX_CONCURRENT` at once.
- **Logs.** Log method, path, status, duration, client IP, session id and workspace id. Never log prompts, file contents or patches.
- **Client.** Never apply a patch silently unless `--apply` was given. Always run `git apply --check` first, and never touch files outside the target folder (`git apply` already refuses paths that leave it).
## Network access: direct IP
Direct IP access is for the owner’s own Windows machines. Access control lives in the app: the IP allowlist middleware decides who may connect, the token proves it is you, and TLS encrypts everything on the wire. The firewall rule below is a one-time setup step; the server does not check it.
**Fixed client addresses.** The allowlist only works if client addresses stay the same, so give each client machine a static IP or a DHCP reservation. VPN addresses change between connections; over VPN, use the SSH tunnel instead, which needs Windows’ built-in OpenSSH Server turned on on the server.
**Firewall setup (one time).** The first time the server listens on a network address, Windows asks whether to allow `python.exe`. Clicking Allow opens Python to every machine on that network. Instead, dismiss the prompt and run this once from an admin PowerShell, limited to your client’s address:
```powershell
New-NetFirewallRule -DisplayName "codex-bridge" -Direction Inbound `
  -Protocol TCP -LocalPort 8765 -RemoteAddress 10.0.5.21 `
  -Action Allow -Profile Domain,Private

# add or change allowed clients later
Set-NetFirewallRule -DisplayName "codex-bridge" -RemoteAddress 10.0.5.21,10.0.5.22

# check
Get-NetFirewallRule -DisplayName "codex-bridge" | Get-NetFirewallAddressFilter
```
If `python.exe` was already allowed through that prompt, remove that broader rule under Windows Defender Firewall, Allowed apps. Company IT policy can override local firewall rules, so check with IT if the rule has no effect.
**IP allowlist middleware (****netguard.py****)**
- A plain ASGI middleware that runs before routing and auth, on every route including `/health`.
- The source address is `scope["client"][0]`, the TCP peer. Never read `X-Forwarded-For`, `X-Real-IP` or `Forwarded`.
- Convert IPv4-mapped IPv6 addresses (`::ffff:10.0.5.21`) to IPv4 before matching. Loopback is always allowed.
- Refuse with 403 `{"detail":"forbidden"}` and no further hint, and log the refused address at WARNING.
**TLS certificate (****cbridge-server init-tls****)**
- `cbridge-server init-tls --ip 10.0.5.10` uses the `cryptography` package to write a self-signed certificate (EC P-256, valid 825 days, subjectAltName = that IP) and its key to `%APPDATA%\codex-bridge\tls`. No OpenSSL install is needed.
- It locks the key to the current user by running `icacls <key> /inheritance:r /grant:r <user>:F`, then prints the certificate’s SHA-256 fingerprint.
- Copy only `cert.pem` to the client, never the key, then run `cbridge login --url https://10.0.5.10:8765 --token <token> --ca-cert cert.pem` and check that the fingerprint matches the server’s.
- If the server’s IP changes, rerun `init-tls` with the new IP and log in again. Renew the certificate before it expires.
- If the company has an internal certificate authority, a certificate from it works the same way: give the CA certificate to `--ca-cert`.
## Testing
All tests run on Windows without a Codex login by pointing `CODEX_BIN` at `tests``\``fake_codex.``cmd`, which calls `fake_codex.py` the same way npm’s shim calls Codex. Finish with one manual smoke test against the real Codex.
**fake_codex.py**
Parse the same argument shape as the real CLI (`exec`, `-s`, `-C`, optional `resume <id>`, a final `-`) and read the prompt from stdin. Then print these JSONL lines:
1. `thread.started` with a new UUID, or the resumed id.
2. `turn.started`.
3. `item.started` and `item.completed` for a `command_execution` (`ls`, exit 0).
4. If the sandbox is `workspace-write` and the prompt contains `edit`: change one existing file, create `NOTES.md`, and emit a `file_change` item.
5. `item.completed` for an `agent_message` that echoes the prompt.
6. `turn.completed` with a `usage` object.
Trigger words in the prompt change its behavior: `sleep` waits 60 seconds (timeout test), `fail` emits `turn.failed` and exits 1, `noisy` writes 1 MB to stderr.
**Test cases**
| Area | Case | Expected |
| Auth | No token, or a wrong token | 401 on every `/v1` route |
| Run | Simple prompt | `completed`, `message` echoes the prompt, `session_id` set |
| Stream | Simple prompt | Lines in order `queued`, `started`, events, `result` |
| Resume | Second run with `session_id` | Same id; same folder; session `turns` = 2 |
| Upload | Small tree | `workspace_id` returned; baseline commit exists |
| Upload | `../evil`, `/etc/x`, a symlink, a `.git/hooks` file | 400 for the first two; the last two skipped |
| Upload | Too large, too many files | 413 |
| Patch | `edit` prompt with `workspace-write` | `patch` and `diffstat` set; `git apply` on a copy of the original tree reproduces the change |
| Patch | `read-only` run | `patch` null |
| Diff | Two edit turns | Cumulative diff holds both |
| Paths | `workdir` outside the allowed roots, including through a symlink | 403 |
| Sandbox | `danger-full-access` while disabled | 403 |
| Timeout | `sleep` with `timeout=10` | `timeout` status; process gone |
| Cancel | Close the stream mid-run | Fake process and its children gone (check with tasklist) |
| Queue | Two runs at once with `MAX_CONCURRENT=1` | Second shows `queued` and starts after the first ends |
| Failure | `fail` | `failed`, `error` set |
| Notice, then success | `warn` | `completed`, `warnings` set, `error` null |
| Notice, then exit 1 | `warn` + `die` | `failed`, `error` = the notice |
| Startup | Short token; non-loopback host | Refuses to start with a clear message |
| CLI | `echo ctx | cbridge ask "q"` | Prompt contains a `<stdin>` block; stdout holds only the answer |
| CLI | `ask -u dir "edit" --apply` | Local files changed; exit 0 |
| CLI | Patch conflict in a non-git folder | Nothing changed; `.patch` file saved |
| CLI | Unreachable server | Exit 3 with a hint about the SSH tunnel |
**Network and Windows test cases**
| Case | Expected |
| Request from an unlisted address (test client host `10.9.9.9`) | 403 on every route, `/health` included |
| Unlisted peer sends `X-Forwarded-For` with an allowed IP | Still 403 |
| Allowed address in IPv4-mapped IPv6 form (`::ffff:10.0.5.21`) | Allowed |
| Non-loopback host with no allowlist, no TLS, or `0.0.0.0/0` | Refuses to start |
| Key file readable by Everyone | Refuses to start |
| End to end over TLS with a certificate from `init-tls` | Run completes |
| Client given the wrong certificate | Exit 3, expected fingerprint shown |
| Client given `http://` to a non-loopback host | Exit 2 |
| Upload containing `CON.txt`, `a:b`, `name.`, or both `A.txt` and `a.txt` | 400 |
| CRLF file through upload, edit and apply | Local file keeps CRLF, byte for byte |
| Session id containing `&` or quotes | 400; Codex never starts |
**Manual smoke test with real Codex**
On the server: `codex login`, start `cbridge-server`, add the firewall rule (or open the SSH tunnel). Then, from the client:
1. `cbridge ask "say hi"`
2. `cbridge ask -u ./sample "add a docstring to main.py"`, then apply the patch.
3. `cbridge ask -r "now add a test"`
## Build order for Claude Code
Build in seven steps, and finish each one with green tests before starting the next. A prompt to paste into Claude Code:
```
Build codex-bridge exactly as described in SPEC.md, one milestone at a time.
After each milestone, run pytest and show me the results before continuing.
Do not add features or multi-user support that the spec does not describe.
Ask me before changing any security rule.
Target Windows 10/11 only; use PowerShell for every command.
```
1. **Skeleton:** `pyproject.toml` with both console scripts and the `server` extra, `.env.example`, `tests\fake_codex.py` and `fake_codex.cmd`, and a GitHub Actions workflow on `windows-latest`.
2. **Server core:** settings, auth, `/health`, `/v1/runs` and `/v1/runs/stream` on scratch folders, `winproc.py` Job Objects, argument validation, session store, resume, queue, timeout and cancel. Tests for auth, run, stream, resume, timeout, cancel, queue and failure.
3. **Network access:** `netguard.py`, `cbridge-server init-tls`, TLS in uvicorn, and the startup checks. Network tests.
4. **Workspaces:** upload with Windows-safe unpacking, git snapshots with `core.autocrlf=false`, `patch` and `diffstat`, the cumulative diff, delete, and the `workdir` path checks. Tests for upload, patch, diff and paths.
5. **Client basics:** config and state in `%APPDATA%`, `login` with `--ca-cert`, `health`, `ask` with streaming render, stdin handling, `-f`, `-i`, `--json`, `-q`, and exit codes.
6. **Client sync:** packing, `-u`, patch prompt and apply with the fallbacks, `-r` with the remembered folder, `diff`, `chat`, `sessions`, `clean`.
7. **Docs and smoke test:** a README in PowerShell covering install, `codex login` and Windows sandbox setup, `init-tls`, the firewall rule, and the Task Scheduler start at logon. Then run the manual smoke test with real Codex.
**Done when**
1. `pytest` passes on Windows 10 and 11 with the fake Codex.
2. The server refuses to start with a short token, or on a network address without an allowlist and TLS.
3. A request from an unlisted IP gets 403, even with forged proxy headers.
4. Upload, edit and apply reproduces Codex’s changes byte for byte in the local folder, CRLF files included.
5. Ctrl-C on the client leaves no Codex or child process running on the server.
6. Prompts, file contents and patches never appear in server logs.
7. The manual smoke test passes against the real Codex CLI over direct IP.