import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

TESTS = Path(__file__).resolve().parent
FAKE_CODEX = TESTS / "fake_codex.cmd"
TOKEN = "test-token-0123456789abcdefghij"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def _python_on_path(monkeypatch):
    # fake_codex.cmd runs `python`, which must be this interpreter.
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def pid_alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                         capture_output=True, text=True).stdout
    return f'"{pid}"' in out


def wait_gone(pids, timeout=10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not any(pid_alive(p) for p in pids):
            return True
        time.sleep(0.25)
    return False


class LiveServer:
    """Runs the app under uvicorn in a background thread (Proactor loop)."""

    def __init__(self, settings, ssl_certfile=None, ssl_keyfile=None):
        import uvicorn
        from codex_bridge.server import create_app

        self.settings = settings
        self.app = create_app(settings)
        self.bridge = self.app.state.bridge
        port = free_port()
        scheme = "https" if ssl_certfile else "http"
        self.url = f"{scheme}://127.0.0.1:{port}"
        config = uvicorn.Config(self.app, host="127.0.0.1", port=port, log_level="warning",
                                proxy_headers=False, ssl_certfile=ssl_certfile,
                                ssl_keyfile=ssl_keyfile)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        end = time.monotonic() + 15
        while not self.server.started:
            if time.monotonic() > end or not self.thread.is_alive():
                raise RuntimeError("server did not start")
            time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=15)

    def client(self, **kw) -> httpx.Client:
        kw.setdefault("headers", AUTH)
        kw.setdefault("timeout", httpx.Timeout(10.0, read=120.0))
        return httpx.Client(base_url=self.url, **kw)


@pytest.fixture
def make_settings(tmp_path):
    from codex_bridge.server import Settings

    def make(**overrides):
        base = dict(token=TOKEN, codex_bin=str(FAKE_CODEX),
                    workspace_root=str(tmp_path / "root"))
        base.update(overrides)
        return Settings(**base)

    return make


@pytest.fixture
def live(make_settings):
    with LiveServer(make_settings()) as srv:
        yield srv


def cli_env(appdata: Path, url: str | None = None, token: str | None = TOKEN, ceiling=None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CODEX_BRIDGE_")}
    env["APPDATA"] = str(appdata)
    env["PYTHONIOENCODING"] = "utf-8"
    if url:
        env["CODEX_BRIDGE_URL"] = url
    if token:
        env["CODEX_BRIDGE_TOKEN"] = token
    if ceiling:
        # keep git from finding a repository above the test folders
        env["GIT_CEILING_DIRECTORIES"] = str(ceiling)
    return env


def run_cli(args, env, input="", cwd=None, timeout=120):
    return subprocess.run([sys.executable, "-m", "codex_bridge.cli", *args], env=env, cwd=cwd,
                          input=input, capture_output=True, text=True, encoding="utf-8",
                          timeout=timeout)


def stream_lines(client: httpx.Client, body: dict):
    """POST /v1/runs/stream and return all parsed messages."""
    with client.stream("POST", "/v1/runs/stream", json=body) as r:
        assert r.status_code == 200, r.read()
        return [json.loads(line) for line in r.iter_lines() if line.strip()]
