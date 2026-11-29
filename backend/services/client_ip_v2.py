"""Which address a request really came from, for throttles and rate limits.

Behind a reverse proxy (Railway's edge, a load balancer) the socket peer is the proxy, so every user would
share one throttle bucket. X-Forwarded-For is trusted only when the peer is in TRUSTED_PROXY_IPS. Walking it
from the right, the first hop that is not a trusted proxy is the client; hops further left are whatever the
client sent and are ignored.
"""

import ipaddress
import time
from collections.abc import Iterable, Sequence

from starlette.requests import Request

Network = ipaddress.IPv4Network | ipaddress.IPv6Network

# Seconds for which a forwarded request from an untrusted peer keeps strict readiness failing.
UNTRUSTED_FORWARD_WINDOW_SECONDS = 15 * 60
_last_untrusted_forward: float | None = None


def parse_trusted_proxies(values: Iterable[str]) -> tuple[Network, ...]:
    """Parse IPs or CIDR ranges. Raises ValueError naming the bad entry."""
    networks = []
    for value in values:
        try:
            networks.append(ipaddress.ip_network(value.strip(), strict=False))
        except ValueError:
            raise ValueError(f"TRUSTED_PROXY_IPS entry {value!r} is not an IP address or CIDR range") from None
    return tuple(networks)


def _is_trusted(address: str, trusted: Sequence[Network]) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in network for network in trusted)


def resolve_client_ip(peer: str | None, forwarded_for: str | None, trusted: Sequence[Network]) -> str:
    global _last_untrusted_forward
    if not peer:
        return "unknown"
    if not _is_trusted(peer, trusted):
        if forwarded_for:
            _last_untrusted_forward = time.monotonic()
        return peer
    hops = [hop.strip() for hop in (forwarded_for or "").split(",") if hop.strip()]
    for hop in reversed(hops):
        if not _is_trusted(hop, trusted):
            return hop[:64]
    # Every hop is a trusted proxy (or there is no header): the leftmost is the best we know.
    return hops[0][:64] if hops else peer


def client_ip(request: Request) -> str:
    from services.settings_v2 import SETTINGS

    peer = request.client.host if request.client else None
    return resolve_client_ip(peer, request.headers.get("x-forwarded-for"), SETTINGS.trusted_proxy_networks)


def proxy_resolution_ok(now: float | None = None) -> bool:
    """False while a forwarded request from an untrusted peer was seen recently.

    That is the signature of a proxy that is not in TRUSTED_PROXY_IPS: every user then shares the proxy's
    address, and one attacker's failed logins lock everyone out.
    """
    if _last_untrusted_forward is None:
        return True
    current = time.monotonic() if now is None else now
    return current - _last_untrusted_forward > UNTRUSTED_FORWARD_WINDOW_SECONDS


def reset_observations() -> None:
    global _last_untrusted_forward
    _last_untrusted_forward = None
