import base64
import os
import threading
import time

import httpx
import pytest

from codex_bridge.server import ConfigError, Settings, check_settings
from conftest import FAKE_CODEX, TOKEN, LiveServer, stream_lines, wait_gone

V1_ROUTES = [
    ("GET", "/v1/sessions", None),
    ("POST", "/v1/runs", {"prompt": "hi"}),
    ("POST", "/v1/runs/stream", {"prompt": "hi"}),
]


# ---- auth


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token-0123456789abcdef"},
                                     {"Authorization": f"Basic {TOKEN}"}])
def test_v1_requires_token(live, headers):
    with live.client(headers=headers) as c:
        for method, path, body in V1_ROUTES:
            r = c.request(method, path, json=body)
            assert r.status_code == 401, (method, path)


def test_health_needs_no_token(live):
    with live.client(headers={}) as c:
        h = c.get("/health").json()
    assert h["status"] == "ok"
    assert "fake" in h["codex_version"]
    assert h["max_concurrent"] == 1
    assert h["full_access_allowed"] is False
    assert h["active_runs"] == 0
    assert h["max_upload_mb"] == 50


# ---- runs


def test_simple_run(live):
    with live.client() as c:
        res = c.post("/v1/runs", json={"prompt": "hello"}).json()
    assert res["status"] == "completed"
    assert res["message"] == "echo: hello"
    assert res["session_id"]
    assert res["commands"] == [{"command": "ls", "exit_code": 0, "status": "completed"}]
    assert res["usage"]["output_tokens"] == 7
    assert res["patch"] is None
    assert res["duration_s"] > 0


def test_stream_order(live):
    with live.client() as c:
        msgs = stream_lines(c, {"prompt": "hello"})
    types = [m["type"] for m in msgs]
    assert types[0] == "queued" and types[1] == "started" and types[-1] == "result"
    assert set(types[2:-1]) == {"event"}
    assert msgs[0]["position"] == 0
    assert msgs[1]["sandbox"] == "read-only"
    assert msgs[2]["event"]["type"] == "thread.started"
    assert msgs[-1]["result"]["status"] == "completed"


def test_resume(live):
    with live.client() as c:
        first = stream_lines(c, {"prompt": "one"})
        sid = first[-1]["result"]["session_id"]
        second = stream_lines(c, {"prompt": "two", "session_id": sid})
        sessions = c.get("/v1/sessions").json()
    assert second[-1]["result"]["session_id"] == sid
    assert second[1]["workdir"] == first[1]["workdir"]
    rec = next(s for s in sessions if s["session_id"] == sid)
    assert rec["turns"] == 2
    assert rec["title"] == "one"
    assert rec["last_status"] == "completed"


def test_sessions_newest_first(live):
    with live.client() as c:
        a = c.post("/v1/runs", json={"prompt": "a"}).json()["session_id"]
        time.sleep(1.1)
        b = c.post("/v1/runs", json={"prompt": "b"}).json()["session_id"]
        ids = [s["session_id"] for s in c.get("/v1/sessions").json()]
    assert ids[:2] == [b, a]


def test_failure(live):
    with live.client() as c:
        res = c.post("/v1/runs", json={"prompt": "fail please"}).json()
    assert res["status"] == "failed"
    assert res["error"] == "fake failure"


def test_warning_event_does_not_fail_a_successful_run(live):
    """Codex 0.180 reports deprecated config as a top-level `error` event, then runs fine."""
    with live.client() as c:
        res = c.post("/v1/runs", json={"prompt": "warn please"}).json()
    assert res["status"] == "completed"
    assert res["message"] == "echo: warn please"
    assert res["error"] is None
    assert res["warnings"] == ["`[features].multi_agent` is deprecated."]


def test_error_event_explains_a_run_that_then_fails(live):
    with live.client() as c:
        res = c.post("/v1/runs", json={"prompt": "warn and die"}).json()
    assert res["status"] == "failed"
    assert res["error"] == "`[features].multi_agent` is deprecated."


def test_noisy_stderr_does_not_block(live):
    with live.client() as c:
        res = c.post("/v1/runs", json={"prompt": "noisy"}).json()
    assert res["status"] == "completed"


