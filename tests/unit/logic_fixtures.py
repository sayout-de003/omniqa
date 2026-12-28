"""A small warehouse application with real logic, served over HTTP. Without a fault it is correct; each fault is one logic
error that every single request survives without anything looking broken."""

import http.server
import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace

from omniqa_contracts.protocol import Account, ApiAuth, JobPolicy, NetworkPolicy
from omniqa_contracts.quality import (
    FormulaRule,
    IdempotencyRule,
    LimitRule,
    OwnershipRule,
    RequiredRule,
    StateChange,
    TransitionRule,
    UniqueRule,
)
from omniqa_worker.proxy import FilteringProxy
from omniqa_worker.redact import Redactor

AUTH = ApiAuth(token_url="/token")
PEOPLE = {r: Account(role=r, username=r, password="S3cret!pw") for r in ("ann", "ben")}
NEXT = {"confirm": ("draft", "confirmed"), "ship": ("confirmed", "shipped")}


class Refused(Exception):
    pass


class Warehouse:
    def __init__(self, fault=""):
        self.fault, self.lock = fault, threading.Lock()
        self.products, self.orders, self.number, self.log = {}, {}, 0, []

    def id(self):
        self.number += 1
        return self.number

    def handle(self, method, path, user, body):
        with self.lock:
            self.log.append((method, path, user))
            try:
                return self.route(method, [p for p in path.split("?")[0].split("/") if p], user, body)
            except Refused as e:
                return e.args

    def route(self, method, parts, user, body):
        if parts == ["token"]:
            return 200, {"token": f"token-of-{body['username']}"}
        if user is None:
            return 401, {}
        kind, rest = parts[0], parts[1:]
        if kind == "products":
            return self.product(method, rest, body)
        return self.order(method, rest, user, body) if kind == "orders" else (404, {})

    @staticmethod
    def valid(body, required):
        body = body if isinstance(body, dict) else {}
        checks = {"name": lambda v: isinstance(v, str) and v.strip(), "sku": lambda v: isinstance(v, str) and v.strip(),
                  "price": lambda v: type(v) in (int, float) and v >= 0, "stock": lambda v: type(v) is int and v >= 0,
                  "product_id": lambda v: type(v) is int, "quantity": lambda v: type(v) is int and v >= 1}
        if any(n not in body for n in required) or any(n in checks and not checks[n](v) for n, v in body.items()):
            raise Refused(422, {"detail": "invalid"})
        return body

    def product(self, method, rest, body):
        if not rest:
            body = self.valid(body, ("name", "sku", "price", "stock"))
            if any(p["sku"] == body["sku"] for p in self.products.values()):
                return 409, {"detail": "sku"}
            row = {"id": self.id(), **{k: body[k] for k in ("name", "sku", "price", "stock")}}
            self.products[row["id"]] = row
            return 201, dict(row)
        row = self.products.get(int(rest[0]))
        if row is None:
            return 404, {}
        if method == "PATCH":
            row |= {k: v for k, v in self.valid(body, ()).items() if k in ("name", "price", "stock")}
        elif method == "DELETE":
            del self.products[row["id"]]
            return 204, None
        return 200, dict(row)

    def order(self, method, rest, user, body):
        if not rest:
            body = self.valid(body, ("product_id", "quantity"))
            product = self.products.get(body["product_id"])
            if product is None:
                return 404, {}
            if product["stock"] < body["quantity"] and self.fault != "oversell":
                return 409, {"detail": "stock"}
            product["stock"] -= body["quantity"]
            total = product["price"] * (1 if self.fault == "total" else body["quantity"])
            row = {"id": self.id(), "product_id": product["id"], "quantity": body["quantity"], "unit_price": product["price"],
                   "total": round(total, 2), "status": "draft", "owner": user}
            self.orders[row["id"]] = row
            return 201, self.shown(row)
        row = self.orders.get(int(rest[0]))
        if row is None or (row["owner"] != user and self.fault != "owner"):
            return 404, {}
        if len(rest) == 1:
            if method == "DELETE":
                del self.orders[row["id"]]
                return 204, None
            return 200, self.shown(row)
        if rest[1] == "cancel":
            again = row["status"] == "cancelled" and self.fault == "cancel_twice"
            if not again and row["status"] not in ("draft", "confirmed") and not (self.fault == "cancel_shipped" and row["status"] == "shipped"):
                return 409, {"detail": "state"}
            if row["product_id"] in self.products:
                self.products[row["product_id"]]["stock"] += row["quantity"]
            row["status"] = "cancelled"
            return 200, self.shown(row)
        before, after = NEXT[rest[1]]
        if row["status"] != before:
            return (500, {}) if self.fault == "crash" and row["status"] == after else (409, {"detail": "state"})
        row["status"] = after
        return 200, self.shown(row)

    @staticmethod
    def shown(row):
        return {k: v for k, v in row.items() if k != "owner"}


