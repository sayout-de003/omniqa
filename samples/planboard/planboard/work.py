import re
import secrets
import sqlite3

from . import mail
from .auth import hash_password
from .db import now

PLANS = {"free": {"projects": 3, "seats": 3}, "team": {"projects": 5, "seats": 8}, "business": {"projects": 50, "seats": 50}}
ROLES = ("member", "admin", "owner")
TASK_STATUSES = ("todo", "doing", "done")
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class WorkError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def require_writable(user: sqlite3.Row) -> None:
    if user["workspace_status"] == "cancelled":
        raise WorkError("The subscription is cancelled, so this workspace is read-only. An owner can reactivate it.")


def count(db: sqlite3.Connection, sql: str, *params) -> int:
    return db.execute(sql, params).fetchone()[0]


def usage(db: sqlite3.Connection, workspace_id: int) -> dict[str, int]:
    return {
        "projects": count(db, "select count(*) from projects where workspace_id = ? and status = 'active'", workspace_id),
        "seats": count(db, "select count(*) from memberships where workspace_id = ?", workspace_id)
        + count(db, "select count(*) from invitations where workspace_id = ? and status = 'pending'", workspace_id),
    }


# ---- projects ----
def find_project(db: sqlite3.Connection, user: sqlite3.Row, project_id: int) -> sqlite3.Row:
    row = db.execute("select * from projects where id = ? and workspace_id = ?", (project_id, user["workspace_id"])).fetchone()
    if row is None:
        raise WorkError("We could not find this project.", 404)
    return row


def check_project_limit(db: sqlite3.Connection, user: sqlite3.Row) -> None:
    limit = PLANS[user["plan"]]["projects"]
    if usage(db, user["workspace_id"])["projects"] >= limit:
        db.rollback()
        raise WorkError(f"The {user['plan']} plan includes {limit} active projects. Archive a project or change the plan.")


def create_project(db: sqlite3.Connection, user: sqlite3.Row, name: str, description: str) -> int:
    require_writable(user)
    db.execute("begin immediate")
    check_project_limit(db, user)
    project_id = db.execute("insert into projects (workspace_id, name, description) values (?, ?, ?)",
                            (user["workspace_id"], name, description)).lastrowid
    db.commit()
    return project_id


def archive(db: sqlite3.Connection, user: sqlite3.Row, project_id: int) -> None:
    require_writable(user)
    if find_project(db, user, project_id)["status"] == "archived":
        raise WorkError("This project is already archived.")
    db.execute("update projects set status = 'archived' where id = ?", (project_id,))
    db.commit()


def restore(db: sqlite3.Connection, user: sqlite3.Row, project_id: int) -> None:
    require_writable(user)
    if find_project(db, user, project_id)["status"] == "active":
        raise WorkError("This project is already active.")
    db.execute("update projects set status = 'active' where id = ?", (project_id,))
    db.commit()


def delete_project(db: sqlite3.Connection, user: sqlite3.Row, project_id: int) -> None:
    require_writable(user)
    find_project(db, user, project_id)
    db.execute("delete from projects where id = ?", (project_id,))
    db.commit()


# ---- tasks ----
def find_task(db: sqlite3.Connection, user: sqlite3.Row, task_id: int) -> sqlite3.Row:
    row = db.execute("select t.* from tasks t join projects p on p.id = t.project_id where t.id = ? and p.workspace_id = ?",
                     (task_id, user["workspace_id"])).fetchone()
    if row is None:
        raise WorkError("We could not find this task.", 404)
    return row


def check_assignee(db: sqlite3.Connection, user: sqlite3.Row, assignee_id: int | None) -> None:
    if assignee_id is not None and not db.execute("select 1 from memberships where user_id = ? and workspace_id = ?",
                                                  (assignee_id, user["workspace_id"])).fetchone():
        raise WorkError("Choose a member of this workspace.", 422)


