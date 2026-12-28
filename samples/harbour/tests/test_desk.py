from datetime import UTC, datetime, timedelta


def in_days(days: int) -> str:
    return str((datetime.now(UTC) + timedelta(days=days)).date())


def test_pages_need_a_session(client):
    r = client.get("/dashboard")
    assert (r.status_code, r.headers["location"]) == (303, "/login")
    assert client.get("/api/me").status_code == 401


def test_every_page_opens(sign_in):
    c = sign_in("manager")
    for path in ("/dashboard", "/rooms", "/rooms/1", f"/rooms/1?day={in_days(3)}", "/bookings", "/bookings/1", "/bookings/5",
                 "/account", "/account?page=2", "/transfers", "/reports/rooms", "/help", "/openapi.json"):
        assert c.get(path).status_code == 200, path


def test_booking_and_cancelling_early(sign_in):
    c = sign_in("member")
    before = c.get("/api/me").json()["balance_cents"]
    r = c.post("/rooms/2/book", data={"day": in_days(4), "start_hour": "9", "hours": "2"})
    assert r.status_code == 303
    assert c.get("/api/me").json()["balance_cents"] == before - 2400
    path = r.headers["location"].split("?")[0]
    assert c.post(f"{path}/cancel").status_code == 303
    assert c.get("/api/me").json()["balance_cents"] == before


def test_a_taken_hour_is_refused(sign_in):
    c = sign_in("member")
    body = {"room_id": 2, "day": in_days(4), "start_hour": 9, "hours": 1}
    assert c.post("/api/bookings", json=body).status_code == 201
    assert c.post("/api/bookings", json=body).status_code == 409
    assert c.post("/api/bookings", json=body | {"start_hour": 10}).status_code == 201


def test_a_transfer_moves_the_balance(sign_in):
    c = sign_in("member")
    before = c.get("/api/me").json()["balance_cents"]
    r = c.post("/api/transfers", json={"email": "kim@harbour.test", "amount_cents": 1500})
    assert (r.status_code, r.json()["balance_cents"]) == (201, before - 1500)


def test_the_front_desk_moves_a_booking_on(sign_in):
    c = sign_in("staff")
    assert c.post("/api/bookings/5/complete").status_code == 409
    assert c.post("/api/bookings/5/check-in").json()["status"] == "checked_in"
    assert c.post("/api/bookings/5/extras", json={"text": "Projector", "amount_cents": 700}).status_code == 201
    assert c.post("/api/bookings/5/complete").json()["status"] == "completed"


def test_members_do_not_manage(sign_in):
    c = sign_in("member")
    assert c.post("/api/bookings/5/check-in").status_code == 403
    assert c.get("/reports/rooms").status_code == 403
    assert c.get("/api/bookings/6").status_code == 404
