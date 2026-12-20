"""cbridge: the codex-bridge client.

Progress goes to stderr and only the final answer goes to stdout, so the
command works in pipes.
"""

from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import locale
import os
import queue
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import packing
from .render import Renderer

DEFAULT_URL = "http://127.0.0.1:8765"
SESSION_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
MAX_FILE_BYTES = 256 * 1024
TUNNEL_HINT = ("If you use an SSH tunnel, start it first, for example:\n"
               "  ssh -N -L 8765:127.0.0.1:8765 <user>@<server>")

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_CONNECT, EXIT_CANCELLED = 0, 1, 2, 3, 130


class CliError(Exception):
    def __init__(self, message: str, code: int = EXIT_USAGE):
        super().__init__(message)
        self.code = code


def eprint(*args) -> None:
    print(*args, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- config and state


def app_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / "codex-bridge"


def _load(name: str) -> dict:
    try:
        data = json.loads((app_dir() / name).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(name: str, data: dict) -> None:
    path = app_dir() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def cert_path() -> Path:
    return app_dir() / "server-cert.pem"


def load_state() -> dict:
    state = _load("state.json")
    state.setdefault("sessions", {})
    return state


def remember(state: dict, session_id: str | None, workspace_id: str | None, folder: str | None) -> None:
    if not session_id:
        return
    rec = state["sessions"].setdefault(session_id, {})
    if workspace_id:
        rec["workspace_id"] = workspace_id
    if folder:
        rec["folder"] = folder
    state["last_session"] = session_id
    _save("state.json", state)


def check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CliError(f"server URL must look like http://127.0.0.1:8765 or https://<ip>:8765, got {url!r}")
    if parts.scheme == "http":
        host = parts.hostname
        try:
            loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise CliError(f"refusing plain http:// to {host}: the token would travel unencrypted. "
                           "Use https:// with the server certificate, or an SSH tunnel to 127.0.0.1.")
    return url.rstrip("/")


def resolve_config(args) -> tuple[str, str]:
    cfg = _load("config.json")
    url = getattr(args, "url", None) or os.environ.get("CODEX_BRIDGE_URL") or cfg.get("url") or DEFAULT_URL
    token = getattr(args, "token", None) or os.environ.get("CODEX_BRIDGE_TOKEN") or cfg.get("token")
    if not token:
        raise CliError("no token configured; run: cbridge login --url <url> --token <token>")
    return check_url(url), token


def fingerprint(pem: Path) -> str:
    from .tls import cert_fingerprint
    return cert_fingerprint(pem)


# --------------------------------------------------------------------------- HTTP


class Api:
    def __init__(self, url: str, token: str):
        self.url = url
        self.https = url.startswith("https://")
        verify: ssl.SSLContext | bool = True
        if self.https:
            if not cert_path().is_file():
                raise CliError("https:// needs the server certificate; run: "
                               "cbridge login --url <url> --token <token> --ca-cert cert.pem")
            # Only the saved certificate is trusted, never the Windows certificate store.
            verify = ssl.create_default_context(cafile=str(cert_path()))
        self.client = httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"},
                                   verify=verify, trust_env=False,
                                   timeout=httpx.Timeout(30.0, read=120.0, write=300.0))

    def connect_error(self, exc: Exception) -> CliError:
        text = str(exc)
        cause = exc
        while cause is not None:
            if isinstance(cause, ssl.SSLCertVerificationError):
                text = "CERTIFICATE_VERIFY_FAILED"
            cause = cause.__cause__ or cause.__context__
        if "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text:
            return CliError(f"TLS verification failed for {self.url}: the server's certificate is not "
                            f"the saved one.\nExpected SHA-256 fingerprint {fingerprint(cert_path())} "
                            f"(from {cert_path()});\ncompare it with the fingerprint the server prints "
                            "at startup.", EXIT_CONNECT)
        hint = TUNNEL_HINT if not self.https else "Check the address, the server and the firewall rule."
        return CliError(f"cannot reach the server at {self.url} ({exc}).\n{hint}", EXIT_CONNECT)

    def check(self, r: httpx.Response) -> httpx.Response:
        if r.status_code < 400:
            return r
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text.strip()
        if r.status_code == 401:
            raise CliError("authentication failed: the server rejected the token", EXIT_CONNECT)
        if r.status_code == 403 and detail == "forbidden":
            raise CliError("the server refused this machine's IP address (it is not on "
                           "BRIDGE_ALLOWED_IPS)", EXIT_CONNECT)
        code = EXIT_FAILED if r.status_code >= 500 else EXIT_USAGE
        raise CliError(f"server answered {r.status_code}: {detail}", code)

    def request(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            r = self.client.request(method, path, **kw)
        except httpx.TransportError as e:
            if isinstance(e, httpx.TimeoutException):
                raise CliError(f"the server at {self.url} did not answer in time", EXIT_CONNECT)
            raise self.connect_error(e) from None
        return self.check(r)

    def stream_run(self, body: dict, on_message) -> dict | None:
        """POST /v1/runs/stream, calling on_message for each message; returns the result.

        The HTTP read happens on a worker thread so Ctrl-C is handled at once even
        while the server is quiet. Exiting the process closes the connection, and
        the server then kills the run.
        """
        q: queue.Queue = queue.Queue()

        def worker():
            try:
                with self.client.stream("POST", "/v1/runs/stream", json=body,
                                        timeout=httpx.Timeout(30.0, read=None)) as r:
                    if r.status_code != 200:
                        r.read()
                        q.put(("http", r))
                        return
                    for line in r.iter_lines():
                        if line.strip():
                            q.put(("msg", json.loads(line)))
                q.put(("end", None))
            except Exception as e:  # handed to the main thread
                q.put(("error", e))

        threading.Thread(target=worker, daemon=True).start()
        result = None
        while True:
            try:
                kind, value = q.get(timeout=0.2)
            except queue.Empty:
                continue
            if kind == "msg":
                on_message(value)
                if value.get("type") == "result":
                    result = value.get("result")
            elif kind == "end":
                return result
            elif kind == "http":
                self.check(value)
            elif isinstance(value, httpx.ConnectError):
                raise self.connect_error(value)
            elif isinstance(value, httpx.TransportError):
                raise CliError(f"lost the connection to the server: {value}", EXIT_CONNECT)
            else:
                raise value


def make_api(args) -> Api:
    return Api(*resolve_config(args))


# --------------------------------------------------------------------------- prompt input


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False), "replace")


