import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel, Field

from . import work
from .auth import Admin, Db, Owner, User, sign_in

router = APIRouter(prefix="/api")
Id = Annotated[int, Path(ge=1, le=2**53)]


class Credentials(BaseModel):
    email: str
    password: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class Me(BaseModel):
    id: int
    email: str
    name: str
    role: str
    workspace: str


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field("", max_length=2000)


class ProjectPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    description: str = Field("", max_length=2000)


class ProjectOut(BaseModel):
    id: int
    name: str
    description: str
    status: str


class TaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    estimate_hours: int = Field(0, ge=0, le=1000)
    assignee_id: int | None = Field(None, ge=1, le=2**53)


class TaskPatch(TaskIn):
    title: str = Field("", min_length=1, max_length=200)
    status: Literal["todo", "doing", "done"] = "todo"


class TaskOut(BaseModel):
    id: int
    project_id: int
    title: str
    status: str
    estimate_hours: int
    assignee_id: int | None


class SearchHit(BaseModel):
    id: int
    title: str
    status: str
    project_id: int
    project: str


class DashboardOut(BaseModel):
    active_projects: int
    open_tasks: int
    done_tasks: int
    open_hours: int
    progress_percent: int


class MemberOut(BaseModel):
    id: int
    name: str
    email: str
    role: str


class InvitationIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    role: Literal["member", "admin", "owner"] = "member"


class InvitationOut(BaseModel):
    id: int
    email: str
    role: str
    status: str
    link: str


class SubscriptionOut(BaseModel):
    plan: str
    status: str
    project_limit: int
    projects: int
    seat_limit: int
    seats: int


class PlanIn(BaseModel):
    plan: Literal["free", "team", "business"]


def out(model: type[BaseModel], row: sqlite3.Row):
    return model(**{k: row[k] for k in model.model_fields})


def invitation_out(row: sqlite3.Row) -> InvitationOut:
    return InvitationOut(**{k: row[k] for k in ("id", "email", "role", "status")}, link=f"/join/{row['token']}")


def subscription_out(db: sqlite3.Connection, workspace_id: int) -> SubscriptionOut:
    row = db.execute("select * from workspaces where id = ?", (workspace_id,)).fetchone()
    limits, used = work.PLANS[row["plan"]], work.usage(db, workspace_id)
    return SubscriptionOut(plan=row["plan"], status=row["status"], project_limit=limits["projects"], projects=used["projects"],
                           seat_limit=limits["seats"], seats=used["seats"])


@router.post("/token")
def create_token(body: Credentials, db: Db) -> Token:
    token = sign_in(db, body.email, body.password)
    if token is None:
        raise HTTPException(401, "Wrong email or password")
    return Token(access_token=token)


@router.get("/me")
def me(user: User) -> Me:
    return out(Me, user)


@router.get("/dashboard")
def dashboard(user: User, db: Db) -> DashboardOut:
    """Figures of the active projects."""
    return DashboardOut(**work.dashboard(db, user))


@router.get("/projects")
def list_projects(user: User, db: Db) -> list[ProjectOut]:
    return [out(ProjectOut, r) for r in db.execute("select * from projects where workspace_id = ? order by name",
                                                   (user["workspace_id"],))]


@router.post("/projects", status_code=201)
def create_project(body: ProjectIn, user: Admin, db: Db) -> ProjectOut:
    return out(ProjectOut, work.find_project(db, user, work.create_project(db, user, body.name, body.description)))


@router.get("/projects/{project_id}")
def get_project(project_id: Id, user: User, db: Db) -> ProjectOut:
    return out(ProjectOut, work.find_project(db, user, project_id))


@router.patch("/projects/{project_id}")
def update_project(project_id: Id, body: ProjectPatch, user: Admin, db: Db) -> ProjectOut:
    """Changes the fields that are sent and keeps the others."""
    work.require_writable(user)
    project = work.find_project(db, user, project_id)
    db.execute("update projects set name = ?, description = ? where id = ?",
               (body.name or project["name"], body.description, project_id))
    db.commit()
    return out(ProjectOut, work.find_project(db, user, project_id))


