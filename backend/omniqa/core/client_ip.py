"""The client's address, for IP rules, rate limits and the audit log."""

import ipaddress
from functools import lru_cache

from starlette.requests import HTTPConnection

from .config import get_settings

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse(value: str) -> Address | None:
    try:
        ip = ipaddress.ip_address(value.strip().strip("[]").split("%")[0])
    except ValueError:
        return None
    return ip.ipv4_mapped or ip if isinstance(ip, ipaddress.IPv6Address) else ip


@lru_cache
def _networks(csv: str) -> tuple[Network, ...]:
    return tuple(ipaddress.ip_network(x.strip()) for x in csv.split(",") if x.strip())


def inside(ip: Address | None, networks) -> bool:
    return ip is not None and any(ip.version == n.version and ip in n for n in networks)


def resolve(peer: str, forwarded_for: str, trusted: tuple[Network, ...]) -> str:
    """Walk X-Forwarded-For from the right, which is the end our own proxies write, and stop at the first address that
    is not one of them. Whatever a client put further left is ignored."""
    ip = parse(peer)
    for hop in reversed(forwarded_for.split(",") if forwarded_for else []):
        if not inside(ip, trusted):
            break
        parsed = parse(hop)
        if parsed is None:  # unreadable: stay with the proxy's address rather than guess
            break
        ip = parsed
    return str(ip) if ip else peer


def client_ip(request: HTTPConnection) -> str:
    peer = request.client.host if request.client else ""
    # Several headers with this name are one list, in order.
    return resolve(peer, ",".join(request.headers.getlist("x-forwarded-for")), _networks(get_settings().trusted_proxies))
