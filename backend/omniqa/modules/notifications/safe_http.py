"""POST to a customer-supplied URL without letting it reach our own network (SSRF)."""

import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

from ...core.errors import Invalid


class DeliveryBlocked(Exception):
    pass


def public_address(host: str, port: int) -> str:
    """Resolve once and return an address to connect to. Every resolved address must be public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise DeliveryBlocked("The host name could not be resolved.") from None
    addresses = [i[4][0] for i in infos]
    for a in addresses:
        ip = ipaddress.ip_address(a.split("%")[0])
        if isinstance(ip, ipaddress.IPv6Address):
            embedded = ip.ipv4_mapped or ip.sixtofour
            if not embedded and ip in ipaddress.ip_network("64:ff9b::/96"):
                embedded = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
            ip = embedded or ip
        if not ip.is_global or ip.is_multicast:
            raise DeliveryBlocked("The host does not have a public address.")
    if not addresses:
        raise DeliveryBlocked("The host name could not be resolved.")
    return addresses[0]


def check_target(url: str) -> str:
    """For when a customer saves the URL. DNS is checked again, for real, at every delivery."""
    try:
        u = urlsplit(url)
        ok = u.scheme == "https" and u.hostname and not u.username and not u.password and u.port in (None, 443, 8443)
    except ValueError:
        ok = False
    if not ok:
        raise Invalid("Use a full https:// URL without a username or password, on port 443 or 8443.")
    return url


def post(url: str, body: bytes, headers: dict[str, str]) -> int:
    """Connects to the address that was checked, so a second DNS answer cannot redirect us. No redirects."""
    u = urlsplit(url)
    port = u.port or 443
    ip = public_address(u.hostname, port)
    host = u.hostname if port == 443 else f"{u.hostname}:{port}"
    pinned = httpx.URL(url).copy_with(host=ip, port=port)
    with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
        request = client.build_request("POST", pinned, content=body, headers=headers | {"Host": host},
                                       extensions={"sni_hostname": u.hostname})
        response = client.send(request, stream=True)  # the body is never read
        response.close()
        return response.status_code
