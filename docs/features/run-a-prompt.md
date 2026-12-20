<!-- codedocs:generated -->
# Run a prompt

`cbridge ask "..."` sends a prompt to the server, which runs one `codex exec --json`
process for it and streams Codex's events back as they happen. The client prints progress
on stderr and only Codex's final message on stdout, so it works in pipes. Every other
feature (sessions, workspaces, cancellation) is built on this run.

## How it works

```mermaid
sequenceDiagram
  participant C as cli.py
  participant R as run_stream
  participant B as Bridge
  participant X as codex exec
  C->>R: POST /v1/runs/stream (RunRequest)
  R->>B: run_events() - first message
  B-->>R: queued (or HTTP error)
  R-->>C: queued
  B->>X: start suspended in a job, prompt on stdin
  X-->>B: JSONL events
  B-->>C: started, event, event ...
  B-->>C: result (RunResult)
```

1. The client builds the prompt from the argument, piped stdin (as a `<stdin>` block) and
   any `-f` files (as `<file path="...">` blocks) — [`build_prompt`](../../codex_bridge/cli.py#L245).
   [`base_body`](../../codex_bridge/cli.py#L434) adds model, timeout, schema and base64 images.
2. [`Api.stream_run`](../../codex_bridge/cli.py#L184) posts the request and reads the
   NDJSON reply on a worker thread, handing each line to the main thread through a queue.
3. The server route [`run_stream` route](../../codex_bridge/server.py#L891) pulls the first
   message from [`Bridge.run_events`](../../codex_bridge/server.py#L444) *before* returning
   the response, so validation failures come back as ordinary HTTP errors instead of
   inside a 200 stream.
4. [`Bridge._validate`](../../codex_bridge/server.py#L429) checks the sandbox, session id,
   model and images; [`Bridge.choose_folder`](../../codex_bridge/server.py#L342) picks the
   working folder (workspace, `workdir`, the session's folder, or a fresh
   `scratch/<random>` folder).
5. `run_events` yields `queued`, then waits for the folder's lock and a slot in the
   semaphore before calling [`Bridge._execute`](../../codex_bridge/server.py#L475).
6. `_execute` yields `started`, builds the command line with
   [`Bridge.build_args`](../../codex_bridge/server.py#L368), starts Codex through
   [`winproc.start`](../../codex_bridge/winproc.py#L123), writes the prompt to stdin and
   closes it.
7. Each stdout line is parsed as JSON, folded into the result by
   [`Bridge.apply_event`](../../codex_bridge/server.py#L396), and forwarded as an `event`.
8. [`Bridge._finish`](../../codex_bridge/server.py#L555) computes the patch (workspaces
   only), the duration and the session's turn count; the last message is `result`.
9. The client renders events with [`Renderer`](../../codex_bridge/render.py#L27), prints
   `message` on stdout, remembers the session in `state.json` and exits 0 if the status is
   `completed`, else 1 — [`run_once`](../../codex_bridge/cli.py#L379),
   [`exit_code`](../../codex_bridge/cli.py#L403).

`POST /v1/runs` ([`run` route](../../codex_bridge/server.py#L883)) drives the same generator and
returns only the final `RunResult`.

## Files involved

| File | Role in this feature |
|---|---|
| [`cli.py`](../../codex_bridge/cli.py) | Builds the prompt and request, streams, prints the answer, sets the exit code |
| [`render.py`](../../codex_bridge/render.py) | Progress lines on stderr; colour only on a terminal with `NO_COLOR` unset |
| [`server.py`](../../codex_bridge/server.py) | Validation, queueing, the Codex process loop, the event-to-result mapping |
| [`winproc.py`](../../codex_bridge/winproc.py) | Starts the process inside a Job Object |

## Key logic and rules

- **Validation happens before streaming starts.** `danger-full-access` without
  `BRIDGE_ALLOW_FULL_ACCESS=1` → 403; a `session_id` that is not 36 hex-or-dash characters
  or a `model` outside `[A-Za-z0-9._:-]{1,64}` → 400; bad base64 in an image → 400; a
  `timeout` under 10 → 422 from pydantic ([`RunRequest`](../../codex_bridge/server.py#L180)).
  These patterns exist because npm's `codex.cmd` shim runs arguments through `cmd.exe`; the
  prompt never goes on the command line.
- **Queue position.** `queued.position` is 0 when nothing is running or waiting for the
  same slot or folder, otherwise the number of waiting runs plus one. Runs take the
  per-folder lock first and the global semaphore second, so a run waiting for a busy
  folder does not hold a slot.
- **The timeout starts when the run gets its slot**, not when the request arrives, and is
  `min(timeout or BRIDGE_TIMEOUT, BRIDGE_MAX_TIMEOUT)`. It covers the pre-run snapshot too.
- **Output parsing is forgiving.** The stdout reader allows 16 MB per line
  ([`STDOUT_LIMIT`](../../codex_bridge/server.py#L37)); longer lines and non-JSON lines are
  skipped. Stderr is drained in the background so a noisy Codex cannot block, and its last
  8 KB are kept ([`_drain_stderr`](../../codex_bridge/server.py#L282)).
- **Status.** `completed` needs exit code 0 and no error event; anything else is `failed`,
  with the error taken from the last `error`/`turn.failed` event, else the last stderr
  line, else the exit code.
- **Temp files.** The output schema and images are written to a per-run temp folder that
  is deleted when the run ends; images go before `--json` on the command line because
  Codex's `-i` takes several values.
- **No bridge settings reach Codex.** [`_child_env`](../../codex_bridge/server.py#L243)
  removes every `BRIDGE_*` variable, the token included, from Codex's environment.

> ⚠️ **Unclear:** Scratch folders (`scratch/<random>`) are created for every new session without a workspace and nothing ever deletes them.
> Over time they accumulate under `BRIDGE_WORKSPACE_ROOT`.

## Data

- **Session record** in `sessions.json`, written when Codex reports `thread.started` and
  updated after the run. See [Data model](../data-model.md#sessionsjson).
- **Scratch folder** under `scratch/` when the run has no workspace, `workdir` or known
  session.

## Configuration

| Setting | Effect here |
|---|---|
| [`BRIDGE_MAX_CONCURRENT`](../configuration.md#server-settings) | Runs at once; the rest queue |
| [`BRIDGE_TIMEOUT`](../configuration.md#server-settings), [`BRIDGE_MAX_TIMEOUT`](../configuration.md#server-settings) | Default and ceiling for a run's timeout |
| [`BRIDGE_ALLOW_FULL_ACCESS`](../configuration.md#server-settings) | Whether `danger-full-access` is accepted |
| [`CODEX_BIN`](../configuration.md#server-settings) | Which Codex executable runs |

## Where to change things

- **Map a new Codex event into the result** → `Bridge.apply_event`; see
  [Handle a new Codex event](../how-to/handle-a-new-codex-event.md).
- **Change the progress output** → `Renderer.event` and `Renderer.summary` in
  [`render.py`](../../codex_bridge/render.py).
- **Change the Codex command line** → `Bridge.build_args`. Keep the argument checks in
  `_validate` in step: anything passed through `codex.cmd` must be safe for `cmd.exe`.
- **Change the stream message format** → `run_events` / `_execute` on the server and
  `Api.stream_run` on the client together.

## Tests

[`test_server.py`](../../tests/test_server.py) covers a simple run
([`test_simple_run`](../../tests/test_server.py#L45)), message order
([`test_stream_order`](../../tests/test_server.py#L57)), failure, 1 MB of stderr, the queue
([`test_queue`](../../tests/test_server.py#L185)) and every validation rule.
[`test_cli.py`](../../tests/test_cli.py) checks that stdout holds only the answer
([`test_ask_stdout_holds_only_the_answer`](../../tests/test_cli.py#L36)), stdin and file
blocks, `--json`, `-q` and exit codes.

## Related

- [Sessions and chat](sessions-and-chat.md)
- [Timeouts and cancellation](timeouts-and-cancellation.md)
- [API: POST /v1/runs/stream](../api.md#post-v1runsstream)

<!-- codedocs:footer:start -->

---
<sub>Generated by code-to-docs from a non-git tree on 2026-12-20. Remove the <code>codedocs:generated</code> marker at the top to stop regeneration of this page.</sub>
<!-- codedocs:footer:end -->
