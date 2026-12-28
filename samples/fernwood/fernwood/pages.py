import re
import sqlite3
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from . import payments, shop
from .auth import COOKIE, Db, Guest, Manager, Staff, User, sign_in, sign_out

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(Path(__file__).parent / "templates")
templates.env.filters["money"] = shop.money

Id = Annotated[int, PathParam(ge=1, le=2**53)]
Text = Annotated[str, Form()]
NOTICES = {
    "added": "Added to your cart.", "updated": "Your changes were saved.", "removed": "Removed from your cart.",
    "coupon": "Coupon applied.", "coupon-removed": "Coupon removed.", "ordered": "Thank you. Your order is placed.",
    "cancelled": "The order was cancelled and the payment refunded.", "advanced": "The order moved to the next step.",
    "refunded": "The refund was made.", "created": "The product was added.", "discontinued": "The product was discontinued.",
}


def render(request: Request, name: str, user: sqlite3.Row | None, status: int = 200, **data):
    notice = NOTICES.get(request.query_params.get("notice", ""), "")
    return templates.TemplateResponse(request, name, {"user": user, "notice": notice, **data}, status)


def go(path: str, notice: str = "") -> RedirectResponse:
    return RedirectResponse(f"{path}?notice={notice}" if notice else path, 303)


def row_or_404(db: sqlite3.Connection, table: str, id_: int) -> sqlite3.Row:
    row = db.execute(f"select * from {table} where id = ?", (id_,)).fetchone()
    if row is None:
        raise HTTPException(404, "Not Found")
    return row


def to_int(value: str) -> int | None:
    try:
        n = int(value)
    except ValueError:
        return None
    return n if abs(n) <= 1_000_000 else None


def to_cents(value: str) -> int | None:
    match = re.fullmatch(r"(\d{1,6})(?:\.(\d{1,2}))?", value.strip(), re.ASCII)
    return int(match[1]) * 100 + int((match[2] or "").ljust(2, "0")) if match else None


# ---- account ----
@router.get("/")
def home():
    return go("/products")


@router.get("/login")
def login_page(request: Request, user: Guest):
    return go("/products") if user else render(request, "login.html", None, email="")


@router.post("/login")
def login(request: Request, db: Db, email: Text = "", password: Text = ""):
    token = sign_in(db, email, password)
    if token is None:
        return render(request, "login.html", None, 401, email=email, error="Wrong email or password.")
    response = go("/products")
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


# ---- catalogue ----
@router.get("/products")
def products(request: Request, user: Guest, db: Db, q: Annotated[str, Query(max_length=100)] = ""):
    rows = db.execute("select * from products where active = 1 order by name").fetchall()
    found = [p for p in rows if q.strip().lower() in p["name"].lower()]
    return render(request, "products.html", user, rows=found, q=q)


@router.get("/products/{product_id}")
def product(request: Request, product_id: Id, user: Guest, db: Db):
    p = row_or_404(db, "products", product_id)
    if not p["active"]:
        raise HTTPException(404, "Not Found")
    return render(request, "product.html", user, p=p)


# ---- cart ----
def show_cart(request: Request, user: sqlite3.Row, db: sqlite3.Connection, error: str = "", status: int = 200, **data):
    return render(request, "cart.html", user, status, cart=shop.get_cart(db, user["id"]), error=error, **data)


@router.get("/cart")
def cart(request: Request, user: User, db: Db):
    return show_cart(request, user, db)


@router.post("/cart/add")
def add_to_cart(request: Request, user: User, db: Db, product_id: Text = "", quantity: Text = "1"):
    count = to_int(quantity)
    if count is None or not 1 <= count <= shop.MAX_QUANTITY:
        return show_cart(request, user, db, f"Enter a quantity from 1 to {shop.MAX_QUANTITY}.", 422)
    try:
        shop.add(db, user["id"], to_int(product_id) or 0, count)
    except shop.ShopError as e:
        return show_cart(request, user, db, str(e), 422)
    return go("/cart", "added")


@router.post("/cart/update")
def update_cart(request: Request, user: User, db: Db, product_id: Text = "", quantity: Text = ""):
    count = to_int(quantity)
    if count is None or not 1 <= count <= shop.MAX_QUANTITY:
        return show_cart(request, user, db, f"Enter a quantity from 1 to {shop.MAX_QUANTITY}.", 422)
    try:
        shop.set_quantity(db, user["id"], to_int(product_id) or 0, count)
    except shop.ShopError as e:
        return show_cart(request, user, db, str(e), 422)
    return go("/cart", "updated")


