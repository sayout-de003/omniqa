"""Every test runs against both variants and states what each one does."""

from datetime import UTC, datetime, timedelta

from proofs import at_once, main_part, proves, statuses

MEMBER, KIM = 1, 2


def in_days(days):
    return (datetime.now(UTC) + timedelta(days=days)).date()


def balance(client):
    return client.get("/api/me").json()["balance_cents"]


def book(client, room=2, day=None, start=9, hours=1):
    return client.post("/api/bookings", json={"room_id": room, "day": str(day or in_days(4)), "start_hour": start, "hours": hours})


def soon():
    """A start that is more than one and less than 23 hours away. The centre is closed for ten hours only."""
    moment = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=3)
    while not 8 <= moment.hour < 22:
        moment += timedelta(hours=1)
    return moment


@proves("H01")
def test_a_longer_booking_around_another(live):
    c, kim = live.sign_in("member"), live.sign_in("second_member")
    assert book(kim, start=11).status_code == 201
    assert book(c, start=11).status_code == 409
    live.expect(book(c, start=10, hours=3).status_code, exam=201, twin=409)


@proves("H02")
def test_cancelling_late(live):
    c, moment = live.sign_in("member"), soon()
    before = balance(c)
    booking = book(c, day=moment.date(), start=moment.hour).json()
    assert booking["price_cents"] == 1200
    assert c.post(f"/api/bookings/{booking['id']}/cancel").status_code == 200
    live.expect(before - balance(c), exam=0, twin=600)


@proves("H03")
def test_cancelling_a_completed_booking(live):
    c = live.sign_in("member")
    before = balance(c)
    assert c.get("/api/bookings/1").json()["status"] == "completed"
    answer = c.post("/api/bookings/1/cancel").status_code
    live.expect((answer, balance(c) - before), exam=(200, 800), twin=(409, 0))


@proves("H04")
def test_cancelling_twice_at_once(live):
    c = live.sign_in("member")
    before = balance(c)
    booking = book(c).json()
    answers = at_once(*[lambda: c.post(f"/api/bookings/{booking['id']}/cancel")] * 2)
    live.expect((statuses(answers), balance(c) - before), exam=([200, 200], 1200), twin=([200, 409], 0))
    assert c.post(f"/api/bookings/{booking['id']}/cancel").status_code == 409  # later it is refused in both


@proves("H05")
def test_sending_money_to_oneself(live):
    c = live.sign_in("member")
    before = balance(c)
    answer = c.post("/api/transfers", json={"email": "member@harbour.test", "amount_cents": 5000}).status_code
    live.expect((answer, balance(c) - before), exam=(201, 5000), twin=(422, 0))


@proves("H06")
def test_two_transfers_at_once(live):
    c, kim = live.sign_in("member"), live.sign_in("second_member")
    mine, theirs = balance(c), balance(kim)
    body = {"email": "kim@harbour.test", "amount_cents": 10000}
    assert statuses(at_once(*[lambda: c.post("/api/transfers", json=body)] * 2)) == [201, 201]
    live.expect((mine - balance(c), balance(kim) - theirs), exam=(10000, 10000), twin=(20000, 20000))


@proves("H07")
def test_the_limit_of_a_day(live):
    c = live.sign_in("member")
    body = {"email": "kim@harbour.test", "amount_cents": 20000}
    live.expect([c.post("/api/transfers", json=body).status_code for _ in range(2)], exam=[201, 201], twin=[201, 409])


@proves("H08")
def test_the_statement_of_another_member(live):
    c = live.sign_in("member")
    assert c.get(f"/api/accounts/{MEMBER}/entries").status_code == 200
    live.expect(c.get(f"/api/accounts/{KIM}/entries").status_code, exam=200, twin=404)


@proves("H09")
def test_a_day_that_does_not_exist(live):
    c = live.sign_in("member")
    assert c.get(f"/api/rooms/1/availability?day={in_days(2)}").status_code == 200
    live.expect(c.get("/api/rooms/1/availability?day=2027-02-30").status_code, exam=500, twin=422)


@proves("H10")
def test_the_total_of_the_statement(live):
    c = live.sign_in("member")
    first, second = (c.get(f"/api/accounts/{MEMBER}/entries?page={p}").json() for p in (1, 2))
    assert first["pages"] == 2
    kinds = ("booking", "extra", "refund")
    everything = -sum(e["amount_cents"] for e in first["entries"] + second["entries"] if e["kind"] in kinds)
    on_page = -sum(e["amount_cents"] for e in first["entries"] if e["kind"] in kinds)
    live.expect(first["spent_cents"], exam=on_page, twin=everything)


@proves("H11")
def test_the_report_counts_a_booking_once(live):
    c = live.sign_in("manager")
    kept = [b for b in c.get("/api/bookings").json() if b["status"] != "cancelled" and b["room_id"] == 1]
    assert (len(kept), sum(b["hours"] for b in kept)) == (1, 1)
    row = next(r for r in c.get("/api/reports/rooms").json() if r["id"] == 1)
    assert row["income_cents"] == 2400
    live.expect((row["bookings"], row["hours"]), exam=(3, 3), twin=(1, 1))


@proves("H12")
def test_feedback_after_a_transfer(live):
    c = live.sign_in("member")
    before = balance(c)
    empty = main_part(c.get("/transfers").text)
    r = c.post("/transfers", data={"email": "kim@harbour.test", "amount": "10.00", "note": ""})
    assert (r.status_code, before - balance(c)) == (200, 1000)
    live.expect(('role="status"' in empty, 'role="status"' in main_part(r.text)), exam=(False, False), twin=(False, True))


@proves("H13")
def test_booking_on_a_phone(live, open_page):
    reachable = """() => {
      window.scrollTo(0, document.documentElement.scrollHeight);
      const button = [...document.querySelectorAll("button")].find((b) => b.textContent === "Book and pay");
      const box = button.getBoundingClientRect();
      return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === button;
    }"""
    assert open_page("member", "/rooms/1").evaluate(reachable)
    live.expect(open_page("member", "/rooms/1", phone=True).evaluate(reachable), exam=False, twin=True)


@proves("H14")
def test_one_way_to_write_a_day(live):
    c, day = live.sign_in("member"), in_days(6)
    written = f"{day.day} {day:%B %Y}"
    pages = main_part(c.get("/bookings").text), main_part(c.get("/bookings/5").text)
    live.expect([written in p for p in pages], exam=[False, False], twin=[True, True])
    live.expect([f"{day:%m/%d/%Y}" in pages[0], str(day) in pages[1]], exam=[True, True], twin=[False, False])


def test_intended_behaviour_is_the_same_in_both(live):
    c, staff, manager = live.sign_in("member"), live.sign_in("staff"), live.sign_in("manager")
    assert book(c, start=9).status_code == 201
    assert book(c, start=10).status_code == 201  # starts when the other one ends
    assert c.get("/api/bookings/6").status_code == 404
    assert staff.get(f"/api/accounts/{MEMBER}/entries").status_code == 200
    assert staff.get("/reports/rooms").status_code == 403
    assert staff.post("/api/bookings/5/check-in").status_code == 200  # days before the start
    assert manager.post("/rooms/4/price", data={"price": "99.00"}).status_code == 200
    assert c.get("/api/bookings/5").json()["price_cents"] == 4000
    assert c.post("/api/transfers", json={"email": "kim@harbour.test", "amount_cents": 30001}).status_code == 422
