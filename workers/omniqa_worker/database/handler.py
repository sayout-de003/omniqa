"""database.check"""

import contextlib

from omniqa_contracts.enums import EvidenceType

from ..errors import EnvironmentFailure
from .checks import Checker
from .engines import MAX_TABLES, QueryFailed, connect

MAX_FINDINGS = 200


def check(ctx) -> dict:
    ctx.event("database.connecting", f"Opening the {ctx.input.engine} database for reading only")
    with contextlib.closing(connect(ctx)) as db:
        ctx.check_cancelled()
        try:
            schema = db.schema()
        except QueryFailed as e:
            raise EnvironmentFailure(f"The list of tables could not be read: the query {e}") from None
        c = Checker(db, schema, only=ctx.input.tables, row_limit=ctx.input.row_limit, expected=ctx.input.expected_models,
                    check=ctx.check_cancelled)
        ctx.event("database.checking", f"Checking {len(c.tables)} tables")
        c.run(ctx.input.checks)
    notes = list(dict.fromkeys(c.notes))
    if len(schema.tables) >= MAX_TABLES:
        notes.append(f"Only the first {MAX_TABLES} tables were checked.")
    if c.sampled:
        notes.append(f"In {len(c.sampled)} tables of unknown or larger size, at most {ctx.input.row_limit} rows were "
                     "examined per check.")
    if not ctx.input.expected_models:
        notes.append("There are no models from a repository, so nulls, duplicates and differences could not be checked.")
    if len(c.found) > MAX_FINDINGS:
        notes.append(f"Only the first {MAX_FINDINGS} of {len(c.found)} results are listed.")
    metrics = {"engine": ctx.input.engine, "tables": len(c.tables), "models_compared": len(c.models), "queries": c.queries,
               "results": len(c.found), "notes": notes[:50], "not_finished": c.unfinished[:50]}
    found = c.found[:MAX_FINDINGS]
    report = ctx.upload_json(EvidenceType.SCAN_REPORT, {"database": metrics, "results": [o.model_dump(mode="json") for o in found]},
                             "Database check")
    for o in found:
        o.evidence_ids = [report]
    problems = {}
    if c.missing_tables:
        problems["database"] = f"These tables do not exist: {', '.join(c.missing_tables[:10])}."
    elif not c.tables:
        problems["database"] = "The account can read no tables."
    elif c.unfinished:
        problems["database"] = f"{len(c.unfinished)} queries did not finish. First: {c.unfinished[0]}."
    ctx.event("database.checked", f"Found {len(found)} problems in {len(c.tables)} tables")
    return {"observations": [o.model_dump(mode="json") for o in found], "metrics": {"database": metrics}, "problems": problems}
