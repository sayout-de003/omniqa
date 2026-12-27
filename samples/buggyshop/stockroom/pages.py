import re
import sqlite3
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi import Path as PathParam
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import orders
from .auth import COOKIE, MIN_PASSWORD, Admin, Db, Manager, User, check_password, current_user, hash_password, sign_in
from .db import now

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(Path(__file__).parent / "templates")
templates.env.filters["money"] = lambda cents: f"{cents / 100:,.2f}"

PAGE_SIZE = 10
MAX_UPLOAD = 1024 * 1024
ROLES = ("staff", "manager", "admin")
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
Id = Annotated[int, PathParam(ge=1, le=2**53)]
Text = Annotated[str, Form()]


def render(request: Request, name: str, user: sqlite3.Row | None, status: int = 200, **data):
    notice = request.query_params.get("notice", "")
    return templates.TemplateResponse(request, name, {"user": user, "notice": NOTICES.get(notice, ""), **data}, status)


NOTICES = {
    "created": "Saved.", "updated": "Your changes were saved.", "deleted": "Deleted.", "ordered": "Order placed.",
    "cancelled": "Order cancelled.", "shipped": "Order marked as shipped.", "uploaded": "File uploaded.",
    "registered": "Your account is ready. Sign in to continue.", "password": "Your password was changed.",
}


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


def add_user(db: sqlite3.Connection, email: str, name: str, role: str, password: str) -> bool:
    try:
        db.execute("insert into users (email, name, role, password_hash) values (?, ?, ?, ?)",
                   (email, name.strip()[:100], role, hash_password(password)))
    except sqlite3.IntegrityError:
        return False
    db.commit()
    return True


# ---- account ----
@router.get("/")
def home(user: Annotated[sqlite3.Row | None, Depends(current_user)]):
    return go("/dashboard" if user else "/login")


@router.get("/login")
def login_page(request: Request, user: Annotated[sqlite3.Row | None, Depends(current_user)]):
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
def logout():
    response = go("/login")
    response.delete_cookie(COOKIE, httponly=True, samesite="lax")
    return response


@router.get("/register")
def register_page(request: Request):
    return render(request, "register.html", None, form={}, errors={})


@router.post("/register")
def register(request: Request, db: Db, name: Text = "", email: Text = "", password: Text = "", confirm: Text = ""):
    email = email.strip().lower()
    errors = {}
    if not name.strip():
        errors["name"] = "Enter your name."
    if not email:
        errors["email"] = "Enter your email address."
    if len(password) < MIN_PASSWORD:
        errors["password"] = f"Use at least {MIN_PASSWORD} characters."
    elif password != confirm:
        errors["confirm"] = "The passwords do not match."
    if not errors and not add_user(db, email, name, "staff", password):
        errors["email"] = "An account with this email already exists."
    if errors:
        return render(request, "register.html", None, 422, form={"name": name, "email": email}, errors=errors)
    return go("/login", "registered")


@router.get("/profile")
def profile(request: Request, user: User):
    return render(request, "profile.html", user, errors={})


@router.post("/profile")
def update_profile(request: Request, user: User, db: Db, name: Text = ""):
    if not name.strip():
        return render(request, "profile.html", user, 422, errors={"name": "Enter your name."})
    db.execute("update users set name = ? where id = ?", (name.strip()[:100], user["id"]))
    db.commit()
    return go("/profile", "updated")


@router.post("/profile/password")
def change_password(request: Request, user: User, db: Db, current: Text = "", password: Text = ""):
    errors = {}
    if not check_password(current, user["password_hash"]):
        errors["current"] = "Your current password is not correct."
    if len(password) < MIN_PASSWORD:
        errors["password"] = f"Use at least {MIN_PASSWORD} characters."
    if errors:
        return render(request, "profile.html", user, 422, errors=errors)
    db.execute("update users set password_hash = ? where id = ?", (hash_password(password), user["id"]))
    db.execute("delete from sessions where user_id = ? and token != ?", (user["id"], request.cookies.get(COOKIE)))
    db.commit()
    return go("/profile", "password")