@router.delete("/projects/{project_id}", status_code=204)
def delete_project(project_id: Id, user: Admin, db: Db) -> None:
    work.delete_project(db, user, project_id)


@router.post("/projects/{project_id}/archive")
def archive_project(project_id: Id, user: Admin, db: Db) -> ProjectOut:
    work.archive(db, user, project_id)
    return out(ProjectOut, work.find_project(db, user, project_id))


@router.post("/projects/{project_id}/restore")
def restore_project(project_id: Id, user: Admin, db: Db) -> ProjectOut:
    """Makes an archived project active again."""
    work.restore(db, user, project_id)
    return out(ProjectOut, work.find_project(db, user, project_id))


@router.get("/projects/{project_id}/tasks")
def list_tasks(project_id: Id, user: User, db: Db) -> list[TaskOut]:
    work.find_project(db, user, project_id)
    return [out(TaskOut, r) for r in db.execute("select * from tasks where project_id = ? order by id", (project_id,))]


@router.post("/projects/{project_id}/tasks", status_code=201)
def create_task(project_id: Id, body: TaskIn, user: User, db: Db) -> TaskOut:
    task_id = work.create_task(db, user, project_id, body.title, body.estimate_hours, body.assignee_id)
    return out(TaskOut, work.find_task(db, user, task_id))


@router.get("/tasks/{task_id}")
def get_task(task_id: Id, user: User, db: Db) -> TaskOut:
    return out(TaskOut, work.find_task(db, user, task_id))


@router.patch("/tasks/{task_id}")
def update_task(task_id: Id, body: TaskPatch, user: User, db: Db) -> TaskOut:
    """Changes the fields that are sent and keeps the others."""
    work.update_task(db, user, task_id, body.model_dump(exclude_unset=True))
    return out(TaskOut, db.execute("select * from tasks where id = ?", (task_id,)).fetchone())


@router.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: Id, user: User, db: Db) -> None:
    work.delete_task(db, user, task_id)


@router.get("/search")
def search(user: User, db: Db, q: Annotated[str, Query(max_length=100)] = "") -> list[SearchHit]:
    return [out(SearchHit, r) for r in work.search(db, user, q)]


@router.get("/members")
def list_members(user: User, db: Db) -> list[MemberOut]:
    return [out(MemberOut, r) for r in work.members(db, user)]


@router.delete("/members/{member_id}", status_code=204)
def remove_member(member_id: Id, user: Admin, db: Db) -> None:
    """The tasks of the person stay and become unassigned."""
    work.remove_member(db, user, member_id)


@router.get("/invitations")
def list_invitations(user: Admin, db: Db) -> list[InvitationOut]:
    return [invitation_out(r) for r in db.execute("select * from invitations where workspace_id = ? order by id",
                                                  (user["workspace_id"],))]


@router.post("/invitations", status_code=201)
def create_invitation(body: InvitationIn, user: Admin, db: Db) -> InvitationOut:
    invitation_id = work.invite(db, user, body.email, body.role)
    if invitation_id is None:
        raise HTTPException(409, "All seats of the plan are taken")
    return invitation_out(work.find_invitation(db, user, invitation_id))


@router.post("/invitations/{invitation_id}/revoke")
def revoke_invitation(invitation_id: Id, user: Admin, db: Db) -> InvitationOut:
    work.revoke(db, user, invitation_id)
    return invitation_out(work.find_invitation(db, user, invitation_id))


@router.get("/subscription")
def get_subscription(user: Admin, db: Db) -> SubscriptionOut:
    return subscription_out(db, user["workspace_id"])


@router.put("/subscription/plan")
def change_plan(body: PlanIn, user: Owner, db: Db) -> SubscriptionOut:
    work.change_plan(db, user, body.plan)
    return subscription_out(db, user["workspace_id"])


@router.post("/subscription/{action}")
def change_subscription(action: Literal["activate", "cancel", "reactivate"], user: Owner, db: Db) -> SubscriptionOut:
    """activate a trial, cancel, or reactivate. A cancelled workspace is read-only."""
    work.change_subscription(db, user, action)
    return subscription_out(db, user["workspace_id"])
