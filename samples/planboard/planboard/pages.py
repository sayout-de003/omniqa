import sqlite3
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Form, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from . import work
from .auth import COOKIE, Admin, Db, Guest, Owner, User, sign_in, sign_out

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(Path(__file__).parent / "templates")

MIN_PASSWORD = 10
Id = Annotated[int, PathParam(ge=1, le=2**53)]
Text = Annotated[str, Form()]
NOTICES = {
    "created": "The project was created.", "updated": "Your changes were saved.", "archived": "The project was closed.",
    "restored": "The project was restored.", "deleted": "The project was deleted.", "task-added": "The task was added.",
    "task-updated": "The task was updated.", "task-deleted": "The task was deleted.",
    "invited": "The invitation was sent.", "revoked": "The invitation was revoked.", "removed": "The member was removed.",
    "joined": "Your account is ready. Sign in to continue.", "plan": "The plan was changed.",
    "activate": "The subscription is active.", "cancel": "The subscription was cancelled. The workspace is now read-only.",
    "reactivate": "The subscription is active again.",
}


def render(request: Request, name: str, user: sqlite3.Row | None, status: int = 200, **data):
    notice = NOTICES.get(request.query_params.get("notice", ""), "")
    return templates.TemplateResponse(request, name, {"user": user, "notice": notice, **data}, status)


def go(path: str, notice: str = "") -> RedirectResponse:
    return RedirectResponse(f"{path}?notice={notice}" if notice else path, 303)


def to_int(value: str) -> int | None:
    try:
        n = int(value)
    except ValueError:
        return None
    return n if abs(n) <= 1_000_000 else None


# ---- account ----
@router.get("/")
def home(user: Guest):
    return go("/dashboard" if user else "/login")


@router.get("/login")
def login_page(request: Request, user: Guest):
    return go("/dashboard") if user else render(request, "login.html", None, email="")


@router.post("/login")
def login(request: Request, db: Db, email: Text = "", password: Text = ""):
    token = sign_in(db, email, password)
    if token is None:
        return render(request, "login.html", None, 401, email=email, error="Wrong email or password.")
    response = go("/dashboard")
    response.set_cookie(COOKIE, token, httponly=True, samesite="lax", max_age=7 * 86400)
    return response


@router.post("/logout")
def logout(request: Request, db: Db):
    sign_out(db, request.cookies.get(COOKIE, ""))
    response = go("/login")
    response.delete_cookie(COOKIE, httponly=True, samesite="lax")
    return response


@router.get("/help")
def help_page(request: Request, user: Guest):
    return render(request, "help.html", user, plans=work.PLANS)


@router.get("/join/{token}")
def join_page(request: Request, token: str, db: Db):
    return render(request, "join.html", None, invitation=work.open_invitation(db, token), form={}, errors={})


@router.post("/join/{token}")
def join(request: Request, token: str, db: Db, name: Text = "", password: Text = ""):
    invitation, errors = work.open_invitation(db, token), {}
    if not name.strip():
        errors["name"] = "Enter your name."
    if len(password) < MIN_PASSWORD:
        errors["password"] = f"Use at least {MIN_PASSWORD} characters."
    if errors:
        return render(request, "join.html", None, 422, invitation=invitation, form={"name": name}, errors=errors)
    work.join(db, token, name.strip()[:100], password)
    return go("/login", "joined")


# ---- overview ----
@router.get("/dashboard")
def dashboard(request: Request, user: User, db: Db):
    mine = db.execute(
        "select t.*, p.name as project from tasks t join projects p on p.id = t.project_id where t.assignee_id = ? "
        "and p.workspace_id = ? and p.status = 'active' and t.status != 'done' order by t.id",
        (user["id"], user["workspace_id"])).fetchall()
    return render(request, "dashboard.html", user, figures=work.dashboard(db, user), mine=mine)


@router.get("/search")
def search(request: Request, user: User, db: Db, q: Annotated[str, Query(max_length=100)] = ""):
    return render(request, "search.html", user, q=q, rows=work.search(db, user, q))


# ---- projects ----
@router.get("/projects")
def projects(request: Request, user: User, db: Db):
    rows = db.execute(
        "select p.*, count(t.id) as tasks, coalesce(sum(t.status = 'done'), 0) as done from projects p "
        "left join tasks t on t.project_id = p.id where p.workspace_id = ? group by p.id order by p.status, p.name",
        (user["workspace_id"],)).fetchall()
    return render(request, "projects.html", user, rows=rows, limit=work.PLANS[user["plan"]]["projects"],
                  used=work.usage(db, user["workspace_id"])["projects"])


def project_errors(name: str) -> dict[str, str]:
    if not name.strip():
        return {"name": "Enter a name."}
    return {"name": "Use at most 100 characters."} if len(name.strip()) > 100 else {}


@router.get("/projects/new")
def new_project(request: Request, user: Admin):
    return render(request, "project_form.html", user, form={}, errors={}, p=None)


@router.post("/projects/new")
def create_project(request: Request, user: Admin, db: Db, name: Text = "", description: Text = ""):
    errors = project_errors(name)
    if not errors:
        try:
            project_id = work.create_project(db, user, name.strip(), description.strip()[:2000])
            return go(f"/projects/{project_id}", "created")
        except work.WorkError as e:
            errors["form"] = str(e)
    return render(request, "project_form.html", user, 422, form={"name": name, "description": description}, errors=errors, p=None)


