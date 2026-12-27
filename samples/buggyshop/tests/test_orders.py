def test_order_reserves_stock_and_cancel_returns_it(sign_in):
    c = sign_in("staff")
    before = c.get("/api/products/5").json()["stock"]
    r = c.post("/orders/new", data={"product_id": "5", "quantity": "3"})
    assert r.status_code == 303
    assert c.get("/api/products/5").json()["stock"] == before - 3
    order = r.headers["location"].split("?")[0]
    assert c.post(f"{order}/cancel").status_code == 303
    assert c.get("/api/products/5").json()["stock"] == before


def test_cannot_order_more_than_the_stock(sign_in):
    r = sign_in("staff").post("/orders/new", data={"product_id": "5", "quantity": "5000"})
    assert r.status_code == 422


def test_shipped_order_cannot_be_cancelled(sign_in):
    assert sign_in("staff").post("/orders/2/cancel").status_code == 409


def test_staff_list_shows_only_their_own_orders(sign_in):
    assert {o["user_id"] for o in sign_in("staff").get("/api/orders").json()} == {3}
