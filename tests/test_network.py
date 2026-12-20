import logging
import ssl
import subprocess
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from codex_bridge import tls
from codex_bridge.netguard import client_allowed, parse_allowlist
from codex_bridge.server import ConfigError, Settings, check_settings, create_app
from conftest import AUTH, FAKE_CODEX, TOKEN, LiveServer

ROUTES = [("GET", "/health"), ("GET", "/v1/sessions"), ("POST", "/v1/runs"),
          ("POST", "/v1/runs/stream")]


@pytest.fixture
def guarded_app(make_settings):
    return create_app(make_settings(allowed_ips=["10.0.5.21", "10.0.5.32/30", "fd00::/64"]))


def client_from(app, host):
    return TestClient(app, client=(host, 50123), headers=AUTH)


# ---- allowlist middleware


def test_unlisted_address_refused_everywhere(guarded_app, caplog):
    with caplog.at_level(logging.WARNING, logger="codex_bridge.netguard"):
        with client_from(guarded_app, "10.9.9.9") as c:
            for method, path in ROUTES:
                r = c.request(method, path, json={"prompt": "x"})
                assert r.status_code == 403, path
                assert r.json() == {"detail": "forbidden"}
    assert "10.9.9.9" in caplog.text


def test_forwarded_headers_ignored(guarded_app):
    spoof = {"X-Forwarded-For": "10.0.5.21", "X-Real-IP": "10.0.5.21",
             "Forwarded": "for=10.0.5.21"}
    with client_from(guarded_app, "10.9.9.9") as c:
        assert c.get("/health", headers=spoof).status_code == 403


@pytest.mark.parametrize("host", ["10.0.5.21", "::ffff:10.0.5.21", "10.0.5.33", "127.0.0.1",
                                  "::1", "fd00::5"])
def test_allowed_addresses(guarded_app, host):
    with client_from(guarded_app, host) as c:
        assert c.get("/health").status_code == 200


@pytest.mark.parametrize("host", ["10.0.5.22", "10.0.5.36", "testclient", "", "fd01::1",
                                  "::ffff:10.9.9.9"])
def test_refused_addresses(host):
    nets = parse_allowlist(["10.0.5.21", "10.0.5.32/30", "fd00::/64"])
    assert not client_allowed(host, nets)


def test_allowed_address_still_needs_token(guarded_app):
    with TestClient(guarded_app, client=("10.0.5.21", 1)) as c:
        assert c.get("/v1/sessions").status_code == 401


# ---- startup checks


def settings(**kw):
    base = dict(token=TOKEN, codex_bin=str(FAKE_CODEX), workspace_root="unused")
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def certs(tmp_path):
    cert, key, fp = tls.init_tls("127.0.0.1", tmp_path / "tls")
    return cert, key, fp


@pytest.mark.parametrize("kw, msg", [
    (dict(host="10.0.5.10"), "BRIDGE_ALLOWED_IPS"),
    (dict(host="10.0.5.10", allowed_ips=["10.0.5.21"]), "BRIDGE_TLS_CERT"),
    (dict(host="10.0.5.10", allowed_ips=["0.0.0.0/0"]), "every address"),
    (dict(host="127.0.0.1", allowed_ips=["::/0"]), "every address"),
    (dict(host="10.0.5.10", allowed_ips=["10.0.5.x"]), "not an IP"),
    (dict(host="0.0.0.0"), "every network"),
    (dict(host="::"), "every network"),
    (dict(host="myserver"), "BRIDGE_HOST"),
])
def test_unsafe_network_settings_refused(kw, msg):
    with pytest.raises(ConfigError, match=msg):
        check_settings(settings(**kw))


def test_non_loopback_with_allowlist_and_tls_ok(certs):
    cert, key, _ = certs
    check_settings(settings(host="10.0.5.10", allowed_ips=["10.0.5.21"],
                            tls_cert=str(cert), tls_key=str(key)))


