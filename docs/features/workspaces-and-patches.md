<!-- codedocs:generated -->
# Workspaces and patches

A workspace is an uploaded copy of a local folder that Codex works on, kept on the server
as a git repository. Every run in it is bracketed by two commits, so the changes Codex made
come back as one exact `git diff --binary` patch, and `GET /v1/workspaces/{id}/diff` returns
everything since the upload. This page is the server side; the client side (packing and
applying) is [Apply changes locally](apply-changes-locally.md).

## How it works

```mermaid
sequenceDiagram
  participant C as cbridge
  participant U as upload_workspace
  participant W as Bridge
  participant G as git
  C->>U: POST /v1/workspaces (.tar.gz)
  U->>W: create_workspace()
  W->>W: vet_members() then extractall
  W->>G: init, exclude, attributes, baseline commit
  U-->>C: workspace_id
  C->>W: run with workspace_id
  W->>G: pre-run snapshot commit
  Note over W: Codex runs
  W->>G: after-run commit, diff pre..HEAD
  W-->>C: result with patch and diffstat
```

1. [`upload_workspace` route](../../codex_bridge/server.py#L840) refuses a declared
   `Content-Length` over the limit at once, then streams the body into a spooled temp file
   and stops with 413 as soon as it passes `BRIDGE_MAX_UPLOAD_MB`.
2. [`Bridge.create_workspace`](../../codex_bridge/server.py#L592) creates
   `workspaces/<12 hex>/`, vets every archive entry with
   [`vet_members`](../../codex_bridge/server.py#L678) and extracts only the vetted ones with
   `filter="data"`.
3. It runs `git init`, adds `/.bridge-baseline` to `.git/info/exclude` (plus the client's
   skip list when the upload has no `.gitignore`), writes `.git/info/attributes`, commits
   everything as `baseline (uploaded)` and stores that hash in `.bridge-baseline`.
4. A run with `workspace_id` calls [`Bridge.snapshot_before`](../../codex_bridge/server.py#L638)
   (`git add -A` and an always-created `pre-run snapshot` commit) before starting Codex.
5. After Codex exits, [`Bridge.snapshot_after`](../../codex_bridge/server.py#L645) commits
   `after run (<status>)` if anything changed and returns `git diff --binary pre HEAD` plus
   `--stat`, or nothing when the diff is empty.
6. [`Bridge.cumulative_diff`](../../codex_bridge/server.py#L633), behind the workspace lock,
   commits any loose changes as `snapshot` and diffs from the baseline.

Any failure during upload deletes the half-made folder and returns 400 (413 for limits).

## Files involved

| File | Role in this feature |
|---|---|
| [`server.py`](../../codex_bridge/server.py) | Upload route, unpacking rules, git snapshots, diff and delete routes |
| [`packing.py`](../../codex_bridge/packing.py) | [`exclude_patterns`](../../codex_bridge/packing.py#L20): the skip list written to `.git/info/exclude` |

## Key logic and rules

**Safe unpacking** ([`vet_members`](../../codex_bridge/server.py#L678)) reads entries
lazily, so an oversized archive is refused at the first header past a limit:

- `\` becomes `/` and leading `./` is stripped. Absolute paths, drive letters and `..` → 400.
- Names Windows cannot hold → 400: `< > : " | ? *`, control characters, a trailing dot or
  space, and reserved device names including `COM¹`–`COM³`
  ([`_windows_name_problem`](../../codex_bridge/server.py#L670)).
- Two paths (or folder prefixes) that differ only by letter case → 400, because NTFS would
  treat them as one.
- Anything inside a `.git` folder at any depth is skipped, so no hooks or config arrive.
- Only regular files and folders are kept; symlinks, hard links and devices are skipped.
- More than `BRIDGE_MAX_UPLOAD_FILES` files or `BRIDGE_MAX_UNPACKED_MB` (from header
  sizes) → 413.

**Byte-exact patches.** Every git call goes through [`Bridge.git`](../../codex_bridge/server.py#L569)
with `core.autocrlf=false`, an empty hooks folder, no GPG signing and default diff prefixes,
and commits use `--no-verify`. `.git/info/attributes` holds
`* -text -filter -ident -working-tree-encoding`, which overrides any uploaded
`.gitattributes`, so CRLF files stay CRLF. The patch text is decoded with
`surrogateescape` and sent as ASCII-escaped JSON, so non-UTF-8 bytes survive the trip.

**Commit-to-commit diffs.** Because the patch is `pre..HEAD` rather than a working-tree
diff, changes still come back if Codex makes its own commits.

**Ignored files.** Files Codex creates that the uploaded `.gitignore` ignores never reach a
patch. If the upload has no top-level `.gitignore`, the client's skip list
(`__pycache__/`, `*.pyc`, `node_modules/`, `build/`, `dist/`, ...) is ignored instead, so
caches from running tests stay out.

> ⚠️ **Unclear:** If the pre-run snapshot fails (for example Codex left the repository broken in an earlier turn), the run still happens but returns no patch, and only a server log line says why.

## Data

Each workspace is a folder under `workspaces/` holding the uploaded files, a `.git`
repository and `.bridge-baseline` — see [Data model](../data-model.md#workspace-repositories).

## Configuration

| Setting | Effect here |
|---|---|
| [`BRIDGE_MAX_UPLOAD_MB`](../configuration.md#server-settings) | Largest compressed upload |
| [`BRIDGE_MAX_UNPACKED_MB`](../configuration.md#server-settings) | Largest total size after unpacking |
| [`BRIDGE_MAX_UPLOAD_FILES`](../configuration.md#server-settings) | Most files in one upload |
| [`BRIDGE_WORKSPACE_ROOT`](../configuration.md#server-settings) | Where workspaces live; keep it short for deep repos |

## Where to change things

- **Add or relax an unpacking rule** → `vet_members` and `_windows_name_problem`.
- **Change what never comes back in patches** → `SKIP_DIRS` / `SKIP_FILES` /
  `SKIP_PATTERNS` in [`packing.py`](../../codex_bridge/packing.py); the client and server
  both read them.
- **Change git behaviour for every call** → the `-c` options in `Bridge.git`.

## Tests

In [`test_server.py`](../../tests/test_server.py):
[`test_upload_rejects_escaping_paths`](../../tests/test_server.py#L285),
[`test_upload_skips_links_and_git`](../../tests/test_server.py#L291),
[`test_upload_rejects_windows_invalid_names`](../../tests/test_server.py#L309),
[`test_upload_limits`](../../tests/test_server.py#L320),
[`test_edit_returns_patch_that_applies`](../../tests/test_server.py#L333) (applies the patch
to a copy of the original tree and compares bytes),
[`test_gitattributes_cannot_rewrite_line_endings`](../../tests/test_server.py#L372) and
[`test_upload_without_gitignore_ignores_client_skip_list`](../../tests/test_server.py#L416).

## Related

- [Apply changes locally](apply-changes-locally.md)
- [Sessions and chat](sessions-and-chat.md)
- [API: POST /v1/workspaces](../api.md#post-v1workspaces)

<!-- codedocs:footer:start -->

---
<sub>Generated by code-to-docs from a non-git tree on 2026-12-20. Remove the <code>codedocs:generated</code> marker at the top to stop regeneration of this page.</sub>
<!-- codedocs:footer:end -->
