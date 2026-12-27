"""Keyset pagination on time-ordered ids: ?limit=50&cursor=<id> -> {"items": [...], "next_cursor": id | null}."""

from typing import Annotated, Any

from fastapi import Depends, Query
from pydantic import BaseModel
from sqlalchemy import Select
from sqlalchemy.orm import Session


class PageParams:
    def __init__(self, limit: Annotated[int, Query(ge=1, le=200)] = 50, cursor: str | None = None):
        self.limit, self.cursor = limit, cursor


Page = Annotated[PageParams, Depends()]


class PageOut[T](BaseModel):
    items: list[T]
    next_cursor: str | None = None


def paginate(db: Session, stmt: Select, model: Any, page: PageParams, serialize) -> dict[str, Any]:
    if page.cursor:
        stmt = stmt.where(model.id < page.cursor)
    rows = list(db.scalars(stmt.order_by(model.id.desc()).limit(page.limit + 1)))
    more = len(rows) > page.limit
    rows = rows[: page.limit]
    return {"items": [serialize(r) for r in rows], "next_cursor": rows[-1].id if more else None}
