def test_wrong_password_is_rejected(client):
    r = client.post("/login", data={"email": "admin@stockroom.test", "password": "nope"})
    assert r.status_code == 401
    assert "Wrong email or password" in r.text


def test_pages_need_a_session(client):
    r = client.get("/dashboard")
    assert (r.status_code, r.headers["location"]) == (303, "/login")
    assert client.get("/api/me").status_code == 401


def test_staff_cannot_open_user_management(sign_in):
    assert sign_in("staff").get("/admin/users").status_code == 403


def test_registration_rejects_a_short_password(client):
    r = client.post("/register", data={"name": "Ann", "email": "ann@example.com", "password": "short", "confirm": "short"})
    assert r.status_code == 422
