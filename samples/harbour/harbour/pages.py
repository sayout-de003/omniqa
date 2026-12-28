import re
import secrets
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Form, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from . import desk
from .auth import COOKIE, Db, Guest, Manager, Staff, User, sign_in, sign_out
from .db import today

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(Path(__file__).parent / "templates")


def long_day(value: str) -> str:
    d = date.fromisoformat(value[:10])
    return f"{d.day} {d:%B %Y}"


templates.env.filters["money"] = desk.money
templates.env.filters["day"] = long_day
templates.env.filters["short_day"] = lambda value: f"{date.fromisoformat(value):%m/%d/%Y}"
templates.env.filters["entry_day"] = lambda value: f"{date.fromisoformat(value[:10]):%d.%m.%y}"
templates.env.filters["status"] = lambda value: value.replace("_", " ")

Id = Annotated[int, PathParam(ge=1, le=2**53)]
Text = Annotated[str, Form()]
NOTICES = {
    "booked": "Your booking is confirmed.", "cancelled": "The booking was cancelled. The refund is on the statement.",
    "checked-in": "The member is checked in.", "completed": "The booking is completed.", "extra": "The extra was added.",
    "topped-up": "Your balance was topped up.", "price": "The new price applies to new bookings.",
}


def render(request: Request, name: str, user: sqlite3.Row | None, status: int = 200, **data):
    notice = NOTICES.get(request.query_params.get("notice", ""), "")
    return templates.TemplateResponse(request, name, {"user": user, "notice": notice, "key": secrets.token_urlsafe(16), **data},
                                      status)


def go(path: str, notice: str = "") -> RedirectResponse:
    return RedirectResponse(f"{path}?notice={notice}" if notice else path, 303)


def to_int(value: str) -> int | None:
    try:
        n = int(value)
    except ValueError:
        return None
    return n if abs(n) <= 1_000_000 else None


def to_cents(value: str) -> int | None:
    match = re.fullmatch(r"(\d{1,6})(?:\.(\d{1,2}))?", value.strip(), re.ASCII)
    return int(match[1]) * 100 + int((match[2] or "").ljust(2, "0")) if match else None


