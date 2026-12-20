import json
import subprocess

from conftest import FAKE_CODEX


def run_fake(args, prompt, cwd):
    return subprocess.run([str(FAKE_CODEX), *args], input=prompt.encode(), cwd=cwd,
                          capture_output=True, timeout=60)


def events(out: bytes):
    return [json.loads(line) for line in out.decode().splitlines() if line.strip()]


def test_version():
    p = subprocess.run([str(FAKE_CODEX), "--version"], capture_output=True, timeout=30)
    assert p.returncode == 0
    assert b"codex-cli" in p.stdout


def test_new_session(tmp_path):
    p = run_fake(["exec", "-s", "read-only", "-C", str(tmp_path), "--json",
                  "--skip-git-repo-check", "-"], "hello", tmp_path)
    assert p.returncode == 0, p.stderr
    ev = events(p.stdout)
    assert [e["type"] for e in ev] == ["thread.started", "turn.started", "item.started",
                                       "item.completed", "item.completed", "turn.completed"]
    assert ev[-2]["item"]["text"] == "echo: hello"


def test_resume_keeps_id(tmp_path):
    sid = "0f8fad5b-d9cb-469f-a165-70867728950e"
    p = run_fake(["exec", "-s", "read-only", "-C", str(tmp_path), "resume", "--json",
                  "--skip-git-repo-check", sid, "-"], "again", tmp_path)
    assert p.returncode == 0, p.stderr
    assert events(p.stdout)[0]["thread_id"] == sid


def test_edit_writes_files(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"one\r\n")
    p = run_fake(["exec", "-s", "workspace-write", "-C", str(tmp_path), "--json",
                  "--skip-git-repo-check", "-"], "please edit", tmp_path)
    assert p.returncode == 0, p.stderr
    assert (tmp_path / "a.txt").read_bytes() == b"one\r\nedited by fake codex\r\n"
    assert (tmp_path / "NOTES.md").exists()
    kinds = [e["item"]["type"] for e in events(p.stdout) if e["type"] == "item.completed"]
    assert "file_change" in kinds


def test_fail(tmp_path):
    p = run_fake(["exec", "-s", "read-only", "-C", str(tmp_path), "--json",
                  "--skip-git-repo-check", "-"], "fail now", tmp_path)
    assert p.returncode == 1
    assert events(p.stdout)[-1]["type"] == "turn.failed"
