import sqlite3
from dataclasses import dataclass

from . import payments
from .db import now, today

MAX_QUANTITY = 20
FREE_SHIPPING_FROM = 5000
SHIPPING = 490
NEXT_STATUS = {"paid": "packed", "packed": "shipped", "shipped": "delivered"}
CANCELLABLE = ("paid", "packed")


class ShopError(Exception):
    pass


@dataclass
class Cart:
    lines: list[sqlite3.Row]
    coupon: str | None
    subtotal: int
    discount: int
    shipping: int
    total: int


def money(cents: int) -> str:
    return f"€{cents / 100:,.2f}"


# ---- cart ----
def usable_coupon(db: sqlite3.Connection, user_id: int, code: str, subtotal: int) -> sqlite3.Row:
    coupon = db.execute("select * from coupons where code = ?", (code.strip().upper(),)).fetchone()
    if coupon is None:
        raise ShopError("We do not know this coupon code. Check the spelling.")
    if coupon["expires_on"] < str(today()):
        raise ShopError(f"The coupon {coupon['code']} has expired.")
    if subtotal < coupon["min_subtotal_cents"]:
        raise ShopError(f"The coupon {coupon['code']} needs items worth at least {money(coupon['min_subtotal_cents'])}.")
    if db.execute("select 1 from orders where user_id = ? and coupon_code = ? and status != 'cancelled'",
                  (user_id, coupon["code"])).fetchone():
        raise ShopError(f"You have already used the coupon {coupon['code']}. Each customer can use it once.")
    return coupon


def discount_for(coupon: sqlite3.Row, subtotal: int) -> int:
    if coupon["kind"] == "percent":
        return (subtotal * coupon["value"] + 50) // 100
    return min(coupon["value"], subtotal)


def cart_lines(db: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "select p.id, p.name, p.price_cents, p.stock, c.quantity, p.price_cents * c.quantity as line_cents "
        "from cart_items c join products p on p.id = c.product_id where c.user_id = ? order by p.name", (user_id,)).fetchall()


def get_cart(db: sqlite3.Connection, user_id: int) -> Cart:
    lines = cart_lines(db, user_id)
    subtotal = sum(x["line_cents"] for x in lines)
    chosen = db.execute("select coupon_code from carts where user_id = ?", (user_id,)).fetchone()
    code, discount = None, 0
    if chosen and lines:
        coupon = db.execute("select * from coupons where code = ?", (chosen["coupon_code"],)).fetchone()
        code, discount = coupon["code"], discount_for(coupon, subtotal)
    shipping = 0 if not lines or subtotal >= FREE_SHIPPING_FROM else SHIPPING
    return Cart(lines, code, subtotal, discount, shipping, subtotal - discount + shipping)


def set_quantity(db: sqlite3.Connection, user_id: int, product_id: int, quantity: int) -> None:
    product = db.execute("select * from products where id = ? and active = 1", (product_id,)).fetchone()
    if product is None:
        raise ShopError("This product is not available.")
    if quantity > product["stock"]:
        raise ShopError(f"Only {product['stock']} of {product['name']} in stock.")
    db.execute("insert into cart_items (user_id, product_id, quantity) values (?, ?, ?) "
               "on conflict (user_id, product_id) do update set quantity = excluded.quantity", (user_id, product_id, quantity))
    db.commit()


def add(db: sqlite3.Connection, user_id: int, product_id: int, quantity: int) -> None:
    """Adds to what is in the cart, up to the stock and the limit per product."""
    product = db.execute("select * from products where id = ? and active = 1", (product_id,)).fetchone()
    if product is None or product["stock"] < 1:
        raise ShopError("This product is not available.")
    row = db.execute("select quantity from cart_items where user_id = ? and product_id = ?", (user_id, product_id)).fetchone()
    held = row["quantity"] if row else 0
    set_quantity(db, user_id, product_id, min(held + quantity, product["stock"], MAX_QUANTITY))


def remove(db: sqlite3.Connection, user_id: int, product_id: int) -> None:
    db.execute("delete from cart_items where user_id = ? and product_id = ?", (user_id, product_id))
    db.commit()


def apply_coupon(db: sqlite3.Connection, user_id: int, code: str) -> None:
    subtotal = sum(x["line_cents"] for x in cart_lines(db, user_id))
    if not subtotal:
        raise ShopError("Add something to your cart first.")
    coupon = usable_coupon(db, user_id, code, subtotal)
    db.execute("insert into carts (user_id, coupon_code) values (?, ?) "
               "on conflict (user_id) do update set coupon_code = excluded.coupon_code", (user_id, coupon["code"]))
    db.commit()


