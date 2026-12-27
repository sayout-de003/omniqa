"""HTTP requests of a scenario, and signing in without a browser."""

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

import httpx
from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.protocol import Account
from omniqa_contracts.scenario import HttpRequest

from .common import MISSING, absolute, json_path, route_of
from .errors import EnvironmentFailure, PolicyBlocked, TestDefect
from .proxy import HEADER
from .runtime import JobContext

MAX_BODY = 5_000_000
TOKEN_PATHS = ("access_token", "accessToken", "token", "jwt", "id_token", "data.access_token", "data.accessToken",
               "data.token", "result.token", "user.token")
LOGIN_PATHS = ("/login", "/signin", "/sign-in", "/auth/login", "/account/login", "/users/sign_in", "/")


@dataclass
class HttpResult:
    method: str
    url: str
    status: int
    headers: dict[str, str]
    body: str
    ms: float

    @property
    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except ValueError:
            return MISSING


@dataclass
class Auth:
    headers: dict[str, str] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)


class HttpClient:
    """Sends through the filtering proxy. Redirects are returned, not followed: the first answer is what an
    authorisation or validation check needs to see."""

    def __init__(self, ctx: JobContext, base_url: str):
        self.ctx, self.base_url = ctx, base_url
        self.log: list[dict[str, Any]] = []

    def client(self, cookies: dict[str, str] | None = None) -> httpx.Client:
        return httpx.Client(proxy=self.ctx.proxy_url, trust_env=False, timeout=30, cookies=cookies,
                            verify=not self.ctx.policy.network.allow_private,
                            headers={"User-Agent": "OmniQA/1.0"},
                            limits=httpx.Limits(max_keepalive_connections=0))

    def fetch(self, client: httpx.Client, method: str, url: str, **kw) -> HttpResult:
        url = absolute(self.base_url, url)
        if not self.ctx.proxy.url_allowed(url):
            raise PolicyBlocked(f"{route_of(url)} is outside the environment's allowed hosts")
        started = time.perf_counter()
        try:
            with client.stream(method, url, **kw) as r:
                chunks, size = [], 0
                for chunk in r.iter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > MAX_BODY:
                        break
                body = b"".join(chunks)[:MAX_BODY].decode(r.encoding or "utf-8", "replace")
                result = HttpResult(method, url, r.status_code, dict(r.headers), body,
                                    (time.perf_counter() - started) * 1000)
        except (httpx.TransportError, httpx.TooManyRedirects) as e:
            self._explain(url, e)
        except httpx.InvalidURL as e:
            raise TestDefect(f"Invalid URL: {e}") from None
        if url.startswith("http://") and (marker := result.headers.get(HEADER)):
            if marker == "blocked":
                raise PolicyBlocked(result.body)
            raise EnvironmentFailure(f"The application is not reachable: {result.body}")
        self.ctx.meter("api_requests", 1)
        self.log.append({"method": method, "url": url, "route": route_of(url), "status": result.status,
                         "ms": round(result.ms, 1), "body": result.body[:2000]})
        return result

    def _explain(self, url: str, e: Exception):
        host = httpx.URL(url)
        label = f"{host.host}:{host.port or (443 if host.scheme == 'https' else 80)}"
        if reason := self.ctx.proxy.blocked.get(label):
            raise PolicyBlocked(f"{label}: {reason}") from None
        raise EnvironmentFailure(f"{label} did not answer ({type(e).__name__})") from None

    def send(self, step: HttpRequest, auth: Auth | None) -> list[HttpResult]:
        auth = auth or Auth()
        kw: dict[str, Any] = {"headers": {**auth.headers, **step.headers}}
        if step.query:
            kw["params"] = step.query
        if step.raw_body is not None:
            kw["content"] = step.raw_body
        elif step.form_body is not None:
            kw["data"] = step.form_body
        elif step.json_body is not None:
            kw["json"] = step.json_body

        def one(_i: int) -> HttpResult:
            with self.client(auth.cookies) as c:
                r = self.fetch(c, step.method, step.url, **kw)
                if not step.concurrent:
                    auth.cookies.update({k: v for k, v in c.cookies.items()})
                return r

        if step.concurrent and step.repeat > 1:
            with ThreadPoolExecutor(step.repeat) as pool:
                results = list(pool.map(one, range(step.repeat)))
        else:
            results = [one(i) for i in range(step.repeat)]
        self.record(step, results)
        return results

    def record(self, step: HttpRequest, results: list[HttpResult]) -> None:
        r = self.ctx.redactor
        self.ctx.upload_json(EvidenceType.API_EXCHANGE, {
            "request": {"method": step.method, "url": absolute(self.base_url, step.url), "query": step.query,
                        "headers": r.headers(step.headers), "as_role": step.auth_role,
                        "body": step.json_body if step.json_body is not None else step.form_body or step.raw_body},
            "responses": [{"status": x.status, "headers": r.headers(x.headers), "body": x.body[:20000],
                           "ms": round(x.ms, 1)} for x in results],
        }, f"{step.method} {route_of(step.url)}",
            scenario_execution_id=getattr(self.ctx.input, "scenario_execution_id", None))


