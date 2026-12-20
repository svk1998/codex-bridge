import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest

from codex_bridge import packing
from codex_bridge.cli import Api, CliError, check_url
from conftest import TOKEN, cli_env, free_port, run_cli


@pytest.fixture
def env(live, tmp_path):
    return cli_env(tmp_path / "appdata", live.url, ceiling=tmp_path)


def make_tree(root: Path, files: dict) -> Path:
    for name, data in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


# ---- milestone 5: client basics


def test_health(env):
    r = run_cli(["health"], env)
    assert r.returncode == 0, r.stderr
    assert "codex-cli 0.179.0 (fake)" in r.stdout


def test_ask_stdout_holds_only_the_answer(env):
    r = run_cli(["ask", "hello"], env)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "echo: hello\n"
    assert "▸ $ ls" in r.stderr and "  ✓" in r.stderr
    assert "session " in r.stderr and "120 in (20 cached) / 7 out tokens" in r.stderr


def test_piped_stdin_appended(env):
    r = run_cli(["ask", "q"], env, input="ctx\n")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "echo: q\n\n<stdin>\nctx\n</stdin>\n"


@pytest.mark.parametrize("args", [["ask"], ["ask", "-"]])
def test_prompt_from_stdin(env, args):
    r = run_cli(args, env, input="from stdin")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "echo: from stdin\n"


def test_empty_prompt(env):
    r = run_cli(["ask"], env, input="")
    assert r.returncode == 2
    assert "empty" in r.stderr


def test_file_attachment(env, tmp_path):
    f = tmp_path / "notes.txt"
    f.write_text("line one\n")
    r = run_cli(["ask", "see file", "-f", str(f)], env)
    assert r.returncode == 0, r.stderr
    assert f'<file path="{f.as_posix()}">\nline one\n</file>' in r.stdout


def test_file_attachment_limits(env, tmp_path):
    binary = tmp_path / "b.bin"
    binary.write_bytes(b"abc\0def")
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * (256 * 1024 + 1))
    for f in (binary, big):
        r = run_cli(["ask", "x", "-f", str(f)], env)
        assert r.returncode == 2, f


def test_image_and_schema(env, tmp_path):
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    schema = tmp_path / "schema.json"
    schema.write_text('{"type": "object"}')
    r = run_cli(["ask", "look", "-i", str(img), "--schema", str(schema), "-m", "gpt-5.1-codex",
                 "--timeout", "60"], env)
    assert r.returncode == 0, r.stderr


def test_json_output(env):
    r = run_cli(["ask", "hello", "--json"], env)
    assert r.returncode == 0, r.stderr
    msgs = [json.loads(line) for line in r.stdout.splitlines()]
    assert msgs[0]["type"] == "queued" and msgs[-1]["type"] == "result"
    assert "▸" not in r.stderr


def test_quiet(env):
    r = run_cli(["ask", "hello", "-q"], env)
    assert r.returncode == 0
    assert r.stdout == "echo: hello\n"
    assert r.stderr == ""


def test_failed_run_exit_1(env):
    r = run_cli(["ask", "fail"], env)
    assert r.returncode == 1
    assert "failed: fake failure" in r.stderr


def test_unreachable_server(tmp_path):
    e = cli_env(tmp_path, f"http://127.0.0.1:{free_port()}")
    r = run_cli(["ask", "hi"], e)
    assert r.returncode == 3
    assert "SSH tunnel" in r.stderr


def test_wrong_token(live, tmp_path):
    e = cli_env(tmp_path, live.url, token="wrong-token-wrong-token-wrong")
    r = run_cli(["ask", "hi"], e)
    assert r.returncode == 3
    assert "authentication failed" in r.stderr


def test_plain_http_to_remote_host_refused(tmp_path):
    r = run_cli(["ask", "hi"], cli_env(tmp_path, "http://10.0.5.10:8765"))
    assert r.returncode == 2
    assert "unencrypted" in r.stderr
    with pytest.raises(CliError):
        check_url("http://example.com:8765")
    assert check_url("http://localhost:8765/") == "http://localhost:8765"


def test_https_without_certificate(tmp_path):
    r = run_cli(["health"], cli_env(tmp_path, "https://10.0.5.10:8765"))
    assert r.returncode == 2
    assert "--ca-cert" in r.stderr