def build_prompt(args) -> str:
    piped = not sys.stdin.isatty()
    if args.prompt in (None, "-"):
        if not piped:
            raise CliError("no prompt: pass PROMPT or pipe it on stdin")
        text = _decode_text(sys.stdin.buffer.read())
    else:
        text = args.prompt
        if piped:
            extra = _decode_text(sys.stdin.buffer.read())
            if extra.strip():
                text += f"\n\n<stdin>\n{extra.rstrip()}\n</stdin>"
    for path in args.file or []:
        p = Path(path)
        try:
            data = p.read_bytes()
        except OSError as e:
            raise CliError(f"cannot read {path}: {e}") from None
        if len(data) > MAX_FILE_BYTES:
            raise CliError(f"{path} is larger than 256 KB")
        if b"\0" in data:
            raise CliError(f"{path} looks like a binary file; only text files can be attached")
        text += f'\n\n<file path="{p.as_posix()}">\n{_decode_text(data).rstrip()}\n</file>'
    if not text.strip():
        raise CliError("the prompt is empty")
    return text


def _input_line(prompt: str) -> str | None:
    """Read one answer from the console even when stdin was piped; None if impossible."""
    if not sys.stderr.isatty():
        return None
    sys.stderr.write(prompt)
    sys.stderr.flush()
    try:
        if sys.stdin.isatty():
            return sys.stdin.readline().strip()
        with open("CONIN$", encoding=sys.stdin.encoding or "utf-8", errors="replace") as con:
            return con.readline().strip()
    except OSError:
        return None


# --------------------------------------------------------------------------- patches


