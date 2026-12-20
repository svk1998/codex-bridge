# Docs plan: codex-bridge

Scanned before the first commit (no git history yet). Audience: developers joining the
project. Scope: whole repo.

## Features

### Run a prompt → `docs/features/run-a-prompt.md`
- Entry: POST /v1/runs/stream → codex_bridge/server.py#L891 (run_stream); POST /v1/runs → #L883; client `cbridge ask` → codex_bridge/cli.py#L469
- Path: cmd_ask → build_prompt → Api.stream_run → run_stream → Bridge.run_events → _validate → choose_folder → _execute → build_args → winproc.start → apply_event → _finish
- Files: cli.py, render.py, server.py, winproc.py
- Key logic: validation before the first message; queue position; stdin prompt; event → RunResult mapping; final status rules
- Data: sessions.json (session record), scratch/<id> folders
- Questions: scratch folders are never deleted (⚠️)

### Sessions and chat → `docs/features/sessions-and-chat.md`
- Entry: `cbridge ask -r`, `cbridge chat`, `cbridge sessions`, GET /v1/sessions
- Path: fix_resume_arg → cmd_ask/cmd_chat → session_id in RunRequest → choose_folder (reuse record) → build_args (resume) → apply_event(thread.started) → SessionStore.upsert → _finish (turns)
- Files: cli.py, server.py
- Key logic: UUID check; folder reuse order; title = first 80 chars; turns counted in _finish
- Data: sessions.json (server), state.json (client)

### Workspaces and patches → `docs/features/workspaces-and-patches.md`
- Entry: POST /v1/workspaces → server.py#L840; GET /v1/workspaces/{id}/diff → #L869; DELETE → #L876
- Path: upload_workspace → create_workspace → vet_members → extractall → git init/baseline; run: snapshot_before → codex → snapshot_after
- Files: server.py, packing.py (exclude_patterns)
- Key logic: safe unpacking rules; limits; info/exclude and info/attributes; commit-to-commit diff
- Data: workspaces/<id> git repos, .bridge-baseline

### Apply changes locally → `docs/features/apply-changes-locally.md`
- Entry: `cbridge ask -u DIR`, `cbridge diff`, `cbridge clean`
- Path: upload_folder → packing.pack → POST /v1/workspaces; handle_patch → apply_patch (check → apply → 3way → save)
- Files: cli.py, packing.py
- Key logic: git ls-files vs walk; skip lists; --directory prefix in repo subfolders; whitespace/autocrlf pinned
- Data: state.json folder mapping

### Timeouts and cancellation → `docs/features/timeouts-and-cancellation.md`
- Entry: run timeout; client disconnect; Ctrl-C in cbridge
- Path: winproc.start (suspended → job → resume) → _execute deadline → JobProcess.kill; NDJSONStream.watch → task.cancel → _execute except CancelledError; cli main KeyboardInterrupt → os._exit(130)
- Files: winproc.py, server.py, cli.py
- Key logic: kill-on-close job; taskkill fallback; non-stream /v1/runs does not cancel on disconnect (⚠️)

### Network access and TLS → `docs/features/network-access.md`
- Entry: startup (check_settings), every request (IPAllowlist), `cbridge-server init-tls`, `cbridge login --ca-cert`
- Path: serve → check_settings → create_app → IPAllowlist → require_token; init_tls_command → tls.init_tls → lock_to_current_user
- Files: server.py, netguard.py, tls.py, cli.py
- Key logic: catch-all ranges refused; mapped IPv6; key ACL check via DACL; client trusts only saved cert; http to non-loopback refused
- Questions: why 825 days (📝)

## Pages

Tick each page when written. Resume from the first unticked item.

- [x] docs/code-map.md
- [x] docs/features/README.md
- [x] docs/features/run-a-prompt.md
- [x] docs/features/sessions-and-chat.md
- [x] docs/features/workspaces-and-patches.md
- [x] docs/features/apply-changes-locally.md
- [x] docs/features/timeouts-and-cancellation.md
- [x] docs/features/network-access.md
- [x] docs/architecture.md
- [x] docs/api.md
- [x] docs/configuration.md
- [x] docs/data-model.md
- [x] docs/getting-started.md
- [x] docs/how-to/README.md
- [x] docs/how-to/add-a-server-setting.md
- [x] docs/how-to/add-an-endpoint.md
- [x] docs/how-to/add-a-cbridge-command.md
- [x] docs/how-to/handle-a-new-codex-event.md
- [x] docs/glossary.md
- [x] docs/README.md
- [ ] finalize_docs.py --fix passes

Skipped pages and why: none. data-model.md covers on-disk state (sessions.json,
workspace repos, client config/state) since there is no database.

## Open questions (📝 for the final report)

- Why certificates are valid for 825 days.
- Whether the GitHub Actions workflow has run anywhere yet.
- Retention policy for scratch folders and workspaces (nothing deletes them automatically).