def test_ip_refused_maps_to_exit_3():
    api = Api("http://127.0.0.1:1", TOKEN)
    with pytest.raises(CliError) as e:
        api.check(httpx.Response(403, json={"detail": "forbidden"}))
    assert e.value.code == 3 and "IP address" in str(e.value)
    with pytest.raises(CliError) as e:
        api.check(httpx.Response(403, json={"detail": "danger-full-access is disabled on this server"}))
    assert e.value.code == 2


def test_login_saves_config(live, tmp_path):
    e = cli_env(tmp_path / "appdata", token=None)
    r = run_cli(["login", "--url", live.url, "--token", TOKEN], e)
    assert r.returncode == 0, r.stderr
    cfg = json.loads((tmp_path / "appdata" / "codex-bridge" / "config.json").read_text())
    assert cfg == {"url": live.url, "token": TOKEN}
    r = run_cli(["ask", "after login"], e)  # no URL or token in the environment
    assert r.stdout == "echo: after login\n"


def test_login_with_bad_token_fails(live, tmp_path):
    e = cli_env(tmp_path / "appdata", token=None)
    r = run_cli(["login", "--url", live.url, "--token", "x" * 30], e)
    assert r.returncode == 3


def test_resume_and_sessions(env):
    first = run_cli(["ask", "one"], env)
    assert first.returncode == 0
    second = run_cli(["ask", "-r", "now add a test"], env)  # -r value that is not an id = prompt
    assert second.returncode == 0, second.stderr
    assert second.stdout == "echo: now add a test\n"
    table = run_cli(["sessions"], env)
    assert table.returncode == 0
    lines = table.stdout.splitlines()
    assert lines[0].startswith("SESSION")
    assert len(lines) == 2 and "    2  completed" in lines[1] and lines[1].endswith("one")
    sid = lines[1].split()[0]
    third = run_cli(["ask", "-r", sid, "three"], env)
    assert third.returncode == 0
    assert f"session {sid}" in third.stderr


def test_resume_without_history(env):
    r = run_cli(["ask", "-r", "x"], env)
    assert r.returncode == 2
    assert "no previous session" in r.stderr


# ---- milestone 6: client sync


SAMPLE = {"README.md": b"# demo\n", "src/main.py": b"print('hi')\n"}


def test_ask_upload_apply(env, tmp_path):
    proj = make_tree(tmp_path / "proj", SAMPLE)
    r = run_cli(["ask", "-u", str(proj), "please edit", "--apply"], env)
    assert r.returncode == 0, r.stderr
    assert (proj / "README.md").read_bytes() == b"# demo\nedited by fake codex\n"
    assert (proj / "NOTES.md").read_bytes() == b"- note from fake codex\n"
    assert "uploaded 2 files" in r.stderr and "applied to" in r.stderr


def test_patch_not_applied_without_terminal(env, tmp_path):
    proj = make_tree(tmp_path / "proj", SAMPLE)
    r = run_cli(["ask", "-u", str(proj), "edit"], env)
    assert r.returncode == 0
    assert (proj / "README.md").read_bytes() == b"# demo\n"
    assert "not applied" in r.stderr and "cbridge diff" in r.stderr


def test_diff_only(env, tmp_path):
    proj = make_tree(tmp_path / "proj", SAMPLE)
    r = run_cli(["ask", "-u", str(proj), "edit", "--diff-only"], env)
    assert r.returncode == 0
    assert "+edited by fake codex" in r.stderr
    assert r.stdout == "echo: edit\n"
    assert not (proj / "NOTES.md").exists()


def test_resume_applies_in_remembered_folder(env, tmp_path):
    proj = make_tree(tmp_path / "proj", SAMPLE)
    assert run_cli(["ask", "-u", str(proj), "edit", "--apply"], env).returncode == 0
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    r = run_cli(["ask", "-r", "edit again", "--apply"], env, cwd=elsewhere)
    assert r.returncode == 0, r.stderr
    assert (proj / "README.md").read_bytes() == b"# demo\nedited by fake codex\nedited by fake codex\n"
    assert (proj / "NOTES.md").read_bytes().count(b"note") == 2


