"""codex-bridge server: a FastAPI app that runs `codex exec --json` for one user."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import netguard, packing, tls, winproc

log = logging.getLogger("codex_bridge")

SESSION_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
WORKSPACE_RE = re.compile(r"^[0-9a-f]{12}$")
IMAGE_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,5}$")
STDOUT_LIMIT = 16 * 1024 * 1024
STDERR_KEEP = 8 * 1024
TOKEN_HINT = 'python -c "import secrets; print(secrets.token_urlsafe(32))"'


class ConfigError(Exception):
    """A setting that keeps the server from starting."""


# --------------------------------------------------------------------------- settings


def _env_int(env: dict[str, str], name: str, default: int, minimum: int = 1) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}")
    return value


def _split(raw: str, sep: str) -> list[str]:
    return [part.strip() for part in raw.split(sep) if part.strip()]


@dataclass
class Settings:
    token: str
    host: str = "127.0.0.1"
    port: int = 8765
    allowed_ips: list[str] = field(default_factory=list)
    tls_cert: str = ""
    tls_key: str = ""
    codex_bin: str = ""
    workspace_root: str = ""
    allowed_dirs: list[str] = field(default_factory=list)
    max_concurrent: int = 1
    timeout: int = 900
    max_timeout: int = 3600
    allow_full_access: bool = False
    max_upload_mb: int = 50
    max_unpacked_mb: int = 500
    max_upload_files: int = 20000

    def __post_init__(self):
        if not self.workspace_root:
            home = os.environ.get("USERPROFILE") or str(Path.home())
            self.workspace_root = str(Path(home) / "codex-bridge-workspaces")
        if not self.codex_bin:
            self.codex_bin = shutil.which("codex") or ""

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        return cls(
            token=env.get("BRIDGE_TOKEN", ""),
            host=env.get("BRIDGE_HOST", "").strip() or "127.0.0.1",
            port=_env_int(env, "BRIDGE_PORT", 8765),
            allowed_ips=_split(env.get("BRIDGE_ALLOWED_IPS", ""), ","),
            tls_cert=env.get("BRIDGE_TLS_CERT", "").strip(),
            tls_key=env.get("BRIDGE_TLS_KEY", "").strip(),
            codex_bin=env.get("CODEX_BIN", "").strip(),
            workspace_root=env.get("BRIDGE_WORKSPACE_ROOT", "").strip(),
            allowed_dirs=_split(env.get("BRIDGE_ALLOWED_DIRS", ""), ";"),
            max_concurrent=_env_int(env, "BRIDGE_MAX_CONCURRENT", 1),
            timeout=_env_int(env, "BRIDGE_TIMEOUT", 900, minimum=10),
            max_timeout=_env_int(env, "BRIDGE_MAX_TIMEOUT", 3600, minimum=10),
            allow_full_access=env.get("BRIDGE_ALLOW_FULL_ACCESS", "0").strip() == "1",
            max_upload_mb=_env_int(env, "BRIDGE_MAX_UPLOAD_MB", 50),
            max_unpacked_mb=_env_int(env, "BRIDGE_MAX_UNPACKED_MB", 500),
            max_upload_files=_env_int(env, "BRIDGE_MAX_UPLOAD_FILES", 20000),
        )


def is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_settings(s: Settings) -> None:
    """Refuse to start on an unsafe or unusable configuration."""
    if len(s.token) < 24:
        raise ConfigError("BRIDGE_TOKEN must be set and at least 24 characters. Generate one with:\n"
                          f"  {TOKEN_HINT}")
    host = s.host.strip("[]")
    try:
        if ipaddress.ip_address(host).is_unspecified:
            raise ConfigError(f"BRIDGE_HOST={s.host} would listen on every network; use 127.0.0.1 "
                              "(SSH tunnel) or this machine's LAN address")
    except ValueError:
        if host.lower() != "localhost":
            raise ConfigError("BRIDGE_HOST must be 127.0.0.1 or an IP address of this machine") from None
    try:
        networks = netguard.parse_allowlist(s.allowed_ips)
    except ValueError as e:
        raise ConfigError(str(e)) from None
    for net in networks:
        if net.prefixlen == 0:
            raise ConfigError(f"BRIDGE_ALLOWED_IPS entry {net} allows every address; list your "
                              "client machines instead")
    if not is_loopback_host(host):
        if not networks:
            raise ConfigError(f"listening on {host} requires BRIDGE_ALLOWED_IPS (your client addresses)")
        if not (s.tls_cert and s.tls_key):
            raise ConfigError(f"listening on {host} requires BRIDGE_TLS_CERT and BRIDGE_TLS_KEY; "
                              f"create them with: cbridge-server init-tls --ip {host}")
    if s.tls_cert or s.tls_key:
        if not (s.tls_cert and s.tls_key):
            raise ConfigError("set both BRIDGE_TLS_CERT and BRIDGE_TLS_KEY, or neither")
        for name, path in (("BRIDGE_TLS_CERT", s.tls_cert), ("BRIDGE_TLS_KEY", s.tls_key)):
            try:
                with open(path, "rb") as f:
                    f.read(1)
            except OSError as e:
                raise ConfigError(f"{name} cannot be read: {e}") from None
        try:
            others = tls.key_acl_problems(s.tls_key)
        except OSError as e:
            raise ConfigError(f"cannot check the access list of BRIDGE_TLS_KEY: {e}") from None
        if others:
            raise ConfigError(f"BRIDGE_TLS_KEY can be read by {', '.join(others)}. Lock it to your "
                              f'account with: icacls "{s.tls_key}" /inheritance:r /grant:r '
                              f'"%USERNAME%":F')
    if not s.codex_bin:
        raise ConfigError("Codex CLI not found on PATH. Install it or set CODEX_BIN.")


# --------------------------------------------------------------------------- models


class ImageIn(BaseModel):
    name: str = Field(max_length=255)
    data_b64: str


class RunRequest(BaseModel):
    prompt: str
    sandbox: Literal["read-only", "workspace-write", "danger-full-access"] = "read-only"
    session_id: str | None = None
    workspace_id: str | None = None
    workdir: str | None = None
    model: str | None = None
    timeout: int | None = Field(default=None, ge=10)
    output_schema: dict[str, Any] | None = None
    images: list[ImageIn] = Field(default_factory=list)


@dataclass
class RunResult:
    status: str = "failed"
    session_id: str | None = None
    workspace_id: str | None = None
    message: str | None = None
    commands: list[dict] = field(default_factory=list)
    file_changes: list[dict] = field(default_factory=list)
    usage: dict | None = None
    error: str | None = None
    # Non-fatal `error` events (e.g. Codex reporting deprecated config). They explain a
    # failure only if the run then fails.
    warnings: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    patch: str | None = None
    diffstat: str | None = None


# --------------------------------------------------------------------------- helpers


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _is_under(path: str, root: str, *, strict: bool) -> bool:
    """True if resolved `path` is inside resolved `root` (case-insensitive)."""
    p, r = _norm(path), _norm(root)
    try:
        if os.path.commonpath([p, r]) != r:
            return False
    except ValueError:  # different drives
        return False
    return p != r if strict else True


def _dumps(obj: Any) -> str:
    # ensure_ascii keeps undecodable patch bytes (surrogate escapes) intact on the wire
    return json.dumps(obj, ensure_ascii=True)


def _codex_version(codex_bin: str) -> str:
    try:
        p = subprocess.run([codex_bin, "--version"], capture_output=True, timeout=30,
                           creationflags=winproc.CREATE_NO_WINDOW)
        return p.stdout.decode("utf-8", "replace").strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _child_env() -> dict[str, str]:
    # Codex must not see the bridge's own settings, the token above all.
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("BRIDGE_")}


class SessionStore:
    """Session records in sessions.json, keyed by lower-case session id."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data: dict[str, dict] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def get(self, sid: str) -> dict | None:
        return self.data.get(sid.lower())

    def upsert(self, sid: str, **fields) -> dict:
        sid = sid.lower()
        rec = self.data.get(sid)
        if rec is None:
            rec = {"session_id": sid, "title": "", "workdir": None, "workspace_id": None,
                   "turns": 0, "last_status": None, "created": _now(), "last_used": _now()}
            self.data[sid] = rec
        rec.update(fields)
        rec["last_used"] = _now()
        self._save()
        return rec

    def list(self) -> list[dict]:
        return sorted(self.data.values(), key=lambda r: r.get("last_used") or "", reverse=True)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)


