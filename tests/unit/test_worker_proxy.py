import http.server
import socket
import threading

import httpx
import pytest
from omniqa_contracts.protocol import NetworkPolicy
from omniqa_worker.proxy import HEADER, FilteringProxy, address_allowed


@pytest.fixture
def site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/away":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            else:
                self.send_response(200)
                self.send_header(HEADER, "blocked")  # a site that imitates the proxy
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body[::-1])

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


def policy(*hosts, **kw):
    return NetworkPolicy(allowed_hosts=list(hosts), requests_per_second=1000, **kw)


@pytest.mark.parametrize(("address", "public", "local_agent"), [
    ("93.184.216.34", True, True), ("127.0.0.1", False, True), ("10.0.0.5", False, True), ("::1", False, True),
    ("169.254.169.254", False, False), ("fe80::1", False, False), ("::ffff:169.254.169.254", False, False),
    ("::ffff:10.0.0.1", False, True), ("64:ff9b::a9fe:a9fe", False, False), ("0.0.0.0", False, False),
    ("100.64.0.1", False, True), ("fd00:ec2::254", False, False), ("2002:7f00:1::", False, True),
])
def test_address_rules(address, public, local_agent):
    assert address_allowed(address, False) is public
    assert address_allowed(address, True) is local_agent


def test_requests_pass_and_a_site_cannot_imitate_the_proxy(site):
    with FilteringProxy(policy(f"127.0.0.1:{site}", allow_private=True)) as p, httpx.Client(proxy=p.url) as c:
        r = c.get(f"http://127.0.0.1:{site}/x")
        assert (r.status_code, r.text) == (200, "ok") and HEADER not in r.headers
        assert c.post(f"http://127.0.0.1:{site}/x", content=b"a" * 200_000 + b"b").text.startswith("ba")


def test_private_address_is_refused_even_when_the_name_is_allowed(site):
    with FilteringProxy(policy(f"127.0.0.1:{site}")) as p, httpx.Client(proxy=p.url) as c:
        r = c.get(f"http://127.0.0.1:{site}/")
        assert r.status_code == 403 and r.headers[HEADER] == "blocked"
        assert "private" in p.blocked[f"127.0.0.1:{site}"]


def test_a_redirect_is_checked_again(site):
    with FilteringProxy(policy(f"127.0.0.1:{site}", allow_private=True)) as p:
        with httpx.Client(proxy=p.url, follow_redirects=True) as c:
            assert c.get(f"http://127.0.0.1:{site}/away").status_code == 403
        assert "169.254.169.254:80" in p.blocked


def test_connect_is_filtered(site):
    with FilteringProxy(policy("example.com")) as p, httpx.Client(proxy=p.url) as c:
        with pytest.raises(httpx.ProxyError):
            c.get("https://internal.example.net/")
        assert "internal.example.net:443" in p.blocked


def test_connect_tunnels_both_ways(site):
    with FilteringProxy(policy(f"127.0.0.1:{site}", allow_private=True)) as p:
        host, port = p.url.removeprefix("http://").split(":")
        with socket.create_connection((host, int(port)), 5) as s:
            s.sendall(f"CONNECT 127.0.0.1:{site} HTTP/1.1\r\n\r\n".encode())
            assert b"200" in s.recv(100)
            s.sendall(b"GET / HTTP/1.0\r\n\r\n")
            data = b""
            while chunk := s.recv(1000):
                data += chunk
        assert data.endswith(b"ok")


def test_the_name_is_resolved_once_and_mixed_answers_are_refused(site):
    answers = [["127.0.0.1"], ["10.0.0.1"]]
    calls = []

    async def resolver(host, port):
        calls.append(host)
        return answers[len(calls) - 1]

    with FilteringProxy(policy(f"app.test:{site}", allow_private=True), resolver) as p, httpx.Client(proxy=p.url) as c:
        for _ in range(3):
            assert c.get(f"http://app.test:{site}/").status_code == 200
    assert calls == ["app.test"]

    async def mixed(host, port):
        return ["93.184.216.34", "127.0.0.1"]

    with FilteringProxy(policy("app.test"), mixed) as p, httpx.Client(proxy=p.url) as c:
        assert c.get("http://app.test/").status_code == 403


def test_host_rules_and_request_budget(site):
    p = FilteringProxy(policy("a.test", "b.test:8080", "*.c.test"))
    assert p.host_allowed("A.test", 443) and not p.host_allowed("a.test", 22)
    assert p.host_allowed("b.test", 8080) and not p.host_allowed("b.test", 80)
    assert p.host_allowed("x.c.test", 443) and not p.host_allowed("evilc.test", 443)
    assert not p.url_allowed("file:///etc/passwd") and not p.url_allowed("http://a.test@evil.test/")
    with FilteringProxy(policy(f"127.0.0.1:{site}", allow_private=True, max_requests=2)) as q, httpx.Client(proxy=q.url) as c:
        assert [c.get(f"http://127.0.0.1:{site}/").status_code for _ in range(3)] == [200, 200, 403]
