<!-- codedocs:generated -->
# Network access and TLS

The bridge runs commands as its owner, so it is reachable only from the owner's machines:
either through an SSH tunnel to `127.0.0.1`, or by direct IP over TLS from an allowlist of
addresses. Three layers decide who gets in: the IP allowlist, the bearer token, and TLS.
The server refuses to start if a network listener would lack any of them.

## How it works

```mermaid
flowchart LR
  req["request"] --> ip{"peer IP on allowlist or loopback?"}
  ip -->|"no"| f403["403 forbidden"]
  ip -->|"yes"| v1{"/v1 route?"}
  v1 -->|"no, /health"| ok["handler"]
  v1 -->|"yes"| tok{"Bearer token matches?"}
  tok -->|"no"| f401["401"]
  tok -->|"yes"| ok
```

**At startup** — [`serve`](../../codex_bridge/server.py#L906) calls
[`check_settings`](../../codex_bridge/server.py#L124), which exits with code 2 and a clear
message when:

1. `BRIDGE_TOKEN` is shorter than 24 characters (it prints the command to generate one);
2. `BRIDGE_HOST` is `0.0.0.0`/`::`, or not an IP address or `localhost`;
3. an allowlist entry does not parse, or is a catch-all (`/0`);
4. the host is not loopback and the allowlist is empty, or TLS files are not set;
5. a TLS file cannot be read, or the key's access list grants anyone other than the
   current user, SYSTEM and Administrators
   ([`key_acl_problems`](../../codex_bridge/tls.py#L120)).

It then prints the URL, the allowlist and the certificate's SHA-256 fingerprint, and runs
uvicorn with `proxy_headers=False`.

**On every request** — [`IPAllowlist`](../../codex_bridge/netguard.py#L42), the outermost
middleware, takes the TCP peer from `scope["client"]`, converts IPv4-mapped IPv6 to IPv4,
always allows loopback, and otherwise answers `403 {"detail":"forbidden"}` and logs the
address. Proxy headers are never read. Behind it,
[`create_app`](../../codex_bridge/server.py#L815)'s `require_token` dependency guards every
`/v1` route with `secrets.compare_digest`.

**Certificates** — `cbridge-server init-tls --ip <addr>`
([`init_tls`](../../codex_bridge/tls.py#L172)) writes a self-signed EC P-256 certificate
with the IP as subjectAltName, valid 825 days, to `%APPDATA%\codex-bridge\tls`, and locks
the key with `icacls /inheritance:r /grant:r *<your SID>:F`
([`lock_to_current_user`](../../codex_bridge/tls.py#L160)).

**Client side** — `cbridge login --ca-cert cert.pem`
([`cmd_login`](../../codex_bridge/cli.py#L557)) copies the certificate to
`%APPDATA%\codex-bridge\server-cert.pem` and prints its fingerprint to compare with the
server's. From then on [`Api`](../../codex_bridge/cli.py#L130) trusts only that file.

## Files involved

| File | Role in this feature |
|---|---|
| [`server.py`](../../codex_bridge/server.py) | Startup checks, token dependency, uvicorn TLS options, `init-tls` command |
| [`netguard.py`](../../codex_bridge/netguard.py) | Allowlist parsing and the 403 middleware |
| [`tls.py`](../../codex_bridge/tls.py) | Certificate generation, fingerprints, key ACL check via the Windows security API |
| [`cli.py`](../../codex_bridge/cli.py) | `login`, certificate pinning, URL checks, error-to-exit-code mapping |

## Key logic and rules

- **The ACL check reads the real DACL**, not `icacls` output (which is localized):
  [`key_acl_problems`](../../codex_bridge/tls.py#L120) walks the access-allowed entries
  with `GetNamedSecurityInfoW`/`GetAce`, skips inherit-only entries, and reports every SID
  besides yours, `S-1-5-18` and `S-1-5-32-544`. An OWNER RIGHTS entry (`S-1-3-4`, which
  some machines, such as GitHub's Windows runners, add to new files) is judged by the
  file's owner: accepted when the owner is one of those three. A missing DACL counts as
  Everyone.
- **The certificate passes strict X.509 checking** (Python 3.13's default): it carries
  `BasicConstraints(ca=False)`, key usage, `serverAuth`, and subject/authority key ids.
- **The client never trusts the Windows certificate store** and has no option to skip
  verification; it also ignores proxy environment variables (`trust_env=False`).
- **Plain `http://` to a non-loopback host is refused** (exit 2), because the token would
  travel unencrypted ([`check_url`](../../codex_bridge/cli.py#L97)).
- **Exit 3 explains itself.** [`Api.connect_error`](../../codex_bridge/cli.py#L145) prints
  the expected fingerprint on a TLS failure and an SSH-tunnel hint when the server is
  unreachable; [`Api.check`](../../codex_bridge/cli.py#L160) tells a refused IP (403
  `forbidden`) apart from a refused token (401).
- **The firewall is not checked.** The one-time `New-NetFirewallRule` in the
  [README](../../README.md) is setup, not something the server verifies.

> 📝 **Needs input:** Why certificates are valid for exactly 825 days; the code takes the number from the spec, which gives no reason.

## Data

`config.json` and `server-cert.pem` on the client, `cert.pem`/`key.pem` on the server —
see [Data model](../data-model.md#client-files).

## Configuration

| Setting | Effect here |
|---|---|
| [`BRIDGE_TOKEN`](../configuration.md#server-settings) | The shared secret; 24+ characters |
| [`BRIDGE_HOST`](../configuration.md#server-settings) | Loopback for SSH tunnels, a LAN address for direct IP |
| [`BRIDGE_ALLOWED_IPS`](../configuration.md#server-settings) | Client IPs or CIDR ranges |
| [`BRIDGE_TLS_CERT`, `BRIDGE_TLS_KEY`](../configuration.md#server-settings) | PEM files from `init-tls` |
| [`CODEX_BRIDGE_URL`, `CODEX_BRIDGE_TOKEN`](../configuration.md#client-settings) | Client connection settings |

## Where to change things

- **Add a startup refusal** → `check_settings` (and a case in
  [`test_unsafe_network_settings_refused`](../../tests/test_network.py#L92)).
- **Change who is let in** → `client_allowed` in
  [`netguard.py`](../../codex_bridge/netguard.py).
- **Change the certificate** → `init_tls`; keep it passing the strict-mode TLS test.

## Tests

[`test_network.py`](../../tests/test_network.py) covers refusals on every route including
`/health`, forged `X-Forwarded-For`, mapped IPv6, every startup refusal, a key made
readable by Everyone ([`test_key_readable_by_everyone_refused`](../../tests/test_network.py#L109)),
an OWNER RIGHTS entry accepted when you own the key
([`test_owner_rights_entry_accepted_when_owner_is_allowed`](../../tests/test_network.py#L119)),
and TLS end to end in normal and strict mode.
[`test_e2e.py`](../../tests/test_e2e.py) logs in over TLS and checks exit 3 with the
fingerprint for a wrong certificate.

## Related

- [Configuration](../configuration.md)
- [Getting started](../getting-started.md)
- [Architecture: cross-cutting concerns](../architecture.md#cross-cutting-concerns)

<!-- codedocs:footer:start -->

---
<sub>Generated by code-to-docs from `d3e2293` on 2026-12-20. Remove the <code>codedocs:generated</code> marker at the top to stop regeneration of this page.</sub>
<!-- codedocs:footer:end -->
