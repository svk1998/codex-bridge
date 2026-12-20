<!-- codedocs:generated -->
# codex-bridge

codex-bridge lets one person drive their own logged-in Codex CLI on a Windows server from
a client CLI on another Windows machine. Prompts stream progress back live, sessions
carry on across turns, and Codex can edit an uploaded copy of a local folder whose changes
come back as a git patch you review and apply. It exists so Codex can run where the
login, the compute or the files are, while you work elsewhere, without ever being exposed
to anyone else.

## At a glance

| | |
|---|---|
| **Type** | HTTP service (`cbridge-server`) plus a CLI client (`cbridge`) |
| **Stack** | Python 3.11+, FastAPI and uvicorn on the server, httpx on the client |
| **Depends on** | Codex CLI and git on the server; git on the client; no database |
| **Runs as** | One server process per Windows user, as the user who ran `codex login` |

## How it fits together

```mermaid
flowchart LR
  cli["cbridge"] -->|"SSH tunnel or HTTPS"| guard["IP allowlist + token"]
  guard --> engine["run engine"]
  engine --> codex["codex exec in a Job Object"]
  engine --> ws[("workspace git repos")]
  ws -->|"patch"| cli
```

The client sends a prompt (and optionally a packed folder). The server checks the caller,
runs one Codex process per prompt inside a Windows Job Object, streams its events back,
and returns a patch for anything Codex changed in a workspace.

## Features

- [Run a prompt](features/run-a-prompt.md) — one prompt, one Codex process, progress streamed live
- [Sessions and chat](features/sessions-and-chat.md) — resume conversations; interactive chat
- [Workspaces and patches](features/workspaces-and-patches.md) — safe uploads and exact patches on the server
- [Apply changes locally](features/apply-changes-locally.md) — pack, upload, review and apply
- [Timeouts and cancellation](features/timeouts-and-cancellation.md) — timeouts, disconnects and Ctrl-C kill the whole process tree
- [Network access and TLS](features/network-access.md) — allowlist, token, TLS and startup refusals

## Start here

- **Run it locally** → [Getting started](getting-started.md)
- **Understand the design** → [Architecture](architecture.md)
- **Find where code lives** → [Code map](code-map.md)
- **Make a change** → [How-to guides](how-to/README.md)
- **Call it** → [API](api.md)

Other docs: the root [README](../README.md) (full Windows setup: firewall rule, Task
Scheduler, SSH tunnel) and [SPEC.md](../SPEC.md) (the build spec).

## Open questions

Notes left in these docs where the code alone couldn't answer. This list is generated from
the pages, so it stays current.

<!-- codedocs:gaps:start -->
**📝 Needs input (2)** — only the team can answer these:

- [Architecture](architecture.md): Whether a Windows service or other always-on deployment is wanted later; the current design assumes a logged-in user session.
- [Network access and TLS](features/network-access.md): Why certificates are valid for exactly 825 days; the code takes the number from the spec, which gives no reason.

**⚠️ Unclear behaviour (7)** — verified in code, possibly unintended:

- [API](api.md): `cbridge login` saves `config.json` before it checks the server, so a login with a wrong token or URL still replaces the saved configuration…
- [Data model](data-model.md): Session records are never removed, not even when their workspace is deleted.
- [Apply changes locally](features/apply-changes-locally.md): `cbridge ask --apply` exits 0 even when the patch could not be applied and was saved to a file, while `cbridge diff --apply` exits 1 in the …
- [Run a prompt](features/run-a-prompt.md): Scratch folders (`scratch/<random>`) are created for every new session without a workspace and nothing ever deletes them.
- [Sessions and chat](features/sessions-and-chat.md): When a session's workspace is deleted with `cbridge clean`, its record keeps the old `workspace_id` and later `-r` runs silently fall back t…
- [Timeouts and cancellation](features/timeouts-and-cancellation.md): `POST /v1/runs` (the non-streaming endpoint) does not watch for disconnects, so a client that gives up keeps the run going until it finishes…
- [Workspaces and patches](features/workspaces-and-patches.md): If the pre-run snapshot fails (for example Codex left the repository broken in an earlier turn), the run still happens but returns no patch,…
<!-- codedocs:gaps:end -->

## All pages

<!-- codedocs:toc:start -->
- [API](api.md) — The server speaks JSON over HTTP on `BRIDGE_HOST:BRIDGE_PORT` (default `http://127.0.0.1:8765`; `https://` when TLS is set).
- [Architecture](architecture.md) — codex-bridge is two small processes on two Windows machines: a FastAPI server that wraps the owner's logged-in Codex CLI, and a command-line client.
- [Code map](code-map.md) — Where things live and what the important files do.
- [Configuration](configuration.md) — The server reads all settings from environment variables once, at startup, in `Settings.from_env`, then `check_settings` refuses to start on anything unsafe.
- [Data model](data-model.md) — There is no database.
- [Getting started](getting-started.md) — At the end you will have the server running against a fake Codex on your machine, the client talking to it, and the test suite passing.
- [Glossary](glossary.md)

**Features**

- [Features](features/README.md) — codex-bridge lets one person run their own Codex CLI on another Windows machine: send prompts and watch progress live, hold multi-turn sessions, and have Codex …
- [Apply changes locally](features/apply-changes-locally.md) — `cbridge ask -u DIR "..."` packs a local folder, uploads it as a workspace, lets Codex work on the server copy, and brings the changes back as a patch.
- [Network access and TLS](features/network-access.md) — The bridge runs commands as its owner, so it is reachable only from the owner's machines: either through an SSH tunnel to `127.0.0.1`, or by direct IP over TLS …
- [Run a prompt](features/run-a-prompt.md) — `cbridge ask "..."` sends a prompt to the server, which runs one `codex exec --json` process for it and streams Codex's events back as they happen.
- [Sessions and chat](features/sessions-and-chat.md) — A session is one Codex conversation.
- [Timeouts and cancellation](features/timeouts-and-cancellation.md) — A run ends early in three ways: its timeout expires, the HTTP client disconnects, or you press Ctrl-C in `cbridge` (which disconnects).
- [Workspaces and patches](features/workspaces-and-patches.md) — A workspace is an uploaded copy of a local folder that Codex works on, kept on the server as a git repository.

**How-to guides**

- [How-to guides](how-to/README.md) — Step-by-step recipes for changes that come up often, each based on an existing example in the code.
- [Add a cbridge command](how-to/add-a-cbridge-command.md) — Use this to add a client subcommand.
- [Add a server setting](how-to/add-a-server-setting.md) — Use this when the server needs a new knob read from the environment.
- [Add an endpoint](how-to/add-an-endpoint.md) — Use this to add an HTTP route.
- [Handle a new Codex event](how-to/handle-a-new-codex-event.md) — Use this when a Codex release adds an event or item type you want in the result or the progress output.
<!-- codedocs:toc:end -->

<!-- codedocs:footer:start -->

---
<sub>Generated by code-to-docs from a non-git tree on 2026-12-20. Remove the <code>codedocs:generated</code> marker at the top to stop regeneration of this page.</sub>
<!-- codedocs:footer:end -->