async def _drain_stderr(stream: asyncio.StreamReader, tail: bytearray) -> None:
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        tail.extend(chunk)
        if len(tail) > STDERR_KEEP:
            del tail[:-STDERR_KEEP]


def _last_line(data: bytes) -> str | None:
    lines = [ln.strip() for ln in data.decode("utf-8", "replace").splitlines() if ln.strip()]
    return lines[-1] if lines else None


# --------------------------------------------------------------------------- run engine


class Bridge:
    def __init__(self, settings: Settings):
        self.s = settings
        self.root = Path(os.path.realpath(settings.workspace_root))
        self.workspaces = self.root / "workspaces"
        self.scratch = self.root / "scratch"
        self.hooks = self.root / "empty-hooks"
        for d in (self.workspaces, self.scratch, self.hooks):
            d.mkdir(parents=True, exist_ok=True)
        self.sessions = SessionStore(self.root / "sessions.json")
        self.codex_version = _codex_version(settings.codex_bin)
        self.sem = asyncio.Semaphore(settings.max_concurrent)
        self.active_runs = 0
        self.waiting = 0
        self._locks: dict[str, asyncio.Lock] = {}

    def lock_for(self, folder: Path) -> asyncio.Lock:
        return self._locks.setdefault(_norm(str(folder)), asyncio.Lock())

    # ---- folders

    def workspace_path(self, workspace_id: str) -> Path | None:
        """The workspace folder if `workspace_id` names a real workspace, else None."""
        if not WORKSPACE_RE.match(workspace_id or ""):
            return None
        path = self.workspaces / workspace_id
        return path if self._is_workspace(path) else None

    def _is_workspace(self, path: Path) -> bool:
        return (_is_under(str(path), str(self.workspaces), strict=True)
                and (path / ".git").is_dir() and (path / ".bridge-baseline").is_file())

    def check_workdir(self, workdir: str) -> Path:
        real = os.path.realpath(workdir)
        allowed = _is_under(real, str(self.root), strict=True) or any(
            _is_under(real, d, strict=False) for d in self.s.allowed_dirs)
        if not allowed:
            raise HTTPException(403, "workdir is outside the allowed folders")
        if not os.path.isdir(real):
            raise HTTPException(404, "workdir does not exist")
        return Path(real)

    def choose_folder(self, req: RunRequest) -> tuple[Path, str | None]:
        if req.workspace_id is not None:
            path = self.workspace_path(req.workspace_id)
            if path is None:
                raise HTTPException(404, "unknown workspace")
            return path, req.workspace_id
        if req.workdir is not None:
            return self.check_workdir(req.workdir), None
        if req.session_id:
            rec = self.sessions.get(req.session_id)
            if rec:
                if rec.get("workspace_id"):
                    path = self.workspace_path(rec["workspace_id"])
                    if path is not None:
                        return path, rec["workspace_id"]
                wd = rec.get("workdir")
                if wd and os.path.isdir(wd) and (
                        _is_under(wd, str(self.root), strict=True)
                        or any(_is_under(wd, d, strict=False) for d in self.s.allowed_dirs)):
                    return Path(wd), None
        folder = self.scratch / secrets.token_hex(8)
        folder.mkdir()
        return folder, None

    # ---- command line

    def build_args(self, req: RunRequest, folder: Path, tmpdir: str,
                   images: list[tuple[str, bytes]]) -> list[str]:
        args = [self.s.codex_bin, "exec", "-s", req.sandbox, "-C", str(folder)]
        if req.session_id:
            args.append("resume")
        # Images go first: `-i` takes several values, so a later flag ends its list
        # before the positional session id and `-`.
        for i, (name, data) in enumerate(images):
            ext = os.path.splitext(name)[1]
            path = os.path.join(tmpdir, f"image{i}{ext if IMAGE_EXT_RE.match(ext) else '.png'}")
            with open(path, "wb") as f:
                f.write(data)
            args += ["-i", path]
        args += ["--json", "--skip-git-repo-check"]
        if req.model:
            args += ["-m", req.model]
        if req.output_schema is not None:
            path = os.path.join(tmpdir, "schema.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(req.output_schema, f)
            args += ["--output-schema", path]
        if req.session_id:
            args.append(req.session_id)
        args.append("-")
        return args

    # ---- events

    def apply_event(self, ev: dict, result: RunResult, req: RunRequest, folder: Path,
                    ids: dict) -> None:
        kind = ev.get("type")
        if kind == "thread.started":
            sid = ev.get("thread_id")
            if isinstance(sid, str) and sid:
                result.session_id = sid
                ids["session_id"] = sid
                fields = {"workdir": str(folder), "workspace_id": result.workspace_id}
                if self.sessions.get(sid) is None or not self.sessions.get(sid).get("title"):
                    fields["title"] = req.prompt[:80]
                self.sessions.upsert(sid, **fields)
        elif kind == "item.completed":
            item = ev.get("item") or {}
            itype = item.get("type")
            if itype == "agent_message":
                result.message = item.get("text")
            elif itype == "command_execution":
                result.commands.append({"command": item.get("command"),
                                        "exit_code": item.get("exit_code"),
                                        "status": item.get("status")})
            elif itype == "file_change":
                result.file_changes.extend(item.get("changes") or [])
            elif itype == "error":
                result.warnings.append(item.get("message") or "codex reported an error")
        elif kind == "turn.completed":
            result.usage = ev.get("usage")
        elif kind == "turn.failed":
            err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            result.error = ev.get("message") or err.get("message") or "codex reported an error"
        elif kind == "error":
            # Codex also uses this for notices it recovers from; the exit code decides.
            err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            result.warnings.append(
                ev.get("message") or err.get("message") or "codex reported an error")

    # ---- the run

    def _validate(self, req: RunRequest) -> list[tuple[str, bytes]]:
        if req.sandbox == "danger-full-access" and not self.s.allow_full_access:
            raise HTTPException(403, "danger-full-access is disabled on this server")
        if req.session_id is not None and not SESSION_RE.match(req.session_id):
            raise HTTPException(400, "session_id must be a UUID")
        if req.model is not None and not MODEL_RE.match(req.model):
            raise HTTPException(400, "invalid model name")
        images = []
        for img in req.images:
            try:
                images.append((img.name, base64.b64decode(img.data_b64, validate=True)))
            except ValueError:
                raise HTTPException(400, f"image {img.name!r} is not valid base64") from None
        return images

    async def run_events(self, req: RunRequest, ids: dict) -> AsyncIterator[dict]:
        """Run one Codex turn, yielding bridge messages and ending with a `result`.

        Validation errors raise HTTPException before the first message.
        """
        images = self._validate(req)
        timeout = min(req.timeout or self.s.timeout, self.s.max_timeout)
        folder, workspace_id = self.choose_folder(req)
        ids["workspace_id"] = workspace_id
        ids["session_id"] = req.session_id
        lock = self.lock_for(folder)

        busy = self.sem.locked() or self.waiting > 0 or lock.locked()
        yield {"type": "queued", "position": self.waiting + 1 if busy else 0}

        self.waiting += 1
        still_waiting = True
        try:
            async with lock, self.sem:
                self.waiting -= 1
                still_waiting = False
                self.active_runs += 1
                try:
                    async for msg in self._execute(req, folder, workspace_id, images, timeout, ids):
                        yield msg
                finally:
                    self.active_runs -= 1
        finally:
            if still_waiting:
                self.waiting -= 1

    async def _execute(self, req, folder, workspace_id, images, timeout, ids):
        t0 = time.monotonic()
        deadline = t0 + timeout
        result = RunResult(session_id=req.session_id.lower() if req.session_id else None,
                           workspace_id=workspace_id)
        pre = None
        if workspace_id:
            pre = await asyncio.to_thread(self.snapshot_before, folder)
        yield {"type": "started", "workdir": str(folder), "workspace_id": workspace_id,
               "sandbox": req.sandbox}

        tmpdir = tempfile.mkdtemp(prefix="cbridge-")
        proc: winproc.JobProcess | None = None
        stderr_task = None
        tail = bytearray()
        rc = None
        try:
            args = self.build_args(req, folder, tmpdir, images)
            proc = await winproc.start(args, cwd=str(folder), env=_child_env(), limit=STDOUT_LIMIT)
            stderr_task = asyncio.create_task(_drain_stderr(proc.proc.stderr, tail))
            try:
                proc.proc.stdin.write(req.prompt.encode("utf-8"))
                await proc.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.proc.stdin.close()

            stdout = proc.proc.stdout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                try:
                    raw = await asyncio.wait_for(stdout.readline(), remaining)
                except ValueError:  # one line longer than the reader limit; skip it
                    continue
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                self.apply_event(ev, result, req, folder, ids)
                yield {"type": "event", "event": ev}

            rc = await asyncio.wait_for(proc.proc.wait(), max(deadline - time.monotonic(), 0.1))
            await stderr_task
            if rc == 0 and not result.error:
                result.status = "completed"
            else:
                result.status = "failed"
                result.error = (result.error or (result.warnings[-1] if result.warnings else None)
                                or _last_line(bytes(tail)) or f"codex exited with code {rc}")
        except TimeoutError:
            if proc:
                proc.kill()
            result.status = "timeout"
            result.error = f"run timed out after {timeout}s"
        except (asyncio.CancelledError, GeneratorExit):
            if proc:
                proc.kill()
            result.status = "cancelled"
            self._finish(result, folder, workspace_id, pre, t0)
            raise
        except OSError as e:
            result.status = "failed"
            result.error = f"could not start codex: {e}"
        finally:
            if stderr_task and not stderr_task.done():
                stderr_task.cancel()
            if proc:
                proc.close()
            shutil.rmtree(tmpdir, ignore_errors=True)

        await asyncio.to_thread(self._finish, result, folder, workspace_id, pre, t0)
        yield {"type": "result", "result": asdict(result)}

    def _finish(self, result: RunResult, folder: Path, workspace_id: str | None,
                pre: str | None, t0: float) -> None:
        if workspace_id and pre:
            result.patch, result.diffstat = self.snapshot_after(folder, pre, result.status)
        result.duration_s = round(time.monotonic() - t0, 2)
        if result.session_id:
            rec = self.sessions.get(result.session_id) or {}
            self.sessions.upsert(result.session_id, turns=rec.get("turns", 0) + 1,
                                 last_status=result.status,
                                 workdir=rec.get("workdir") or str(folder),
                                 workspace_id=rec.get("workspace_id") or workspace_id)

    # ---- workspaces

    def git(self, folder: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        cmd = ["git", "-c", "user.name=codex-bridge", "-c", "user.email=codex-bridge@localhost",
               "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={self.hooks}",
               "-c", "core.autocrlf=false", "-c", "core.longpaths=true",
               "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", *args]
        env = _child_env()
        env["GIT_TERMINAL_PROMPT"] = "0"
        p = subprocess.run(cmd, cwd=folder, capture_output=True, env=env,
                           creationflags=winproc.CREATE_NO_WINDOW)
        if check and p.returncode != 0:
            raise GitError(f"git {args[0]} failed: {p.stderr.decode('utf-8', 'replace').strip()}")
        return p

    def _commit_all(self, folder: Path, message: str, *, allow_empty: bool) -> str:
        self.git(folder, "add", "-A")
        changed = self.git(folder, "diff", "--cached", "--quiet", check=False).returncode != 0
        if changed or allow_empty:
            self.git(folder, "commit", "-q", "--no-verify", "--allow-empty", "-m", message)
        return self.git(folder, "rev-parse", "HEAD").stdout.decode().strip()

    def _diff(self, folder: Path, base: str, *extra: str) -> bytes:
        return self.git(folder, "diff", "--no-color", "--no-ext-diff", *extra, base, "HEAD").stdout

    def create_workspace(self, fileobj) -> tuple[str, int, int]:
        """Unpack an uploaded .tar.gz into a new workspace and commit the baseline."""
        wid = secrets.token_hex(6)
        folder = self.workspaces / wid
        folder.mkdir()
        try:
            try:
                tar = tarfile.open(fileobj=fileobj, mode="r:gz")
            except (tarfile.TarError, OSError, EOFError):
                raise HTTPException(400, "upload is not a valid .tar.gz archive") from None
            with tar:
                members, files, size = vet_members(tar, max_files=self.s.max_upload_files,
                                                   max_bytes=self.s.max_unpacked_mb * 1024 * 1024)
                tar.extractall(folder, members=members, filter="data")
            self.git(folder, "init", "-q")
            info = folder / ".git" / "info"
            info.mkdir(exist_ok=True)
            with open(info / "exclude", "a", encoding="utf-8") as f:
                f.write("\n/.bridge-baseline\n")
                if not (folder / ".gitignore").is_file():
                    # No ignore rules came with the upload: keep what the client
                    # skips when packing (caches, build output) out of patches too.
                    f.write("".join(p + "\n" for p in packing.exclude_patterns()))
            # Keep every byte as uploaded whatever the upload's .gitattributes say.
            (info / "attributes").write_text("* -text -filter -ident -working-tree-encoding\n",
                                             encoding="utf-8")
            (folder / ".bridge-baseline").write_text("", encoding="utf-8")
            head = self._commit_all(folder, "baseline (uploaded)", allow_empty=True)
            (folder / ".bridge-baseline").write_text(head, encoding="utf-8")
            return wid, files, size
        except BaseException as e:
            _rmtree(folder)
            if isinstance(e, HTTPException):
                raise
            if isinstance(e, (OSError, tarfile.TarError, EOFError, GitError)):
                raise HTTPException(400, f"could not unpack the upload: {e}") from None
            raise

    def delete_workspace(self, folder: Path) -> None:
        _rmtree(folder)

    def cumulative_diff(self, folder: Path) -> bytes:
        self._commit_all(folder, "snapshot", allow_empty=False)
        baseline = (folder / ".bridge-baseline").read_text(encoding="utf-8").strip()
        return self._diff(folder, baseline, "--binary")

    def snapshot_before(self, folder: Path) -> str | None:
        try:
            return self._commit_all(folder, "pre-run snapshot", allow_empty=True)
        except GitError as e:
            log.warning("pre-run snapshot failed in %s: %s", folder.name, e)
            return None

    def snapshot_after(self, folder: Path, pre: str, status: str) -> tuple[str | None, str | None]:
        try:
            self._commit_all(folder, f"after run ({status})", allow_empty=False)
            patch = self._diff(folder, pre, "--binary")
            if not patch:
                return None, None
            stat = self._diff(folder, pre, "--stat")
            return (patch.decode("utf-8", "surrogateescape"),
                    stat.decode("utf-8", "replace").rstrip("\n"))
        except GitError as e:
            log.warning("post-run snapshot failed in %s: %s", folder.name, e)
            return None, None


class GitError(Exception):
    pass


# --------------------------------------------------------------------------- safe unpacking

WINDOWS_BAD_CHARS = set('<>:"|?*')
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL",
                  *(f"COM{c}" for c in "123456789¹²³"), *(f"LPT{c}" for c in "123456789¹²³")}


def _windows_name_problem(part: str) -> bool:
    if any(c in WINDOWS_BAD_CHARS or ord(c) < 32 for c in part):
        return True
    if part.endswith((".", " ")):
        return True
    return part.split(".", 1)[0].rstrip(" ").upper() in RESERVED_NAMES


def vet_members(tar: tarfile.TarFile, *, max_files: int, max_bytes: int):
    """Check every archive entry before anything is written to disk.

    Returns (members to extract, file count, total bytes). Raises HTTPException
    400 for unsafe or Windows-invalid paths and 413 when a limit is passed.
    """
    members = []
    seen: dict[str, str] = {}  # lower-case path prefix -> spelling first seen
    files = size = 0
    for m in tar:  # lazily, so a huge archive is refused at the first header past a limit
        name = m.name.replace("\\", "/")
        while name.startswith("./"):
            name = name[2:]
        if name in ("", "."):
            continue
        if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
            raise HTTPException(400, f"absolute path in upload: {m.name}")
        parts = [p for p in name.split("/") if p not in ("", ".")]
        if ".." in parts:
            raise HTTPException(400, f"path leaves the upload folder: {m.name}")
        if any(p.lower() == ".git" for p in parts):
            continue
        if not (m.isreg() or m.isdir()):
            continue
        if any(_windows_name_problem(p) for p in parts):
            raise HTTPException(400, f"name Windows cannot hold: {m.name}")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            first = seen.setdefault(prefix.lower(), prefix)
            if first != prefix:
                raise HTTPException(400, f"paths differ only by letter case: {first} and {prefix}")
        if m.isreg():
            files += 1
            size += m.size
            if files > max_files:
                raise HTTPException(413, f"upload has more than {max_files} files")
            if size > max_bytes:
                raise HTTPException(413, f"upload unpacks to more than {max_bytes // (1024 * 1024)} MB")
        m.name = "/".join(parts)
        members.append(m)
    return members, files, size


def _rmtree(path: Path) -> None:
    def make_writable(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)  # git marks object files read-only
        func(p)

    if not path.exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=make_writable)
    else:
        shutil.rmtree(path, onerror=make_writable)