@router.get("/dashboard")
def dashboard(request: Request, user: User, db: Db):
    low = db.execute("select * from products where stock <= reorder_level order by stock, name limit 5").fetchall()
    recent = db.execute("select * from orders where user_id = ? order by id desc limit 5", (user["id"],)).fetchall()
    total = db.execute("select count(*) from products").fetchone()[0]
    return render(request, "dashboard.html", user, low=low, recent=recent, total=total)


@router.get("/help")
def help_page(request: Request, user: Annotated[sqlite3.Row | None, Depends(current_user)]):
    return render(request, "help.html", user)


@router.get("/help/ordering")
def help_ordering(request: Request, user: Annotated[sqlite3.Row | None, Depends(current_user)]):
    return render(request, "help_ordering.html", user)


# ---- products ----
@router.get("/products")
def products(request: Request, user: User, db: Db, q: Annotated[str, Query(max_length=100)] = "",
             category: str = "", page: Annotated[int, Query(ge=1, le=10_000)] = 1):
    where, params = "1 = 1", []
    if q.strip():
        where += f" and (p.name like '%{q.strip()}%' or p.sku like '%{q.strip()}%')"
    if to_int(category):
        where += " and p.category_id = ?"
        params.append(to_int(category))
    # One extra row tells us whether there is a next page.
    size = PAGE_SIZE + 1
    rows = db.execute(
        f"select p.*, c.name as category from products p join categories c on c.id = p.category_id "
        f"where {where} order by p.name, p.id limit ? offset ?", (*params, size, (page - 1) * size)).fetchall()
    total = db.execute(f"select count(*) from products p where {where}", params).fetchone()[0]
    return render(request, "products.html", user, rows=rows[:PAGE_SIZE], more=len(rows) > PAGE_SIZE, page=page, q=q,
                  category=to_int(category), total=total,
                  categories=db.execute("select * from categories order by name").fetchall())


def product_values(db: sqlite3.Connection, form: dict[str, str]) -> tuple[dict, dict[str, str]]:
    values, errors = {}, {}
    for field, label, longest in (("sku", "a SKU", 20), ("name", "a name", 100)):
        values[field] = form[field].strip()
        if not values[field]:
            errors[field] = f"Enter {label}."
        elif len(values[field]) > longest:
            errors[field] = f"Use at most {longest} characters."
    values["description"] = form["description"].strip()[:1000]
    category = to_int(form["category_id"])
    if not category or not db.execute("select 1 from categories where id = ?", (category,)).fetchone():
        errors["category_id"] = "Choose a category."
    values["category_id"] = category
    if not re.fullmatch(r"\d{1,6}(\.\d{1,2})?", form["price"].strip()):
        errors["price"] = "Enter a price such as 12.50."
    else:
        values["price_cents"] = round(float(form["price"]) * 100)
    for field in ("stock", "reorder_level"):
        values[field] = to_int(form[field])
        if values[field] is None or values[field] < 0:
            errors[field] = "Enter a whole number, 0 or more."
    return values, errors


def product_form(sku: Text = "", name: Text = "", description: Text = "", category_id: Text = "", price: Text = "",
                 stock: Text = "0", reorder_level: Text = "0") -> dict[str, str]:
    return {"sku": sku, "name": name, "description": description, "category_id": category_id, "price": price,
            "stock": stock, "reorder_level": reorder_level}


ProductForm = Annotated[dict[str, str], Depends(product_form)]


def show_product_form(request, user, db, form, errors, product=None, status=200):
    categories = db.execute("select * from categories order by name").fetchall()
    return render(request, "product_form.html", user, status, form=form, errors=errors, product=product,
                  categories=categories)


@router.get("/products/new")
def new_product(request: Request, user: Manager, db: Db):
    return show_product_form(request, user, db, {"stock": "0", "reorder_level": "0"}, {})