def show_project(request: Request, user: sqlite3.Row, db: sqlite3.Connection, project_id: int, error: str = "",
                 status: int = 200):
    project = work.find_project(db, user, project_id)
    tasks = db.execute("select t.*, u.name as assignee from tasks t left join users u on u.id = t.assignee_id "
                       "where t.project_id = ? order by t.id", (project_id,)).fetchall()
    return render(request, "project.html", user, status, p=project, tasks=tasks, error=error, statuses=work.TASK_STATUSES,
                  people=work.members(db, user))


@router.get("/projects/{project_id}")
def project(request: Request, project_id: Id, user: User, db: Db):
    return show_project(request, user, db, project_id)


@router.get("/projects/{project_id}/edit")
def edit_project(request: Request, project_id: Id, user: Admin, db: Db):
    p = work.find_project(db, user, project_id)
    return render(request, "project_form.html", user, form=p, errors={}, p=p)


@router.post("/projects/{project_id}/edit")
def update_project(request: Request, project_id: Id, user: Admin, db: Db, name: Text = "", description: Text = ""):
    work.require_writable(user)
    p, errors = work.find_project(db, user, project_id), project_errors(name)
    if errors:
        return render(request, "project_form.html", user, 422, form={"name": name, "description": description}, errors=errors, p=p)
    db.execute("update projects set name = ?, description = ? where id = ?", (name.strip(), description.strip()[:2000], project_id))
    db.commit()
    return go(f"/projects/{project_id}", "updated")


@router.post("/projects/{project_id}/archive")
def archive_project(project_id: Id, user: Admin, db: Db):
    work.archive(db, user, project_id)
    return go(f"/projects/{project_id}", "archived")


@router.post("/projects/{project_id}/restore")
def restore_project(project_id: Id, user: Admin, db: Db):
    work.restore(db, user, project_id)
    return go(f"/projects/{project_id}", "restored")


@router.post("/projects/{project_id}/delete")
def delete_project(project_id: Id, user: Admin, db: Db):
    work.delete_project(db, user, project_id)
    return go("/projects", "deleted")


# ---- tasks ----
@router.post("/projects/{project_id}/tasks")
def add_task(request: Request, project_id: Id, user: User, db: Db, title: Text = "", estimate: Text = "0", assignee: Text = ""):
    work.require_writable(user)
    hours = to_int(estimate)
    if not title.strip() or len(title.strip()) > 200:
        return show_project(request, user, db, project_id, "Enter a title of at most 200 characters.", 422)
    if hours is None or not 0 <= hours <= 1000:
        return show_project(request, user, db, project_id, "Enter an estimate from 0 to 1000 hours.", 422)
    work.create_task(db, user, project_id, title.strip(), hours, to_int(assignee))
    return go(f"/projects/{project_id}", "task-added")


@router.post("/tasks/{task_id}/move")
def move_task(task_id: Id, user: User, db: Db, status: Text = ""):
    task = work.find_task(db, user, task_id)
    if status not in work.TASK_STATUSES:
        raise work.WorkError("Choose a status.", 422)
    work.update_task(db, user, task_id, {"status": status})
    return go(f"/projects/{task['project_id']}", "task-updated")


@router.post("/tasks/{task_id}/delete")
def delete_task(task_id: Id, user: User, db: Db):
    task = work.find_task(db, user, task_id)
    work.delete_task(db, user, task_id)
    return go(f"/projects/{task['project_id']}", "task-deleted")


# ---- members ----
def show_members(request: Request, user: sqlite3.Row, db: sqlite3.Connection, email: str = "", error: str = "", status: int = 200):
    invitations = db.execute("select * from invitations where workspace_id = ? and status = 'pending' order by id",
                             (user["workspace_id"],)).fetchall()
    return render(request, "members.html", user, status, rows=work.members(db, user), invitations=invitations, email=email,
                  error=error, roles=work.ROLES if user["role"] == "owner" else work.ROLES[:2],
                  seats=work.usage(db, user["workspace_id"])["seats"], limit=work.PLANS[user["plan"]]["seats"])


@router.get("/members")
def members(request: Request, user: User, db: Db):
    return show_members(request, user, db)


@router.post("/members/invite")
def invite(request: Request, user: Admin, db: Db, email: Text = "", role: Text = "member"):
    try:
        if role == "owner" and user["role"] != "owner":
            raise work.WorkError("Only an owner can invite another owner.", 403)
        work.invite(db, user, email, role)
    except work.WorkError as e:
        return show_members(request, user, db, email, str(e), e.status)
    return go("/members", "invited")


@router.post("/invitations/{invitation_id}/revoke")
def revoke(invitation_id: Id, user: Admin, db: Db):
    work.revoke(db, user, invitation_id)
    return go("/members", "revoked")


@router.post("/members/{member_id}/remove")
def remove(member_id: Id, user: Admin, db: Db):
    work.remove_member(db, user, member_id)
    return go("/members", "removed")


# ---- subscription ----
@router.get("/subscription")
def subscription(request: Request, user: Owner, db: Db):
    return render(request, "subscription.html", user, plans=work.PLANS, used=work.usage(db, user["workspace_id"]))


@router.post("/subscription/plan")
def change_plan(request: Request, user: Owner, db: Db, plan: Text = ""):
    try:
        work.change_plan(db, user, plan)
    except work.WorkError as e:
        return render(request, "subscription.html", user, e.status, plans=work.PLANS,
                      used=work.usage(db, user["workspace_id"]), error=str(e))
    return go("/subscription", "plan")


@router.post("/subscription/{action}")
def change_subscription(action: str, user: Owner, db: Db):
    if action not in ("activate", "cancel", "reactivate"):
        raise work.WorkError("We could not find that page.", 404)
    work.change_subscription(db, user, action)
    return go("/subscription", action)
