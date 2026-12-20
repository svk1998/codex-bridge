<!-- codedocs:generated -->
# Code map

Where things live and what the important files do. The project is one Python package,
`codex_bridge`, that holds both the server and the client; they share only
[`packing.py`](../codex_bridge/packing.py) (the skip list) and
[`tls.py`](../codex_bridge/tls.py) (certificate fingerprints).

## Folder map

```text
cbridge/
├── codex_bridge/        the package: server, client and their Windows helpers
├── tests/               pytest suite and the fake Codex CLI it runs against
├── .github/workflows/   CI on windows-latest
├── pyproject.toml       package, the `server` and `dev` extras, console scripts
├── .env.example         every server environment variable with its default
├── README.md            setup and usage, in PowerShell
└── SPEC.md              the build spec the code implements
```

| Folder | Purpose | Main files |
|---|---|---|
| [`codex_bridge/`](../codex_bridge/) | Server (`cbridge-server`) and client (`cbridge`) | `server.py`, `cli.py` |
| [`tests/`](../tests/) | Unit, HTTP, CLI and end-to-end tests, all against a fake Codex | `conftest.py`, `fake_codex.py` |
| [`.github/workflows/`](../.github/workflows/) | Runs `pytest` on Windows with Python 3.11 and 3.12 | `ci.yml` |

## Key files

| File | Role | Main symbols | Used by features |
|---|---|---|---|
| [`server.py`](../codex_bridge/server.py) | The whole server: settings and startup checks, the run engine that drives one `codex exec` per run, workspace git snapshots, safe unpacking, the HTTP routes | [`Settings`](../codex_bridge/server.py#L67), [`check_settings`](../codex_bridge/server.py#L124), [`Bridge`](../codex_bridge/server.py#L300), [`vet_members`](../codex_bridge/server.py#L678), [`create_app`](../codex_bridge/server.py#L815) | all |
| [`cli.py`](../codex_bridge/cli.py) | The `cbridge` client: config and state in `%APPDATA%`, the HTTP wrapper with error-to-exit-code mapping, prompt building, patch apply, every subcommand | [`Api`](../codex_bridge/cli.py#L130), [`cmd_ask`](../codex_bridge/cli.py#L469), [`apply_patch`](../codex_bridge/cli.py#L296), [`build_parser`](../codex_bridge/cli.py#L646) | [Run a prompt](features/run-a-prompt.md), [Sessions and chat](features/sessions-and-chat.md), [Apply changes locally](features/apply-changes-locally.md) |
| [`winproc.py`](../codex_bridge/winproc.py) | Starts Codex suspended inside a kill-on-close Windows Job Object so a run's whole process tree can be killed | [`start`](../codex_bridge/winproc.py#L123), [`JobProcess`](../codex_bridge/winproc.py#L96) | [Timeouts and cancellation](features/timeouts-and-cancellation.md) |
| [`netguard.py`](../codex_bridge/netguard.py) | ASGI middleware that answers 403 to any TCP peer not on the allowlist, before routing and auth | [`IPAllowlist`](../codex_bridge/netguard.py#L42), [`client_allowed`](../codex_bridge/netguard.py#L28) | [Network access and TLS](features/network-access.md) |
| [`tls.py`](../codex_bridge/tls.py) | `init-tls` certificate generation, SHA-256 fingerprints, and the private-key ACL check through the Windows security API | [`init_tls`](../codex_bridge/tls.py#L164), [`key_acl_problems`](../codex_bridge/tls.py#L117) | [Network access and TLS](features/network-access.md) |
| [`packing.py`](../codex_bridge/packing.py) | Turns a local folder into an in-memory `.tar.gz`; owns the skip list the server also uses for `.git/info/exclude` | [`pack`](../codex_bridge/packing.py#L84), [`list_files`](../codex_bridge/packing.py#L67), [`exclude_patterns`](../codex_bridge/packing.py#L20) | [Apply changes locally](features/apply-changes-locally.md), [Workspaces and patches](features/workspaces-and-patches.md) |
| [`render.py`](../codex_bridge/render.py) | Turns Codex events into the progress lines on stderr (`▸ $ cmd`, `✓`, `✎ path`) | [`Renderer`](../codex_bridge/render.py#L27) | [Run a prompt](features/run-a-prompt.md) |

## Other files

- **[`codex_bridge/`](../codex_bridge/)** — [`__init__.py`](../codex_bridge/__init__.py): package marker with `__version__`.
- **Root** — [`pyproject.toml`](../pyproject.toml) declares the console scripts
  `cbridge` and `cbridge-server`, the `server` extra (FastAPI, uvicorn, pydantic,
  cryptography) and the `dev` extra (pytest); [`.env.example`](../.env.example) lists the
  server settings described in [Configuration](configuration.md).

## Tests

All tests run on Windows without a Codex login. `CODEX_BIN` points at
[`fake_codex.cmd`](../tests/fake_codex.cmd), a one-line shim that runs
[`fake_codex.py`](../tests/fake_codex.py) the way npm's `codex.cmd` runs Codex. The fake
parses the real argument shape, reads the prompt from stdin and prints JSONL events;
trigger words in the prompt change what it does (`edit`, `sleep`, `nap`, `fail`, `noisy`).

| Test file | Covers |
|---|---|
| [`conftest.py`](../tests/conftest.py) | Fixtures: [`LiveServer`](../tests/conftest.py#L46) runs the real app under uvicorn in a thread; [`run_cli`](../tests/conftest.py#L117) runs `cbridge` as a subprocess with its own `%APPDATA%` |
| [`test_server.py`](../tests/test_server.py) | Auth, runs, streaming, resume, queue, timeout, cancel, validation, uploads, patches, workdir checks, log contents |
| [`test_network.py`](../tests/test_network.py) | Allowlist, startup refusals, key ACL check, TLS end to end |
| [`test_cli.py`](../tests/test_cli.py) | Every `cbridge` command, exit codes, patch apply paths, packing |
| [`test_e2e.py`](../tests/test_e2e.py) | CRLF round trip, login over TLS, wrong certificate, Ctrl-C |
| [`test_fake_codex.py`](../tests/test_fake_codex.py) | The fake itself, through its `.cmd` shim |

Gaps: nothing runs against the real Codex CLI automatically; the manual smoke test in the
[README](../README.md) covers that. The `-v` reasoning output and `--diff-only` through
`more.com` are not tested.

## Generated and vendored code

None.

<!-- codedocs:footer:start -->

---
<sub>Generated by code-to-docs from a non-git tree on 2026-12-20. Remove the <code>codedocs:generated</code> marker at the top to stop regeneration of this page.</sub>
<!-- codedocs:footer:end -->
