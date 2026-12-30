"""Stand-in for `codex exec --json` used by the tests.

Accepts the same argument shape as the real CLI:

    codex exec -s <sandbox> -C <workdir> --json --skip-git-repo-check [...] -
    codex exec -s <sandbox> -C <workdir> resume --json --skip-git-repo-check [...] <id> -

reads the prompt from stdin and prints JSONL events. Trigger words in the
prompt: `edit` (with workspace-write) changes files, `sleep` waits 60 s while a
child process runs, `nap` waits 2 s, `fail` emits turn.failed and exits 1,
`noisy` writes 1 MB to stderr, `warn` emits a top-level `error` event (as Codex
0.180 does for deprecated config) and then finishes normally, `die` exits 1 right
after that event without a turn.failed.
"""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def parse(argv):
    if argv[:1] == ["--version"]:
        print("codex-cli 0.179.0 (fake)")
        sys.exit(0)
    if argv[:1] != ["exec"]:
        sys.exit("fake_codex: expected `exec`")
    opts = {"sandbox": None, "cd": None, "resume": None, "model": None,
            "schema": None, "images": [], "json": False}
    rest = argv[1:]
    positional = []
    resume = False
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-s", "--sandbox"):
            opts["sandbox"] = rest[i + 1]; i += 2
        elif a in ("-C", "--cd"):
            opts["cd"] = rest[i + 1]; i += 2
        elif a in ("-m", "--model"):
            opts["model"] = rest[i + 1]; i += 2
        elif a == "--output-schema":
            opts["schema"] = rest[i + 1]; i += 2
        elif a in ("-i", "--image"):
            opts["images"].append(rest[i + 1]); i += 2
        elif a == "--json":
            opts["json"] = True; i += 1
        elif a == "--skip-git-repo-check":
            i += 1
        elif a == "resume" and not resume and not positional:
            resume = True; i += 1
        else:
            positional.append(a); i += 1
    if positional[-1:] != ["-"]:
        sys.exit("fake_codex: expected a trailing `-`")
    if resume:
        if len(positional) != 2:
            sys.exit("fake_codex: resume needs a session id")
        opts["resume"] = positional[0]
    if not opts["json"]:
        sys.exit("fake_codex: expected --json")
    return opts


def edit_files(workdir: Path):
    changes = []
    # first text file, by case-sensitive path (WindowsPath sorting ignores case)
    candidates = sorted(
        (p for p in workdir.rglob("*")
         if p.is_file() and ".git" not in p.relative_to(workdir).parts
         and not p.name.startswith(".") and p.name != "NOTES.md"
         and b"\0" not in p.read_bytes()),
        key=lambda p: p.relative_to(workdir).as_posix(),
    )
    if candidates:
        target = candidates[0]
        data = target.read_bytes()
        eol = b"\r\n" if b"\r\n" in data else b"\n"
        if data and not data.endswith(b"\n"):
            data += eol
        target.write_bytes(data + b"edited by fake codex" + eol)
        changes.append({"path": target.relative_to(workdir).as_posix(), "kind": "update"})
    notes = workdir / "NOTES.md"
    kind = "update" if notes.exists() else "add"
    with open(notes, "ab") as f:
        f.write(b"- note from fake codex\n")
    changes.append({"path": "NOTES.md", "kind": kind})
    return changes


def main():
    opts = parse(sys.argv[1:])
    prompt = sys.stdin.buffer.read().decode("utf-8")
    workdir = Path(opts["cd"] or os.getcwd())

    thread_id = opts["resume"] or str(uuid.uuid4())
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})

    if "noisy" in prompt:
        chunk = "x" * 1023 + "\n"
        for _ in range(1024):
            sys.stderr.write(chunk)
        sys.stderr.flush()

    if "warn" in prompt:
        emit({"type": "error", "message": "`[features].multi_agent` is deprecated."})
        if "die" in prompt:
            sys.exit(1)

    if "fail" in prompt:
        sys.stderr.write("fake codex failing\n")
        emit({"type": "turn.failed", "error": {"message": "fake failure"}})
        sys.exit(1)

    cmd = {"id": "item_0", "type": "command_execution", "command": "ls",
           "aggregated_output": "", "exit_code": None, "status": "in_progress"}
    emit({"type": "item.started", "item": cmd})
    emit({"type": "item.completed",
          "item": {**cmd, "aggregated_output": "file.txt\n", "exit_code": 0, "status": "completed"}})

    if "sleep" in prompt:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        emit({"type": "fake.pids", "pids": [os.getpid(), child.pid]})
        time.sleep(60)

    if "nap" in prompt:
        time.sleep(2)

    if opts["sandbox"] == "workspace-write" and "edit" in prompt:
        changes = edit_files(workdir)
        emit({"type": "item.completed",
              "item": {"id": "item_1", "type": "file_change", "changes": changes,
                       "status": "completed"}})

    emit({"type": "item.completed",
          "item": {"id": "item_2", "type": "agent_message", "text": f"echo: {prompt}"}})
    emit({"type": "turn.completed",
          "usage": {"input_tokens": 120, "cached_input_tokens": 20, "output_tokens": 7}})


if __name__ == "__main__":
    main()
