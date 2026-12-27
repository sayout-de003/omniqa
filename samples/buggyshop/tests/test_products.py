FORM = {"sku": "NEW-1", "name": "Tape", "description": "Clear", "category_id": "1", "price": "3.20", "stock": "5",
        "reorder_level": "2"}


def test_manager_creates_a_product(sign_in):
    c = sign_in("manager")
    r = c.post("/products/new", data=FORM)
    assert r.status_code == 303
    page = c.get(r.headers["location"]).text
    assert "Tape" in page and "3.20" in page


def test_duplicate_sku_is_rejected(sign_in):
    r = sign_in("manager").post("/products/new", data=FORM | {"sku": "PEN-001"})
    assert r.status_code == 422
    assert "already in use" in r.text


def test_staff_cannot_delete(sign_in):
    c = sign_in("staff")
    assert c.post("/products/1/delete").status_code == 403
    assert c.delete("/api/products/1").status_code == 403


def test_search(sign_in):
    text = sign_in("staff").get("/products?q=chair").text
    assert "Office chair" in text and "Stapler" not in text


def test_api_create_product(sign_in):
    r = sign_in("manager").post("/api/products", json={"sku": "API-1", "name": "Glue", "category_id": 1, "price": 1.5})
    assert r.status_code == 201
    assert r.json()["price"] == 1.5
