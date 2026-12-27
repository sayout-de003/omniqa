import io
from datetime import UTC, datetime

import httpx
import pytest
from omniqa.core.errors import Invalid
from omniqa.modules.audit.router import _cell
from omniqa.modules.billing.service import previous_month
from omniqa.modules.environments.service import check_hosts, check_url
from omniqa.modules.integrations.service import check_clone_url, check_local_path
from omniqa.modules.notifications import safe_http
from omniqa.modules.notifications.service import signature, subscribed
from omniqa.modules.usage.plans import METERS, OVERAGE, PLANS
from omniqa.modules.usage.service import overage_paise


@pytest.mark.parametrize("url", [
    "http://localhost:3000", "http://127.0.0.1", "http://10.0.0.5/x", "http://169.254.169.254/latest", "http://[::1]/",
    "http://2130706433/", "http://db.internal", "http://intranet",
])
def test_private_urls_need_a_local_agent(url):
    with pytest.raises(Invalid) as e:
        check_url(url, via_agent=False)
    assert e.value.code == "private_address"
    assert check_url(url, via_agent=True)


@pytest.mark.parametrize("url", ["ftp://example.com", "javascript:alert(1)", "https://user:pw@example.com", "example.com", ""])
def test_unusable_urls_are_refused_even_with_an_agent(url):
    with pytest.raises(Invalid):
        check_url(url, via_agent=True)


def test_hosts():
    assert check_hosts(["Example.com", "example.com:8443"], via_agent=False) == ["example.com", "example.com:8443"]
    for bad in ("*.example.com", "https://example.com", "example.com/x", "example.com:99999", ""):
        with pytest.raises(Invalid):
            check_hosts([bad], via_agent=False)


def test_clone_urls():
    assert check_clone_url("https://git.example.com/a/b.git")
    for bad in ("http://x.com/a", "ssh://git@x.com/a", "--upload-pack=id", "https://t:x@x.com/a", "https://127.0.0.1/a",
                "file:///etc", "https://x.com:22/a"):
        with pytest.raises(Invalid):
            check_clone_url(bad)


def test_local_paths_stay_inside_shared_folders():
    from types import SimpleNamespace

    agent = SimpleNamespace(revoked_at=None, local_paths=["/home/me/code"])
    assert check_local_path(agent, "/home/me/code/shop") == "/home/me/code/shop"
    for bad in ("/home/me/code/../.ssh", "/home/me/codex", "/etc", "code/shop"):
        with pytest.raises(Invalid):
            check_local_path(agent, bad)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.1.1", "169.254.169.254", "::1", "::ffff:10.0.0.1", "fd00::1",
                                     "64:ff9b::a9fe:a9fe", "0.0.0.0", "224.0.0.1", "100.64.0.1"])
def test_webhooks_cannot_reach_private_addresses(monkeypatch, address):
    public = (2, 1, 6, "", ("93.184.216.34", 443))
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lambda *a, **k: [public, (2, 1, 6, "", (address, 443))])
    with pytest.raises(safe_http.DeliveryBlocked):
        safe_http.post("https://hooks.example.com/x", b"{}", {})


def test_webhooks_connect_to_the_checked_address(monkeypatch):
    seen = []
    monkeypatch.setattr(safe_http.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))])

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})

    real = httpx.Client
    monkeypatch.setattr(safe_http.httpx, "Client", lambda **k: real(**k, transport=httpx.MockTransport(answer)))
    assert safe_http.post("https://hooks.example.com/x?y=1", b"{}", {}) == 302
    assert len(seen) == 1  # the redirect was not followed
    assert seen[0].url.host == "93.184.216.34" and seen[0].headers["host"] == "hooks.example.com"
    assert seen[0].extensions["sni_hostname"] == "hooks.example.com"


@pytest.mark.parametrize("url", ["http://example.com/x", "https://u:p@example.com", "https://example.com:22/", "nonsense"])
def test_webhook_url_rules(url):
    with pytest.raises(Invalid):
        safe_http.check_target(url)


def test_signature_and_subscriptions():
    import hashlib
    import hmac

    mac = hmac.new(b"s", b"5.{}", hashlib.sha256).hexdigest()
    assert signature("s", 5, b"{}") == f"t=5,v1={mac}"
    assert subscribed(["run.*"], "run.failed") and subscribed(["*"], "x.y") and not subscribed(["run.*"], "runner.x")


def test_csv_cells_cannot_be_formulas():
    assert _cell("=HYPERLINK(1)") == "'=HYPERLINK(1)" and _cell("member.left") == "member.left"
    assert io.StringIO(_cell({"a": 1})).read() == '{"a": 1}'


def test_overage_and_periods():
    allowed = dict.fromkeys(METERS, 0.0) | {"browser_seconds": 3600.0, "api_requests": None}
    used = dict.fromkeys(METERS, 0.0) | {"browser_seconds": 7200.0, "api_requests": 1e9}
    assert overage_paise(used, allowed) == {"browser_seconds": 4000.0}
    assert previous_month(datetime(2027, 1, 15, tzinfo=UTC)) == (
        datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
    assert all(set(p.monthly) == set(METERS) for p in PLANS.values()) and set(OVERAGE) == set(METERS)
