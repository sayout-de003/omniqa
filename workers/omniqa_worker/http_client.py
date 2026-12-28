"""HTTP requests of a scenario, and signing in without a browser."""

import json
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

import httpx
from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.protocol import Account, ApiAuth
from omniqa_contracts.scenario import Assertion, HttpRequest

from .common import MISSING, absolute, compare, json_path, route_of
from .errors import EnvironmentFailure, PolicyBlocked, TestDefect
from .proxy import HEADER
from .runtime import JobContext

MAX_BODY = 5_000_000
TOKEN_PATHS = ("access_token", "accessToken", "token", "jwt", "id_token", "data.access_token", "data.accessToken",
               "data.token", "result.token", "user.token")
_LOGIN_ROUTE = re.compile(r"/(log[-_]?in|sign[-_]?in|session|sessions|token)(/|$)|/auth/?$", re.I)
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


def is_login_route(url: str) -> bool:
    return bool(_LOGIN_ROUTE.search(route_of(url)))


def _graphql_refusal(r: HttpResult) -> bool:
    """GraphQL often answers 200 and names the reason in the body."""
    if '"errors"' not in r.body[:20_000] or not isinstance(body := r.json, dict) or not isinstance(body.get("errors"), list):
        return False
    no_data = not body.get("data") or (isinstance(body["data"], dict) and not any(body["data"].values()))
    return no_data and any(isinstance(e, dict) and (
        str((e.get("extensions") or {}).get("code", "")).upper() in ("UNAUTHENTICATED", "UNAUTHORIZED")
        or re.search(r"not (authenticated|logged in|signed in)|authentication (is )?required|must (be logged|log|sign) in", str(e.get("message")), re.I))
        for e in body["errors"])


def signed_out(r: HttpResult) -> bool:
    """The answer to someone who is not signed in: 401, or a redirect to the login page."""
    if r.status == 401 or _graphql_refusal(r):
        return True
    location = next((v for k, v in r.headers.items() if k.lower() == "location"), "")
    return 300 <= r.status < 400 and is_login_route(location) and not is_login_route(r.url)


def needs_a_token(r: HttpResult) -> bool:
    """The answer says that only a token counts, so it says nothing about a visitor who came with cookies."""
    challenge = next((v for k, v in r.headers.items() if k.lower() == "www-authenticate"), "")
    return r.status == 401 and challenge.strip().lower().startswith("bearer")


def request_options(step: HttpRequest, auth: Auth) -> dict[str, Any]:
    kw: dict[str, Any] = {"headers": {**auth.headers, **step.headers}}
    if step.query:
        kw["params"] = step.query
    if step.raw_body is not None:
        kw["content"] = step.raw_body
    elif step.form_body is not None:
        kw["data"] = step.form_body
    elif step.json_body is not None:
        kw["json"] = step.json_body
    return kw


