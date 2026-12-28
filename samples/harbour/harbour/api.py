import sqlite3
from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel, Field

from . import desk
from .auth import Db, Manager, Staff, User, sign_in

router = APIRouter(prefix="/api")
Id = Annotated[int, Path(ge=1, le=2**53)]


class Credentials(BaseModel):
    email: str
    password: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class Me(BaseModel):
    id: int
    email: str
    name: str
    role: str
    balance_cents: int


class RoomOut(BaseModel):
    id: int
    name: str
    capacity: int
    price_cents: int = Field(description="For one hour")


class HourOut(BaseModel):
    hour: int
    free: bool


class BookingIn(BaseModel):
    room_id: int = Field(ge=1, le=2**53)
    day: date
    start_hour: int = Field(ge=desk.OPENS, lt=desk.CLOSES)
    hours: int = Field(1, ge=1, le=desk.MAX_HOURS)


class BookingOut(BaseModel):
    id: int
    room_id: int
    user_id: int
    day: date
    start_hour: int
    hours: int
    price_cents: int
    status: str


class ExtraIn(BaseModel):
    text: str = Field(min_length=1, max_length=100)
    amount_cents: int = Field(ge=1, le=10000)


class TopUpIn(BaseModel):
    amount_cents: int = Field(ge=1000, le=20000)


class TransferIn(BaseModel):
    email: str = Field(max_length=200)
    amount_cents: int = Field(ge=100, le=desk.DAILY_LIMIT)
    note: str = Field("", max_length=100)


class TransferOut(BaseModel):
    recipient: str
    amount_cents: int
    balance_cents: int


class EntryOut(BaseModel):
    id: int
    kind: str
    amount_cents: int
    text: str
    booking_id: int | None
    created_at: str


class StatementOut(BaseModel):
    balance_cents: int
    spent_cents: int
    page: int
    pages: int
    entries: list[EntryOut]


class RoomReport(BaseModel):
    id: int
    name: str
    bookings: int
    hours: int
    income_cents: int


def out(model: type[BaseModel], row: sqlite3.Row):
    return model(**{k: row[k] for k in model.model_fields})


def statement_out(db: sqlite3.Connection, user_id: int, page: int) -> StatementOut:
    s = desk.statement(db, user_id, page)
    return StatementOut(balance_cents=s["balance"], spent_cents=s["spent"], page=s["page"], pages=s["pages"],
                        entries=[out(EntryOut, r) for r in s["rows"]])


@router.post("/token")
def create_token(body: Credentials, db: Db) -> Token:
    token = sign_in(db, body.email, body.password)
    if token is None:
        raise HTTPException(401, "Wrong email or password")
    return Token(access_token=token)


@router.get("/me")
def me(user: User) -> Me:
    return out(Me, user)


@router.get("/rooms")
def list_rooms(user: User, db: Db) -> list[RoomOut]:
    return [out(RoomOut, r) for r in db.execute("select * from rooms order by name")]


@router.get("/rooms/{room_id}/availability")
def availability(room_id: Id, user: User, db: Db,
                 day: Annotated[str, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")]) -> list[HourOut]:
    """Every opening hour of a day, written as YYYY-MM-DD."""
    desk.find_room(db, room_id)
    return [HourOut(**h) for h in desk.free_hours(db, room_id, date.fromisoformat(day))]


@router.get("/bookings")
def list_bookings(user: User, db: Db) -> list[BookingOut]:
    if user["role"] == "member":
        rows = db.execute("select * from bookings where user_id = ? order by day desc, start_hour desc limit 100", (user["id"],))
    else:
        rows = db.execute("select * from bookings order by day desc, start_hour desc limit 100")
    return [out(BookingOut, r) for r in rows]


@router.post("/bookings", status_code=201)
def create_booking(body: BookingIn, user: User, db: Db) -> BookingOut:
    """Books a room and pays from the balance."""
    booking_id = desk.book(db, user, body.room_id, body.day, body.start_hour, body.hours)
    return out(BookingOut, desk.find_booking(db, user, booking_id))


@router.get("/bookings/{booking_id}")
def get_booking(booking_id: Id, user: User, db: Db) -> BookingOut:
    return out(BookingOut, desk.find_booking(db, user, booking_id))


@router.post("/bookings/{booking_id}/cancel")
def cancel_booking(booking_id: Id, user: User, db: Db) -> BookingOut:
    """Only a confirmed booking that has not started. Refunds the price, or half of it in the last 24 hours."""
    desk.cancel(db, desk.find_booking(db, user, booking_id))
    return out(BookingOut, desk.find_booking(db, user, booking_id))


@router.post("/bookings/{booking_id}/check-in")
def check_in(booking_id: Id, user: Staff, db: Db) -> BookingOut:
    desk.move_on(db, desk.find_booking(db, user, booking_id), "confirmed", "checked_in")
    return out(BookingOut, desk.find_booking(db, user, booking_id))


@router.post("/bookings/{booking_id}/complete")
def complete(booking_id: Id, user: Staff, db: Db) -> BookingOut:
    desk.move_on(db, desk.find_booking(db, user, booking_id), "checked_in", "completed")
    return out(BookingOut, desk.find_booking(db, user, booking_id))


@router.post("/bookings/{booking_id}/extras", status_code=201)
def add_extra(booking_id: Id, body: ExtraIn, user: Staff, db: Db) -> BookingOut:
    """Charges something that was used with the booking. The price of the booking stays the same."""
    desk.add_extra(db, desk.find_booking(db, user, booking_id), body.amount_cents, body.text.strip())
    return out(BookingOut, desk.find_booking(db, user, booking_id))


@router.get("/accounts/{user_id}/entries")
def account_entries(user_id: Id, user: User, db: Db, page: Annotated[int, Query(ge=1, le=100_000)] = 1) -> StatementOut:
    """The statement of an account. Members read their own, the front desk reads all."""
    if not db.execute("select 1 from users where id = ?", (user_id,)).fetchone():
        raise HTTPException(404, "Not found")
    return statement_out(db, user_id, page)


@router.post("/top-ups", status_code=201)
def top_up(body: TopUpIn, user: User, db: Db) -> StatementOut:
    desk.top_up(db, user["id"], body.amount_cents)
    return statement_out(db, user["id"], 1)


@router.post("/transfers", status_code=201)
def create_transfer(body: TransferIn, user: User, db: Db) -> TransferOut:
    """Every request is a transfer of its own."""
    recipient = desk.transfer(db, user, body.email, body.amount_cents, body.note.strip())
    balance = db.execute("select balance_cents from users where id = ?", (user["id"],)).fetchone()[0]
    return TransferOut(recipient=recipient, amount_cents=body.amount_cents, balance_cents=balance)


@router.get("/reports/rooms")
def room_report(user: Manager, db: Db) -> list[RoomReport]:
    """Bookings that were not cancelled, their hours and their income with extras."""
    return [out(RoomReport, r) for r in desk.room_report(db)]
