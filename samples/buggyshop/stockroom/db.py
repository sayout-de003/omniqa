import os
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime

SCHEMA = """
create table users (
  id integer primary key, email text not null unique, name text not null, role text not null,
  password_hash text not null, active integer not null default 1
);
create table sessions (
  token text primary key, user_id integer not null references users(id) on delete cascade, created_at text not null
);
create table categories (id integer primary key, name text not null unique);
create table products (
  id integer primary key, sku text not null unique, name text not null, description text not null default '',
  category_id integer not null references categories(id), price_cents integer not null,
  stock integer not null default 0, reorder_level integer not null default 0
);
create table orders (
  id integer primary key, user_id integer not null references users(id),
  product_id integer references products(id) on delete set null, product_name text not null,
  quantity integer not null, total_cents integer not null, note text not null default '',
  status text not null default 'placed', created_at text not null
);
create table attachments (
  id integer primary key, product_id integer not null references products(id) on delete cascade,
  filename text not null, content_type text not null, content blob not null, created_at text not null
);
"""

CATEGORIES = ["Stationery", "Furniture", "Electronics"]
PRODUCTS = [
    ("PEN-001", "Gel pen, blue", 0, 2.50, 400), ("PEN-002", "Gel pen, black", 0, 2.50, 380),
    ("NBK-010", "Notebook A5", 0, 4.20, 150), ("NBK-011", "Notebook A4", 0, 6.10, 120),
    ("STP-100", "Stapler", 0, 11.00, 40), ("ENV-200", "Envelopes, pack of 50", 0, 7.75, 90),
    ("DSK-001", "Standing desk", 1, 420.00, 12), ("CHR-001", "Office chair", 1, 185.00, 25),
    ("CHR-002", "Visitor chair", 1, 79.00, 30), ("SHL-001", "Bookshelf", 1, 98.50, 14),
    ("CAB-001", "Filing cabinet", 1, 149.00, 9), ("LMP-001", "Desk lamp", 1, 34.90, 60),
    ("MON-024", "24 inch monitor", 2, 159.00, 22), ("MON-027", "27 inch monitor", 2, 229.00, 17),
    ("KEY-001", "Wireless keyboard", 2, 45.00, 55), ("MOU-001", "Wireless mouse", 2, 25.00, 70),
    ("HUB-001", "USB-C hub", 2, 39.00, 48), ("CAM-001", "Webcam", 2, 64.00, 33),
    ("HDS-001", "Headset", 2, 72.00, 28), ("CBL-001", "HDMI cable", 2, 9.50, 200),
    ("CBL-002", "Ethernet cable", 2, 8.00, 180), ("PRJ-001", "Projector", 2, 540.00, 5),
    ("WBD-001", "Whiteboard", 1, 88.00, 11),
]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(os.environ.get("STOCKROOM_DB", "stockroom.db"), check_same_thread=False, timeout=10)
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

    for role, email, name in (("admin", "admin", "Asha Admin"), ("manager", "manager", "Marco Manager"),
                              ("staff", "staff", "Stella Staff"), ("staff", "sam", "Sam Staff")):
        con.execute("insert into users (email, name, role, password_hash) values (?, ?, ?, ?)",
                    (f"{email}@stockroom.test", name, role, hash_password(f"Stockroom-{role}-1")))
    con.executemany("insert into categories (name) values (?)", [(c,) for c in CATEGORIES])
    con.executemany(
        "insert into products (sku, name, category_id, price_cents, stock, reorder_level) values (?, ?, ?, ?, ?, 10)",
        [(sku, name, cat + 1, round(price * 100), stock) for sku, name, cat, price, stock in PRODUCTS])
    for user_id, product_id, quantity, status in ((3, 1, 10, "placed"), (3, 8, 1, "shipped"), (4, 13, 2, "placed"),
                                                  (4, 3, 5, "cancelled"), (2, 6, 4, "placed")):
        p = con.execute("select name, price_cents from products where id = ?", (product_id,)).fetchone()
        con.execute(
            "insert into orders (user_id, product_id, product_name, quantity, total_cents, status, created_at) "
            "values (?, ?, ?, ?, ?, ?, ?)",
            (user_id, product_id, p["name"], quantity, p["price_cents"] * quantity, status, now()))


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
        for table in ("attachments", "orders", "products", "categories", "sessions", "users"):
            con.execute(f"delete from {table}")
        seed(con)
        con.commit()
    finally:
        con.close()