class HttpClient:
    """Sends through the filtering proxy. Redirects are returned, not followed: the first answer is what an
    authorisation or validation check needs to see."""

    def __init__(self, ctx: JobContext, base_url: str):
        self.ctx, self.base_url = ctx, base_url
        self.log: list[dict[str, Any]] = []
        self.session = "main"  # the visitor who is acting, for the evidence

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
                         "ms": round(result.ms, 1), "body": result.body[:2000], "session": self.session})
        return result

    def _explain(self, url: str, e: Exception):
        host = httpx.URL(url)
        label = f"{host.host}:{host.port or (443 if host.scheme == 'https' else 80)}"
        if reason := self.ctx.proxy.blocked.get(label):
            raise PolicyBlocked(f"{label}: {reason}") from None
        raise EnvironmentFailure(f"{label} did not answer ({type(e).__name__})") from None

    def send(self, step: HttpRequest, auth: Auth | None) -> list[HttpResult]:
        auth = auth or Auth()
        kw = request_options(step, auth)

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
    """Signs a role in once per job and way. A failure is remembered, so a wrong password cannot lock the account.

    The ways, in order: the account's own API login or the one the application is known to have, and the login form. A
    second way is tried only when the application answers the first as if nobody had signed in."""

    def __init__(self, http: HttpClient):
        self.http = http
        self._done: dict[tuple[str, str], Auth | EnvironmentFailure] = {}
        self._cookies: dict[str, dict[str, str]] = {}  # set by an API login that also returned a token
        self._best: dict[str, str] = {}
        self.last_auth = Auth()  # the identity whose answer `send` returned
        self._accepted: dict[str, dict[tuple[str, str], bool]] = {}  # role -> (method, url) that answered 2xx

    def _account(self, role: str) -> Account:
        account = self.http.ctx.account(role)
        if account is None:
            raise EnvironmentFailure(f"No test account is stored for the role {role}")
        return account

    def _ways(self, role: str) -> list[str]:
        explicit = self._account(role).api_login_url
        known = getattr(self.http.ctx.input, "api_auth", None)
        ways = ["token", "token and cookies"] * bool(explicit or known) + ["form"] * (not explicit)
        best = self._best.get(role)
        return sorted(ways, key=lambda w: w != best)

    def _sign_in(self, role: str, way: str) -> Auth | None:
        if way == "token and cookies":  # both only if the token alone is refused
            token = self._done.get((role, "token"))
            if not isinstance(token, Auth) or not self._cookies.get(role):
                return None
            return self._done.setdefault((role, way), Auth(dict(token.headers), dict(self._cookies[role])))
        if (role, way) not in self._done:
            try:
                account = self._account(role)
                self._done[role, way] = self._api(account) if way == "token" else self._form(account)
            except EnvironmentFailure as e:
                self._done[role, way] = e
        found = self._done[role, way]
        if isinstance(found, EnvironmentFailure):
            raise found
        return found

    def auth(self, role: str | None) -> Auth:
        if role is None:
            return Auth()
        problem: EnvironmentFailure | None = None
        for way in self._ways(role):
            try:
                if found := self._sign_in(role, way):
                    return found
            except EnvironmentFailure as e:
                problem = problem or e
        raise problem or EnvironmentFailure(f"Signing in as {role} did not work")

    def send(self, step: HttpRequest, role: str | None, page: Callable[[], Auth] | None = None,
             refusal_expected: bool = False) -> list[HttpResult]:
        """`page` gives the identity of an open browser session, which then replaces the login form."""
        if role is None:
            return self.http.send(step, Auth())
        ways = [w for w in self._ways(role) if page is None or w != "form"]
        ways = ["page", *ways] if page and self._best.get(role) not in ways else ways + ["page"] * bool(page)
        first: list[HttpResult] | None = None
        problem: EnvironmentFailure | None = None
        for way in ways:
            try:
                auth = page() if way == "page" else self._sign_in(role, way)
            except EnvironmentFailure as e:
                if way == "page":
                    raise
                problem = problem or e
                continue
            if auth is None:
                continue
            results = self.http.send(step, auth)
            if not all(map(signed_out, results)):
                self._best[role], self.last_auth = way, auth
                if any(200 <= r.status < 300 for r in results):
                    self._accepted.setdefault(role, {})[step.method, results[0].url] = True
                return results
            if first is None:
                first, self.last_auth = results, auth
            # A second identity must not hide a session that ended, on purpose or by mistake.
            if refusal_expected or own_identity(step) or self.demonstrated(role):
                break
        if first is None:
            raise problem or EnvironmentFailure(f"Signing in as {role} did not work")
        return first

    def demonstrated(self, role: str) -> bool:
        """Whether this API accepted the role earlier in the job, for something it refuses to strangers."""
        for method, url in list(self._accepted.get(role, {}))[-3:]:
            if is_login_route(url):
                continue
            if method not in ("GET", "HEAD"):
                return True  # not repeated without an identity: it could write again
            with self.http.client() as c:
                r = self.http.fetch(c, method, url)
            if signed_out(r) or r.status == 403:
                return True
        return False

    def _api(self, a: Account) -> Auth:
        known = getattr(self.http.ctx.input, "api_auth", None)
        base = self.http.base_url
        if known and a.api_login_url and absolute(base, known.token_url) != absolute(base, a.api_login_url):
            known = None
        with self.http.client() as c:
            if known:
                body = {known.username_field: a.username, known.password_field: a.password}
                r = self.http.fetch(c, "POST", known.token_url, **(
                    {"data": {"grant_type": "password", **body}} if known.body == "form" else {"json": body}))
            else:
                r = self._guess(c, a)
            cookies = dict(c.cookies.items())
        if r.status >= 400:
            raise EnvironmentFailure(f"Signing in to the API as {a.role} failed with status {r.status}")
        token = find_token(r.json, a.api_token_path or (known.token_path if known else None))
        if not token and not cookies:
            raise EnvironmentFailure(f"The login response for {a.role} has neither a token nor a cookie")
        if not token:
            return Auth(cookies=cookies)
        self.http.ctx.redactor.add_secret(token)
        self._cookies[a.role] = cookies
        return Auth({"Authorization": f"Bearer {token}"})

    def _guess(self, c: httpx.Client, a: Account) -> HttpResult:
        for user_field in ("email", "username"):
            r = self.http.fetch(c, "POST", a.api_login_url, json={user_field: a.username, "password": a.password})
            if r.status not in (400, 422):  # the other field name may be the right one
                break
        if r.status in (400, 415, 422):  # OAuth2 password form
            r = self.http.fetch(c, "POST", a.api_login_url, data={"username": a.username, "password": a.password})
        return r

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


def own_identity(step: HttpRequest) -> bool:
    return any(k.lower() in ("authorization", "cookie") for k in step.headers)


def expects_refusal(assertions: list[Assertion], status: int = 401) -> bool:
    """Whether a check of the step is satisfied by the answer that a signed-out visitor gets."""
    for a in assertions:
        if a.kind in ("http_status", "same_status_all") and (status in (a.one_of or []) or (
                a.number is not None and a.op in ("eq", "gte", "gt") and compare(a.op, status, a.number))):
            return True
        if a.kind == "count_success" and compare(a.op, 0, a.number):
            return True
        if a.kind == "header_present" and str(a.value).lower() == "www-authenticate":
            return True
    return False


def observed_api_auth(entries: list[tuple[str, str, str | None, int, str, str]], a: Account) -> ApiAuth | None:
    """The API login a page used, from its (method, url, request body, status, response body, set-cookie header)."""
    for method, url, sent, status, body, cookie in entries:
        if method != "POST" or not 200 <= status < 300 or not sent or a.password not in sent:
            continue
        try:
            fields = json.loads(sent)
        except ValueError:
            continue  # an ordinary login form
        if not isinstance(fields, dict):
            continue
        name = next((k for k, v in fields.items() if v == a.username), None)
        secret = next((k for k, v in fields.items() if v == a.password), None)
        answer = HttpResult(method, url, status, {}, body, 0).json
        path = next((p for p in TOKEN_PATHS if find_token(answer, p)), None)
        if name and secret and (path or cookie):
            return ApiAuth(token_url=url, username_field=name, password_field=secret, token_path=path)
    return None


def looks_like_attack(text: str) -> bool:
    return bool(re.search(r"<\s*script|javascript:|on(?:error|load)\s*=|'\s*or\s*'?1|union\s+select|\.\./\.\./|;\s*sleep",
                          text, re.I))