def drop_coupon(db: sqlite3.Connection, user_id: int) -> None:
    db.execute("delete from carts where user_id = ?", (user_id,))
    db.commit()


# ---- orders ----
def insert_order(db: sqlite3.Connection, user_id: int, cart: Cart, name: str, address: str, card: str) -> int:
    order_id = db.execute(
        "insert into orders (user_id, status, coupon_code, subtotal_cents, discount_cents, shipping_cents, total_cents, "
        "name, address, card_last4, created_at) values (?, 'paid', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, cart.coupon, cart.subtotal, cart.discount, cart.shipping, cart.total, name, address,
         card.replace(" ", "")[-4:], now())).lastrowid
    db.executemany("insert into order_lines (order_id, product_id, name, quantity, price_cents) values (?, ?, ?, ?, ?)",
                   [(order_id, x["id"], x["name"], x["quantity"], x["price_cents"]) for x in cart.lines])
    return order_id


def record_payment(db: sqlite3.Connection, order_id: int, kind: str, amount: int, reference: str) -> None:
    db.execute("insert into payments (order_id, kind, amount_cents, reference, created_at) values (?, ?, ?, ?, ?)",
               (order_id, kind, amount, reference, now()))


def checkout(db: sqlite3.Connection, user_id: int, name: str, address: str, card: str) -> int:
    cart = get_cart(db, user_id)
    if not cart.lines:
        raise ShopError("Your cart is empty.")
    for x in cart.lines:
        if x["quantity"] > x["stock"]:
            raise ShopError(f"Only {x['stock']} of {x['name']} in stock. Change the quantity in your cart.")
    reference = payments.charge(card, cart.total)
    order_id = insert_order(db, user_id, cart, name, address, card)
    record_payment(db, order_id, "charge", cart.total, reference)
    for x in cart.lines:
        db.execute("update products set stock = stock - ?, version = version + 1 where id = ?", (x["quantity"], x["id"]))
    db.execute("delete from cart_items where user_id = ?", (user_id,))
    db.execute("delete from carts where user_id = ?", (user_id,))
    db.commit()
    return order_id


def cancel(db: sqlite3.Connection, order: sqlite3.Row) -> None:
    done = db.execute("update orders set status = 'cancelled', refunded_cents = total_cents where id = ? "
                      "and status != 'cancelled'", (order["id"],))
    if not done.rowcount:
        db.rollback()
        raise ShopError("This order is already cancelled.")
    line = db.execute("select product_id, quantity from order_lines where order_id = ?", (order["id"],)).fetchone()
    db.execute("update products set stock = stock + ?, version = version + 1 where id = ?", (line["quantity"], line["product_id"]))
    record_payment(db, order["id"], "refund", order["total_cents"], payments.refund(order["total_cents"]))
    db.commit()


def advance(db: sqlite3.Connection, order: sqlite3.Row) -> str:
    status = NEXT_STATUS.get(order["status"])
    if status is None or not db.execute("update orders set status = ? where id = ? and status = ?",
                                        (status, order["id"], order["status"])).rowcount:
        raise ShopError(f"This order is {order['status']}. There is no next step.")
    db.commit()
    return status


def refund(db: sqlite3.Connection, order: sqlite3.Row, amount: int) -> None:
    if order["status"] != "delivered":
        raise ShopError("Only a delivered order can be refunded.")
    if amount < 1:
        raise ShopError("Enter an amount above zero.")
    if amount > order["total_cents"]:
        raise ShopError(f"At most {money(order['total_cents'])} can be refunded.")
    done = db.execute("update orders set refunded_cents = refunded_cents + :amount, "
                      "status = case when refunded_cents + :amount >= total_cents then 'refunded' else status end "
                      "where id = :id and status = 'delivered'", {"amount": amount, "id": order["id"]})
    if not done.rowcount:
        db.rollback()
        raise ShopError("This order is already refunded.")
    record_payment(db, order["id"], "refund", amount, payments.refund(amount))
    db.commit()


def sales(db: sqlite3.Connection) -> dict[str, int]:
    row = db.execute("select count(*) as orders, coalesce(sum(total_cents), 0) as revenue, "
                     "coalesce(sum(case when status != 'cancelled' then refunded_cents end), 0) as refunds "
                     "from orders").fetchone()
    return {"orders": row["orders"], "revenue_cents": row["revenue"], "refunds_cents": row["refunds"],
            "net_cents": row["revenue"] - row["refunds"]}
