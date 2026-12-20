"""End to end: the real cbridge CLI against a live server with the fake Codex."""

import json
import signal
import subprocess
import sys
import time

import pytest

from codex_bridge import tls
from conftest import TOKEN, LiveServer, cli_env, run_cli, wait_gone


def test_crlf_round_trip_byte_for_byte(live, tmp_path):
    env = cli_env(tmp_path / "appdata", live.url, ceiling=tmp_path)
    proj = tmp_path / "proj"
    proj.mkdir()
    original = b"line one\r\nline two\r\n"
    (proj / "a.txt").write_bytes(original)
    (proj / "b.txt").write_bytes(b"lf only\n")
    r = run_cli(["ask", "-u", str(proj), "edit", "--apply"], env)
    assert r.returncode == 0, r.stderr
    assert (proj / "a.txt").read_bytes() == original + b"edited by fake codex\r\n"
    assert (proj / "b.txt").read_bytes() == b"lf only\n"
    server_copy = live.bridge.workspaces / r.stderr.split("as workspace ")[1].split()[0]
    for name in ("a.txt", "b.txt", "NOTES.md"):
        assert (proj / name).read_bytes() == (server_copy / name).read_bytes()


@pytest.fixture
def tls_server(make_settings, tmp_path):
    cert, key, fp = tls.init_tls("127.0.0.1", tmp_path / "server-tls")
    with LiveServer(make_settings(tls_cert=str(cert), tls_key=str(key)),
                    ssl_certfile=str(cert), ssl_keyfile=str(key)) as srv:
        yield srv, cert, fp


def test_login_and_run_over_tls(tls_server, tmp_path):
    srv, cert, fp = tls_server
    env = cli_env(tmp_path / "appdata", token=None)
    r = run_cli(["login", "--url", srv.url, "--token", TOKEN, "--ca-cert", str(cert)], env)
    assert r.returncode == 0, r.stderr
    assert fp in r.stderr
    r = run_cli(["ask", "over tls"], env)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "echo: over tls\n"


def test_wrong_certificate_exit_3(tls_server, tmp_path):
    srv, _, _ = tls_server
    other, _, other_fp = tls.init_tls("127.0.0.1", tmp_path / "other-tls")
    env = cli_env(tmp_path / "appdata", token=None)
    r = run_cli(["login", "--url", srv.url, "--token", TOKEN, "--ca-cert", str(other)], env)
    assert r.returncode == 3
    assert "TLS verification failed" in r.stderr
    assert other_fp in r.stderr  # the expected fingerprint is shown


def test_login_refuses_private_key(tmp_path):
    _, key, _ = tls.init_tls("127.0.0.1", tmp_path / "t")
    r = run_cli(["login", "--url", "https://127.0.0.1:1", "--token", TOKEN, "--ca-cert", str(key)],
                cli_env(tmp_path / "appdata", token=None))
    assert r.returncode == 2


def test_ctrl_c_cancels_run_on_server(live, tmp_path):
    env = cli_env(tmp_path / "appdata", live.url)
    p = subprocess.Popen([sys.executable, "-m", "codex_bridge.cli", "ask", "sleep", "--json"],
                         env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8",
                         creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    pids = None
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        line = p.stdout.readline()
        if not line:
            break
        msg = json.loads(line)
        if msg["type"] == "event" and msg["event"]["type"] == "fake.pids":
            pids = msg["event"]["pids"]
            break
    assert pids, "never saw the fake codex start"
    p.send_signal(signal.CTRL_BREAK_EVENT)  # handled like Ctrl-C
    assert p.wait(timeout=15) == 130
    assert "cancelled" in p.stderr.read()
    assert wait_gone(pids), "Codex or its child kept running after Ctrl-C"
    end = time.monotonic() + 10
    while live.bridge.active_runs and time.monotonic() < end:
        time.sleep(0.2)
    assert live.bridge.active_runs == 0
    assert live.bridge.sessions.list()[0]["last_status"] == "cancelled"
