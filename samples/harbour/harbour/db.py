import os
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

SCHEMA = """
create table users (
  id integer primary key, email text not null unique, name text not null, role text not null, password_hash text not null,
  balance_cents integer not null default 0
);
create table sessions (
  token text primary key, user_id integer not null references users(id) on delete cascade, created_at text not null
);
create table rooms (id integer primary key, name text not null, capacity integer not null, price_cents integer not null);
create table bookings (
  id integer primary key, room_id integer not null references rooms(id), user_id integer not null references users(id),
  day text not null, start_hour integer not null, hours integer not null, price_cents integer not null,
  status text not null default 'confirmed', created_at text not null
);
create table entries (
  id integer primary key, user_id integer not null references users(id), kind text not null, amount_cents integer not null,
  text text not null, booking_id integer references bookings(id), form_key text, created_at text not null,
  unique (user_id, form_key)
);
"""
TABLES = ("entries", "bookings", "rooms", "sessions", "users")

USERS = [("member", "member", "Mona Member"), ("member", "kim", "Kim Larsen"), ("staff", "staff", "Stefan Staff"),
         ("manager", "manager", "Maren Manager")]
ROOMS = [("Badminton court", 4, 1600), ("Squash court", 2, 1200), ("Dance studio", 20, 2800), ("Meeting room", 10, 2000)]
# room, user, days from today, start hour, hours, status
BOOKINGS = [
    (1, 1, -12, 18, 1, "completed"), (3, 2, -9, 17, 2, "completed"), (2, 1, -5, 19, 1, "completed"),
    (1, 2, -3, 10, 2, "cancelled"), (4, 1, 6, 10, 2, "confirmed"), (3, 2, 6, 14, 2, "confirmed"), (2, 2, 7, 18, 1, "confirmed"),
]
EXTRAS = [(1, 500, "Racket hire"), (1, 300, "Shuttlecocks"), (2, 1000, "Sound system")]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def today() -> date:
    return datetime.now(UTC).date()


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(os.environ.get("HARBOUR_DB", "harbour.db"), check_same_thread=False, timeout=15)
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

    def entry(user_id: int, kind: str, amount: int, text: str, days_ago: int, booking_id: int | None = None) -> None:
        created = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat(timespec="seconds")
        con.execute("insert into entries (user_id, kind, amount_cents, text, booking_id, created_at) values (?, ?, ?, ?, ?, ?)",
                    (user_id, kind, amount, text, booking_id, created))

    for number, (role, email, name) in enumerate(USERS, 1):
        con.execute("insert into users (id, email, name, role, password_hash) values (?, ?, ?, ?, ?)",
                    (number, f"{email}@harbour.test", name, role, hash_password(f"Harbour-{role}-1")))
    con.executemany("insert into rooms (id, name, capacity, price_cents) values (?, ?, ?, ?)",
                    [(n, *r) for n, r in enumerate(ROOMS, 1)])
    for user_id in (1, 2):
        for days_ago, amount in ((40, 20000), (30, 20000), (20, 20000)):
            entry(user_id, "top_up", amount, "Top-up", days_ago)
    for week in range(8):
        entry(1, "extra", -250, "Locker, one week", 60 - 5 * week)
    for number, (room_id, user_id, offset, start, hours, status) in enumerate(BOOKINGS, 1):
        price = ROOMS[room_id - 1][2] * hours
        con.execute("insert into bookings (id, room_id, user_id, day, start_hour, hours, price_cents, status, created_at) "
                    "values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (number, room_id, user_id, str(today() + timedelta(days=offset)), start, hours, price, status, now()))
        entry(user_id, "booking", -price, ROOMS[room_id - 1][0], max(0, 2 - offset), number)
        for booking_id, amount, text in EXTRAS:
            if booking_id == number:
                entry(user_id, "extra", -amount, text, -offset, number)
        if status == "cancelled":
            entry(user_id, "refund", price, f"Cancelled: {ROOMS[room_id - 1][0]}", 4, number)
    con.execute("update users set balance_cents = (select coalesce(sum(amount_cents), 0) from entries where user_id = users.id)")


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
