<!-- codedocs:generated -->
# Apply changes locally

`cbridge ask -u DIR "..."` packs a local folder, uploads it as a workspace, lets Codex work
on the server copy, and brings the changes back as a patch. The local folder changes only
when that patch is applied: after you answer `y`, or straight away with `--apply`.
`cbridge diff` fetches all changes since the upload, and `cbridge clean` deletes the
server copy.

## How it works

```mermaid
flowchart TD
  pack["pack(): list files, build .tar.gz"] --> up["POST /v1/workspaces"]
  up --> run["run in workspace"]
  run --> res["result: patch + diffstat"]
  res --> mode{"--apply / ask / --no-apply / --diff-only"}
  mode -->|"apply or y"| check["git apply --check"]
  check -->|"ok"| apply["git apply"]
  check -->|"fails, in a repo"| three["git apply --3way"]
  check -->|"fails, plain folder"| save["save codex-bridge-SESSION.patch"]
  three -->|"fails"| save
```

1. [`upload_folder`](../../codex_bridge/cli.py#L417) reads `max_upload_mb` from `/health`,
   then calls [`pack`](../../codex_bridge/packing.py#L84), which fails before uploading if
   the archive would pass that limit.
2. [`list_files`](../../codex_bridge/packing.py#L67) takes the file list from
   `git ls-files -co --exclude-standard` in a git work tree, otherwise walks the folder
   with the skip list; symlinks and junctions are dropped either way.
3. `pack` stores each file's bytes unchanged (CRLF survives) under a `/`-separated
   relative path.
4. [`cmd_ask`](../../codex_bridge/cli.py#L469) sends the run with the workspace id and
   `workspace-write` (unless `-s` was given) and remembers session → workspace → folder in
   `state.json`.
5. [`handle_patch`](../../codex_bridge/cli.py#L340) prints the diffstat and, by default,
   asks `Apply to <dir>? [y/N/d]`; `d` shows the diff and asks again.
6. [`apply_patch`](../../codex_bridge/cli.py#L296) writes the patch to a temp file and runs
   `git apply --check`, then `git apply`; failing that, `--3way` inside a repo; failing
   that, it saves `codex-bridge-<session>.patch` in the current folder and changes nothing.
7. [`cmd_diff`](../../codex_bridge/cli.py#L607) fetches the cumulative patch and prints it,
   writes it with `-o`, or applies it with `--apply` through the same `apply_patch`.

## Files involved

| File | Role in this feature |
|---|---|
| [`packing.py`](../../codex_bridge/packing.py) | Chooses files and builds the archive |
| [`cli.py`](../../codex_bridge/cli.py) | Upload, the apply prompt, `git apply` with fallbacks, `diff` and `clean` |

## Key logic and rules

- **Never silent.** Without `--apply` the patch is applied only after an explicit `y`.
  The prompt needs a terminal on stderr; it reads from `CONIN$` when stdin was piped, and
  with no terminal at all it does not apply and prints `cbridge diff <id> --apply` instead
  ([`_input_line`](../../codex_bridge/cli.py#L273)). `--json` never prompts.
- **Pinned git options.** Every apply uses `core.autocrlf=false` and
  `apply.whitespace=nowarn` so the user's git config cannot rewrite line endings or
  "fix" whitespace.
- **Repo subfolders.** When the folder is inside a git repository but not at its top,
  `apply_patch` passes `--directory=<prefix>` from `git rev-parse --show-prefix`. Without
  it git reads patch paths from the repo root and silently skips every file outside the
  current folder.
- **Atomic by default.** `git apply` changes all files or none; only a `--3way` merge with
  conflicts can leave conflict markers, which `cbridge` reports.
- **`-r` remembers the folder.** A resumed run applies into the folder recorded for that
  session, whatever the current directory is.
- **What is skipped when packing**: `.git`, `node_modules`, `__pycache__`, `.venv`, `venv`,
  `.mypy_cache`, `.pytest_cache`, `dist`, `build`, `Thumbs.db`, `desktop.ini`, `*.pyc`
  ([`SKIP_DIRS`](../../codex_bridge/packing.py#L13)). If `git ls-files` returns nothing
  (for example the folder sits in a repo that ignores everything), the walk is used instead.

> ⚠️ **Unclear:** `cbridge ask --apply` exits 0 even when the patch could not be applied and was saved to a file, while `cbridge diff --apply` exits 1 in the same situation.

## Data

`state.json` in `%APPDATA%\codex-bridge` maps each session to its workspace id and local
folder — see [Data model](../data-model.md#client-files).

## Configuration

| Setting | Effect here |
|---|---|
| [`BRIDGE_MAX_UPLOAD_MB`](../configuration.md#server-settings) | Read by the client from `/health` to fail early on a large folder |

## Where to change things

- **Change which files get uploaded** → `SKIP_DIRS`, `SKIP_FILES`, `SKIP_PATTERNS` in
  [`packing.py`](../../codex_bridge/packing.py) (the server's ignore list follows).
- **Change the apply fallbacks or the saved file name** → `apply_patch`.
- **Change the default apply behaviour** → [`patch_mode`](../../codex_bridge/cli.py#L407).

## Tests

[`test_cli.py`](../../tests/test_cli.py) covers upload + apply
([`test_ask_upload_apply`](../../tests/test_cli.py#L196)), no terminal → not applied,
`--diff-only`, resume into the remembered folder, a conflict in a plain folder
([`test_conflict_in_plain_folder_saves_patch`](../../tests/test_cli.py#L233)), a repo
subfolder ([`test_apply_in_repo_subfolder`](../../tests/test_cli.py#L249)), `diff`/`clean`
and packing rules. [`test_crlf_round_trip_byte_for_byte`](../../tests/test_e2e.py#L15)
checks CRLF end to end. The interactive `y/N/d` prompt is not tested.

## Related

- [Workspaces and patches](workspaces-and-patches.md)
- [Sessions and chat](sessions-and-chat.md)
- [API: CLI](../api.md#cli)

<!-- codedocs:footer:start -->

---
<sub>Generated by code-to-docs from a non-git tree on 2026-12-20. Remove the <code>codedocs:generated</code> marker at the top to stop regeneration of this page.</sub>
<!-- codedocs:footer:end -->
