# codex-bridge

Drive **your own** logged-in Codex CLI on a server machine from a client CLI on
another machine.

- `cbridge-server` — a FastAPI server that wraps `codex exec --json`.
- `cbridge` — a client CLI that streams progress, uploads folders and applies
  the changes Codex makes as a reviewable git patch.

It is for one person: one token, reachable only from your own machines, by an
SSH tunnel to localhost or by direct IP over TLS from an allowlist of addresses.
Never expose it to other users. The full design is in [SPEC.md](SPEC.md).

Windows 10/11 on both machines; every command below is PowerShell.

## Requirements

| Machine | Needs |
| --- | --- |
| Server | Python 3.11+, Git for Windows, Node.js LTS, Codex CLI 0.179+ (native Windows sandbox, not WSL) |
| Client | Python 3.11+, Git for Windows |

## Install

On the server:

```powershell
git clone <this repo> codex-bridge
cd codex-bridge
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[server]"
```

On the client (installs only httpx):

```powershell
cd codex-bridge
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
```

## Server setup

### 1. Log in to Codex as the user who will run the server

Codex keeps its login in `%USERPROFILE%\.codex`, so the server must run as the
same Windows user. Run Codex once interactively so it finishes its Windows
sandbox setup:

```powershell
npm install -g @openai/codex
codex login
codex          # once, interactively; then exit
```

The sandbox mode (`mxc`, `elevated` or `unelevated`) lives under `[windows]` in
`%USERPROFILE%\.codex\config.toml`; the bridge does not change it.

### 2. Create a token

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
[Environment]::SetEnvironmentVariable("BRIDGE_TOKEN", "<the token>", "User")
```

User environment variables are stored under your own registry hive. Open a new
PowerShell window afterwards so it picks the variable up. All settings are listed
in [.env.example](.env.example).

If uploaded repos have deep folders, use a short workspace root (or enable long
paths once as admin: `LongPathsEnabled = 1` under
`HKLM\SYSTEM\CurrentControlSet\Control\FileSystem`):

```powershell
[Environment]::SetEnvironmentVariable("BRIDGE_WORKSPACE_ROOT", "C:\cb", "User")
```

### 3a. Option A: SSH tunnel (simplest)

The server listens on `127.0.0.1` only (the default). Turn on Windows' built-in
OpenSSH Server on the server machine (admin PowerShell):

```powershell
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service sshd -StartupType Automatic
```

Start the bridge with `cbridge-server`, then on the client open the tunnel and
leave it running:

```powershell
ssh -N -L 8765:127.0.0.1:8765 <user>@<server>
```

Use the SSH tunnel whenever client addresses change (VPN, Wi-Fi).

### 3b. Option B: direct IP over TLS

Give each client machine a static IP or a DHCP reservation; the allowlist only
works if client addresses stay the same.

Create a certificate for the server's address. The private key is locked to your
account; the command prints the certificate's SHA-256 fingerprint.

```powershell
cbridge-server init-tls --ip 10.0.5.10
```

Configure the server:

```powershell
[Environment]::SetEnvironmentVariable("BRIDGE_HOST", "10.0.5.10", "User")
[Environment]::SetEnvironmentVariable("BRIDGE_ALLOWED_IPS", "10.0.5.21", "User")
[Environment]::SetEnvironmentVariable("BRIDGE_TLS_CERT", "$env:APPDATA\codex-bridge\tls\cert.pem", "User")
[Environment]::SetEnvironmentVariable("BRIDGE_TLS_KEY", "$env:APPDATA\codex-bridge\tls\key.pem", "User")
```

**Firewall (one time).** The first time the server listens on a network
address, Windows asks whether to allow `python.exe`. Clicking *Allow* opens
Python to every machine on that network. Dismiss the prompt and instead run this
once from an **admin** PowerShell, limited to your client's address:

```powershell
New-NetFirewallRule -DisplayName "codex-bridge" -Direction Inbound `
  -Protocol TCP -LocalPort 8765 -RemoteAddress 10.0.5.21 `
  -Action Allow -Profile Domain,Private

# add or change allowed clients later
Set-NetFirewallRule -DisplayName "codex-bridge" -RemoteAddress 10.0.5.21,10.0.5.22