@router.post("/products/new")
def create_product(request: Request, user: Manager, db: Db, form: ProductForm):
    values, errors = product_values(db, form)
    if not errors:
        try:
            cur = db.execute(
                "insert into products (sku, name, description, category_id, price_cents, stock, reorder_level) "
                "values (:sku, :name, :description, :category_id, :price_cents, :stock, :reorder_level)", values)
            db.commit()
            return go(f"/products/{cur.lastrowid}", "created")
        except sqlite3.IntegrityError:
            errors["sku"] = "This SKU is already in use."
    return show_product_form(request, user, db, form, errors, status=422)


@router.get("/products/{product_id}")
def product(request: Request, product_id: Id, user: User, db: Db):
    p = row_or_404(db, "products", product_id)
    files = db.execute("select id, filename, length(content) as size from attachments where product_id = ? order by id",
                       (product_id,)).fetchall()
    category = row_or_404(db, "categories", p["category_id"])
    return render(request, "product.html", user, p=p, files=files, category=category["name"])


@router.get("/products/{product_id}/edit")
def edit_product(request: Request, product_id: Id, user: Manager, db: Db):
    p = row_or_404(db, "products", product_id)
    return show_product_form(request, user, db, dict(p) | {"price": f"{p['price_cents'] / 100:.2f}"}, {}, p)


@router.post("/products/{product_id}/edit")
def update_product(request: Request, product_id: Id, user: Manager, db: Db, form: ProductForm):
    p = row_or_404(db, "products", product_id)
    values, errors = product_values(db, form)
    if not errors:
        try:
            db.execute("update products set sku = :sku, name = :name, description = :description, "
                       "category_id = :category_id, price_cents = :price_cents, stock = :stock where id = :id",
                       values | {"id": product_id})
            db.commit()
            return go(f"/products/{product_id}", "updated")
        except sqlite3.IntegrityError:
            errors["sku"] = "This SKU is already in use."
    return show_product_form(request, user, db, form, errors, p, 422)


@router.post("/products/{product_id}/delete")
def delete_product(product_id: Id, user: Manager, db: Db):
    row_or_404(db, "products", product_id)
    db.execute("delete from products where id = ?", (product_id,))
    db.commit()
    return go("/products", "deleted")


@router.post("/products/{product_id}/attachments")
def upload(request: Request, product_id: Id, user: Manager, db: Db, file: Annotated[UploadFile | str, File()] = ""):
    row_or_404(db, "products", product_id)
    if isinstance(file, str) or not file.filename:
        raise HTTPException(422, "Choose a file to upload.")
    content = file.file.read(MAX_UPLOAD + 1)
    if len(content) > MAX_UPLOAD:
        raise HTTPException(413, "The file is larger than 1 MB.")
    if not content:
        raise HTTPException(422, "The file is empty.")
    db.execute(
        "insert into attachments (product_id, filename, content_type, content, created_at) values (?, ?, ?, ?, ?)",
        (product_id, file.filename[:200], file.content_type or "application/octet-stream", content, now()))
    db.commit()
    return go(f"/products/{product_id}", "uploaded")