# --------------------------------------------------------------------------- HTTP


class NDJSONStream(Response):
    """Streams bridge messages and cancels the run when the client disconnects."""

    media_type = "application/x-ndjson"

    def __init__(self, first: dict, rest: AsyncIterator[dict]):
        self.first = first
        self.rest = rest
        self.status_code = 200
        self.background = None

    async def __call__(self, scope, receive, send):
        task = asyncio.current_task()
        disconnected = False

        async def watch():
            nonlocal disconnected
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    disconnected = True
                    task.cancel()
                    return

        watcher = asyncio.create_task(watch())
        try:
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/x-ndjson"),
                                    (b"cache-control", b"no-store")]})
            await send({"type": "http.response.body",
                        "body": (_dumps(self.first) + "\n").encode(), "more_body": True})
            async for msg in self.rest:
                await send({"type": "http.response.body",
                            "body": (_dumps(msg) + "\n").encode(), "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        except asyncio.CancelledError:
            if not disconnected:
                raise
            task.uncancel()
        except OSError:
            pass  # client went away mid-write
        finally:
            watcher.cancel()
            await self.rest.aclose()


class AccessLog:
    """Logs one line per request: no prompts, file contents, patches or headers."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start = time.monotonic()
        status = 0
        ids = scope.setdefault("state", {}).setdefault("log_ids", {})

        async def send_wrapper(msg):
            nonlocal status
            if msg["type"] == "http.response.start":
                status = msg["status"]
            await send(msg)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            client = (scope.get("client") or ("-",))[0]
            log.info("%s %s %s %.2fs client=%s session=%s workspace=%s",
                     scope["method"], scope["path"], status or "-", time.monotonic() - start,
                     client, ids.get("session_id") or "-", ids.get("workspace_id") or "-")


def _json(obj: Any, status: int = 200) -> Response:
    return Response(_dumps(obj), status_code=status, media_type="application/json")


def create_app(settings: Settings) -> FastAPI:
    bridge = Bridge(settings)
    token = settings.token.encode()

    async def require_token(request: Request):
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(value.strip().encode(), token):
            raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})

    app = FastAPI(title="codex-bridge", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.bridge = bridge
    v1 = APIRouter(prefix="/v1", dependencies=[Depends(require_token)])

    @app.get("/health")
    async def health():
        return {"status": "ok", "codex_version": bridge.codex_version,
                "active_runs": bridge.active_runs, "max_concurrent": settings.max_concurrent,
                "full_access_allowed": settings.allow_full_access,
                "max_upload_mb": settings.max_upload_mb}

    @v1.get("/sessions")
    async def sessions():
        return bridge.sessions.list()

    @v1.post("/workspaces")
    async def upload_workspace(request: Request):
        limit = settings.max_upload_mb * 1024 * 1024
        too_big = HTTPException(413, f"upload is larger than {settings.max_upload_mb} MB")
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            raise too_big
        spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
        try:
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > limit:
                    raise too_big
                spool.write(chunk)
            spool.seek(0)
            wid, files, size = await asyncio.to_thread(bridge.create_workspace, spool)
        finally:
            spool.close()
        request.state.log_ids["workspace_id"] = wid
        return {"workspace_id": wid, "files": files, "bytes": size}

    def workspace_or_404(wid: str, request: Request) -> Path:
        path = bridge.workspace_path(wid)
        if path is None:
            raise HTTPException(404, "unknown workspace")
        request.state.log_ids["workspace_id"] = wid
        return path

    @v1.get("/workspaces/{wid}/diff")
    async def workspace_diff(wid: str, request: Request):
        path = workspace_or_404(wid, request)
        async with bridge.lock_for(path):
            data = await asyncio.to_thread(bridge.cumulative_diff, path)
        return Response(data, media_type="text/x-diff")

    @v1.delete("/workspaces/{wid}")
    async def delete_workspace(wid: str, request: Request):
        path = workspace_or_404(wid, request)
        async with bridge.lock_for(path):
            await asyncio.to_thread(bridge.delete_workspace, path)
        return {"deleted": wid}

    @v1.post("/runs")
    async def run(req: RunRequest, request: Request):
        result = None
        async for msg in bridge.run_events(req, request.state.log_ids):
            if msg["type"] == "result":
                result = msg["result"]
        return _json(result)

    @v1.post("/runs/stream")
    async def run_stream(req: RunRequest, request: Request):
        gen = bridge.run_events(req, request.state.log_ids)
        first = await gen.__anext__()  # validation errors surface as normal HTTP errors
        return NDJSONStream(first, gen)

    app.include_router(v1)
    app.add_middleware(AccessLog)
    # Added last, so it runs first: before logging, routing and auth.
    app.add_middleware(netguard.IPAllowlist, networks=netguard.parse_allowlist(settings.allowed_ips))
    return app


# --------------------------------------------------------------------------- entry point


def serve() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = Settings.from_env()
        check_settings(settings)
    except ConfigError as e:
        print(f"cbridge-server: {e}", file=sys.stderr)
        sys.exit(2)

    import uvicorn

    app = create_app(settings)
    use_tls = bool(settings.tls_cert)
    host = f"[{settings.host}]" if ":" in settings.host else settings.host
    print(f"codex-bridge listening on {'https' if use_tls else 'http'}://{host}:{settings.port}")
    print(f"allowed clients: loopback{''.join(', ' + e for e in settings.allowed_ips)}")
    if use_tls:
        print(f"certificate SHA-256: {tls.cert_fingerprint(settings.tls_cert)}")
    sys.stdout.flush()
    uvicorn.run(app, host=settings.host, port=settings.port, proxy_headers=False,
                access_log=False, server_header=False, log_level="info",
                ssl_certfile=settings.tls_cert or None, ssl_keyfile=settings.tls_key or None)


def init_tls_command(ip: str, out: str | None) -> None:
    try:
        cert, key, fp = tls.init_tls(ip, out)
    except ValueError:
        print(f"cbridge-server: {ip!r} is not an IP address", file=sys.stderr)
        sys.exit(2)
    except OSError as e:
        print(f"cbridge-server: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"certificate: {cert}")
    print(f"private key: {key} (readable by your account only)")
    print(f"SHA-256 fingerprint: {fp}")
    print("\nSet on the server:")
    print(f'  $env:BRIDGE_HOST = "{ip}"')
    print(f'  $env:BRIDGE_TLS_CERT = "{cert}"')
    print(f'  $env:BRIDGE_TLS_KEY = "{key}"')
    print("Copy only cert.pem to the client (never the key), then run there:")
    print(f"  cbridge login --url https://{ip}:<port> --token <token> --ca-cert cert.pem")


def main(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(prog="cbridge-server", description="codex-bridge server")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the server (default)")
    p = sub.add_parser("init-tls", help="create a self-signed certificate for direct-IP access")
    p.add_argument("--ip", required=True, help="the server address clients connect to")
    p.add_argument("--out", help=r"output folder (default %%APPDATA%%\codex-bridge\tls)")
    args = parser.parse_args(argv)
    if args.command == "init-tls":
        init_tls_command(args.ip, args.out)
    else:
        serve()
