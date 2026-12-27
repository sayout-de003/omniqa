import sqlite3

from .db import now


class OrderError(Exception):
    pass


def place(db: sqlite3.Connection, user_id: int, product_id: int, quantity: int, note: str = "") -> int:
    product = db.execute("select * from products where id = ?", (product_id,)).fetchone()
    if product is None:
        raise OrderError("Choose a product.")
    if quantity > product["stock"]:
        raise OrderError(f"Only {product['stock']} in stock.")
    taken = db.execute("update products set stock = stock - ? where id = ? and stock >= ?", (quantity, product_id, quantity))
    if taken.rowcount == 0:
        db.rollback()
        raise OrderError("Someone else has just ordered the last items.")
    cur = db.execute(
        "insert into orders (user_id, product_id, product_name, quantity, total_cents, note, created_at) "
        "values (?, ?, ?, ?, ?, ?, ?)",
        (user_id, product_id, product["name"], quantity, product["price_cents"] * quantity, note.strip(), now()))
    db.commit()
    return cur.lastrowid


def cancel(db: sqlite3.Connection, order: sqlite3.Row) -> None:
    if order["status"] != "placed":
        raise OrderError(f"This order is already {order['status']}.")
    db.execute("update orders set status = 'cancelled' where id = ?", (order["id"],))
    db.execute("update products set stock = stock + ? where id = ?", (order["quantity"], order["product_id"]))
    db.commit()


def ship(db: sqlite3.Connection, order: sqlite3.Row) -> None:
    if order["status"] != "placed":
        raise OrderError(f"This order is already {order['status']}.")
    db.execute("update orders set status = 'shipped' where id = ?", (order["id"],))
    db.commit()
