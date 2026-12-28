CHECKOUT = {"name": "Clara", "address": "1 Garden Lane", "card": "4242 4242 4242 4242"}


def test_pages_need_a_session(client):
    r = client.get("/cart")
    assert (r.status_code, r.headers["location"]) == (303, "/login")
    assert client.get("/api/me").status_code == 401
    assert client.get("/products").status_code == 200


def test_every_page_opens(sign_in):
    c = sign_in("manager")
    c.put("/api/cart/items/1", json={"quantity": 2})
    for path in ("/products", "/products/1", "/products/16", "/cart", "/checkout", "/orders", "/orders/1", "/orders/1/invoice",
                 "/manage/products", "/manage/products/new", "/manage/products/1/edit", "/manage/reports", "/help",
                 "/openapi.json"):
        assert c.get(path).status_code == 200, path


def test_a_cart_becomes_an_order(sign_in):
    c = sign_in("customer")
    assert c.post("/cart/add", data={"product_id": "1", "quantity": "2"}).headers["location"] == "/cart?notice=added"
    cart = c.get("/api/cart").json()
    assert (cart["subtotal_cents"], cart["shipping_cents"], cart["total_cents"]) == (2580, 490, 3070)
    stock = c.get("/api/products/1").json()["stock"]
    r = c.post("/checkout", data=CHECKOUT)
    assert r.status_code == 303
    assert "Your order is placed" in c.get(r.headers["location"]).text
    assert c.get("/api/products/1").json()["stock"] == stock - 2
    assert c.get("/api/cart").json()["items"] == []


def test_a_coupon_takes_ten_percent_off(sign_in):
    c = sign_in("customer")
    c.put("/api/cart/items/1", json={"quantity": 1})
    cart = c.post("/api/cart/coupon", json={"code": "welcome10"}).json()
    assert (cart["discount_cents"], cart["total_cents"]) == (129, 1290 - 129 + 490)
    assert c.post("/api/cart/coupon", json={"code": "AUTUMN20"}).status_code == 422
    assert c.post("/api/cart/coupon", json={"code": "NOPE"}).status_code == 422


def test_an_order_moves_forward(sign_in):
    c = sign_in("support")
    assert [c.post("/api/orders/3/advance").json().get("status") for _ in range(4)] == ["packed", "shipped", "delivered", None]
    assert c.post("/orders/3/cancel").status_code == 409


def test_a_paid_order_can_be_cancelled(sign_in):
    c = sign_in("customer")
    order = c.post("/api/orders/3/cancel").json()
    assert (order["status"], order["refunded_cents"]) == ("cancelled", order["total_cents"])


def test_customers_do_not_manage(sign_in):
    c = sign_in("customer")
    for path in ("/manage/products", "/manage/reports", "/api/reports/sales"):
        assert c.get(path).status_code == 403
    assert c.post("/api/orders/3/advance").status_code == 403


def test_a_product_needs_a_unique_sku(sign_in):
    c = sign_in("manager")
    form = {"sku": "NEW-1", "name": "Twine", "description": "", "price": "2.50", "stock": "10"}
    assert c.post("/manage/products/new", data=form).status_code == 303
    assert "already in use" in c.post("/manage/products/new", data=form).text