# check
Get-NetFirewallRule -DisplayName "codex-bridge" | Get-NetFirewallAddressFilter
```

If `python.exe` was already allowed through that prompt, remove that broader
rule under *Windows Defender Firewall → Allowed apps*. Company IT policy can
override local rules; ask IT if the rule has no effect.

Copy **only** `cert.pem` to the client (never `key.pem`). If the server's IP
changes, rerun `init-tls` with the new IP and log in again. Renew the
certificate (825 days) before it expires. A certificate from a company CA works
the same way: give the CA certificate to `--ca-cert`.

### 4. Start the server

```powershell
cbridge-server
```

It refuses to start, with a clear message, on a short token, on `0.0.0.0`/`::`,
or on a network address without an allowlist and TLS, or when the TLS key is
readable by anyone but you, SYSTEM and Administrators. On start it prints the
URL, the allowlist and the certificate fingerprint.

### 5. Start automatically at log on

Use a Task Scheduler task for your user, not a Windows service running as SYSTEM
(Codex's login lives in your profile):

```powershell
New-Item -ItemType Directory -Force "$env:LOCALAPPDATA\codex-bridge" | Out-Null
$server = (Get-Command cbridge-server).Source
$log = "$env:LOCALAPPDATA\codex-bridge\server.log"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
  -Argument "-NoProfile -WindowStyle Hidden -Command `"& '$server' *>> '$log'`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "codex-bridge" -Action $action -Trigger $trigger `
  -Settings $settings -Description "codex-bridge server"
```

The server log holds method, path, status, duration, client IP, session id and
workspace id, and never prompts, file contents or patches.

## Client

### Log in

```powershell
# SSH tunnel
cbridge login --url http://127.0.0.1:8765 --token <token>

# direct IP: compare the printed fingerprint with the server's startup output
cbridge login --url https://10.0.5.10:8765 --token <token> --ca-cert cert.pem
```

URL and token are resolved from `--url`/`--token`, then `CODEX_BRIDGE_URL` /
`CODEX_BRIDGE_TOKEN`, then `%APPDATA%\codex-bridge\config.json`. Over https the
client trusts only the saved `server-cert.pem`, never the Windows certificate
store, and there is no option to skip verification. Plain `http://` is refused
for any host but loopback.

### Use

```powershell
cbridge health
cbridge ask "say hi"
Get-Content error.log | cbridge ask "why does this fail?"     # stdin added as a <stdin> block
cbridge ask -f src\main.py "review this file"
cbridge ask -u .\sample "add a docstring to main.py"          # upload, edit, review the patch
cbridge ask -r "now add a test"                               # continue the last session
cbridge ask -u . "fix the build" --apply                      # apply without asking
cbridge chat -u .                                             # /new /session /diff /exit
cbridge sessions
cbridge diff --apply                                          # all changes of the last session
cbridge diff <session> -o changes.patch
cbridge clean <workspace>
```

`ask` flags: `-s` sandbox (`read-only` default; `-u` and resumed upload sessions
default to `workspace-write`), `-u DIR`, `-C PATH` (server folder), `-r [ID]`,
`-f PATH`, `-i PATH`, `-m MODEL`, `--schema FILE`, `--timeout SEC`,
`--apply` / `--diff-only` / `--no-apply`, `--json`, `-q`, `-v`.

Progress goes to stderr and only the final answer to stdout, so `cbridge` works
in pipes. When a run returns a patch, `cbridge` shows the diffstat and asks
`Apply to <dir>? [y/N/d]`. It always runs `git apply --check` first, falls back
to `--3way` in a git repo, and otherwise saves `codex-bridge-<session>.patch`
and changes nothing.

Ctrl-C closes the stream and the server kills the run (exit 130).

| Exit code | Meaning |
| --- | --- |
| 0 | completed |
| 1 | run failed or timed out |
| 2 | usage or config error |
| 3 | cannot reach the server, TLS verification failed, IP refused, or authentication failed |
| 130 | cancelled |

## Development

```powershell
pip install -e ".[server,dev]"
pytest
```

The tests run without a Codex login: they point `CODEX_BIN` at
`tests\fake_codex.cmd`, which calls `tests\fake_codex.py` the way npm's shim
calls Codex.

### Manual smoke test with the real Codex

On the server: `codex login`, start `cbridge-server`, add the firewall rule (or
open the SSH tunnel). Then on the client:

```powershell
cbridge ask "say hi"
cbridge ask -u .\sample "add a docstring to main.py"   # then apply the patch
cbridge ask -r "now add a test"
```

## Notes on the implementation

- Codex is started **suspended**, put in a kill-on-close Job Object, then
  resumed. npm's `codex.cmd` shim runs through `cmd.exe`, which would otherwise
  start node before the job assignment.
- Codex's environment never contains `BRIDGE_*` variables, so the agent cannot
  read the token.
- Each workspace gets `.git/info/attributes` with
  `* -text -filter -ident -working-tree-encoding`, so an uploaded
  `.gitattributes` cannot rewrite line endings; patches stay byte for byte.
- An upload with no top-level `.gitignore` gets the client's packing skip list
  (`__pycache__/`, `*.pyc`, `node_modules/`, `build/`, `dist/`, …) in
  `.git/info/exclude`, so caches Codex creates (for example by running tests)
  stay out of patches. An upload that has a `.gitignore` uses only its own rules.
- `cbridge` applies patches in a subfolder of a git repo with
  `--directory=<prefix>`; otherwise git would read the paths from the repo root
  and silently skip them.