def _handler(app):
    class Handler(http.server.BaseHTTPRequestHandler):
        def answer(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            user = (self.headers.get("Authorization") or "").removeprefix("Bearer token-of-") or None
            status, value = app.handle(self.command, self.path, user, json.loads(raw) if raw else None)
            data = b"" if value is None else json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = do_DELETE = answer

        def log_message(self, *_a):
            pass

    return Handler


@contextmanager
def lab(app, **policy):
    """make(input) -> the context of a job whose traffic goes through the real proxy."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(app))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host = f"127.0.0.1:{server.server_address[1]}"
    network = NetworkPolicy(allowed_hosts=[host], allow_private=True, max_requests=6000, requests_per_second=2000)
    with FilteringProxy(network) as proxy:
        def make(given):
            ctx = SimpleNamespace(
                input=given, policy=JobPolicy(network=network, **{"allow_destructive": True, **policy}), proxy=proxy, proxy_url=proxy.url,
                redactor=Redactor(), account=PEOPLE.get, accounts=list(PEOPLE.values()), check_cancelled=lambda: None, paused=False,
                remaining_seconds=lambda: 120, event=lambda *a, **k: None, meter=lambda *a: None, uploads=[], _cancel=threading.Event())
            ctx.upload_json = lambda kind, value, *a, **k: ctx.uploads.append(value) or "ev"
            return ctx

        try:
            yield SimpleNamespace(base=f"http://{host}", make=make)
        finally:
            server.shutdown()
            server.server_close()


# ---------------------------------------------------------------- its description
def _json(name):
    return {"content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{name}"}}}}


def _op(answer=None, body=None, status="200"):
    return {"responses": {status: _json(answer) if answer else {}}, **({"requestBody": _json(body)} if body else {})}


def _object(required, **properties):
    return {"type": "object", "required": required, "properties": properties}


INTEGER, TEXT = {"type": "integer"}, {"type": "string"}
PRICE, STOCK = {"type": "number", "minimum": 0}, {"type": "integer", "minimum": 0}
WAREHOUSE = {
    "openapi": "3.1.0", "security": [{"bearer": []}],
    "paths": {
        "/products": {"post": _op("Product", "NewProduct", "201")},
        "/products/{id}": {"get": _op("Product"), "patch": _op("Product", "ProductChange"), "delete": _op(status="204")},
        "/orders": {"post": _op("Order", "NewOrder", "201")},
        "/orders/{id}": {"get": _op("Order"), "delete": _op(status="204")},
        **{f"/orders/{{id}}/{x}": {"post": _op("Order")} for x in ("confirm", "ship", "cancel")},
    },
    "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}, "schemas": {
        "NewProduct": _object(["name", "sku", "price", "stock"], name=TEXT, sku=TEXT, price=PRICE, stock=STOCK),
        "ProductChange": _object([], name=TEXT, price=PRICE, stock=STOCK),
        "Product": _object(["id"], id=INTEGER, name=TEXT, sku=TEXT, price=PRICE, stock=INTEGER),
        "NewOrder": _object(["product_id", "quantity"], product_id=INTEGER, quantity={"type": "integer", "minimum": 1}),
        "Order": _object(["id"], id=INTEGER, product_id=INTEGER, quantity=INTEGER, unit_price=PRICE, total=PRICE, status=TEXT)}},
}

RULES = {
    "states": TransitionRule(entity="order", field="status", states=["draft", "confirmed", "shipped", "cancelled"], complete=True, allowed=[
        StateChange(source=a, to=b) for a, b in (("draft", "confirmed"), ("confirmed", "shipped"), ("draft", "cancelled"), ("confirmed", "cancelled"))]),
    "stock": LimitRule(entity="product", field="stock", minimum=0),
    "total": FormulaRule(entity="order", expression="total == quantity * unit_price"),
    "owner": OwnershipRule(entity="order"),
    "cancel": IdempotencyRule(operation="POST /orders/{id}/cancel"),
    "sku": UniqueRule(entity="product", fields=["sku"]),
    "name": RequiredRule(entity="product", field="name"),
}
# fault -> the rule it breaks. None: a server error, which needs no rule.
FAULTS = {"cancel_shipped": "states", "oversell": "stock", "total": "total", "owner": "owner", "cancel_twice": "cancel", "crash": None}
