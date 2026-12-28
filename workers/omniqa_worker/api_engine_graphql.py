"""Finds a GraphQL endpoint and reads its schema by introspection. It only ever sends queries."""

from typing import Any
from urllib.parse import urljoin

from omniqa_contracts.discovery import ObservedRequest

from .common import MISSING, absolute
from .errors import EnvironmentFailure, PolicyBlocked, TestDefect
from .http_client import Auth, HttpClient, HttpResult
from .runtime import JobContext

PATHS = ("/graphql", "/api/graphql", "/graphql/v1", "/query")
# Servers with CSRF protection refuse simple requests without a header like this one.
HEADERS = {"Accept": "application/json", "apollo-require-preflight": "true"}
_TYPE = "kind name ofType { kind name ofType { kind name ofType { kind name ofType { kind name } } } }"
INTROSPECTION = f"""query OmniQAIntrospection {{ __schema {{
  queryType {{ name }} mutationType {{ name }}
  types {{ kind name
    fields(includeDeprecated: false) {{ name args {{ name defaultValue type {{ {_TYPE} }} }} type {{ {_TYPE} }} }}
    inputFields {{ name defaultValue type {{ {_TYPE} }} }}
    enumValues(includeDeprecated: false) {{ name }}
  }} }} }}"""


def is_graphql(r: HttpResult) -> bool:
    """A GraphQL server answers `{__typename}` with data or errors, or says in JSON or text that it wants a query."""
    if r.status == 404 or r.status >= 500 or "<html" in r.body[:500].lower():
        return False
    body = r.json
    if isinstance(body, dict):
        return isinstance(body.get("data"), dict) and "__typename" in body["data"] or bool(
            isinstance(body.get("errors"), list) and body["errors"])
    return r.status in (400, 405) and ("query" in r.body.lower() or "graphql" in r.body.lower())


def schema_of(r: HttpResult) -> dict[str, Any] | None:
    body = r.json
    found = body.get("data") if body is not MISSING and isinstance(body, dict) else None
    found = found.get("__schema") if isinstance(found, dict) else None
    return found if isinstance(found, dict) and isinstance(found.get("types"), list) and found.get("queryType") else None


def find_graphql(ctx: JobContext, seen: list[ObservedRequest], auth: Auth | None = None) -> tuple[dict[str, Any] | None, str | None]:
    """(schema, address). The address alone when the endpoint exists but does not allow introspection."""
    http = HttpClient(ctx, ctx.input.base_url)
    observed = [r.url.split("?")[0] for r in seen if "graphql" in r.route.lower() and r.status not in (404, None)]
    given = ctx.input.graphql_url
    certain = [given] if given else list(dict.fromkeys(observed))
    root = absolute(ctx.input.base_url, "/")
    guesses = [] if certain else [urljoin(root, p) for p in PATHS]
    for url in [*certain, *guesses]:
        ctx.check_cancelled()
        try:
            # A guess is asked with GET, which changes nothing whatever is there. POST follows only when it is GraphQL.
            if url in guesses:
                with http.client() as c:
                    if not is_graphql(http.fetch(c, "GET", url, params={"query": "{__typename}"}, headers=HEADERS)):
                        continue
            for who in (Auth(), auth) if auth and (auth.headers or auth.cookies) else (Auth(),):
                with http.client(who.cookies) as c:
                    r = http.fetch(c, "POST", url, json={"query": INTROSPECTION}, headers=HEADERS | who.headers)
                if schema := schema_of(r):
                    ctx.event("discovery.graphql", "Read the GraphQL schema", url=url)
                    return schema, url
            ctx.event("discovery.graphql", "The GraphQL endpoint does not allow introspection", url=url)
            return None, url
        except (EnvironmentFailure, PolicyBlocked, TestDefect) as e:
            ctx.event("log", f"GraphQL was not read: {e}")
    return None, None
