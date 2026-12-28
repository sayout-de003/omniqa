import sqlite3
from datetime import UTC, date, datetime, time, timedelta

from . import partners
from .db import now, today

OPENS, CLOSES = 8, 22
MAX_HOURS = 4
DAYS_AHEAD = 30
LATE_HOURS = 24
DAILY_LIMIT = 30000
PAGE_SIZE = 10


class DeskError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def money(cents: int) -> str:
    return f"{'-' if cents < 0 else ''}€{abs(cents) / 100:,.2f}"


def start_of(booking: sqlite3.Row) -> datetime:
    return datetime.combine(date.fromisoformat(booking["day"]), time(booking["start_hour"]), UTC)


# ---- money ----
def write_entry(db: sqlite3.Connection, user_id: int, kind: str, amount: int, text: str, booking_id: int | None = None,
                key: str | None = None) -> None:
    """A line of the statement. The database refuses a key that was used before."""
    db.execute("insert into entries (user_id, kind, amount_cents, text, booking_id, form_key, created_at) "
               "values (?, ?, ?, ?, ?, ?, ?)", (user_id, kind, amount, text, booking_id, key, now()))


def book_entry(db: sqlite3.Connection, user_id: int, kind: str, amount: int, text: str, booking_id: int | None = None,
               key: str | None = None) -> None:
    """Writes a line of the statement and moves the balance with it."""
    write_entry(db, user_id, kind, amount, text, booking_id, key)
    if not db.execute("update users set balance_cents = balance_cents + ? where id = ? and balance_cents + ? >= 0",
                      (amount, user_id, amount)).rowcount:
        db.rollback()
        raise DeskError("Your balance is too low. Top up your account first.")


def top_up(db: sqlite3.Connection, user_id: int, amount: int, key: str | None = None) -> None:
    if not 1000 <= amount <= 20000:
        raise DeskError("Top up between €10.00 and €200.00.", 422)
    try:
        book_entry(db, user_id, "top_up", amount, "Top-up", key=key)
    except sqlite3.IntegrityError:
        db.rollback()  # the same form was sent again
        return
    db.commit()


def transfer(db: sqlite3.Connection, sender: sqlite3.Row, email: str, amount: int, note: str, key: str | None = None) -> str:
    """Moves money to another member and returns the name of the recipient."""
    recipient = db.execute("select * from users where email = ? and role = 'member'", (email.strip().lower(),)).fetchone()
    if recipient is None:
        raise DeskError("We could not find a member with this email address.", 422)
    if amount < 100:
        raise DeskError("Send at least €1.00.", 422)
    if amount > DAILY_LIMIT:
        raise DeskError(f"You can send {money(DAILY_LIMIT)} a day.")
    if amount > sender["balance_cents"]:
        raise DeskError("Your balance is too low. Top up your account first.")
    partners.screen_transfer(sender["id"], recipient["id"], amount)
    try:
        write_entry(db, sender["id"], "transfer_out", -amount, f"To {recipient['name']}" + (f": {note}" if note else ""), key=key)
    except sqlite3.IntegrityError:
        db.rollback()  # the same form was sent again
        return recipient["name"]
    write_entry(db, recipient["id"], "transfer_in", amount, f"From {sender['name']}" + (f": {note}" if note else ""))
    db.execute("update users set balance_cents = ? where id = ?", (sender["balance_cents"] - amount, sender["id"]))
    db.execute("update users set balance_cents = ? where id = ?", (recipient["balance_cents"] + amount, recipient["id"]))
    db.commit()
    return recipient["name"]