def test_schema_and_images_accepted(live):
    img = {"name": "shot.png", "data_b64": base64.b64encode(b"\x89PNG fake").decode()}
    with live.client() as c:
        res = c.post("/v1/runs", json={"prompt": "hi", "model": "gpt-5.1-codex",
                                       "output_schema": {"type": "object"},
                                       "images": [img]}).json()
    assert res["status"] == "completed"


# ---- validation


def test_full_access_refused(live):
    with live.client() as c:
        for path in ("/v1/runs", "/v1/runs/stream"):
            r = c.post(path, json={"prompt": "x", "sandbox": "danger-full-access"})
            assert r.status_code == 403


@pytest.mark.parametrize("sid", ["abc&calc", '0f8fad5b-d9cb-469f-a165-70867728950"',
                                 "0f8fad5b-d9cb-469f-a165-7086772895&e", "not-a-uuid"])
def test_bad_session_id(live, sid):
    with live.client() as c:
        for path in ("/v1/runs", "/v1/runs/stream"):
            assert c.post(path, json={"prompt": "x", "session_id": sid}).status_code == 400
    assert live.bridge.sessions.list() == []  # Codex never started


@pytest.mark.parametrize("model", ["gpt&calc", "a b", "x" * 65, '"quoted"'])
def test_bad_model(live, model):
    with live.client() as c:
        assert c.post("/v1/runs", json={"prompt": "x", "model": model}).status_code == 400


def test_timeout_below_minimum(live):
    with live.client() as c:
        assert c.post("/v1/runs", json={"prompt": "x", "timeout": 5}).status_code == 422


def test_bad_image(live):
    with live.client() as c:
        r = c.post("/v1/runs", json={"prompt": "x", "images": [{"name": "a.png", "data_b64": "!!"}]})
    assert r.status_code == 400


# ---- timeout, cancel, queue


def test_timeout_kills_process(live):
    with live.client() as c:
        msgs = stream_lines(c, {"prompt": "sleep", "timeout": 10})
    pids = next(m["event"]["pids"] for m in msgs
                if m["type"] == "event" and m["event"]["type"] == "fake.pids")
    res = msgs[-1]["result"]
    assert res["status"] == "timeout"
    assert 9 < res["duration_s"] < 20
    assert wait_gone(pids)


def test_cancel_on_disconnect(live):
    with live.client() as c:
        with c.stream("POST", "/v1/runs/stream", json={"prompt": "sleep"}) as r:
            pids = None
            for line in r.iter_lines():
                if '"fake.pids"' in line:
                    import json
                    pids = json.loads(line)["event"]["pids"]
                    break
    assert pids
    assert wait_gone(pids), "fake codex or its child survived the disconnect"
    end = time.monotonic() + 10
    while time.monotonic() < end:
        recs = live.bridge.sessions.list()
        if recs and recs[0]["last_status"] == "cancelled":
            break
        time.sleep(0.2)
    assert recs[0]["last_status"] == "cancelled"
    assert live.bridge.active_runs == 0


def test_queue(live):
    out = {}

    def run(name, prompt):
        with live.client() as c:
            msgs = stream_lines(c, {"prompt": prompt})
        out[name] = (msgs, time.monotonic())

    a = threading.Thread(target=run, args=("a", "nap"))
    a.start()
    time.sleep(1.0)  # a is running
    started_b = time.monotonic()
    b = threading.Thread(target=run, args=("b", "hello"))
    b.start()
    a.join(30)
    b.join(30)
    msgs_a, end_a = out["a"]
    msgs_b, end_b = out["b"]
    assert msgs_b[0] == {"type": "queued", "position": 1}
    assert msgs_a[-1]["result"]["status"] == "completed"
    assert msgs_b[-1]["result"]["status"] == "completed"
    assert end_b >= end_a - 0.5
    assert end_b - started_b > 0.5  # b waited for a


# ---- startup


def test_short_token_refused(tmp_path):
    s = Settings(token="short", codex_bin=str(FAKE_CODEX), workspace_root=str(tmp_path))
    with pytest.raises(ConfigError, match="24 characters"):
        check_settings(s)