def create_task(db: sqlite3.Connection, user: sqlite3.Row, project_id: int, title: str, estimate_hours: int,
                assignee_id: int | None) -> int:
    if find_project(db, user, project_id)["status"] == "archived":
        raise WorkError("This project is archived. Restore it to add tasks.")
    check_assignee(db, user, assignee_id)
    task_id = db.execute("insert into tasks (project_id, title, estimate_hours, assignee_id) values (?, ?, ?, ?)",
                         (project_id, title, estimate_hours, assignee_id)).lastrowid
    db.commit()
    return task_id


def update_task(db: sqlite3.Connection, user: sqlite3.Row, task_id: int, changes: dict) -> None:
    require_writable(user)
    task = db.execute("select * from tasks where id = ?", (task_id,)).fetchone()
    if task is None:
        raise WorkError("We could not find this task.", 404)
    if db.execute("select status from projects where id = ?", (task["project_id"],)).fetchone()["status"] == "archived":
        raise WorkError("This project is archived. Restore it to change tasks.")
    if "assignee_id" in changes:
        check_assignee(db, user, changes["assignee_id"])
    if changes:
        columns = ", ".join(f"{k} = ?" for k in changes)
        db.execute(f"update tasks set {columns} where id = ?", (*changes.values(), task_id))
        db.commit()


def delete_task(db: sqlite3.Connection, user: sqlite3.Row, task_id: int) -> None:
    require_writable(user)
    find_task(db, user, task_id)
    db.execute("delete from tasks where id = ?", (task_id,))
    db.commit()


def search(db: sqlite3.Connection, user: sqlite3.Row, text: str) -> list[sqlite3.Row]:
    if not text.strip():
        return []
    return db.execute(
        "select t.id, t.title, t.status, p.id as project_id, p.name as project from tasks t join projects p on p.id = t.project_id "
        "where instr(lower(t.title), lower(?)) order by t.title limit 50", (text.strip(),)).fetchall()


def dashboard(db: sqlite3.Connection, user: sqlite3.Row) -> dict[str, int]:
    row = db.execute(
        "select count(*) as tasks, coalesce(sum(t.status = 'done'), 0) as done, "
        "coalesce(sum(case when t.status != 'done' then t.estimate_hours end), 0) as hours "
        "from tasks t join projects p on p.id = t.project_id where p.workspace_id = ?",
        (user["workspace_id"],)).fetchone()
    return {"active_projects": usage(db, user["workspace_id"])["projects"], "open_tasks": row["tasks"] - row["done"],
            "done_tasks": row["done"], "open_hours": row["hours"],
            "progress_percent": round(100 * row["done"] / row["tasks"]) if row["tasks"] else 0}


# ---- members ----
def members(db: sqlite3.Connection, user: sqlite3.Row) -> list[sqlite3.Row]:
    return db.execute("select u.id, u.name, u.email, m.role from memberships m join users u on u.id = m.user_id "
                      "where m.workspace_id = ? order by u.name", (user["workspace_id"],)).fetchall()


def invite(db: sqlite3.Connection, user: sqlite3.Row, email: str, role: str) -> int | None:
    """Returns the id of the new invitation, or None when all seats of the plan are taken."""
    require_writable(user)
    email = email.strip().lower()
    if not EMAIL.fullmatch(email) or len(email) > 200:
        raise WorkError("Enter a valid email address.", 422)
    if role not in ROLES:
        raise WorkError("Choose a role.", 422)
    if db.execute("select 1 from users u join memberships m on m.user_id = u.id where u.email = ?", (email,)).fetchone():
        raise WorkError("This person already has an account.")
    if db.execute("select 1 from invitations where workspace_id = ? and email = ? and status = 'pending'",
                    (user["workspace_id"], email)).fetchone():
        raise WorkError("This address already has an open invitation.")
    if usage(db, user["workspace_id"])["seats"] >= PLANS[user["plan"]]["seats"]:
        return None
    mail.deliver(email, f"Join {user['workspace']} on Planboard")
    invitation_id = db.execute(
        "insert into invitations (workspace_id, email, role, token, created_at) values (?, ?, ?, ?, ?)",
        (user["workspace_id"], email, role, secrets.token_urlsafe(16), now())).lastrowid
    db.commit()
    return invitation_id


