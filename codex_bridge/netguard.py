"""IP allowlist middleware: decides who may connect, before routing and auth.

The source address is the TCP peer (`scope["client"]`). Proxy headers such as
X-Forwarded-For are never read. Loopback is always allowed.
"""

from __future__ import annotations

import ipaddress
import logging

log = logging.getLogger("codex_bridge.netguard")

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
FORBIDDEN = b'{"detail":"forbidden"}'


def parse_allowlist(entries: list[str]) -> list[Network]:
    networks = []
    for entry in entries:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            raise ValueError(f"BRIDGE_ALLOWED_IPS entry {entry!r} is not an IP address or CIDR range") from None
    return networks


def client_allowed(host: str | None, networks: list[Network]) -> bool:
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    return any(ip in net for net in networks if net.version == ip.version)


class IPAllowlist:
    """Plain ASGI middleware that answers 403 to any peer not on the allowlist."""

    def __init__(self, app, networks: list[Network]):
        self.app = app
        self.networks = networks

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        client = scope.get("client")
        host = client[0] if client else None
        if client_allowed(host, self.networks):
            return await self.app(scope, receive, send)
        log.warning("refused request from %s", host or "unknown address")
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(FORBIDDEN)).encode())]})
        await send({"type": "http.response.body", "body": FORBIDDEN})