def test_settings_from_env(tmp_path):
    s = Settings.from_env({"BRIDGE_TOKEN": TOKEN, "BRIDGE_MAX_CONCURRENT": "3",
                           "BRIDGE_ALLOWED_DIRS": r"C:\a; D:\b", "CODEX_BIN": str(FAKE_CODEX),
                           "BRIDGE_ALLOW_FULL_ACCESS": "1", "BRIDGE_WORKSPACE_ROOT": str(tmp_path)})
    assert s.max_concurrent == 3
    assert s.allowed_dirs == [r"C:\a", r"D:\b"]
    assert s.allow_full_access is True
    with pytest.raises(ConfigError):
        Settings.from_env({"BRIDGE_TOKEN": TOKEN, "BRIDGE_PORT": "abc"})


# ---- workspaces


def make_tgz(entries) -> bytes:
    """entries: name -> bytes (file), None (folder) or ("symlink"|"hardlink", target)."""
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, value in entries.items():
            info = tarfile.TarInfo(name)
            if value is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif isinstance(value, tuple):
                info.type = tarfile.SYMTYPE if value[0] == "symlink" else tarfile.LNKTYPE
                info.linkname = value[1]
                tar.addfile(info)
            else:
                info.size = len(value)
                tar.addfile(info, io.BytesIO(value))
    return buf.getvalue()


TREE = {"src": None, "src/main.py": b"print('hi')\r\n", "README.md": b"# demo\n",
        "data.bin": bytes(range(256))}


def upload(c, entries=TREE):
    return c.post("/v1/workspaces", content=make_tgz(entries),
                  headers={"Content-Type": "application/gzip"})


def git_out(folder, *args):
    import subprocess
    return subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True,
                          check=True).stdout


def test_upload_small_tree(live):
    with live.client() as c:
        r = upload(c)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["files"] == 3
    assert body["bytes"] == sum(len(v) for v in TREE.values() if v)
    folder = live.bridge.workspaces / body["workspace_id"]
    baseline = (folder / ".bridge-baseline").read_text().strip()
    assert git_out(folder, "log", "--format=%H %s") == f"{baseline} baseline (uploaded)\n"
    assert (folder / "src" / "main.py").read_bytes() == b"print('hi')\r\n"
    assert git_out(folder, "status", "--porcelain") == ""


@pytest.mark.parametrize("name", ["../evil", "/etc/x", "C:/x", "a/../../b", "..\\evil"])
def test_upload_rejects_escaping_paths(live, name):
    with live.client() as c:
        assert upload(c, {"ok.txt": b"1", name: b"x"}).status_code == 400
    assert list(live.bridge.workspaces.iterdir()) == []  # nothing left behind


def test_upload_skips_links_and_git(live):
    entries = {"ok.txt": b"1", "link": ("symlink", "C:/Windows/win.ini"),
               "hard": ("hardlink", "ok.txt"), ".git/hooks/pre-commit": b"evil",
               "sub/.GIT/config": b"evil"}
    with live.client() as c:
        r = upload(c, entries)
    assert r.status_code == 200, r.text
    folder = live.bridge.workspaces / r.json()["workspace_id"]
    assert r.json()["files"] == 1
    assert not (folder / "link").exists() and not (folder / "hard").exists()
    assert not (folder / ".git" / "hooks" / "pre-commit").exists()
    assert not (folder / "sub").exists()


@pytest.mark.parametrize("entries", [
    {"CON.txt": b"x"}, {"a:b": b"x"}, {"name.": b"x"}, {"dir /f": b"x"}, {"lpt1": b"x"},
    {"A.txt": b"x", "a.txt": b"y"}, {"Src/x": b"x", "src/y": b"y"}, {"q?.txt": b"x"},
])
def test_upload_rejects_windows_invalid_names(live, entries):
    with live.client() as c:
        r = upload(c, entries)
    assert r.status_code == 400, r.text


def test_upload_not_gzip(live):
    with live.client() as c:
        assert c.post("/v1/workspaces", content=b"not an archive").status_code == 400


def test_upload_limits(make_settings):
    import os
    big = os.urandom(2 * 1024 * 1024)
    with LiveServer(make_settings(max_upload_mb=1, max_upload_files=3, max_unpacked_mb=1)) as srv:
        with srv.client() as c:
            assert upload(c, {"big.bin": big}).status_code == 413          # compressed size
            many = {f"f{i}.txt": b"x" for i in range(5)}
            assert upload(c, many).status_code == 413                       # file count
            sparse = {"zeros.bin": b"\0" * (2 * 1024 * 1024)}               # compresses well
            assert upload(c, sparse).status_code == 413                     # unpacked size
        assert list(srv.bridge.workspaces.iterdir()) == []