def test_conflict_in_plain_folder_saves_patch(env, tmp_path):
    proj = make_tree(tmp_path / "proj", SAMPLE)
    r = run_cli(["ask", "-u", str(proj), "edit", "--no-apply"], env)
    sid = json.loads((tmp_path / "appdata" / "codex-bridge" / "state.json").read_text())["last_session"]
    (proj / "README.md").write_bytes(b"something else entirely\n")
    before = {p: p.read_bytes() for p in proj.rglob("*") if p.is_file()}
    out = tmp_path / "cwd"
    out.mkdir()
    r = run_cli(["diff", "--apply"], env, cwd=out)
    assert r.returncode == 1
    assert {p: p.read_bytes() for p in proj.rglob("*") if p.is_file()} == before
    saved = out / f"codex-bridge-{sid}.patch"
    assert saved.exists() and b"+edited by fake codex" in saved.read_bytes()
    assert "nothing was changed" in r.stderr


def test_apply_in_repo_subfolder(env, tmp_path):
    repo = tmp_path / "repo"
    make_tree(repo, {"top.txt": b"top\n", "sub/README.md": b"# sub\n"})
    for cmd in (["init", "-q"], ["add", "-A"],
                ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", *cmd], cwd=repo, check=True, env=env)
    r = run_cli(["ask", "-u", str(repo / "sub"), "edit", "--apply"], env)
    assert r.returncode == 0, r.stderr
    assert (repo / "sub" / "README.md").read_bytes() == b"# sub\nedited by fake codex\n"
    assert (repo / "sub" / "NOTES.md").exists()
    assert not (repo / "NOTES.md").exists()


def test_diff_and_clean(env, tmp_path):
    proj = make_tree(tmp_path / "proj", SAMPLE)
    run_cli(["ask", "-u", str(proj), "edit", "--no-apply"], env)
    run_cli(["ask", "-r", "edit two", "--no-apply"], env)
    r = run_cli(["diff"], env)
    assert r.returncode == 0
    assert r.stdout.count("+edited by fake codex") == 2
    out = tmp_path / "all.patch"
    assert run_cli(["diff", "-o", str(out)], env).returncode == 0
    assert out.read_bytes().count(b"+edited by fake codex") == 2

    wid = next(iter(json.loads((tmp_path / "appdata" / "codex-bridge" / "state.json")
                               .read_text())["sessions"].values()))["workspace_id"]
    assert run_cli(["clean", wid], env).returncode == 0
    r = run_cli(["diff"], env)
    assert r.returncode == 2 and "404" in r.stderr


def test_chat(env, tmp_path):
    proj = make_tree(tmp_path / "proj", SAMPLE)
    r = run_cli(["chat", "-u", str(proj), "--apply"], env,
                input="edit please\n/session\n/diff\nedit more\n/new\nhello\n/exit\n")
    assert r.returncode == 0, r.stderr
    assert "echo: edit please" in r.stdout and "echo: edit more" in r.stdout
    assert "echo: hello" in r.stdout
    assert "+- note from fake codex" in r.stdout  # /diff output
    assert (proj / "NOTES.md").read_bytes().count(b"note") == 2
    assert "new session" in r.stderr


# ---- packing


def test_pack_walk_skips(tmp_path):
    root = make_tree(tmp_path / "p", {
        "a.txt": b"a\r\n", "node_modules/x.js": b"x", "pkg/__pycache__/m.pyc": b"x",
        "m.pyc": b"x", "Thumbs.db": b"x", "build/out": b"x", ".venv/x": b"x", "src/keep.py": b"k",
        ".git/config": b"x"})
    target = tmp_path / "outside"
    target.mkdir()
    (target / "secret.txt").write_text("s")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "linked"), str(target)],
                   check=True, capture_output=True)
    env_ceiling = {"GIT_CEILING_DIRECTORIES": str(tmp_path)}
    old = os.environ.copy()
    os.environ.update(env_ceiling)
    try:
        assert sorted(packing.list_files(root)) == ["a.txt", "src/keep.py"]
        data, count = packing.pack(root)
    finally:
        os.environ.clear()
        os.environ.update(old)
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        assert tar.extractfile("a.txt").read() == b"a\r\n"
    assert count == 2


def test_pack_git_respects_gitignore(tmp_path):
    root = make_tree(tmp_path / "r", {".gitignore": b"*.log\nout/\n", "a.txt": b"a",
                                      "debug.log": b"x", "out/o.txt": b"x", "new.txt": b"n"})
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "a.txt", ".gitignore"], cwd=root, check=True)
    assert sorted(packing.list_files(root)) == [".gitignore", "a.txt", "new.txt"]


def test_pack_size_limit(tmp_path):
    root = make_tree(tmp_path / "p", {"big.bin": os.urandom(300 * 1024)})
    with pytest.raises(packing.PackError, match="upload limit"):
        packing.pack(root, max_bytes=100 * 1024)