def find_token(body: Any, path: str | None) -> str | None:
    for p in [path] if path else TOKEN_PATHS:
        v = json_path(body, p)
        if isinstance(v, str) and len(v) >= 8:
            return v
    return None


class _LoginForm(HTMLParser):
    """The first form that has a password field."""

    def __init__(self, html: str):
        super().__init__()
        self.form: dict[str, Any] | None = None
        self._open: dict[str, Any] | None = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag == "form":
            self._open = {"action": a.get("action", ""), "method": a.get("method", "get").upper(), "fields": {},
                          "user": None, "password": None}
        elif tag in ("input", "button") and self._open is not None and a.get("name"):
            kind = a.get("type", "text" if tag == "input" else "submit").lower()
            if kind == "password":
                self._open["password"] = a["name"]
            elif kind in ("text", "email", "tel") and not self._open["user"]:
                self._open["user"] = a["name"]
            elif kind in ("hidden", "submit") or (kind in ("checkbox", "radio") and "checked" in a):
                self._open["fields"].setdefault(a["name"], a.get("value", ""))

    def handle_endtag(self, tag):
        if tag == "form":
            if self._open and self._open["password"] and self._open["user"] and self.form is None:
                self.form = self._open
            self._open = None


class HttpLogin:
    """Signs a role in once per job. A failure is remembered, so a wrong password cannot lock the account."""

    def __init__(self, http: HttpClient):
        self.http = http
        self._done: dict[str, Auth | EnvironmentFailure] = {}

    def auth(self, role: str | None) -> Auth:
        if role is None:
            return Auth()
        if role not in self._done:
            account = self.http.ctx.account(role)
            if account is None:
                raise EnvironmentFailure(f"No test account is stored for the role {role}")
            try:
                self._done[role] = self._api(account) if account.api_login_url else self._form(account)
            except EnvironmentFailure as e:
                self._done[role] = e
        found = self._done[role]
        if isinstance(found, EnvironmentFailure):
            raise found
        return found

    def _api(self, a: Account) -> Auth:
        with self.http.client() as c:
            for user_field in ("email", "username"):
                r = self.http.fetch(c, "POST", a.api_login_url, json={user_field: a.username, "password": a.password})
                if r.status == 422 or r.status == 400:
                    continue  # the other field name may be the right one
                break
            if r.status in (400, 415, 422):  # OAuth2 password form
                r = self.http.fetch(c, "POST", a.api_login_url, data={"username": a.username, "password": a.password})
            cookies = dict(c.cookies.items())
        if r.status >= 400:
            raise EnvironmentFailure(f"Signing in as {a.role} failed with status {r.status}")
        token = find_token(r.json, a.api_token_path)
        if not token and not cookies:
            raise EnvironmentFailure(f"The login response for {a.role} has neither a token nor a cookie")
        if token:
            self.http.ctx.redactor.add_secret(token)
        return Auth({"Authorization": f"Bearer {token}"} if token else {}, cookies)

    def _form(self, a: Account) -> Auth:
        with self.http.client() as c:
            for path in [a.login_url] if a.login_url else LOGIN_PATHS:
                page = self._follow(c, self.http.fetch(c, "GET", path))
                form = _LoginForm(page.body).form if page.status < 400 else None
                if form:
                    break
            else:
                raise EnvironmentFailure(f"No login form was found for {a.role}. Set an API login URL for this account")
            before = dict(c.cookies.items())
            data = {**form["fields"], form["user"]: a.username, form["password"]: a.password}
            r = self.http.fetch(c, "POST", str(httpx.URL(page.url).join(form["action"] or page.url)), data=data)
            final = self._follow(c, r)
            cookies = dict(c.cookies.items())
        if final.status >= 400 or _LoginForm(final.body).form or cookies == before:
            raise EnvironmentFailure(f"Signing in as {a.role} did not work")
        return Auth(cookies=cookies)

    def _follow(self, c: httpx.Client, r: HttpResult) -> HttpResult:
        for _ in range(5):
            location = next((v for k, v in r.headers.items() if k.lower() == "location"), None)
            if r.status not in (301, 302, 303, 307, 308) or not location:
                return r
            r = self.http.fetch(c, "GET", str(httpx.URL(r.url).join(location)))
        return r


def looks_like_attack(text: str) -> bool:
    return bool(re.search(r"<\s*script|javascript:|on(?:error|load)\s*=|'\s*or\s*'?1|union\s+select|\.\./\.\./|;\s*sleep",
                          text, re.I))


