import sqlite3
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel, Field

from . import payments, shop
from .auth import Db, Manager, Staff, User, sign_in

router = APIRouter(prefix="/api")
Id = Annotated[int, Path(ge=1, le=2**53)]


class Credentials(BaseModel):
    email: str
    password: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    id: int
    email: str
    name: str
    role: str


class ProductOut(BaseModel):
    id: int
    sku: str
    name: str
    description: str
    price_cents: int
    stock: int


class QuantityIn(BaseModel):
    quantity: int = Field(le=shop.MAX_QUANTITY)


class CouponIn(BaseModel):
    code: str = Field(min_length=1, max_length=30)


class CartLine(BaseModel):
    product_id: int
    name: str
    quantity: int
    price_cents: int
    line_cents: int


class CartOut(BaseModel):
    items: list[CartLine]
    coupon: str | None
    subtotal_cents: int
    discount_cents: int
    shipping_cents: int
    total_cents: int


class CheckoutIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    address: str = Field(min_length=1, max_length=300)
    card: str = Field(description="16 digits", max_length=30)


class OrderLine(BaseModel):
    product_id: int
    name: str
    quantity: int
    price_cents: int


class OrderOut(BaseModel):
    id: int
    status: str
    coupon: str | None
    subtotal_cents: int
    discount_cents: int
    shipping_cents: int
    total_cents: int
    refunded_cents: int
    created_at: str
    items: list[OrderLine]


class RefundIn(BaseModel):
    amount_cents: int = Field(ge=1, le=10_000_000)


class SalesOut(BaseModel):
    orders: int
    revenue_cents: int
    refunds_cents: int
    net_cents: int


def product_out(row: sqlite3.Row) -> ProductOut:
    return ProductOut(**{k: row[k] for k in ProductOut.model_fields})


def cart_out(db: sqlite3.Connection, user_id: int) -> CartOut:
    cart = shop.get_cart(db, user_id)
    return CartOut(items=[CartLine(product_id=x["id"], **{k: x[k] for k in ("name", "quantity", "price_cents", "line_cents")})
                          for x in cart.lines],
                   coupon=cart.coupon, subtotal_cents=cart.subtotal, discount_cents=cart.discount,
                   shipping_cents=cart.shipping, total_cents=cart.total)


def order_out(db: sqlite3.Connection, row: sqlite3.Row) -> OrderOut:
    lines = db.execute("select * from order_lines where order_id = ? order by id", (row["id"],)).fetchall()
    return OrderOut(**{k: row[k] for k in OrderOut.model_fields if k not in ("items", "coupon")}, coupon=row["coupon_code"],
                    items=[OrderLine(**{k: x[k] for k in OrderLine.model_fields}) for x in lines])


def visible_order(db: sqlite3.Connection, order_id: int, user: sqlite3.Row) -> sqlite3.Row:
    row = db.execute("select * from orders where id = ?", (order_id,)).fetchone()
    if row is None or (user["role"] == "customer" and row["user_id"] != user["id"]):
        raise HTTPException(404, "Not found")
    return row


@router.post("/token")
def create_token(body: Credentials, db: Db) -> Token:
    token = sign_in(db, body.email, body.password)
    if token is None:
        raise HTTPException(401, "Wrong email or password")
    return Token(access_token=token)


@router.get("/me")
def me(user: User) -> UserOut:
    return UserOut(**{k: user[k] for k in UserOut.model_fields})


@router.get("/products")
def list_products(db: Db, q: Annotated[str, Query(max_length=100)] = "") -> list[ProductOut]:
    rows = db.execute("select * from products where active = 1 and instr(lower(name), lower(?)) order by name", (q,))
    return [product_out(r) for r in (rows if q else db.execute("select * from products where active = 1 order by name"))]


@router.get("/products/{product_id}")
def get_product(product_id: Id, db: Db) -> ProductOut:
    row = db.execute("select * from products where id = ? and active = 1", (product_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Not found")
    return product_out(row)


@router.get("/cart")
def get_cart(user: User, db: Db) -> CartOut:
    return cart_out(db, user["id"])


@router.put("/cart/items/{product_id}")
def put_item(product_id: Id, body: QuantityIn, user: User, db: Db) -> CartOut:
    """Sets the quantity of one product in the cart."""
    try:
        shop.set_quantity(db, user["id"], product_id, body.quantity)
    except shop.ShopError as e:
        raise HTTPException(422, str(e)) from None
    return cart_out(db, user["id"])


@router.delete("/cart/items/{product_id}")
def delete_item(product_id: Id, user: User, db: Db) -> CartOut:
    shop.remove(db, user["id"], product_id)
    return cart_out(db, user["id"])


@router.post("/cart/coupon")
def apply_coupon(body: CouponIn, user: User, db: Db) -> CartOut:
    try:
        shop.apply_coupon(db, user["id"], body.code)
    except shop.ShopError as e:
        raise HTTPException(422, str(e)) from None
    return cart_out(db, user["id"])


@router.post("/checkout", status_code=201)
def checkout(body: CheckoutIn, user: User, db: Db) -> OrderOut:
    """Pays for the cart and turns it into an order."""
    if not payments.valid_card(body.card):
        raise HTTPException(422, "A card number has 16 digits")
    try:
        order_id = shop.checkout(db, user["id"], body.name, body.address, body.card)
    except shop.ShopError as e:
        raise HTTPException(409, str(e)) from None
    except payments.Declined:
        raise HTTPException(402, "The card was declined. Nothing was charged") from None
    return order_out(db, visible_order(db, order_id, user))


@router.get("/orders")
def list_orders(user: User, db: Db) -> list[OrderOut]:
    if user["role"] == "customer":
        rows = db.execute("select * from orders where user_id = ? order by id desc limit 100", (user["id"],))
    else:
        rows = db.execute("select * from orders order by id desc limit 100")
    return [order_out(db, r) for r in rows.fetchall()]


@router.get("/orders/{order_id}")
def get_order(order_id: Id, user: User, db: Db) -> OrderOut:
    return order_out(db, visible_order(db, order_id, user))


@router.post("/orders/{order_id}/cancel")
def cancel_order(order_id: Id, user: User, db: Db) -> OrderOut:
    """Possible until the order is shipped. Refunds the payment and returns the items to stock."""
    try:
        shop.cancel(db, visible_order(db, order_id, user))
    except shop.ShopError as e:
        raise HTTPException(409, str(e)) from None
    return order_out(db, visible_order(db, order_id, user))


@router.post("/orders/{order_id}/advance")
def advance_order(order_id: Id, user: Staff, db: Db) -> OrderOut:
    """Moves the order one step: paid, packed, shipped, delivered."""
    try:
        shop.advance(db, visible_order(db, order_id, user))
    except shop.ShopError as e:
        raise HTTPException(409, str(e)) from None
    return order_out(db, visible_order(db, order_id, user))


@router.post("/orders/{order_id}/refunds", status_code=201)
def refund_order(order_id: Id, body: RefundIn, user: Staff, db: Db) -> OrderOut:
    """Refunds a part of a delivered order. All refunds together never exceed the total."""
    try:
        shop.refund(db, visible_order(db, order_id, user), body.amount_cents)
    except shop.ShopError as e:
        raise HTTPException(409, str(e)) from None
    return order_out(db, visible_order(db, order_id, user))


@router.get("/reports/sales")
def sales_report(user: Manager, db: Db) -> SalesOut:
    """Revenue of all orders that were not cancelled, and what was refunded of it."""
    return SalesOut(**shop.sales(db))
