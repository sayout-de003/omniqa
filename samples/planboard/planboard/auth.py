import hashlib
import hmac
import os
import secrets
import sqlite3
from typing import Annotated

from fastapi import Depends, HTTPException, Request

from .db import get_db, now

COOKIE = "planboard_session"
Db = Annotated[sqlite3.Connection, Depends(get_db)]


class LoginRequired(Exception):
    pass


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    return f"{salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, n=2**12, r=8, p=1).hex()}"


def check_password(password: str, stored: str) -> bool:
    salt, digest = stored.split("$")
    actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**12, r=8, p=1).hex()
    return hmac.compare_digest(actual, digest)


def sign_in(db: sqlite3.Connection, email: str, password: str) -> str | None:
    user = db.execute("select * from users where email = ?", (email.strip().lower(),)).fetchone()
    if not user or not check_password(password, user["password_hash"]):
        return None
    if not db.execute("select 1 from memberships where user_id = ?", (user["id"],)).fetchone():
        return None
    token = secrets.token_urlsafe(32)
    db.execute("insert into sessions (token, user_id, created_at) values (?, ?, ?)", (token, user["id"], now()))
    db.commit()
    return token


def sign_out(db: sqlite3.Connection, token: str) -> None:
    db.execute("delete from sessions where token = ?", (token,))
    db.commit()


def current_user(request: Request, db: Db) -> sqlite3.Row | None:
    """The person with the role and the workspace. Without a membership there is no access."""
    header = request.headers.get("authorization", "")
    token = header[7:] if header.lower().startswith("bearer ") else request.cookies.get(COOKIE)
    if not token:
        return None
    return db.execute(
        "select u.id, u.email, u.name, m.role, m.workspace_id, w.name as workspace, w.plan, w.status as workspace_status "
        "from sessions s join users u on u.id = s.user_id join memberships m on m.user_id = u.id "
        "join workspaces w on w.id = m.workspace_id where s.token = ?", (token,)).fetchone()


def require_user(request: Request, user: Annotated[sqlite3.Row | None, Depends(current_user)]) -> sqlite3.Row:
    if user is None:
        if request.url.path.startswith("/api/"):
            raise HTTPException(401, "Authentication required", {"WWW-Authenticate": "Bearer"})
        raise LoginRequired
    return user


def require_role(*roles: str):
    def dep(user: Annotated[sqlite3.Row, Depends(require_user)]) -> sqlite3.Row:
        if user["role"] not in roles:
            raise HTTPException(403, "You do not have access to this page.")
        return user

    return dep


Guest = Annotated[sqlite3.Row | None, Depends(current_user)]
User = Annotated[sqlite3.Row, Depends(require_user)]
Admin = Annotated[sqlite3.Row, Depends(require_role("admin", "owner"))]
Owner = Annotated[sqlite3.Row, Depends(require_role("owner"))]
