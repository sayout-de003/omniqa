def test_pages_need_a_session(client):
    r = client.get("/dashboard")
    assert (r.status_code, r.headers["location"]) == (303, "/login")
    assert client.get("/api/me").status_code == 401


def test_every_page_opens(sign_in):
    c = sign_in("owner")
    for path in ("/dashboard", "/projects", "/projects/1", "/projects/4", "/projects/new", "/projects/1/edit", "/members",
                 "/search?q=the", "/subscription", "/help", "/join/welcome-lena-7Qx2", "/openapi.json"):
        assert c.get(path).status_code == 200, path


def test_a_project_with_a_task(sign_in):
    c = sign_in("admin")
    r = c.post("/projects/new", data={"name": "Trade fair", "description": "Booth and flyers"})
    assert r.status_code == 303
    path = r.headers["location"].split("?")[0]
    assert c.post(f"{path}/tasks", data={"title": "Book the booth", "estimate": "2"}).status_code == 303
    assert "Book the booth" in c.get(path).text


def test_the_plan_limits_new_projects(sign_in):
    c = sign_in("admin")
    assert [c.post("/api/projects", json={"name": f"P{i}"}).status_code for i in range(3)] == [201, 201, 409]


def test_members_do_not_manage(sign_in):
    c = sign_in("member")
    assert c.post("/api/projects", json={"name": "Mine"}).status_code == 403
    assert c.get("/subscription").status_code == 403
    assert c.post("/members/invite", data={"email": "a@example.com"}).status_code == 403


def test_an_invited_person_joins(sign_in, client):
    c = sign_in("admin")
    link = c.post("/api/invitations", json={"email": "kai@example.com"}).json()["link"]
    client.cookies.clear()
    assert client.post(link, data={"name": "Kai", "password": "long-enough-1"}).status_code == 303
    assert client.post("/login", data={"email": "kai@example.com", "password": "long-enough-1"}).status_code == 303


def test_a_foreign_project_is_not_found(sign_in):
    assert sign_in("owner").get("/api/projects/5").status_code == 404


def test_a_cancelled_workspace_takes_no_projects(sign_in):
    c = sign_in("owner")
    assert c.post("/api/subscription/cancel").json()["status"] == "cancelled"
    assert c.post("/api/projects", json={"name": "Late"}).status_code == 409
    assert c.post("/api/subscription/reactivate").json()["status"] == "active"
