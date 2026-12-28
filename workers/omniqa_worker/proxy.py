"""Filtering forward proxy. All browser and HTTP test traffic of a job goes through one instance.

It is the enforcement point against SSRF: every connection, including each redirect hop and WebSocket, is checked
against the job's NetworkPolicy, the name is resolved once per job, and the socket is opened to the checked address.
"""

import asyncio
import ipaddress
import socket
import threading
import time
from urllib.parse import urlsplit

import structlog
from omniqa_contracts import tracing
from omniqa_contracts.protocol import NetworkPolicy
from opentelemetry.trace import NoOpTracer, SpanKind

log = structlog.get_logger()
HEADER = "x-omniqa-proxy"
_MAX_HEAD = 256 * 1024
_MAX_SPANS = 300  # per job; a load test sends far more


class Blocked(Exception):
    pass


def split_host(entry: str) -> tuple[str, int | None]:
    p = urlsplit("//" + entry.strip().lower())
    return (p.hostname or "").rstrip("."), p.port


def address_allowed(address: str, allow_private: bool) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is None and ip in ipaddress.ip_network("64:ff9b::/96"):
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return address_allowed(str(embedded), allow_private)
    # Link-local holds the cloud metadata services: never, not even for a local agent.
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified or (ip.is_reserved and not ip.is_loopback) or str(ip) == "fd00:ec2::254":
        return False
    return allow_private or ip.is_global