def _git(folder: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def apply_patch(folder: str, patch: bytes, session_id: str | None) -> bool:
    """Apply `patch` in `folder`; on failure save it and change nothing. True if applied."""
    tmp = tempfile.NamedTemporaryFile("wb", suffix=".patch", delete=False)
    try:
        tmp.write(patch)
        tmp.close()
        prefix = _git(folder, "rev-parse", "--show-prefix")
        in_repo = prefix.returncode == 0
        base = ["-c", "core.autocrlf=false", "-c", "apply.whitespace=nowarn", "apply", "--binary"]
        if in_repo and prefix.stdout.strip():
            # Inside a repo subfolder, git reads patch paths from the repo root
            # and silently skips files outside this folder; re-anchor them here.
            base.append(f"--directory={prefix.stdout.strip().rstrip('/')}")
        if _git(folder, *base, "--check", tmp.name).returncode == 0:
            r = _git(folder, *base, tmp.name)
            if r.returncode == 0:
                eprint(f"applied to {folder}")
                return True
        if in_repo:
            r = _git(folder, *base, "--3way", tmp.name)
            if r.returncode == 0:
                eprint(f"applied to {folder} with a three-way merge")
                return True
            if "with conflicts" in r.stderr:
                eprint(f"applied to {folder} with conflicts; resolve the conflict markers:\n{r.stderr.strip()}")
                return True
        saved = Path.cwd() / f"codex-bridge-{session_id or 'run'}.patch"
        saved.write_bytes(patch)
        eprint(f"the patch does not apply cleanly to {folder}; nothing was changed.\n"
               f"Saved it as {saved}. To apply it by hand:\n"
               f'  cd "{folder}"\n  git -c core.autocrlf=false apply --binary --3way "{saved}"')
        return False
    finally:
        os.unlink(tmp.name)


def show_diff(patch: bytes) -> None:
    if sys.stdout.isatty() and shutil.which("more.com"):
        subprocess.run(["more.com"], input=patch)
    else:
        sys.stderr.buffer.write(patch)
        sys.stderr.flush()


def handle_patch(result: dict, folder: str | None, mode: str) -> None:
    """mode: ask, apply, diff-only or no."""
    if not result.get("patch"):
        return
    patch = result["patch"].encode("utf-8", "surrogateescape")
    sid = result.get("session_id")
    if result.get("diffstat"):
        eprint(result["diffstat"])
    if folder is None:
        saved = Path.cwd() / f"codex-bridge-{sid or 'run'}.patch"
        saved.write_bytes(patch)
        eprint(f"no local folder is known for this session; saved the patch as {saved}")
        return
    if mode == "diff-only":
        show_diff(patch)
        return
    if mode == "ask":
        while True:
            answer = _input_line(f"Apply to {folder}? [y/N/d] ")
            if answer is None:
                mode = "no"
                break
            if answer.lower() in ("y", "yes"):
                mode = "apply"
                break
            if answer.lower() == "d":
                show_diff(patch)
                continue
            mode = "no"
            break
    if mode == "apply":
        apply_patch(folder, patch, sid)
    else:
        eprint(f"not applied; later: cbridge diff {sid} --apply")


# --------------------------------------------------------------------------- run


def run_once(api: Api, body: dict, args) -> dict:
    """Stream one run with the chosen output mode; returns the RunResult."""
    renderer = Renderer(verbose=getattr(args, "verbose", False))

    def on_message(msg):
        if args.json:
            sys.stdout.write(json.dumps(msg) + "\n")
            sys.stdout.flush()
        elif not args.quiet:
            renderer.message(msg)

    result = api.stream_run(body, on_message)
    if result is None:
        raise CliError("the server closed the stream without a result", EXIT_CONNECT)
    if not args.json:
        if result.get("message"):
            print(result["message"], flush=True)
        if result.get("status") != "completed":
            eprint(f"{result.get('status')}: {result.get('error') or 'no details'}")
        if not args.quiet:
            renderer.summary(result)
    return result


def exit_code(result: dict) -> int:
    return EXIT_OK if result.get("status") == "completed" else EXIT_FAILED


def patch_mode(args) -> str:
    if args.apply:
        return "apply"
    if args.diff_only:
        return "diff-only"
    if args.no_apply or args.json:
        return "no"
    return "ask"


def upload_folder(api: Api, folder: str, quiet: bool) -> tuple[str, str]:
    root = Path(folder).resolve()
    if not root.is_dir():
        raise CliError(f"{folder} is not a folder")
    max_mb = api.request("GET", "/health").json().get("max_upload_mb", 50)
    try:
        data, count = packing.pack(root, max_mb * 1024 * 1024)
    except packing.PackError as e:
        raise CliError(str(e)) from None
    r = api.request("POST", "/v1/workspaces", content=data,
                    headers={"Content-Type": "application/gzip"})
    wid = r.json()["workspace_id"]
    if not quiet:
        eprint(f"uploaded {count} files from {root} ({len(data) // 1024} KB) as workspace {wid}")
    return wid, str(root)


def base_body(args, prompt: str) -> dict:
    body: dict = {"prompt": prompt}
    if args.cd:
        body["workdir"] = args.cd
    if args.model:
        body["model"] = args.model
    if args.timeout:
        body["timeout"] = args.timeout
    if args.schema:
        try:
            body["output_schema"] = json.loads(Path(args.schema).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            raise CliError(f"cannot read the schema {args.schema}: {e}") from None
        if not isinstance(body["output_schema"], dict):
            raise CliError("the schema must be a JSON object")
    images = []
    for path in args.image or []:
        try:
            images.append({"name": Path(path).name,
                           "data_b64": base64.b64encode(Path(path).read_bytes()).decode()})
        except OSError as e:
            raise CliError(f"cannot read {path}: {e}") from None
    if images:
        body["images"] = images
    return body


def fix_resume_arg(args) -> None:
    """`ask -r "some prompt"`: a -r value that is not a session id is the prompt."""
    if args.resume and not SESSION_RE.match(args.resume):
        if args.prompt is not None:
            raise CliError(f"-r expects a session id, got {args.resume!r}")
        args.prompt, args.resume = args.resume, ""


def cmd_ask(args) -> int:
    fix_resume_arg(args)
    if args.upload and args.cd:
        raise CliError("use either -u/--upload or -C/--cd, not both")
    prompt = build_prompt(args)
    api = make_api(args)
    state = load_state()
    body = base_body(args, prompt)
    folder = None
    workspace_id = None
    if args.resume is not None:
        sid = args.resume or state.get("last_session")
        if not sid:
            raise CliError("there is no previous session to resume")
        body["session_id"] = sid
        rec = state["sessions"].get(sid, {})
        folder, workspace_id = rec.get("folder"), rec.get("workspace_id")
    if args.upload:
        workspace_id, folder = upload_folder(api, args.upload, args.quiet or args.json)
        body["workspace_id"] = workspace_id
    # An uploaded workspace (new, or resumed with -r) defaults to workspace-write.
    body["sandbox"] = args.sandbox or ("workspace-write" if workspace_id else "read-only")

    result = run_once(api, body, args)
    remember(state, result.get("session_id"), result.get("workspace_id") or workspace_id, folder)
    handle_patch(result, folder, patch_mode(args))
    return exit_code(result)


def cmd_chat(args) -> int:
    fix_resume_arg(args)
    if args.prompt is not None:
        raise CliError("chat takes no prompt; type it at the prompt")
    if args.upload and args.cd:
        raise CliError("use either -u/--upload or -C/--cd, not both")
    api = make_api(args)
    state = load_state()
    session_id = None
    folder = workspace_id = None
    if args.resume is not None:
        session_id = args.resume or state.get("last_session")
        if not session_id:
            raise CliError("there is no previous session to resume")
        rec = state["sessions"].get(session_id, {})
        folder, workspace_id = rec.get("folder"), rec.get("workspace_id")
    if args.upload:
        workspace_id, folder = upload_folder(api, args.upload, args.quiet or args.json)
    sandbox = args.sandbox or ("workspace-write" if workspace_id else "read-only")
    eprint("codex-bridge chat: /new starts a new session, /session shows it, /diff shows all "
           "changes, /exit quits")
    while True:
        sys.stderr.write("› ")
        sys.stderr.flush()
        line = sys.stdin.readline()
        if not line:
            break
        text = line.strip()
        if not text:
            continue
        if text == "/exit":
            break
        if text == "/new":
            session_id = None
            eprint("new session")
            continue
        if text == "/session":
            eprint(session_id or "no session yet")
            continue
        if text == "/diff":
            if not workspace_id:
                eprint("this chat has no uploaded workspace")
            else:
                sys.stdout.buffer.write(api.request("GET", f"/v1/workspaces/{workspace_id}/diff").content)
                sys.stdout.flush()
            continue
        body = base_body(args, text)
        body["sandbox"] = sandbox
        if session_id:
            body["session_id"] = session_id
        if workspace_id:
            body["workspace_id"] = workspace_id
        result = run_once(api, body, args)
        session_id = result.get("session_id") or session_id
        remember(state, session_id, result.get("workspace_id") or workspace_id, folder)
        handle_patch(result, folder, patch_mode(args))
    return EXIT_OK


def cmd_login(args) -> int:
    url = check_url(args.url)
    if args.ca_cert:
        src = Path(args.ca_cert)
        try:
            text = src.read_text(encoding="ascii")
            ssl.PEM_cert_to_DER_cert(text[text.index("-----BEGIN CERTIFICATE-----"):])
        except (OSError, ValueError, UnicodeDecodeError):
            raise CliError(f"{args.ca_cert} is not a PEM certificate") from None
        if "PRIVATE KEY" in text:
            raise CliError(f"{args.ca_cert} contains a private key; copy only cert.pem to the client")
        cert_path().parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, cert_path())
        eprint(f"server certificate saved to {cert_path()}")
        eprint(f"SHA-256 fingerprint: {fingerprint(cert_path())}")
        eprint("Check that it matches the fingerprint the server printed at startup.")
    elif url.startswith("https://") and not cert_path().is_file():
        raise CliError("https:// needs the server certificate: add --ca-cert cert.pem")
    _save("config.json", {"url": url, "token": args.token})
    eprint(f"saved {app_dir() / 'config.json'}")
    api = Api(url, args.token)
    health = api.request("GET", "/health").json()
    api.request("GET", "/v1/sessions")  # /health needs no token, so check the token too
    eprint(f"connected: {health.get('codex_version')}")
    return EXIT_OK


def cmd_health(args) -> int:
    h = make_api(args).request("GET", "/health").json()
    print(f"status:       {h.get('status')}")
    print(f"codex:        {h.get('codex_version')}")
    print(f"active runs:  {h.get('active_runs')} of {h.get('max_concurrent')}")
    print(f"full access:  {'allowed' if h.get('full_access_allowed') else 'disabled'}")
    print(f"upload limit: {h.get('max_upload_mb')} MB")
    return EXIT_OK


def cmd_sessions(args) -> int:
    rows = make_api(args).request("GET", "/v1/sessions").json()
    if not rows:
        eprint("no sessions yet")
        return EXIT_OK
    print(f"{'SESSION':36}  {'TURNS':>5}  {'STATUS':9}  {'LAST USED':20}  TITLE")
    for r in rows:
        title = (r.get("title") or "").replace("\r", " ").replace("\n", " ")[:50]
        print(f"{r.get('session_id', ''):36}  {r.get('turns', 0):>5}  "
              f"{r.get('last_status') or '-':9}  {(r.get('last_used') or '')[:19]:20}  {title}")
    return EXIT_OK


def cmd_diff(args) -> int:
    api = make_api(args)
    state = load_state()
    sid = args.session or state.get("last_session")
    if not sid:
        raise CliError("no session given and no previous session")
    rec = state["sessions"].get(sid, {})
    wid = rec.get("workspace_id")
    if not wid:
        server = {r["session_id"]: r for r in api.request("GET", "/v1/sessions").json()}
        wid = (server.get(sid.lower()) or {}).get("workspace_id")
    if not wid:
        raise CliError(f"session {sid} has no uploaded workspace")
    patch = api.request("GET", f"/v1/workspaces/{wid}/diff").content
    if args.output:
        Path(args.output).write_bytes(patch)
        eprint(f"saved {len(patch)} bytes to {args.output}")
    if args.apply:
        if not patch:
            eprint("no changes")
        elif not rec.get("folder"):
            raise CliError("no local folder is known for this session; use -o FILE and apply it by hand")
        else:
            return EXIT_OK if apply_patch(rec["folder"], patch, sid) else EXIT_FAILED
    elif not args.output:
        sys.stdout.buffer.write(patch)
        sys.stdout.flush()
    return EXIT_OK


def cmd_clean(args) -> int:
    make_api(args).request("DELETE", f"/v1/workspaces/{args.workspace}")
    eprint(f"deleted workspace {args.workspace}")
    return EXIT_OK


# --------------------------------------------------------------------------- argparse


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", help="server URL (default: config, then http://127.0.0.1:8765)")
    common.add_argument("--token", help="bearer token (default: CODEX_BRIDGE_TOKEN, then config)")

    run = argparse.ArgumentParser(add_help=False)
    run.add_argument("-s", "--sandbox", choices=["read-only", "workspace-write", "danger-full-access"])
    run.add_argument("-u", "--upload", metavar="DIR", help="upload DIR and run in it")
    run.add_argument("-C", "--cd", metavar="PATH", help="server-side folder")
    run.add_argument("-r", "--resume", nargs="?", const="", metavar="ID",
                     help="continue a session (default: the last one)")
    run.add_argument("-f", "--file", action="append", metavar="PATH", help="attach a text file")
    run.add_argument("-i", "--image", action="append", metavar="PATH", help="attach an image")
    run.add_argument("-m", "--model")
    run.add_argument("--schema", metavar="FILE", help="JSON Schema for structured output")
    run.add_argument("--timeout", type=int, metavar="SEC")
    group = run.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true", help="apply a returned patch")
    group.add_argument("--diff-only", action="store_true", help="show a returned patch, do not apply")
    group.add_argument("--no-apply", action="store_true", help="do not apply a returned patch")
    run.add_argument("--json", action="store_true", help="print raw NDJSON messages to stdout")
    run.add_argument("-q", "--quiet", action="store_true", help="print only the final message")
    run.add_argument("-v", "--verbose", action="store_true", help="show reasoning summaries")

    parser = argparse.ArgumentParser(prog="cbridge", description="Drive Codex on another machine.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("login", help="save the server URL and token")
    p.add_argument("--url", required=True)
    p.add_argument("--token", required=True)
    p.add_argument("--ca-cert", metavar="FILE", help="server certificate (cert.pem) for https://")
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("health", parents=[common], help="show server status")
    p.set_defaults(func=cmd_health)

    p = sub.add_parser("ask", parents=[common, run], help="run one prompt")
    p.add_argument("prompt", nargs="?", metavar="PROMPT", help="prompt text; - or omitted reads stdin")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("chat", parents=[common, run], help="interactive conversation")
    p.add_argument("prompt", nargs="?", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_chat)

    p = sub.add_parser("sessions", parents=[common], help="list sessions")
    p.set_defaults(func=cmd_sessions)

    p = sub.add_parser("diff", parents=[common], help="fetch a session's cumulative patch")
    p.add_argument("session", nargs="?", metavar="SESSION")
    p.add_argument("--apply", action="store_true", help="apply it to the session's local folder")
    p.add_argument("-o", "--output", metavar="FILE", help="write the patch to FILE")
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser("clean", parents=[common], help="delete a server workspace")
    p.add_argument("workspace", metavar="WORKSPACE")
    p.set_defaults(func=cmd_clean)
    return parser


def _ctrl_break(signum, frame):
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except AttributeError:
            pass
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _ctrl_break)
    args = build_parser().parse_args(argv)
    try:
        code = args.func(args)
    except CliError as e:
        eprint(f"cbridge: {e}")
        code = e.code
    except KeyboardInterrupt:
        eprint("cancelled")
        sys.stdout.flush()
        # Exit at once; closing the process closes the stream, and the server kills the run.
        os._exit(EXIT_CANCELLED)
    sys.exit(code)


if __name__ == "__main__":
    main()
