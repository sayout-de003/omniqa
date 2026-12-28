"""Every test runs against both variants and states what each one does."""

from proofs import at_once, fields, main_part, proves, statuses

PAY = {"name": "Clara", "address": "1 Garden Lane", "card": "4242424242424242"}
HOSE, RAKE, FEEDER = 7, 4, 13


def put(client, product, quantity):
    return client.put(f"/api/cart/items/{product}", json={"quantity": quantity})


def stock(client, product):
    return client.get(f"/api/products/{product}").json()["stock"]


@proves("S01")
def test_coupon_after_the_cart_shrinks(live):
    c = live.sign_in("customer")
    put(c, HOSE, 1), put(c, RAKE, 1)
    assert c.post("/api/cart/coupon", json={"code": "GIFT15"}).json()["discount_cents"] == 1500
    cart = c.delete(f"/api/cart/items/{HOSE}").json()
    assert cart["subtotal_cents"] == 2250  # below the 60.00 that the coupon needs
    live.expect(cart["discount_cents"], exam=1500, twin=0)


@proves("S02")
def test_shipping_after_the_discount(live):
    c = live.sign_in("customer")
    put(c, HOSE, 1), put(c, RAKE, 1)
    cart = c.post("/api/cart/coupon", json={"code": "GIFT15"}).json()
    assert cart["subtotal_cents"] - cart["discount_cents"] == 4950  # below the 50.00 for free shipping
    live.expect(cart["shipping_cents"], exam=0, twin=490)


@proves("S03")
def test_refunds_together(live):
    c = live.sign_in("support")
    total = c.get("/api/orders/4").json()["total_cents"]
    answers = [c.post("/api/orders/4/refunds", json={"amount_cents": 3000}).status_code for _ in range(2)]
    assert total == 4270
    live.expect((answers, c.get("/api/orders/4").json()["refunded_cents"]), exam=([201, 201], 6000), twin=([201, 409], 3000))


@proves("S04")
def test_cancel_after_shipping(live):
    c = live.sign_in("customer")
    assert c.get("/api/orders/2").json()["status"] == "shipped"
    live.expect(c.post("/api/orders/2/cancel").status_code, exam=200, twin=409)


@proves("S05")
def test_two_customers_want_the_last_items(live):
    one, two = live.sign_in("customer"), live.sign_in("second_customer")
    assert stock(one, FEEDER) == 3
    put(one, FEEDER, 2), put(two, FEEDER, 2)
    answers = at_once(lambda: one.post("/api/checkout", json=PAY), lambda: two.post("/api/checkout", json=PAY))
    live.expect((statuses(answers), stock(one, FEEDER)), exam=([201, 201], -1), twin=([201, 409], 1))


@proves("S06")
def test_the_checkout_form_is_sent_twice(live):
    c = live.sign_in("customer")
    before = len(c.get("/api/orders").json())
    put(c, RAKE, 1)
    form = fields(c.get("/checkout").text) | PAY
    answers = at_once(*[lambda: c.post("/checkout", data=form)] * 2)
    assert statuses(answers) == [200, 200]
    live.expect(len(c.get("/api/orders").json()) - before, exam=2, twin=1)


@proves("S07")
def test_invoice_of_another_customer(live):
    c = live.sign_in("customer")
    assert c.get("/orders/4").status_code == 404
    r = c.get("/orders/4/invoice")
    live.expect((r.status_code, "2 Garden Lane" in r.text), exam=(200, True), twin=(404, False))


@proves("S08")
def test_quantity_below_one(live):
    c = live.sign_in("customer")
    put(c, HOSE, 1)
    live.expect(put(c, RAKE, -1).status_code, exam=200, twin=422)
    live.expect(c.get("/api/cart").json()["subtotal_cents"], exam=4200 - 2250, twin=4200)


@proves("S09")
def test_cancelling_returns_every_line(live):
    c = live.sign_in("second_customer")
    before = stock(c, 11), stock(c, 15)
    assert c.post("/orders/6/cancel").status_code == 200
    live.expect((stock(c, 11) - before[0], stock(c, 15) - before[1]), exam=(1, 0), twin=(1, 3))


@proves("S10")
def test_revenue_without_cancelled_orders(live):
    c = live.sign_in("manager")
    orders = c.get("/api/orders").json()
    everything = sum(o["total_cents"] for o in orders)
    kept = sum(o["total_cents"] for o in orders if o["status"] != "cancelled")
    live.expect(c.get("/api/reports/sales").json()["revenue_cents"], exam=everything, twin=kept)


@proves("S11")
def test_two_managers_edit_one_product(live):
    first, second = live.sign_in("manager"), live.sign_in("manager")
    path = "/manage/products/1/edit"
    mine, theirs = fields(first.get(path).text), fields(second.get(path).text)
    assert first.post(path, data=mine | {"price": "15.00"}).status_code == 200
    answer = second.post(path, data=theirs | {"description": "Steel"}).status_code
    live.expect((answer, first.get("/api/products/1").json()["price_cents"]), exam=(200, 1290), twin=(409, 1500))


@proves("S12")
def test_a_declined_card(live):
    c = live.sign_in("customer")
    put(c, RAKE, 1)
    r = c.post("/checkout", data=fields(c.get("/checkout").text) | PAY | {"card": "4000000000000002"})
    assert r.status_code == 402
    assert len(c.get("/api/cart").json()["items"]) == 1
    text = main_part(r.text)
    live.expect(("another card" in text, "1 Garden Lane" in text, "href=" in text or "<form" in text),
                exam=(False, False, False), twin=(True, True, True))


@proves("S13")
def test_the_cart_on_a_phone(live, open_page):
    put(live.sign_in("customer"), RAKE, 1)
    assert open_page("customer", "/cart").get_by_role("link", name="Go to checkout").is_visible()
    small = open_page("customer", "/cart", phone=True)
    live.expect(small.locator("a[href='/checkout']").is_visible(), exam=False, twin=True)


@proves("S14")
def test_adding_more_than_the_stock(live):
    c = live.sign_in("customer")
    r = c.post("/cart/add", data={"product_id": FEEDER, "quantity": 10})
    assert c.get("/api/cart").json()["items"][0]["quantity"] == 3
    live.expect(("Added to your cart" in r.text, "only 3 of 10" in r.text), exam=(True, False), twin=(False, True))


def test_intended_behaviour_is_the_same_in_both(live):
    c, manager = live.sign_in("customer"), live.sign_in("manager")
    assert "disabled>Sold out" in c.get("/products/16").text
    assert c.post("/orders/2/cancel").status_code == 409
    assert c.get("/orders/4").status_code == 404
    assert live.sign_in("support").get("/manage/products").status_code == 403
    put(c, RAKE, 1)
    c.post("/api/cart/coupon", json={"code": "WELCOME10"})
    assert c.post("/api/checkout", json=PAY).status_code == 201
    put(c, RAKE, 1)
    assert c.post("/api/cart/coupon", json={"code": "WELCOME10"}).status_code == 422
    form = fields(manager.get("/manage/products/4/edit").text)
    assert manager.post("/manage/products/4/edit", data=form | {"price": "99.00"}).status_code == 200
    assert c.get("/api/orders").json()[0]["items"][0]["price_cents"] == 2250
    support = live.sign_in("support")
    assert support.post("/api/orders/1/refunds", json={"amount_cents": 100}).json()["status"] == "delivered"
