"""POST to a customer-supplied URL without letting it reach our own network (SSRF)."""

import ipaddress
import socket
from urllib.parse import urlsplit

import httpx
from omniqa_contracts import tracing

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


def _pinned(client: httpx.Client, method: str, url: str, headers: dict[str, str], **kw) -> httpx.Request:
    """Connects to the address that was checked, so a second DNS answer cannot redirect us."""
    u = urlsplit(url)
    port = u.port or 443
    ip = public_address(u.hostname, port)
    host = u.hostname if port == 443 else f"{u.hostname}:{port}"
    return client.build_request(method, httpx.URL(url).copy_with(host=ip, port=port), headers=headers | {"Host": host},
                                extensions={"sni_hostname": u.hostname}, **kw)


def post(url: str, body: bytes, headers: dict[str, str]) -> int:
    """For notifications. No redirects."""
    with (httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client,
          tracing.outgoing("POST", urlsplit(url).hostname or "") as span):
        response = client.send(_pinned(client, "POST", url, headers, content=body), stream=True)  # the body is never read
        response.close()
        tracing.finished(span, response.status_code)
        return response.status_code


def request(method: str, url: str, *, headers: dict[str, str] | None = None, timeout: float = 20,
            max_bytes: int = 20 * 1024 * 1024, **kw) -> httpx.Response:
    """For APIs at an address that a customer gave us, such as their own GitLab. No redirects."""
    check_target(url)
    with (httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client,
          tracing.outgoing(method, urlsplit(url).hostname or "") as span):
        r = client.send(_pinned(client, method, url, headers or {}, **kw), stream=True)
        tracing.finished(span, r.status_code)
        try:
            body = bytearray()
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) > max_bytes:
                    raise DeliveryBlocked("The answer is too large.")
        finally:
            r.close()
    # The body is already decoded and complete.
    kept = [(k, v) for k, v in r.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
    return httpx.Response(r.status_code, headers=kept, content=bytes(body), request=r.request)