def test_missing_tls_file_refused(certs, tmp_path):
    cert, _, _ = certs
    with pytest.raises(ConfigError, match="BRIDGE_TLS_KEY cannot be read"):
        check_settings(settings(tls_cert=str(cert), tls_key=str(tmp_path / "nope.pem")))


def test_key_readable_by_everyone_refused(certs):
    cert, key, _ = certs
    assert tls.key_acl_problems(key) == []
    subprocess.run(["icacls", str(key), "/grant", "*S-1-1-0:R"], check=True, capture_output=True)
    assert "Everyone" in tls.key_acl_problems(key)
    with pytest.raises(ConfigError, match="Everyone"):
        check_settings(settings(host="10.0.5.10", allowed_ips=["10.0.5.21"],
                                tls_cert=str(cert), tls_key=str(key)))


def test_owner_rights_entry_accepted_when_owner_is_allowed(certs):
    # GitHub's Windows runners leave an OWNER RIGHTS (S-1-3-4) entry on new files. It
    # grants access to the file's owner, which here is the current user.
    _, key, _ = certs
    subprocess.run(["icacls", str(key), "/grant", "*S-1-3-4:R"], check=True, capture_output=True)
    assert tls.key_acl_problems(key) == []


def test_server_process_refuses_short_token(tmp_path):
    env = {"SYSTEMROOT": "C:\\Windows", "BRIDGE_TOKEN": "short", "CODEX_BIN": str(FAKE_CODEX),
           "BRIDGE_WORKSPACE_ROOT": str(tmp_path)}
    p = subprocess.run([sys.executable, "-c", "from codex_bridge.server import main; main()"],
                       env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 2
    assert "at least 24 characters" in p.stderr
    assert "secrets.token_urlsafe" in p.stderr


def test_server_process_refuses_open_host(tmp_path):
    env = {"SYSTEMROOT": "C:\\Windows", "BRIDGE_TOKEN": TOKEN, "BRIDGE_HOST": "10.0.5.10",
           "CODEX_BIN": str(FAKE_CODEX), "BRIDGE_WORKSPACE_ROOT": str(tmp_path)}
    p = subprocess.run([sys.executable, "-c", "from codex_bridge.server import main; main()"],
                       env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 2
    assert "BRIDGE_ALLOWED_IPS" in p.stderr


# ---- TLS


def test_init_tls_certificate(certs):
    from cryptography import x509

    cert, key, fp = certs
    c = x509.load_pem_x509_certificate(cert.read_bytes())
    san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert [str(ip) for ip in san.get_values_for_type(x509.IPAddress)] == ["127.0.0.1"]
    assert (c.not_valid_after_utc - c.not_valid_before_utc).days in (825, 824)
    assert tls.cert_fingerprint(cert) == fp
    assert len(fp.split(":")) == 32


def _ctx(cafile, strict=False):
    ctx = ssl.create_default_context(cafile=str(cafile))
    if strict:  # Python 3.13+ default; make sure the certificate passes it
        ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    return ctx


@pytest.mark.parametrize("strict", [False, True])
def test_end_to_end_over_tls(make_settings, certs, strict):
    cert, key, _ = certs
    with LiveServer(make_settings(tls_cert=str(cert), tls_key=str(key)),
                    ssl_certfile=str(cert), ssl_keyfile=str(key)) as srv:
        assert srv.url.startswith("https://")
        with srv.client(verify=_ctx(cert, strict)) as c:
            res = c.post("/v1/runs", json={"prompt": "over tls"}).json()
    assert res["status"] == "completed"
    assert res["message"] == "echo: over tls"


def test_wrong_certificate_rejected(make_settings, certs, tmp_path):
    cert, key, _ = certs
    other, _, _ = tls.init_tls("127.0.0.1", tmp_path / "other")
    with LiveServer(make_settings(tls_cert=str(cert), tls_key=str(key)),
                    ssl_certfile=str(cert), ssl_keyfile=str(key)) as srv:
        with srv.client(verify=_ctx(other)) as c:
            with pytest.raises(httpx.ConnectError):
                c.get("/health")