def statement(db: sqlite3.Connection, user_id: int, page: int = 1) -> dict:
    """The newest entries first. `spent` is the sum of bookings and extras less refunds."""
    rows = db.execute("select * from entries where user_id = ? order by created_at desc, id desc limit ? offset ?",
                      (user_id, PAGE_SIZE, (page - 1) * PAGE_SIZE)).fetchall()
    total = db.execute("select count(*) from entries where user_id = ?", (user_id,)).fetchone()[0]
    spent = -sum(r["amount_cents"] for r in rows if r["kind"] in ("booking", "extra", "refund"))
    balance = db.execute("select balance_cents from users where id = ?", (user_id,)).fetchone()[0]
    return {"rows": rows, "page": page, "pages": max(1, -(-total // PAGE_SIZE)), "spent": spent, "balance": balance}


# ---- bookings ----
def find_room(db: sqlite3.Connection, room_id: int) -> sqlite3.Row:
    room = db.execute("select * from rooms where id = ?", (room_id,)).fetchone()
    if room is None:
        raise DeskError("We could not find this room.", 404)
    return room


def free_hours(db: sqlite3.Connection, room_id: int, day: date) -> list[dict]:
    taken = db.execute("select start_hour, hours from bookings where room_id = ? and day = ? and status != 'cancelled'",
                       (room_id, str(day))).fetchall()
    current = datetime.now(UTC)
    return [{"hour": hour, "free": datetime.combine(day, time(hour), UTC) > current
             and not any(b["start_hour"] <= hour < b["start_hour"] + b["hours"] for b in taken)}
            for hour in range(OPENS, CLOSES)]


def book(db: sqlite3.Connection, user: sqlite3.Row, room_id: int, day: date, start_hour: int, hours: int) -> int:
    room = find_room(db, room_id)
    if not 1 <= hours <= MAX_HOURS:
        raise DeskError(f"Book 1 to {MAX_HOURS} hours.", 422)
    if start_hour < OPENS or start_hour + hours > CLOSES:
        raise DeskError(f"We are open from {OPENS}:00 to {CLOSES}:00.", 422)
    if datetime.combine(day, time(start_hour), UTC) <= datetime.now(UTC):
        raise DeskError("Choose a time in the future.", 422)
    if day > today() + timedelta(days=DAYS_AHEAD):
        raise DeskError(f"You can book up to {DAYS_AHEAD} days ahead.", 422)
    db.execute("begin immediate")
    if db.execute("select 1 from bookings where room_id = ? and day = ? and status != 'cancelled' "
                  "and start_hour <= ? and start_hour + hours > ?", (room_id, str(day), start_hour, start_hour)).fetchone():
        db.rollback()
        raise DeskError("This time is already taken. Choose another one.")
    price = room["price_cents"] * hours
    booking_id = db.execute(
        "insert into bookings (room_id, user_id, day, start_hour, hours, price_cents, created_at) values (?, ?, ?, ?, ?, ?, ?)",
        (room_id, user["id"], str(day), start_hour, hours, price, now())).lastrowid
    book_entry(db, user["id"], "booking", -price, room["name"], booking_id)
    db.commit()
    return booking_id


def find_booking(db: sqlite3.Connection, user: sqlite3.Row, booking_id: int) -> sqlite3.Row:
    row = db.execute("select b.*, r.name as room, u.name as member from bookings b join rooms r on r.id = b.room_id "
                     "join users u on u.id = b.user_id where b.id = ?", (booking_id,)).fetchone()
    if row is None or (user["role"] == "member" and row["user_id"] != user["id"]):
        raise DeskError("We could not find this booking.", 404)
    return row


def refund_for(booking: sqlite3.Row) -> int:
    """The full price until 24 hours before the start, half of it later."""
    hours_left = (start_of(booking) - datetime.now(UTC)).total_seconds() / 60
    return booking["price_cents"] // 2 if hours_left < LATE_HOURS else booking["price_cents"]


def cancel(db: sqlite3.Connection, booking: sqlite3.Row) -> None:
    if booking["status"] == "cancelled":
        raise DeskError("This booking is already cancelled.")
    amount = refund_for(booking)
    partners.withdraw_door_code(booking["id"])
    db.execute("update bookings set status = 'cancelled' where id = ?", (booking["id"],))
    book_entry(db, booking["user_id"], "refund", amount, f"Cancelled: {booking['room']}", booking["id"])
    db.commit()


def move_on(db: sqlite3.Connection, booking: sqlite3.Row, source: str, target: str) -> None:
    if not db.execute("update bookings set status = ? where id = ? and status = ?",
                      (target, booking["id"], source)).rowcount:
        db.rollback()
        raise DeskError(f"This booking is {booking['status'].replace('_', ' ')}, so this is not possible.")
    db.commit()


def add_extra(db: sqlite3.Connection, booking: sqlite3.Row, amount: int, text: str, key: str | None = None) -> None:
    if booking["status"] not in ("confirmed", "checked_in"):
        raise DeskError("Extras can be added until the booking is completed.")
    if not 1 <= amount <= 10000 or not text:
        raise DeskError("Enter what the extra is and an amount up to €100.00.", 422)
    try:
        book_entry(db, booking["user_id"], "extra", -amount, text, booking["id"], key)
    except sqlite3.IntegrityError:
        db.rollback()  # the same form was sent again
        return
    db.commit()


def room_report(db: sqlite3.Connection) -> list[sqlite3.Row]:
    """Bookings that were not cancelled, their hours, and everything that was paid for them, extras included."""
    return db.execute(
        "select r.id, r.name, count(b.id) as bookings, coalesce(sum(b.hours), 0) as hours, "
        "coalesce(-sum(e.amount_cents), 0) as income_cents "
        "from rooms r left join bookings b on b.room_id = r.id and b.status != 'cancelled' "
        "left join entries e on e.booking_id = b.id group by r.id order by r.name").fetchall()