def test_edit_returns_patch_that_applies(live, tmp_path):
    import subprocess
    with live.client() as c:
        wid = upload(c).json()["workspace_id"]
        res = c.post("/v1/runs", json={"prompt": "please edit", "workspace_id": wid,
                                       "sandbox": "workspace-write"}).json()
    assert res["status"] == "completed"
    assert res["workspace_id"] == wid
    assert res["patch"] and res["diffstat"]
    assert "NOTES.md" in res["diffstat"]
    assert {c["path"] for c in res["file_changes"]} == {"README.md", "NOTES.md"}

    copy = tmp_path / "copy"
    for name, value in TREE.items():
        p = copy / name
        if value is None:
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(value)
    patch = tmp_path / "p.diff"
    patch.write_bytes(res["patch"].encode("utf-8", "surrogateescape"))
    # Stop git from finding a repository above tmp_path (it would apply relative to that).
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path)}
    subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--binary", str(patch)],
                   cwd=copy, check=True, env=env)
    server = live.bridge.workspaces / wid
    for name in ("README.md", "NOTES.md", "src/main.py", "data.bin"):
        assert (copy / name).read_bytes() == (server / name).read_bytes(), name


def test_crlf_survives_patch(live):
    with live.client() as c:
        wid = upload(c, {"a.txt": b"one\r\ntwo\r\n"}).json()["workspace_id"]
        res = c.post("/v1/runs", json={"prompt": "edit", "workspace_id": wid,
                                       "sandbox": "workspace-write"}).json()
    assert "two\r\n+edited by fake codex\r\n" in res["patch"]


def test_gitattributes_cannot_rewrite_line_endings(live):
    entries = {".gitattributes": b"* text=auto eol=lf\n", "a.txt": b"one\r\n"}
    with live.client() as c:
        wid = upload(c, entries).json()["workspace_id"]
        res = c.post("/v1/runs", json={"prompt": "edit", "workspace_id": wid,
                                       "sandbox": "workspace-write"}).json()
    assert " one\r\n+edited by fake codex\r\n" in res["patch"]


def test_read_only_run_has_no_patch(live):
    with live.client() as c:
        wid = upload(c).json()["workspace_id"]
        res = c.post("/v1/runs", json={"prompt": "edit", "workspace_id": wid}).json()
    assert res["status"] == "completed"
    assert res["patch"] is None and res["diffstat"] is None


def test_cumulative_diff_and_resume_reuses_workspace(live):
    with live.client() as c:
        wid = upload(c).json()["workspace_id"]
        first = c.post("/v1/runs", json={"prompt": "edit one", "workspace_id": wid,
                                         "sandbox": "workspace-write"}).json()
        msgs = stream_lines(c, {"prompt": "edit two", "session_id": first["session_id"],
                                "sandbox": "workspace-write"})
        diff = c.get(f"/v1/workspaces/{wid}/diff")
    assert msgs[1]["workspace_id"] == wid
    second = msgs[-1]["result"]
    assert second["workspace_id"] == wid
    assert second["patch"].count("+edited by fake codex") == 1
    assert diff.status_code == 200
    assert diff.headers["content-type"].startswith("text/x-diff")
    assert diff.text.count("+edited by fake codex") == 2
    assert diff.text.count("+- note from fake codex") == 2


def test_diff_includes_uncommitted_changes(live):
    with live.client() as c:
        wid = upload(c).json()["workspace_id"]
        (live.bridge.workspaces / wid / "extra.txt").write_text("manual\n")
        diff = c.get(f"/v1/workspaces/{wid}/diff").text
    assert "+manual" in diff
    assert ".bridge-baseline" not in diff


def test_upload_without_gitignore_ignores_client_skip_list(live):
    with live.client() as c:
        wid = upload(c).json()["workspace_id"]
        folder = live.bridge.workspaces / wid
        for name in ("__pycache__/main.cpython-312.pyc", "src/__pycache__/m.pyc", "stray.pyc",
                     "node_modules/x.js", "build/out.txt", "dist/pkg.whl", ".venv/x",
                     ".pytest_cache/v", "Thumbs.db", "keep.txt"):
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(b"generated\n")
        diff = c.get(f"/v1/workspaces/{wid}/diff").text
    assert "b/keep.txt" in diff
    assert diff.count("diff --git") == 1