@router.post("/cart/remove")
def remove_from_cart(user: User, db: Db, product_id: Text = ""):
    shop.remove(db, user["id"], to_int(product_id) or 0)
    return go("/cart", "removed")


@router.post("/cart/coupon")
def apply_coupon(request: Request, user: User, db: Db, code: Text = ""):
    try:
        shop.apply_coupon(db, user["id"], code)
    except shop.ShopError as e:
        return show_cart(request, user, db, str(e), 422, code=code)
    return go("/cart", "coupon")


@router.post("/cart/coupon/remove")
def remove_coupon(user: User, db: Db):
    shop.drop_coupon(db, user["id"])
    return go("/cart", "coupon-removed")


# ---- checkout ----
def show_checkout(request: Request, user: sqlite3.Row, db: sqlite3.Connection, form: dict, errors: dict, status: int = 200):
    return render(request, "checkout.html", user, status, cart=shop.get_cart(db, user["id"]), form=form, errors=errors)


@router.get("/checkout")
def checkout_page(request: Request, user: User, db: Db):
    if not shop.cart_lines(db, user["id"]):
        return go("/cart")
    return show_checkout(request, user, db, {"name": user["name"]}, {})


@router.post("/checkout")
def checkout(request: Request, user: User, db: Db, name: Text = "", address: Text = "", card: Text = ""):
    form = {"name": name.strip()[:100], "address": address.strip()[:300]}
    errors = {}
    if not form["name"]:
        errors["name"] = "Enter the name of the recipient."
    if not form["address"]:
        errors["address"] = "Enter the delivery address."
    if not payments.valid_card(card):
        errors["card"] = "A card number has 16 digits."
    if errors:
        return show_checkout(request, user, db, form, errors, 422)
    try:
        order_id = shop.checkout(db, user["id"], form["name"], form["address"], card)
    except shop.ShopError as e:
        return show_cart(request, user, db, str(e), 409)
    except payments.Declined:
        return render(request, "payment.html", user, 402, code="402-17")
    return go(f"/orders/{order_id}", "ordered")


# ---- orders ----
def visible_order(db: sqlite3.Connection, order_id: int, user: sqlite3.Row) -> sqlite3.Row:
    order = row_or_404(db, "orders", order_id)
    if user["role"] == "customer" and order["user_id"] != user["id"]:
        raise HTTPException(404, "Not Found")
    return order


def show_order(request: Request, user: sqlite3.Row, db: sqlite3.Connection, order_id: int, error: str = "", status: int = 200):
    order = visible_order(db, order_id, user)
    lines = db.execute("select * from order_lines where order_id = ? order by id", (order_id,)).fetchall()
    return render(request, "order.html", user, status, o=order, lines=lines, error=error,
                  can_cancel=order["status"] in shop.CANCELLABLE, next_status=shop.NEXT_STATUS.get(order["status"]))


@router.get("/orders")
def order_list(request: Request, user: User, db: Db):
    sql = "select o.*, u.name as customer from orders o join users u on u.id = o.user_id"
    if user["role"] == "customer":
        rows = db.execute(f"{sql} where o.user_id = ? order by o.id desc limit 100", (user["id"],))
    else:
        rows = db.execute(f"{sql} order by o.id desc limit 100")
    return render(request, "orders.html", user, rows=rows.fetchall())


@router.get("/orders/{order_id}")
def order_page(request: Request, order_id: Id, user: User, db: Db):
    return show_order(request, user, db, order_id)


@router.get("/orders/{order_id}/invoice")
def invoice(request: Request, order_id: Id, user: User, db: Db):
    order = row_or_404(db, "orders", order_id)
    lines = db.execute("select * from order_lines where order_id = ? order by id", (order_id,)).fetchall()
    return render(request, "invoice.html", user, o=order, lines=lines)


@router.post("/orders/{order_id}/cancel")
def cancel_order(request: Request, order_id: Id, user: User, db: Db):
    order = visible_order(db, order_id, user)
    if order["status"] not in shop.CANCELLABLE:
        return show_order(request, user, db, order_id, f"This order is {order['status']} and can no longer be cancelled.", 409)
    try:
        shop.cancel(db, order)
    except shop.ShopError as e:
        return show_order(request, user, db, order_id, str(e), 409)
    return go(f"/orders/{order_id}", "cancelled")


