import sqlite3
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel, Field

from . import orders
from .auth import Admin, Db, Manager, User, sign_in

router = APIRouter(prefix="/api")
Id = Annotated[int, Path(ge=1, le=2**53)]


class Credentials(BaseModel):
    email: str
    password: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class ProductIn(BaseModel):
    sku: str = Field(min_length=1, max_length=20)
    name: str = Field(min_length=1, max_length=100)
    description: str = Field("", max_length=1000)
    category_id: int = Field(ge=1, le=2**53)
    price: float | None = Field(None, ge=0, le=1_000_000)
    stock: int = Field(0, ge=0, le=1_000_000)
    reorder_level: int = Field(0, ge=0, le=1_000_000)


class ProductPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    description: str | None = Field(None, max_length=1000)
    price: float | None = Field(None, ge=0, le=1_000_000)
    stock: int | None = Field(None, ge=0, le=1_000_000)
    reorder_level: int | None = Field(None, ge=0, le=1_000_000)


class ProductOut(BaseModel):
    id: int
    sku: str
    name: str
    description: str
    category_id: int
    price: float
    stock: int
    reorder_level: int


class ProductPage(BaseModel):
    items: list[ProductOut]
    total: int


class OrderIn(BaseModel):
    product_id: int = Field(ge=1, le=2**53)
    quantity: int = Field(gt=0, le=1_000_000)
    note: str = Field("", max_length=500)


class OrderOut(BaseModel):
    id: int
    user_id: int
    product_name: str
    quantity: int
    total: float
    note: str
    status: str


class UserOut(BaseModel):
    id: int
    email: str
    name: str
    role: str
    active: bool


def product_out(row: sqlite3.Row) -> ProductOut:
    return ProductOut(**{k: row[k] for k in ("id", "sku", "name", "description", "category_id", "stock",
                                             "reorder_level")}, price=row["price_cents"] / 100)


def order_out(row: sqlite3.Row) -> OrderOut:
    return OrderOut(**{k: row[k] for k in ("id", "user_id", "product_name", "quantity", "note", "status")},
                    total=row["total_cents"] / 100)


def find(db: sqlite3.Connection, table: str, id_: int) -> sqlite3.Row:
    row = db.execute(f"select * from {table} where id = ?", (id_,)).fetchone()
    if row is None:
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
    return UserOut(**{k: user[k] for k in ("id", "email", "name", "role", "active")})


@router.get("/products")
def list_products(user: User, db: Db, q: Annotated[str, Query(max_length=100)] = "",
                  limit: Annotated[int, Query(ge=1, le=100)] = 20,
                  offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0) -> ProductPage:
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = db.execute("select * from products where name like ? escape '\\' order by name, id limit ? offset ?",
                      (like, limit, offset)).fetchall()
    total = db.execute("select count(*) from products where name like ? escape '\\'", (like,)).fetchone()[0]
    return ProductPage(items=[product_out(r) for r in rows], total=total)


@router.post("/products", status_code=201)
def create_product(body: ProductIn, user: Manager, db: Db) -> ProductOut:
    if not db.execute("select 1 from categories where id = ?", (body.category_id,)).fetchone():
        raise HTTPException(422, "Unknown category")
    price_cents = round(body.price * 100)
    try:
        cur = db.execute(
            "insert into products (sku, name, description, category_id, price_cents, stock, reorder_level) "
            "values (?, ?, ?, ?, ?, ?, ?)",
            (body.sku, body.name, body.description, body.category_id, price_cents, body.stock, body.reorder_level))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "This SKU is already in use") from None
    db.commit()
    return product_out(find(db, "products", cur.lastrowid))


@router.get("/products/{product_id}")
def get_product(product_id: Id, user: User, db: Db) -> ProductOut:
    return product_out(find(db, "products", product_id))


@router.patch("/products/{product_id}")
def update_product(product_id: Id, body: ProductPatch, user: Manager, db: Db) -> ProductOut:
    find(db, "products", product_id)
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if "price" in changes:
        changes["price_cents"] = round(changes.pop("price") * 100)
    if changes:
        columns = ", ".join(f"{k} = ?" for k in changes)
        db.execute(f"update products set {columns} where id = ?", (*changes.values(), product_id))
        db.commit()
    return product_out(find(db, "products", product_id))


@router.delete("/products/{product_id}", status_code=204)
def delete_product(product_id: Id, user: Manager, db: Db) -> None:
    find(db, "products", product_id)
    db.execute("delete from products where id = ?", (product_id,))
    db.commit()


@router.get("/orders")
def list_orders(user: User, db: Db) -> list[OrderOut]:
    if user["role"] == "staff":
        rows = db.execute("select * from orders where user_id = ? order by id desc limit 100", (user["id"],))
    else:
        rows = db.execute("select * from orders order by id desc limit 100")
    return [order_out(r) for r in rows]


@router.post("/orders", status_code=201)
def create_order(body: OrderIn, user: User, db: Db) -> OrderOut:
    try:
        order_id = orders.place(db, user["id"], body.product_id, body.quantity, body.note)
    except orders.OrderError as e:
        raise HTTPException(422, str(e)) from None
    return order_out(find(db, "orders", order_id))


@router.get("/orders/{order_id}")
def get_order(order_id: Id, user: User, db: Db) -> OrderOut:
    return order_out(find(db, "orders", order_id))


@router.get("/users")
def list_users(user: Admin, db: Db) -> list[UserOut]:
    return [UserOut(**{k: r[k] for k in ("id", "email", "name", "role", "active")})
            for r in db.execute("select * from users order by id")]


@router.get("/stats")
def stats(user: Admin, db: Db) -> dict[str, int]:
    return {t: db.execute(f"select count(*) from {t}").fetchone()[0] for t in ("users", "products", "orders")}