def test_upload_with_gitignore_uses_only_its_rules(live):
    with live.client() as c:
        wid = upload(c, {**TREE, ".gitignore": b"*.log\n"}).json()["workspace_id"]
        folder = live.bridge.workspaces / wid
        (folder / "__pycache__").mkdir()
        (folder / "__pycache__" / "m.pyc").write_bytes(b"\0pyc")
        (folder / "debug.log").write_bytes(b"log\n")
        diff = c.get(f"/v1/workspaces/{wid}/diff").text
    assert "b/__pycache__/m.pyc" in diff
    assert "debug.log" not in diff


def test_delete_workspace(live):
    with live.client() as c:
        wid = upload(c).json()["workspace_id"]
        c.post("/v1/runs", json={"prompt": "edit", "workspace_id": wid,
                                 "sandbox": "workspace-write"})
        assert c.delete(f"/v1/workspaces/{wid}").json() == {"deleted": wid}
        assert not (live.bridge.workspaces / wid).exists()
        assert c.get(f"/v1/workspaces/{wid}/diff").status_code == 404
        assert c.post("/v1/runs", json={"prompt": "x", "workspace_id": wid}).status_code == 404


@pytest.mark.parametrize("wid", ["..", "ABCDEF123456", "0123456789ab0", "nope"])
def test_unknown_workspace(live, wid):
    with live.client() as c:
        assert c.post("/v1/runs", json={"prompt": "x", "workspace_id": wid}).status_code == 404
        assert c.get(f"/v1/workspaces/{wid}/diff").status_code == 404


# ---- workdir path checks


def test_workdir_outside_roots(live, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    with live.client() as c:
        for wd in (str(outside), str(live.bridge.root),
                   str(live.bridge.scratch / ".." / ".." / "outside"), "C:\\Windows"):
            assert c.post("/v1/runs", json={"prompt": "x", "workdir": wd}).status_code == 403, wd


def test_workdir_through_junction(live, tmp_path):
    import subprocess
    outside = tmp_path / "outside"
    outside.mkdir()
    junction = live.bridge.scratch / "sneaky"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                   check=True, capture_output=True)
    with live.client() as c:
        r = c.post("/v1/runs", json={"prompt": "x", "workdir": str(junction)})
    assert r.status_code == 403


def test_workdir_allowed(make_settings, tmp_path):
    allowed = tmp_path / "Projects"
    (allowed / "app").mkdir(parents=True)
    with LiveServer(make_settings(allowed_dirs=[str(allowed)])) as srv:
        with srv.client() as c:
            msgs = stream_lines(c, {"prompt": "x", "workdir": str(tmp_path / "PROJECTS" / "app")})
            assert msgs[-1]["result"]["status"] == "completed"
            missing = c.post("/v1/runs", json={"prompt": "x", "workdir": str(allowed / "nope")})
            assert missing.status_code == 404
            inside_root = srv.bridge.scratch / "mine"
            inside_root.mkdir()
            ok = c.post("/v1/runs", json={"prompt": "x", "workdir": str(inside_root)}).json()
            assert ok["status"] == "completed"


# ---- logging


def test_logs_hold_no_prompts_files_or_patches(live, caplog):
    import logging
    secret_prompt = "edit SECRET-PROMPT-7731"
    secret_file = b"SECRET-FILE-CONTENT-4402\n"
    with caplog.at_level(logging.DEBUG):
        with live.client() as c:
            wid = upload(c, {"secret.txt": secret_file}).json()["workspace_id"]
            res = c.post("/v1/runs", json={"prompt": secret_prompt, "workspace_id": wid,
                                           "sandbox": "workspace-write"}).json()
            c.get(f"/v1/workspaces/{wid}/diff")
    assert res["patch"] and "SECRET-FILE-CONTENT-4402" in res["patch"]
    text = caplog.text
    assert "POST /v1/runs 200" in text and f"workspace={wid}" in text
    assert f"session={res['session_id']}" in text
    for secret in ("SECRET-PROMPT-7731", "SECRET-FILE-CONTENT-4402", "edited by fake codex", TOKEN):
        assert secret not in text