class FilteringProxy:
    def __init__(self, policy: NetworkPolicy, resolver=None):
        self.policy = policy
        self.rules = [split_host(h) for h in policy.allowed_hosts]
        self.blocked: dict[str, str] = {}  # "host:port" -> reason
        self.unreachable: dict[str, str] = {}
        self.count = 0
        self.url = ""
        self._resolver = resolver or self._system_resolver
        self._pins: dict[tuple[str, int], list[str]] = {}
        self._tokens = float(max(policy.requests_per_second, 1))
        self._refilled = time.monotonic()
        self._transfers: set[asyncio.Task] = set()
        self.trace_parent = None  # context of the job's span
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="proxy", daemon=True)

    # ---- lifecycle
    def __enter__(self) -> "FilteringProxy":
        self._thread.start()
        if not self._ready.wait(10):
            raise RuntimeError("proxy did not start")
        return self

    def __exit__(self, *_exc) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        server = self._loop.run_until_complete(
            asyncio.start_server(self._client, "127.0.0.1", 0, limit=_MAX_HEAD))
        self.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            server.close()
            tasks = asyncio.all_tasks(self._loop)
            for t in tasks:
                t.cancel()
            self._loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            self._loop.close()

    def cut_connections(self) -> None:
        """Ends every open transfer, for example a download above its limit. New requests still work."""
        def cut() -> None:
            for t in list(self._transfers):
                t.cancel()

        self._loop.call_soon_threadsafe(cut)

    # ---- policy
    def host_allowed(self, host: str, port: int) -> bool:
        """A rule without a port means the standard web ports."""
        host = host.lower().rstrip(".")
        for rule, rule_port in self.rules:
            named = host == rule or (rule.startswith("*.") and host.endswith(rule[1:]))
            if named and (port == rule_port if rule_port else port in (80, 443)):
                return True
        return False

    def url_allowed(self, url: str) -> bool:
        try:
            p = urlsplit(url)
            port = p.port or (443 if p.scheme in ("https", "wss") else 80)
        except ValueError:
            return False
        return p.scheme in ("http", "https", "ws", "wss") and bool(p.hostname) and self.host_allowed(p.hostname, port)

    async def _system_resolver(self, host: str, port: int) -> list[str]:
        infos = await self._loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return list(dict.fromkeys(i[4][0] for i in infos))

    async def _pin(self, host: str, port: int) -> list[str]:
        if not self.host_allowed(host, port):
            raise Blocked("host is not in the environment's allowed hosts")
        key = (host.lower().rstrip("."), port)
        if key not in self._pins:
            found = await self._resolver(host, port)
            # One bad address rejects the name: a mixed answer is how DNS rebinding looks.
            if not found or not all(address_allowed(a, self.policy.allow_private) for a in found):
                raise Blocked("host resolves to a private or reserved address")
            self._pins.setdefault(key, found)
        return self._pins[key]

    async def _throttle(self) -> None:
        self.count += 1
        if self.count > self.policy.max_requests:
            raise Blocked("request budget of this job is used up")
        rate = max(self.policy.requests_per_second, 0.1)
        while True:
            now = time.monotonic()
            self._tokens = min(max(rate, 1), self._tokens + (now - self._refilled) * rate)
            self._refilled = now
            if self._tokens >= 1:
                self._tokens -= 1
                return
            await asyncio.sleep((1 - self._tokens) / rate)

    def seconds_until(self, count: int) -> float | None:
        """How long until `count` requests pass without a pause between them. None = never at this rate."""
        rate = max(self.policy.requests_per_second, 0.1)
        if count > max(rate, 1):
            return None
        ready = min(max(rate, 1), self._tokens + (time.monotonic() - self._refilled) * rate)
        return max(count - ready, 0) / rate if count - ready > 1e-6 else 0

    async def _open(self, host: str, port: int):
        error: Exception | None = None
        for address in await self._pin(host, port):
            try:
                return await asyncio.wait_for(asyncio.open_connection(address, port, limit=_MAX_HEAD), 10)
            except (OSError, TimeoutError) as e:
                error = e
        raise error or OSError("no address")

    # ---- traffic
    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream = span = None
        self._transfers.add(task := asyncio.current_task())
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 60)
            request, *lines = head[:-4].split(b"\r\n")
            method, target, _version = request.decode("latin-1").split(" ", 2)
            tunnel = method.upper() == "CONNECT"
            parts = urlsplit("//" + target if tunnel else target)
            host, port = parts.hostname or "", parts.port or (443 if tunnel else 80)
            if not host or (not tunnel and parts.scheme != "http"):
                return await self._refuse(writer, 400, "bad-request", "Unsupported proxy request")
            label = f"{host}:{port}"
            span = self._span(method.upper(), host, port)
            try:
                await self._throttle()
                up_reader, upstream = await self._open(host, port)
            except Blocked as e:
                self.blocked[label] = str(e)
                tracing.annotate(span, omniqa_outcome="blocked")
                return await self._refuse(writer, 403, "blocked", f"{label}: {e}")
            except (OSError, TimeoutError) as e:
                self.unreachable[label] = type(e).__name__
                tracing.annotate(span, omniqa_outcome="unreachable")
                return await self._refuse(writer, 502, "unreachable", f"{label} is not reachable")
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await self._relay(reader, upstream, up_reader, writer)
                return
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            keep = [x for x in lines if x.split(b":", 1)[0].strip().lower()
                    not in (b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive", b"host")]
            netloc = parts.netloc.rsplit("@", 1)[-1]
            out = [f"{method} {path} HTTP/1.1".encode("latin-1"), f"Host: {netloc}".encode("latin-1"), *keep,
                   b"Connection: close"]
            upstream.write(b"\r\n".join(out) + b"\r\n\r\n")
            await upstream.drain()
            await self._relay(reader, upstream, up_reader, writer, rewrite=True)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, TimeoutError, ValueError):
            pass
        finally:
            self._transfers.discard(task)
            if span is not None:
                span.end()
            for w in (writer, upstream):
                if w is not None:
                    w.close()

    def _span(self, method: str, host: str, port: int):
        """Method and host only: a path or a query can hold personal data or a token."""
        method = method if method.isalpha() and len(method) <= 10 else "OTHER"
        tracer = tracing.tracer() if self.trace_parent is not None and self.count < _MAX_SPANS else NoOpTracer()
        span = tracer.start_span(f"{method} {host}", context=self.trace_parent, kind=SpanKind.CLIENT)
        tracing.annotate(span, http_request_method=method, server_address=host, server_port=port)
        return span

    async def _relay(self, reader, upstream, up_reader, writer, rewrite: bool = False) -> None:
        async def pump(src, dst):
            try:
                while data := await src.read(65536):
                    dst.write(data)
                    await dst.drain()
                if dst.can_write_eof():
                    dst.write_eof()
            except (ConnectionError, OSError):
                pass

        async def respond():
            if rewrite:
                await self._response_head(up_reader, writer)
            await pump(up_reader, writer)

        sending = asyncio.create_task(pump(reader, upstream))
        try:
            await respond()
        finally:
            sending.cancel()

    async def _response_head(self, src, dst) -> None:
        """One connection carries one request, so the client must not reuse it for another host. Our own marker
        header is removed so that a site cannot imitate a proxy error."""
        while True:
            head = await src.readuntil(b"\r\n\r\n")
            status, *lines = head[:-4].split(b"\r\n")
            code = status.split(b" ", 2)[1]
            if code == b"101" or not code.startswith(b"1"):
                break
            dst.write(head)
        drop = (HEADER.encode(),) if code == b"101" else (HEADER.encode(), b"connection", b"keep-alive")
        keep = [x for x in lines if x.split(b":", 1)[0].strip().lower() not in drop]
        if code != b"101":
            keep.append(b"Connection: close")
        dst.write(b"\r\n".join([status, *keep]) + b"\r\n\r\n")
        await dst.drain()

    async def _refuse(self, writer, status: int, kind: str, message: str) -> None:
        body = message.encode()
        writer.write(f"HTTP/1.1 {status} OmniQA\r\n{HEADER}: {kind}\r\nContent-Type: text/plain\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()
