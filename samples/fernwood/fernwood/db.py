import os
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

SCHEMA = """
create table users (
  id integer primary key, email text not null unique, name text not null, role text not null, password_hash text not null
);
create table sessions (
  token text primary key, user_id integer not null references users(id) on delete cascade, created_at text not null
);
create table products (
  id integer primary key, sku text not null unique, name text not null, description text not null default '',
  price_cents integer not null, stock integer not null default 0, active integer not null default 1,
  version integer not null default 1
);
create table coupons (
  code text primary key, kind text not null, value integer not null, min_subtotal_cents integer not null default 0,
  expires_on text not null
);
create table carts (user_id integer primary key references users(id) on delete cascade, coupon_code text not null);
create table cart_items (
  user_id integer not null references users(id) on delete cascade, product_id integer not null references products(id),
  quantity integer not null, primary key (user_id, product_id)
);
create table orders (
  id integer primary key, user_id integer not null references users(id), status text not null, coupon_code text,
  subtotal_cents integer not null, discount_cents integer not null, shipping_cents integer not null,
  total_cents integer not null, refunded_cents integer not null default 0, name text not null, address text not null,
  card_last4 text not null, created_at text not null
);
create table order_lines (
  id integer primary key, order_id integer not null references orders(id) on delete cascade,
  product_id integer not null references products(id), name text not null, quantity integer not null,
  price_cents integer not null
);
create table payments (
  id integer primary key, order_id integer not null references orders(id) on delete cascade, kind text not null,
  amount_cents integer not null, reference text not null, created_at text not null
);
"""
TABLES = ("payments", "order_lines", "orders", "cart_items", "carts", "coupons", "products", "sessions", "users")

USERS = [("customer", "customer", "Clara Customer"), ("customer", "jo", "Jo Marsh"), ("support", "support", "Sofia Support"),
         ("manager", "manager", "Mikael Manager")]
PRODUCTS = [
    ("TRW-01", "Hand trowel", 1290, 40), ("FRK-01", "Hand fork", 1350, 35), ("SPD-10", "Digging spade", 3400, 18),
    ("RKE-10", "Leaf rake", 2250, 22), ("GLV-01", "Garden gloves", 890, 120), ("WCN-05", "Watering can, 5 litres", 1990, 30),
    ("HSE-20", "Garden hose, 20 metres", 4200, 16), ("SHR-01", "Pruning shears", 2650, 25),
    ("PTS-12", "Clay pots, set of 12", 1800, 45), ("CMP-40", "Compost, 40 litres", 950, 80),
    ("BIN-300", "Compost bin", 6900, 7), ("LMP-SOL", "Solar path light", 1590, 60), ("BRD-01", "Bird feeder", 2100, 3),
    ("TBL-01", "Potting table", 12900, 5), ("SED-TOM", "Tomato seeds", 320, 200), ("SED-BAS", "Basil seeds", 280, 0),
]
# customer, status, coupon, discount, shipping, days ago, lines of (product, quantity)
ORDERS = [
    (1, "delivered", None, 0, 0, 21, [(3, 1), (5, 2)]),
    (1, "shipped", None, 0, 490, 3, [(9, 1)]),
    (1, "paid", None, 0, 490, 1, [(1, 1), (10, 2)]),
    (2, "delivered", "WELCOME10", 420, 490, 14, [(7, 1)]),
    (2, "cancelled", None, 0, 0, 9, [(14, 1)]),
    (2, "packed", None, 0, 0, 2, [(11, 1), (15, 3)]),
]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def today() -> date:
    return datetime.now(UTC).date()


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(os.environ.get("FERNWOOD_DB", "fernwood.db"), check_same_thread=False, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("pragma foreign_keys = on")
    return con


def get_db() -> Iterator[sqlite3.Connection]:
    con = connect()
    try:
        yield con
    finally:
        con.close()


def seed(con: sqlite3.Connection) -> None:
    from .auth import hash_password

    for number, (role, email, name) in enumerate(USERS, 1):
        con.execute("insert into users (id, email, name, role, password_hash) values (?, ?, ?, ?, ?)",
                    (number, f"{email}@fernwood.test", name, role, hash_password(f"Fernwood-{role}-1")))
    con.executemany("insert into products (id, sku, name, price_cents, stock) values (?, ?, ?, ?, ?)",
                    [(n, *p) for n, p in enumerate(PRODUCTS, 1)])
    con.executemany("insert into coupons (code, kind, value, min_subtotal_cents, expires_on) values (?, ?, ?, ?, ?)", [
        ("WELCOME10", "percent", 10, 0, str(today() + timedelta(days=365))),
        ("GIFT15", "fixed", 1500, 6000, str(today() + timedelta(days=365))),
        ("AUTUMN20", "percent", 20, 0, str(today() - timedelta(days=30))),
    ])
    for order_id, (user_id, status, coupon, discount, shipping, days, lines) in enumerate(ORDERS, 1):
        created = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
        subtotal = sum(PRODUCTS[p - 1][2] * quantity for p, quantity in lines)
        total = subtotal - discount + shipping
        cancelled = status == "cancelled"
        con.execute(
            "insert into orders (id, user_id, status, coupon_code, subtotal_cents, discount_cents, shipping_cents, "
            "total_cents, refunded_cents, name, address, card_last4, created_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (order_id, user_id, status, coupon, subtotal, discount, shipping, total, total if cancelled else 0,
             USERS[user_id - 1][2], f"{user_id} Garden Lane, Fernwood", "4242", created))
        con.executemany(
            "insert into order_lines (order_id, product_id, name, quantity, price_cents) values (?, ?, ?, ?, ?)",
            [(order_id, p, PRODUCTS[p - 1][1], quantity, PRODUCTS[p - 1][2]) for p, quantity in lines])
        for kind in ("charge", "refund") if cancelled else ("charge",):
            con.execute("insert into payments (order_id, kind, amount_cents, reference, created_at) values (?, ?, ?, ?, ?)",
                        (order_id, kind, total, f"pay_seed{order_id}{kind[0]}", created))


def init() -> None:
    con = connect()
    try:
        if not con.execute("select 1 from sqlite_master where name = 'users'").fetchone():
            con.executescript(SCHEMA)
            seed(con)
            con.commit()
    finally:
        con.close()


def reset() -> None:
    con = connect()
    try:
        for table in TABLES:
            con.execute(f"delete from {table}")
        seed(con)
        con.commit()
    finally:
        con.close()