def find_invitation(db: sqlite3.Connection, user: sqlite3.Row, invitation_id: int) -> sqlite3.Row:
    row = db.execute("select * from invitations where id = ? and workspace_id = ?",
                     (invitation_id, user["workspace_id"])).fetchone()
    if row is None:
        raise WorkError("We could not find this invitation.", 404)
    return row


def revoke(db: sqlite3.Connection, user: sqlite3.Row, invitation_id: int) -> None:
    find_invitation(db, user, invitation_id)
    if not db.execute("update invitations set status = 'revoked' where id = ? and status = 'pending'",
                      (invitation_id,)).rowcount:
        raise WorkError("This invitation is no longer open.")
    db.commit()


def open_invitation(db: sqlite3.Connection, token: str) -> sqlite3.Row:
    row = db.execute("select i.*, w.name as workspace, w.status as workspace_status from invitations i join workspaces w on w.id = i.workspace_id "
                     "where i.token = ?", (token,)).fetchone()
    if row is None:
        raise WorkError("We could not find this invitation.", 404)
    if row["status"] == "accepted":
        raise WorkError("This invitation was already used. Ask the workspace for a new one.", 410)
    require_writable(row)
    return row


def join(db: sqlite3.Connection, token: str, name: str, password: str) -> str:
    hashed = hash_password(password)
    db.execute("begin immediate")
    try:
        invitation = open_invitation(db, token)
    except WorkError:
        db.rollback()
        raise
    # Somebody who was removed before keeps the old record and starts again with a new name and password.
    db.execute("insert into users (email, name, password_hash) values (?, ?, ?) "
               "on conflict (email) do update set name = excluded.name, password_hash = excluded.password_hash",
               (invitation["email"], name, hashed))
    user_id = db.execute("select id from users where email = ?", (invitation["email"],)).fetchone()["id"]
    try:
        db.execute("insert into memberships (user_id, workspace_id, role) values (?, ?, ?)",
                   (user_id, invitation["workspace_id"], invitation["role"]))
    except sqlite3.IntegrityError:
        db.rollback()
        raise WorkError("This person already has an account.") from None
    db.execute("update invitations set status = 'accepted' where id = ?", (invitation["id"],))
    db.commit()
    return invitation["email"]


def remove_member(db: sqlite3.Connection, user: sqlite3.Row, member_id: int) -> None:
    require_writable(user)
    target = db.execute("select * from memberships where user_id = ? and workspace_id = ?",
                        (member_id, user["workspace_id"])).fetchone()
    if target is None:
        raise WorkError("We could not find this member.", 404)
    if member_id == user["id"]:
        raise WorkError("You cannot remove yourself.")
    if target["role"] == "owner" and user["role"] != "owner":
        raise WorkError("Only an owner can remove an owner.", 403)
    db.execute("delete from sessions where user_id = ?", (member_id,))
    db.execute("delete from memberships where user_id = ?", (member_id,))
    db.commit()


# ---- subscription ----
def change_plan(db: sqlite3.Connection, user: sqlite3.Row, plan: str) -> None:
    require_writable(user)
    if plan not in PLANS:
        raise WorkError("Choose a plan.", 422)
    used = usage(db, user["workspace_id"])
    for what, limit in PLANS[plan].items():
        if used[what] > limit:
            raise WorkError(f"The {plan} plan includes {limit} {what} and you use {used[what]}. Reduce them first.")
    db.execute("update workspaces set plan = ? where id = ?", (plan, user["workspace_id"]))
    db.commit()


def change_subscription(db: sqlite3.Connection, user: sqlite3.Row, action: str) -> None:
    """activate: trial to active. cancel: trial or active to cancelled. reactivate: cancelled to active."""
    sources, target = {"activate": (("trial",), "active"), "cancel": (("trial", "active"), "cancelled"),
                       "reactivate": (("cancelled",), "active")}[action]
    if user["workspace_status"] not in sources:
        raise WorkError(f"The subscription is {user['workspace_status']}, so this is not possible.")
    db.execute("update workspaces set status = ? where id = ?", (target, user["workspace_id"]))
    db.commit()
