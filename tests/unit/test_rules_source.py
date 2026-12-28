"""Business rules read in code. Fixture repositories are written to tmp_path and never executed. As important as what is found is
what must not be found: a wrong rule makes a wrong finding."""

import textwrap

import pytest
from omniqa_contracts.quality import SourceRule
from omniqa_worker.repo.analyze import analyze_tree

APP = """
    from fastapi import Depends, FastAPI, HTTPException
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

    app = FastAPI()

    class Base(DeclarativeBase): ...
"""


@pytest.fixture
def read(tmp_path):
    def make(files: dict[str, str]) -> list[SourceRule]:
        for path, body in files.items():
            p = tmp_path / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(textwrap.dedent(body).lstrip("\n"))
        bundle = analyze_tree(tmp_path)
        assert not [n for n in bundle.unresolved if n.startswith("Business rules could not be read")]
        return [SourceRule.model_validate(r) for r in bundle.rules]

    return make


def of(rules, kind):
    return [r.definition for r in rules if r.definition.type == kind]


def limits(rules):
    return {(d.entity, d.field, d.of, d.minimum, d.maximum, d.exclusive) for d in of(rules, "limit") if d.max_expression is None}


def test_limits_declared_in_pydantic(read):
    rules = read({"app.py": """
        from pydantic import BaseModel, Field

        class ParcelCreate(BaseModel):
            weight: int = Field(ge=1, le=30)
            label: str = Field(min_length=2, max_length=40)
            fee: float = Field(gt=0)
    """})
    assert {("parcel", "weight", "value", 1, 30, False), ("parcel", "label", "length", 2, 40, False), ("parcel", "fee", "value", 0, None, True)} <= limits(rules)
    key = next(r.key for r in rules if r.definition.type == "limit" and r.definition.field == "weight")
    assert key == "limit:parcel.weight:ParcelCreate"


def test_keys_do_not_move_with_the_code(read):
    body = """
        from pydantic import BaseModel, Field

        class ParcelCreate(BaseModel):
            weight: int = Field(ge=1, le=30)
    """
    first = {r.key for r in read({"app.py": body})}
    assert first and first == {r.key for r in read({"app.py": "# moved\n\n\n" + textwrap.dedent(body)})}


def test_limits_in_zod_and_in_a_check_constraint(read):
    rules = read({"src/schema.ts": """
        import { z } from "zod";
        export const parcelSchema = z.object({ weight: z.number().int().min(1).max(30), label: z.string().max(40) });
    """, "schema.sql": """
        CREATE TABLE tickets (
          id serial PRIMARY KEY,
          seats integer NOT NULL CHECK (seats BETWEEN 1 AND 8),
          code varchar(12) UNIQUE
        );
    """})
    assert {("parcel", "weight", "value", 1, 30, False), ("parcel", "label", "length", None, 40, False), ("ticket", "seats", "value", 1, 8, False)} <= limits(rules)
    assert ("ticket", ["code"]) in [(d.entity, d.fields) for d in of(rules, "unique")]


def test_a_guard_that_refuses_is_a_limit(read):
    rules = read({"app.py": APP + """
    class Parcel(Base):
        __tablename__ = "parcels"
        id: Mapped[int] = mapped_column(primary_key=True)
        weight: Mapped[int]

    @app.post("/parcels")
    def create_parcel(body: dict):
        if body["weight"] < 1 or body["weight"] > 30:
            raise HTTPException(422, "Weight must be 1 to 30")
        return {}
    """})
    assert any(x[:2] == ("parcel", "weight") and x[3:5] == (1, 30) for x in limits(rules))


@pytest.mark.parametrize("body", [
    "if body['weight'] > 30:\n            log('heavy')",  # says something, refuses nothing
    "if body['weight'] > 30 and body['express']:\n            raise HTTPException(422, 'no')",  # only for some
    "if vip:\n            if body['weight'] > 30:\n                raise HTTPException(422, 'no')",
    "if body['weight'] > 30:\n            raise RuntimeError('broken')",  # a fault, not an answer
    "if body['page'] > 30:\n            raise HTTPException(422, 'no')",  # technical
])
def test_these_guards_are_no_limits(read, body):
    rules = read({"app.py": APP + f"""
    class Parcel(Base):
        __tablename__ = "parcels"
        id: Mapped[int] = mapped_column(primary_key=True)
        weight: Mapped[int]

    @app.post("/parcels")
    def create_parcel(body: dict, vip: bool = False):
        {body}
        return {{}}
    """})
    assert limits(rules) == set()


STATES = """
    from enum import StrEnum

    class ParcelStatus(StrEnum):
        PACKED = "packed"
        SENT = "sent"
        LOST = "lost"

    class Parcel(Base):
        __tablename__ = "parcels"
        id: Mapped[int] = mapped_column(primary_key=True)
        status: Mapped[ParcelStatus]

    PARCEL_TRANSITIONS = {
        ParcelStatus.PACKED: {ParcelStatus.SENT},
        ParcelStatus.SENT: {ParcelStatus.LOST},
        ParcelStatus.LOST: set(),
    }
"""


def test_a_table_is_complete_only_when_the_code_enforces_it(read):
    enforced = """
    @app.post("/parcels/{parcel_id}/status")
    def change(parcel: Parcel, new: ParcelStatus):
        if new not in PARCEL_TRANSITIONS[parcel.status]:
            raise HTTPException(409, "Not possible")
        parcel.status = new
    """
    (rule,) = [d for d in of(read({"app.py": APP + STATES + enforced}), "transitions") if d.allowed]
    assert rule.complete and rule.entity == "parcel" and {(c.source, c.to) for c in rule.allowed} == {("packed", "sent"), ("sent", "lost")}