def to_day(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


# ---- account ----
@router.get("/")
def home(user: Guest):
    return go("/dashboard" if user else "/login")


@router.get("/login")
def login_page(request: Request, user: Guest):
    return go("/dashboard") if user else render(request, "login.html", None, email="")


@router.post("/login")
def login(request: Request, db: Db, email: Text = "", password: Text = ""):
    token = sign_in(db, email, password)
    if token is None:
        return render(request, "login.html", None, 401, email=email, error="Wrong email or password.")
    response = go("/dashboard")
    response.set_cookie(COOKIE, token, httponly=True, samesite="lax", max_age=7 * 86400)
    return response


@router.post("/logout")
def logout(request: Request, db: Db):
    sign_out(db, request.cookies.get(COOKIE, ""))
    response = go("/login")
    response.delete_cookie(COOKIE, httponly=True, samesite="lax")
    return response


@router.get("/help")
def help_page(request: Request, user: Guest):
    return render(request, "help.html", user)


@router.get("/dashboard")
def dashboard(request: Request, user: User, db: Db):
    rows = db.execute(
        "select b.*, r.name as room from bookings b join rooms r on r.id = b.room_id where b.user_id = ? and b.day >= ? "
        "and b.status in ('confirmed', 'checked_in') order by b.day, b.start_hour", (user["id"], str(today()))).fetchall()
    return render(request, "dashboard.html", user, rows=rows)


# ---- rooms ----
@router.get("/rooms")
def rooms(request: Request, user: User, db: Db):
    return render(request, "rooms.html", user, rows=db.execute("select * from rooms order by name").fetchall())


def show_room(request: Request, user: sqlite3.Row, db: sqlite3.Connection, room_id: int, day: date, form: dict | None = None,
              error: str = "", status: int = 200):
    room = desk.find_room(db, room_id)
    return render(request, "room.html", user, status, r=room, day=str(day), hours=desk.free_hours(db, room_id, day),
                  form=form or {"hours": 1}, error=error, first=str(today()),
                  last=str(today() + timedelta(days=desk.DAYS_AHEAD)))


@router.get("/rooms/{room_id}")
def room_page(request: Request, room_id: Id, user: User, db: Db, day: Annotated[str, Query(max_length=20)] = ""):
    chosen = to_day(day) if day else today() + timedelta(days=1)
    if chosen is None:
        return show_room(request, user, db, room_id, today() + timedelta(days=1), error="Choose a valid day.", status=422)
    return show_room(request, user, db, room_id, chosen)


@router.post("/rooms/{room_id}/book")
def book(request: Request, room_id: Id, user: User, db: Db, day: Text = "", start_hour: Text = "", hours: Text = ""):
    chosen, start, count = to_day(day), to_int(start_hour), to_int(hours)
    if chosen is None or start is None or count is None:
        return show_room(request, user, db, room_id, chosen or today() + timedelta(days=1),
                         {"start_hour": start, "hours": count}, "Choose a day, a start and the number of hours.", 422)
    try:
        booking_id = desk.book(db, user, room_id, chosen, start, count)
    except desk.DeskError as e:
        return show_room(request, user, db, room_id, chosen, {"start_hour": start, "hours": count}, str(e), e.status)
    return go(f"/bookings/{booking_id}", "booked")


@router.post("/rooms/{room_id}/price")
def change_price(request: Request, room_id: Id, user: Manager, db: Db, price: Text = ""):
    desk.find_room(db, room_id)
    cents = to_cents(price)
    if not cents or cents > 50000:
        return show_room(request, user, db, room_id, today() + timedelta(days=1),
                         error="Enter a price for one hour up to 500.00, such as 12.50.", status=422)
    db.execute("update rooms set price_cents = ? where id = ?", (cents, room_id))
    db.commit()
    return go(f"/rooms/{room_id}", "price")


# ---- bookings ----
@router.get("/bookings")
def bookings(request: Request, user: User, db: Db):
    sql = ("select b.*, r.name as room, u.name as member from bookings b join rooms r on r.id = b.room_id "
           "join users u on u.id = b.user_id")
    if user["role"] == "member":
        rows = db.execute(f"{sql} where b.user_id = ? order by b.day desc, b.start_hour desc limit 100", (user["id"],))
    else:
        rows = db.execute(f"{sql} order by b.day desc, b.start_hour desc limit 100")
    return render(request, "bookings.html", user, rows=rows.fetchall())


def show_booking(request: Request, user: sqlite3.Row, db: sqlite3.Connection, booking_id: int, error: str = "", status: int = 200):
    b = desk.find_booking(db, user, booking_id)
    extras = db.execute("select * from entries where booking_id = ? and kind = 'extra' order by id", (booking_id,)).fetchall()
    return render(request, "booking.html", user, status, b=b, extras=extras, error=error, refund=desk.refund_for(b),
                  can_cancel=b["status"] == "confirmed" and desk.start_of(b).isoformat() > desk.now())


@router.get("/bookings/{booking_id}")
def booking(request: Request, booking_id: Id, user: User, db: Db):
    return show_booking(request, user, db, booking_id)


@router.post("/bookings/{booking_id}/cancel")
def cancel_booking(request: Request, booking_id: Id, user: User, db: Db):
    b = desk.find_booking(db, user, booking_id)
    try:
        desk.cancel(db, b)
    except desk.DeskError as e:
        return show_booking(request, user, db, booking_id, str(e), e.status)
    return go(f"/bookings/{booking_id}", "cancelled")


@router.post("/bookings/{booking_id}/check-in")
def check_in(booking_id: Id, user: Staff, db: Db):
    desk.move_on(db, desk.find_booking(db, user, booking_id), "confirmed", "checked_in")
    return go(f"/bookings/{booking_id}", "checked-in")


@router.post("/bookings/{booking_id}/complete")
def complete(booking_id: Id, user: Staff, db: Db):
    desk.move_on(db, desk.find_booking(db, user, booking_id), "checked_in", "completed")
    return go(f"/bookings/{booking_id}", "completed")


@router.post("/bookings/{booking_id}/extras")
def add_extra(request: Request, booking_id: Id, user: Staff, db: Db, text: Text = "", amount: Text = "", key: Text = ""):
    b = desk.find_booking(db, user, booking_id)
    try:
        desk.add_extra(db, b, to_cents(amount) or 0, text.strip()[:100], key[:40] or None)
    except desk.DeskError as e:
        return show_booking(request, user, db, booking_id, str(e), e.status)
    return go(f"/bookings/{booking_id}", "extra")


# ---- money ----
def show_account(request: Request, user: sqlite3.Row, db: sqlite3.Connection, page: int = 1, error: str = "", status: int = 200):
    return render(request, "account.html", user, status, s=desk.statement(db, user["id"], page), error=error)


@router.get("/account")
def account(request: Request, user: User, db: Db, page: Annotated[int, Query(ge=1, le=100_000)] = 1):
    return show_account(request, user, db, page)


@router.post("/account/top-up")
def top_up(request: Request, user: User, db: Db, amount: Text = "", key: Text = ""):
    try:
        desk.top_up(db, user["id"], to_cents(amount) or 0, key[:40] or None)
    except desk.DeskError as e:
        return show_account(request, user, db, error=str(e), status=e.status)
    return go("/account", "topped-up")


@router.get("/transfers")
def transfers(request: Request, user: User):
    return render(request, "transfers.html", user, form={}, error="")


@router.post("/transfers")
def send(request: Request, user: User, db: Db, email: Text = "", amount: Text = "", note: Text = "", key: Text = ""):
    form = {"email": email, "amount": amount, "note": note}
    cents = to_cents(amount)
    if cents is None:
        return render(request, "transfers.html", user, 422, form=form, error="Enter an amount such as 12.50.")
    try:
        desk.transfer(db, user, email, cents, note.strip()[:100], key[:40] or None)
    except desk.DeskError as e:
        return render(request, "transfers.html", user, e.status, form=form, error=str(e))
    return go("/transfers")


# ---- reports ----
@router.get("/reports/rooms")
def room_report(request: Request, user: Manager, db: Db):
    rows = desk.room_report(db)
    return render(request, "report.html", user, rows=rows, totals={k: sum(r[k] for r in rows)
                                                                   for k in ("bookings", "hours", "income_cents")})