@router.post("/orders/{order_id}/advance")
def advance_order(request: Request, order_id: Id, user: Staff, db: Db):
    try:
        shop.advance(db, visible_order(db, order_id, user))
    except shop.ShopError as e:
        return show_order(request, user, db, order_id, str(e), 409)
    return go(f"/orders/{order_id}", "advanced")


@router.post("/orders/{order_id}/refund")
def refund_order(request: Request, order_id: Id, user: Staff, db: Db, amount: Text = ""):
    order = visible_order(db, order_id, user)
    cents = to_cents(amount)
    if cents is None:
        return show_order(request, user, db, order_id, "Enter an amount such as 12.50.", 422)
    try:
        shop.refund(db, order, cents)
    except shop.ShopError as e:
        return show_order(request, user, db, order_id, str(e), 409)
    return go(f"/orders/{order_id}", "refunded")


# ---- administration ----
def product_form(sku: Text = "", name: Text = "", description: Text = "", price: Text = "", stock: Text = "") -> dict[str, str]:
    return {"sku": sku, "name": name, "description": description, "price": price, "stock": stock}


ProductForm = Annotated[dict[str, str], Depends(product_form)]


def product_values(form: dict[str, str]) -> tuple[dict, dict[str, str]]:
    values, errors = {"description": form["description"].strip()[:1000]}, {}
    for field, label, longest in (("sku", "a SKU", 20), ("name", "a name", 100)):
        values[field] = form[field].strip()
        if not values[field]:
            errors[field] = f"Enter {label}."
        elif len(values[field]) > longest:
            errors[field] = f"Use at most {longest} characters."
    values["price_cents"] = to_cents(form["price"])
    if not values["price_cents"]:
        errors["price"] = "Enter a price above zero, such as 12.50."
    values["stock"] = to_int(form["stock"])
    if values["stock"] is None or values["stock"] < 0:
        errors["stock"] = "Enter a whole number, 0 or more."
    return values, errors


@router.get("/manage/products")
def manage_products(request: Request, user: Manager, db: Db):
    return render(request, "manage.html", user, rows=db.execute("select * from products order by name").fetchall())


@router.get("/manage/products/new")
def new_product(request: Request, user: Manager):
    return render(request, "product_form.html", user, form={"stock": "0"}, errors={}, p=None)


@router.post("/manage/products/new")
def create_product(request: Request, user: Manager, db: Db, form: ProductForm):
    values, errors = product_values(form)
    if not errors:
        try:
            db.execute("insert into products (sku, name, description, price_cents, stock) "
                       "values (:sku, :name, :description, :price_cents, :stock)", values)
            db.commit()
            return go("/manage/products", "created")
        except sqlite3.IntegrityError:
            errors["sku"] = "This SKU is already in use."
    return render(request, "product_form.html", user, 422, form=form, errors=errors, p=None)


@router.get("/manage/products/{product_id}/edit")
def edit_product(request: Request, product_id: Id, user: Manager, db: Db):
    p = row_or_404(db, "products", product_id)
    return render(request, "product_form.html", user, form=dict(p) | {"price": f"{p['price_cents'] / 100:.2f}"}, errors={}, p=p)


@router.post("/manage/products/{product_id}/edit")
def update_product(request: Request, product_id: Id, user: Manager, db: Db, form: ProductForm):
    p = row_or_404(db, "products", product_id)
    values, errors = product_values(form)
    if not errors:
        try:
            db.execute(
                "update products set sku = :sku, name = :name, description = :description, price_cents = :price_cents, "
                "stock = :stock, version = version + 1 where id = :id", values | {"id": product_id})
            db.commit()
            return go("/manage/products", "updated")
        except sqlite3.IntegrityError:
            errors["sku"] = "This SKU is already in use."
    return render(request, "product_form.html", user, 422, form=form, errors=errors, p=p)


@router.post("/manage/products/{product_id}/discontinue")
def discontinue_product(product_id: Id, user: Manager, db: Db):
    row_or_404(db, "products", product_id)
    db.execute("update products set active = 0, version = version + 1 where id = ?", (product_id,))
    db.execute("delete from cart_items where product_id = ?", (product_id,))
    db.commit()
    return go("/manage/products", "discontinued")


@router.get("/manage/reports")
def reports(request: Request, user: Manager, db: Db):
    by_status = db.execute("select status, count(*) as orders, sum(total_cents) as total from orders "
                           "group by status order by status").fetchall()
    return render(request, "reports.html", user, sales=shop.sales(db), by_status=by_status)
