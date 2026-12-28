import os
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime

SCHEMA = """
create table workspaces (id integer primary key, name text not null, plan text not null, status text not null);
create table users (id integer primary key, email text not null unique, name text not null, password_hash text not null);
create table memberships (
  user_id integer primary key references users(id) on delete cascade,
  workspace_id integer not null references workspaces(id), role text not null
);
create table sessions (
  token text primary key, user_id integer not null references users(id) on delete cascade, created_at text not null
);
create table invitations (
  id integer primary key, workspace_id integer not null references workspaces(id), email text not null, role text not null,
  token text not null unique, status text not null default 'pending', created_at text not null
);
create table projects (
  id integer primary key, workspace_id integer not null references workspaces(id), name text not null,
  description text not null default '', status text not null default 'active'
);
create table tasks (
  id integer primary key, project_id integer not null references projects(id) on delete cascade, title text not null,
  status text not null default 'todo', estimate_hours integer not null default 0, assignee_id integer references users(id)
);
"""
TABLES = ("tasks", "projects", "invitations", "sessions", "memberships", "users", "workspaces")

WORKSPACES = [("Alder Studio", "team", "active"), ("Birch Labs", "free", "trial")]
USERS = [("owner", "Olga Owner", 1, "owner"), ("admin", "Arno Admin", 1, "admin"), ("member", "Mira Member", 1, "member"),
         ("tom", "Tom Weber", 1, "member"), ("nina", "Nina Lind", 1, "member"), ("birch", "Bruno Birch", 2, "owner"),
         ("bea", "Bea Holm", 2, "member")]
PROJECTS = [
    (1, "Website relaunch", "New pages, new texts, same address.", "active"),
    (1, "Spring campaign", "Posters, mailing and a small film.", "active"),
    (1, "Customer survey", "Twelve questions for existing customers.", "active"),
    (1, "Office move", "Finished last year.", "archived"),
    (2, "Sensor prototype", "Second board revision.", "active"),
    (2, "Patent application", "Draft with the lawyers.", "active"),
]
TASKS = [
    (1, "Write the start page", "done", 6, 3), (1, "Choose photos", "doing", 4, 4), (1, "Test the contact form", "todo", 2, 3),
    (1, "Plan the redirects", "todo", 3, None), (2, "Brief the printer", "done", 1, 5), (2, "Cut the film", "doing", 16, 4),
    (2, "Send the mailing", "todo", 3, None), (3, "Draft the questions", "done", 5, 2), (3, "Invite customers", "todo", 2, 5),
    (4, "Pack the archive", "done", 8, 4), (4, "Return the keys", "todo", 1, None), (4, "Cancel the old lease", "todo", 1, 2),
    (5, "Order circuit boards", "doing", 2, 6), (5, "Measure the noise", "todo", 12, 7), (6, "Review the claims", "todo", 9, 6),
]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(os.environ.get("PLANBOARD_DB", "planboard.db"), check_same_thread=False, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("pragma foreign_keys = on")
    return con


def get_db() -> Iterator[sqlite3.Connection]:
    con = connect()
    try:
        yield con
    finally:
        con.close()


def seed(con: sqlite3.Connection) -> None:
    from .auth import hash_password

    con.executemany("insert into workspaces (id, name, plan, status) values (?, ?, ?, ?)",
                    [(n, *w) for n, w in enumerate(WORKSPACES, 1)])
    for number, (email, name, workspace_id, role) in enumerate(USERS, 1):
        con.execute("insert into users (id, email, name, password_hash) values (?, ?, ?, ?)",
                    (number, f"{email}@planboard.test", name, hash_password(f"Planboard-{role}-1")))
        con.execute("insert into memberships (user_id, workspace_id, role) values (?, ?, ?)", (number, workspace_id, role))
    con.executemany("insert into projects (id, workspace_id, name, description, status) values (?, ?, ?, ?, ?)",
                    [(n, *p) for n, p in enumerate(PROJECTS, 1)])
    con.executemany("insert into tasks (id, project_id, title, status, estimate_hours, assignee_id) values (?, ?, ?, ?, ?, ?)",
                    [(n, *t) for n, t in enumerate(TASKS, 1)])
    con.execute("insert into invitations (workspace_id, email, role, token, created_at) "
                "values (1, 'lena@example.com', 'member', 'welcome-lena-7Qx2', ?)", (now(),))


def init() -> None:
    con = connect()
    try:
        if not con.execute("select 1 from sqlite_master where name = 'users'").fetchone():
            con.executescript(SCHEMA)
            seed(con)
            con.commit()
    finally:
        con.close()


def reset() -> None:
    con = connect()
    try:
        for table in TABLES:
            con.execute(f"delete from {table}")
        seed(con)
        con.commit()
    finally:
        con.close()