@router.get("/attachments/{attachment_id}")
def download(attachment_id: Id, user: User, db: Db):
    a = row_or_404(db, "attachments", attachment_id)
    name = re.sub(r"[^\w.\- ]", "_", a["filename"], flags=re.ASCII)
    return Response(a["content"], media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---- orders ----
@router.get("/orders")
def order_list(request: Request, user: User, db: Db):
    sql = "select o.*, u.name as customer from orders o join users u on u.id = o.user_id"
    if user["role"] == "staff":
        rows = db.execute(f"{sql} where o.user_id = ? order by o.id desc limit 100", (user["id"],))
    else:
        rows = db.execute(f"{sql} order by o.id desc limit 100")
    return render(request, "orders.html", user, rows=rows.fetchall())


def show_order_form(request, user, db, form, error="", status=200):
    rows = db.execute("select id, name, stock from products where stock > 0 order by name").fetchall()
    return render(request, "order_form.html", user, status, products=rows, form=form, error=error)


@router.get("/orders/new")
def new_order(request: Request, user: User, db: Db, product: str = ""):
    return show_order_form(request, user, db, {"product_id": to_int(product), "quantity": "1"})


@router.post("/orders/new")
def create_order(request: Request, user: User, db: Db, product_id: Text = "", quantity: Text = "", note: Text = ""):
    form = {"product_id": to_int(product_id), "quantity": quantity, "note": note}
    count = to_int(quantity)
    if count is None:
        return show_order_form(request, user, db, form, "Enter a whole number for the quantity.", 422)
    try:
        order_id = orders.place(db, user["id"], form["product_id"] or 0, count, note[:500])
    except orders.OrderError as e:
        return show_order_form(request, user, db, form, str(e), 422)
    return go(f"/orders/{order_id}", "ordered")


def visible_order(db: sqlite3.Connection, order_id: int, user: sqlite3.Row) -> sqlite3.Row:
    order = row_or_404(db, "orders", order_id)
    if user["role"] == "staff" and order["user_id"] != user["id"]:
        raise HTTPException(403, "You do not have access to this page.")
    return order


@router.get("/orders/{order_id}")
def order(request: Request, order_id: Id, user: User, db: Db):
    return render(request, "order.html", user, o=visible_order(db, order_id, user))


@router.post("/orders/{order_id}/cancel")
def cancel_order(request: Request, order_id: Id, user: User, db: Db):
    o = visible_order(db, order_id, user)
    try:
        orders.cancel(db, o)
    except orders.OrderError as e:
        return render(request, "order.html", user, 409, o=o, error=str(e))
    return go(f"/orders/{order_id}", "cancelled")


@router.post("/orders/{order_id}/ship")
def ship_order(request: Request, order_id: Id, user: Manager, db: Db):
    o = row_or_404(db, "orders", order_id)
    try:
        orders.ship(db, o)
    except orders.OrderError as e:
        return render(request, "order.html", user, 409, o=o, error=str(e))
    return go(f"/orders/{order_id}", "shipped")


# ---- administration ----
def show_users(request, user, db, form=None, errors=None, status=200):
    return render(request, "users.html", user, status, rows=db.execute("select * from users order by name").fetchall(),
                  roles=ROLES, form=form or {}, errors=errors or {})


@router.get("/admin/users")
def users(request: Request, user: Admin, db: Db):
    return show_users(request, user, db)


@router.post("/admin/users")
def create_user(request: Request, user: Admin, db: Db, name: Text = "", email: Text = "", role: Text = "",
                password: Text = ""):
    email = email.strip().lower()
    errors = {}
    if not name.strip():
        errors["name"] = "Enter a name."
    if not EMAIL.fullmatch(email):
        errors["email"] = "Enter a valid email address."
    if role not in ROLES:
        errors["role"] = "Choose a role."
    if len(password) < MIN_PASSWORD:
        errors["password"] = f"Use at least {MIN_PASSWORD} characters."
    if not errors and not add_user(db, email, name, role, password):
        errors["email"] = "An account with this email already exists."
    if errors:
        return show_users(request, user, db, {"name": name, "email": email, "role": role}, errors, 422)
    return go("/admin/users", "created")


@router.post("/admin/users/{user_id}")
def update_user(user_id: Id, user: Admin, db: Db, role: Text = "", active: Text = ""):
    target = row_or_404(db, "users", user_id)
    if target["id"] == user["id"]:
        raise HTTPException(409, "You cannot change your own access.")
    if role not in ROLES:
        raise HTTPException(422, "Choose a role.")
    db.execute("update users set role = ?, active = ? where id = ?", (role, int(active == "1"), user_id))
    db.commit()
    return go("/admin/users", "updated")


@router.get("/admin/reports")
def reports(request: Request, user: User, db: Db):
    by_product = db.execute(
        "select product_name, sum(quantity) as units, sum(total_cents) as revenue from orders "
        "where status != 'cancelled' group by product_name order by revenue desc limit 10").fetchall()
    by_user = db.execute(
        "select u.name, u.email, count(o.id) as orders, coalesce(sum(o.total_cents), 0) as revenue from users u "
        "left join orders o on o.user_id = u.id and o.status != 'cancelled' group by u.id order by revenue desc"
    ).fetchall()
    return render(request, "reports.html", user, by_product=by_product, by_user=by_user)
