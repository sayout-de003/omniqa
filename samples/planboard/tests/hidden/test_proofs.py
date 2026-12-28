"""Every test runs against both variants and states what each one does."""

from proofs import at_once, main_part, proves, statuses

NEW_PERSON = {"name": "Kai Moser", "password": "long-enough-1"}


@proves("P01")
def test_restoring_beyond_the_plan(live):
    c = live.sign_in("admin")
    for name in ("One", "Two"):
        assert c.post("/api/projects", json={"name": name}).status_code == 201
    assert c.post("/api/projects", json={"name": "Three"}).status_code == 409
    answer = c.post("/api/projects/4/restore").status_code
    active = sum(p["status"] == "active" for p in c.get("/api/projects").json())
    live.expect((answer, active), exam=(200, 6), twin=(409, 5))


@proves("P02")
def test_joining_with_a_revoked_invitation(live):
    c = live.sign_in("admin")
    invitation = c.post("/api/invitations", json={"email": "kai@example.com"}).json()
    assert c.post(f"/api/invitations/{invitation['id']}/revoke").json()["status"] == "revoked"
    guest = live.guest()
    answer = guest.post(invitation["link"], data=NEW_PERSON).status_code
    joined = "kai@example.com" in [m["email"] for m in c.get("/api/members").json()]
    live.expect((answer, joined), exam=(200, True), twin=(410, False))


@proves("P03")
def test_a_task_in_a_cancelled_workspace(live):
    owner, member = live.sign_in("owner"), live.sign_in("member")
    assert owner.post("/api/subscription/cancel").status_code == 200
    assert member.post("/projects/1/tasks", data={"title": "Late", "estimate": "1"}).status_code == 409
    live.expect(member.post("/api/projects/1/tasks", json={"title": "Late"}).status_code, exam=201, twin=409)


@proves("P04")
def test_an_admin_invites_an_owner(live):
    c = live.sign_in("admin")
    assert c.post("/members/invite", data={"email": "kai@example.com", "role": "owner"}).status_code == 403
    live.expect(c.post("/api/invitations", json={"email": "kai@example.com", "role": "owner"}).status_code, exam=201, twin=403)


@proves("P05")
def test_search_stays_in_the_workspace(live):
    c = live.sign_in("member")
    assert c.get("/api/projects/5").status_code == 404
    titles = [x["title"] for x in c.get("/api/search?q=circuit").json()]
    live.expect((titles, "Order circuit boards" in c.get("/search?q=circuit").text),
                exam=(["Order circuit boards"], True), twin=([], False))


@proves("P06")
def test_changing_a_task_of_another_workspace(live):
    c = live.sign_in("member")
    assert c.get("/api/tasks/13").status_code == 404
    answer = c.patch("/api/tasks/13", json={"title": "Changed"}).status_code
    title = live.sign_in("other_owner").get("/api/tasks/13").json()["title"]
    live.expect((answer, title), exam=(200, "Changed"), twin=(404, "Order circuit boards"))


@proves("P07")
def test_one_address_is_invited_twice_at_once(live):
    c = live.sign_in("admin")
    body = {"email": "kai@example.com", "role": "member"}
    answers = at_once(*[lambda: c.post("/api/invitations", json=body)] * 2)
    is_open = [i for i in c.get("/api/invitations").json() if i["email"] == "kai@example.com" and i["status"] == "pending"]
    live.expect((statuses(answers), len(is_open)), exam=([201, 201], 2), twin=([201, 409], 1))
    # One after the other is refused in both.
    assert c.post("/api/invitations", json=body).status_code == 409


@proves("P08")
def test_dashboard_leaves_out_archived_projects(live):
    c = live.sign_in("member")
    active = [p["id"] for p in c.get("/api/projects").json() if p["status"] == "active"]
    tasks = [t for p in active for t in c.get(f"/api/projects/{p}/tasks").json()]
    assert sum(t["status"] != "done" for t in tasks) == 6
    live.expect(c.get("/api/dashboard").json()["open_tasks"], exam=8, twin=6)


@proves("P09")
def test_renaming_keeps_the_description(live):
    c = live.sign_in("admin")
    before = c.get("/api/projects/1").json()["description"]
    after = c.patch("/api/projects/1", json={"name": "Website"}).json()
    assert before and after["name"] == "Website"
    live.expect(after["description"], exam="", twin=before)


@proves("P10")
def test_tasks_of_a_removed_member(live):
    c = live.sign_in("admin")
    assert c.get("/api/tasks/2").json()["assignee_id"] == 4
    assert c.delete("/api/members/4").status_code == 204
    live.expect((c.get("/api/tasks/2").json()["assignee_id"], "Tom Weber" in c.get("/projects/1").text),
                exam=(4, True), twin=(None, False))


@proves("P11")
def test_one_word_for_one_action(live):
    c = live.sign_in("admin")
    words = ("archive", "deactivate", "inactive", "closed")
    text = (main_part(c.get("/projects").text) + main_part(c.get("/projects/1").text)
            + main_part(c.post("/projects/1/archive").text)).lower()
    live.expect([w for w in words if w in text], exam=list(words), twin=["archive"])


@proves("P12")
def test_leaving_the_description_with_the_keyboard(live, open_page):
    page = open_page("admin", "/projects/new")
    focused = "document.activeElement.id"
    page.locator("#description").focus()
    page.keyboard.press("Tab")
    forward = page.evaluate(focused)
    page.locator("#description").focus()
    page.keyboard.press("Shift+Tab")
    live.expect((forward == "description", page.evaluate(focused)), exam=(True, "description"), twin=(False, "name"))


@proves("P13")
def test_inviting_without_a_free_seat(live):
    c = live.sign_in("admin")
    for name in ("one", "two"):
        assert c.post("/api/invitations", json={"email": f"{name}@example.com"}).status_code == 201
    r = c.post("/members/invite", data={"email": "kai@example.com", "role": "member"})
    assert "kai@example.com" not in [i["email"] for i in c.get("/api/invitations").json()]
    live.expect(("The invitation was sent" in r.text, "nobody was invited" in r.text), exam=(True, False), twin=(False, True))


@proves("P14")
def test_deleting_a_project_asks_first(live, open_page):
    page = open_page("admin", "/projects/2")
    asked = []
    page.on("dialog", lambda dialog: (asked.append(dialog.message), dialog.dismiss()))
    page.get_by_role("button", name="Delete project").click()
    page.wait_for_load_state("networkidle")
    status = live.sign_in("admin").get("/api/projects/2").status_code
    live.expect((len(asked), status), exam=(0, 404), twin=(1, 200))


def test_intended_behaviour_is_the_same_in_both(live):
    owner, admin, member = live.sign_in("owner"), live.sign_in("admin"), live.sign_in("member")
    assert member.get("/subscription").status_code == 403
    assert admin.delete("/api/members/2").status_code == 409  # oneself
    assert admin.delete("/api/members/1").status_code == 403  # an owner
    assert owner.get("/api/projects/5").status_code == 404
    assert owner.put("/api/subscription/plan", json={"plan": "free"}).status_code == 409
    assert admin.post("/api/projects/4/tasks", json={"title": "More"}).status_code == 409  # archived
    assert owner.post("/api/subscription/cancel").json()["status"] == "cancelled"
    assert member.get("/projects/1").status_code == 200
    assert admin.post("/api/invitations/1/revoke").status_code == 200