def test_a_table_that_nothing_enforces_is_not_complete(read):
    (rule,) = [d for d in of(read({"app.py": APP + STATES}), "transitions") if d.allowed]
    assert not rule.complete


def test_a_guarded_change_of_state_is_known_but_not_all_of_them(read):
    rules = read({"src/parcels.js": """
        const express = require("express");
        const router = express.Router();
        const Parcel = require("./parcel");

        router.post("/parcels/:id/send", async (req, res) => {
          const parcel = await Parcel.findById(req.params.id);
          if (parcel.status !== "packed") return res.status(409).json({ error: "Not packed" });
          parcel.status = "sent";
          await parcel.save();
          res.json(parcel);
        });
        module.exports = router;
    """, "src/parcel.js": """
        const mongoose = require("mongoose");
        const parcelSchema = new mongoose.Schema({ status: { type: String, enum: ["packed", "sent", "lost"], default: "packed" } });
        module.exports = mongoose.model("Parcel", parcelSchema);
    """})
    found = of(rules, "transitions")
    assert found and not any(d.complete for d in found)
    assert ("packed", "sent") in {(c.source, c.to) for d in found for c in d.allowed}


def test_words_that_only_look_like_a_state(read):
    rules = read({"app.py": """
        from typing import Literal
        from pydantic import BaseModel

        class Address(BaseModel):
            state: Literal["CA", "NY", "TX"]
            estate: Literal["house", "flat"]

        class Anfrage(BaseModel):
            rezept: Literal["kurz", "lang"]
    """})
    assert of(rules, "transitions") == []


def test_ownership_and_roles(read):
    rules = read({"app.py": APP + """
    def current_user(): ...
    def require_admin(user=Depends(current_user)): ...

    class Parcel(Base):
        __tablename__ = "parcels"
        id: Mapped[int] = mapped_column(primary_key=True)
        owner_id: Mapped[int]

    @app.get("/parcels/{parcel_id}")
    def get_parcel(parcel_id: int, user=Depends(current_user)):
        parcel = db.get(Parcel, parcel_id)
        if parcel.owner_id != user.id:
            raise HTTPException(403)
        return parcel

    @app.delete("/parcels/{parcel_id}", dependencies=[Depends(require_admin)])
    def delete_parcel(parcel_id: int): ...
    """})
    assert [(d.entity, d.owner_field, d.routes) for d in of(rules, "ownership")] == [("parcel", "owner_id", ["GET /parcels/{parcel_id}"])]
    assert [(d.operation, d.roles) for d in of(rules, "permission")] == [("DELETE /parcels/{parcel_id}", ["admin"])]


def test_the_organization_is_no_owner(read):
    rules = read({"app.py": APP + """
    class Parcel(Base):
        __tablename__ = "parcels"
        id: Mapped[int] = mapped_column(primary_key=True)
        organization_id: Mapped[int]

    @app.get("/parcels/{parcel_id}")
    def get_parcel(parcel_id: int, user=None):
        parcel = db.get(Parcel, parcel_id)
        if parcel.organization_id != user.organization_id:
            raise HTTPException(404)
        return parcel
    """})
    assert of(rules, "ownership") == []


SUM = """
    class Parcel(Base):
        __tablename__ = "parcels"
        id: Mapped[int] = mapped_column(primary_key=True)
        postage: Mapped[int]
        rebate: Mapped[int]
        total: Mapped[int]

    def price(parcel: Parcel):
        parcel.total = parcel.postage - parcel.rebate
"""


def test_a_total_is_a_formula(read):
    assert [(d.entity, d.expression) for d in of(read({"app.py": APP + SUM}), "formula")] == [("parcel", "total == postage - rebate")]


def test_two_calculations_of_one_total_are_no_rule(read):
    other = """
    def reprice(parcel: Parcel):
        parcel.total = parcel.postage + parcel.rebate
    """
    assert of(read({"app.py": APP + SUM + other}), "formula") == []


def test_a_search_before_creating_makes_a_field_unique(read):
    text = APP + """
    class Badge(Base):
        __tablename__ = "badges"
        id: Mapped[int] = mapped_column(primary_key=True)
        email: Mapped[str]

    @app.post("/badges")
    def create_badge(body: dict):
        if db.query(Badge).filter_by(email=body["email"]).first():
            raise HTTPException(409, "Already exists")
        db.add(%s)
    """
    assert [(d.entity, d.fields) for d in of(read({"app.py": text % "Badge(email=body['email'])"}), "unique")] == [("badge", ["email"])]


def test_a_search_for_something_else_makes_nothing_unique(read):
    rules = read({"app.py": APP + """
    class Ban(Base):
        __tablename__ = "bans"
        id: Mapped[int] = mapped_column(primary_key=True)
        email: Mapped[str]

    @app.post("/sign-up")
    def sign_up(body: dict):
        if db.query(Ban).filter_by(email=body["email"]).first():
            raise HTTPException(409, "Not allowed")
        return {}
    """})
    assert of(rules, "unique") == []


def test_tests_examples_and_answers_state_no_rules(read):
    model = """
        from pydantic import BaseModel, Field

        class {}(BaseModel):
            weight: int = Field(ge=1, le=30)
    """
    assert read({"tests/test_app.py": model.format("Parcel"), "examples/demo.py": model.format("Parcel"), "app.py": model.format("ParcelResponse")}) == []


def test_broken_code_does_not_stop_the_rest(read):
    rules = read({"bad.py": "def (:\n", "bad.ts": "const = {{{", "app.py": """
        from pydantic import BaseModel, Field

        class ParcelCreate(BaseModel):
            weight: int = Field(ge=1)
    """})
    assert ("parcel", "weight", "value", 1, None, False) in limits(rules)
