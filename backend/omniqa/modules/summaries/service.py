"""The weekly quality summary and reminders for assigned findings. Both are sent once per target and ISO week, however often
the daily maintenance runs."""

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...core.tenancy import system_session, tenant_session
from ...db.models import (
    Finding,
    Integration,
    Membership,
    Organization,
    Project,
    QualityAssessment,
    RegressionResult,
    RepairProposal,
    ScenarioExecution,
    TestRun,
    User,
    now,
)
from ..defect_intelligence.counting import counted
from ..notifications.service import KINDS, notify

log = structlog.get_logger()
OPEN = ("open", "triaged")


def week_start(at: datetime | None = None) -> datetime:
    """Monday 00:00 UTC of that week."""
    at = (at or now()).astimezone(UTC)
    return (at - timedelta(days=at.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def week_name(start: datetime) -> str:
    year, week, _ = start.isocalendar()
    return f"{year}-W{week:02d}"


def _pass_rate(db: Session, project_id: str, start: datetime, end: datetime) -> tuple[int, int]:
    """(passed, evaluated). A blocked or cancelled test has no result and is not counted."""
    E = ScenarioExecution
    rows = Counter(dict(db.execute(select(E.status, func.count()).where(
        E.project_id == project_id, E.purpose == "test", E.finished_at >= start, E.finished_at < end).group_by(E.status)).all()))
    return rows["passed"], rows["passed"] + rows["failed"]


def _quality(db: Session, project_id: str, start: datetime, end: datetime) -> QualityAssessment | None:
    """The last assessment of the week."""
    Q = QualityAssessment
    return db.scalar(select(Q).join(TestRun, TestRun.id == Q.run_id).where(
        Q.project_id == project_id, TestRun.finished_at >= start, TestRun.finished_at < end).order_by(Q.id.desc()).limit(1))


def build(db: Session, org_id: str, start: datetime) -> dict[str, Any]:
    """Counted from the stored runs and findings of [start, start + 7 days)."""
    end, before = start + timedelta(days=7), start - timedelta(days=7)
    projects = []
    for p in db.scalars(select(Project).where(Project.organization_id == org_id, Project.archived_at.is_(None)).order_by(Project.name)):
        runs = list(db.scalars(select(TestRun).where(TestRun.project_id == p.id, TestRun.kind != "discovery",
                                                     TestRun.finished_at >= start, TestRun.finished_at < end)))
        in_week = lambda c, a=start, b=end: (c >= a, c < b)  # noqa: E731
        F, own = Finding, Finding.project_id == p.id

        def count(*where, column=F.id) -> int:
            return db.scalar(select(func.count(column)).where(*where)) or 0

        passed, evaluated = _pass_rate(db, p.id, start, end)
        old_passed, old_evaluated = _pass_rate(db, p.id, before, start)
        regressions = db.scalars(select(RegressionResult.newly_failing).where(RegressionResult.run_id.in_([r.id for r in runs]))).all() if runs else []
        quality, earlier = _quality(db, p.id, start, end), _quality(db, p.id, before, start)
        projects.append({
            "id": p.id, "name": p.name, "runs": len(runs), "quality_index": quality.index if quality else None,
            "previous_quality_index": earlier.index if earlier else None, "quality_coverage": quality.coverage if quality else None,
            "ready": quality.readiness.get("ready") if quality else None, "assessed": quality is not None, "runs_by_status": dict(Counter(r.status for r in runs)),
            "gate_passed": sum(r.gate.get("passed") is True for r in runs), "gate_failed": sum(r.gate.get("passed") is False for r in runs),
            "tests_passed": passed, "tests_evaluated": evaluated,
            "pass_percent": round(100 * passed / evaluated, 1) if evaluated else None,
            "previous_pass_percent": round(100 * old_passed / old_evaluated, 1) if old_evaluated else None,
            "scenarios_newly_failing": len({s for x in regressions for s in x}),
            "new_findings": count(own, counted(), *in_week(F.created_at)),
            "verified_fixed": count(own, F.status == "verified_fixed", *in_week(F.updated_at)),
            "open_findings": dict(db.execute(select(F.severity, func.count()).where(own, F.status.in_(OPEN), counted()).group_by(F.severity)).all()),
            "repairs_merged": count(RepairProposal.project_id == p.id, RepairProposal.status == "merged",
                                    *in_week(RepairProposal.updated_at), column=RepairProposal.id)})
    return {"week": week_name(start), "from": start.date().isoformat(), "to": (end - timedelta(days=1)).date().isoformat(), "projects": projects}


def _quality_text(p: dict[str, Any]) -> str:
    if not p.get("assessed"):
        return ""
    ready = {True: "ready", False: "not ready"}.get(p["ready"], "readiness not known")
    if p["quality_index"] is None:
        return f" Too little was tested for a quality index; {ready}."
    old = p["previous_quality_index"]
    return (f" Quality index {p['quality_index']:g} of 100" + (f" ({old:g} the week before)" if old is not None else "")
            + f", with {round(100 * p['quality_coverage'])}% tested; {ready}.")


def as_text(s: dict[str, Any]) -> str:
    out = []
    for p in s["projects"]:
        opened = p["open_findings"]
        total = sum(opened.values())
        if not (p["runs"] or p["new_findings"] or total):
            continue
        rate = "no test results"
        if p["pass_percent"] is not None:
            old = p["previous_pass_percent"]
            rate = f"{p['pass_percent']:g}% of tests passed" + (f" ({old:g}% the week before)" if old is not None else "")
        serious = "".join(f", {opened[k]} {k}" for k in ("critical", "high") if opened.get(k))
        out.append(f"{p['name']}: {p['runs']} runs, {rate}. {p['gate_failed']} quality gates failed. {p['new_findings']} new findings, "
                   f"{p['verified_fixed']} verified as fixed, {total} open{serious}.{_quality_text(p)}")
    return "\n".join(out)


def _organizations(event: str) -> list[str]:
    """Those with a target that may listen. `notify` checks the exact subscription."""
    with system_session() as db:
        return list(db.scalars(select(Organization.id).where(Organization.deleted_at.is_(None), Organization.id.in_(
            select(Integration.organization_id).where(Integration.kind.in_(KINDS), Integration.state == "connected")))))


def _for_each(event: str, send) -> int:
    sent = 0
    for org_id in _organizations(event):
        try:
            with tenant_session(org_id) as db:
                sent += send(db, org_id)
        except Exception:  # one organization's data must not stop the others
            log.exception("summary_failed", organization_id=org_id, summary=event)
    return sent


def send_weekly(at: datetime | None = None) -> int:
    start = week_start(at) - timedelta(days=7)

    def send(db: Session, org_id: str) -> int:
        summary = build(db, org_id, start)
        body = as_text(summary)
        if not body:
            return 0  # nothing happened and nothing is open
        return notify(db, organization_id=org_id, event="quality.weekly", title=f"Weekly quality summary, {summary['from']} to {summary['to']}",
                      body=body, url="/", data=summary, dedup_key=f"quality.weekly:{summary['week']}")

    return _for_each("quality.weekly", send)


def send_reminders(at: datetime | None = None) -> int:
    """One message per person and week with the findings that are assigned to them and still open."""
    week = week_name(week_start(at))

    def send(db: Session, org_id: str) -> int:
        rows = db.execute(select(Finding, Project.name, User.id, User.name, User.email).join(Project, Project.id == Finding.project_id).join(
            User, User.id == Finding.assignee_id).join(
            Membership, (Membership.user_id == User.id) & (Membership.organization_id == org_id)).where(
            Finding.organization_id == org_id, Finding.status.in_(OPEN), Project.archived_at.is_(None),
            Finding.created_at < (at or now()) - timedelta(days=1))).all()
        people: dict[tuple[str, str, str], list[tuple[Finding, str]]] = defaultdict(list)
        for f, project, *person in rows:
            people[tuple(person)].append((f, project))
        sent = 0
        order = ["critical", "high", "medium", "low"]
        for (user_id, name, email), items in people.items():
            items.sort(key=lambda x: (order.index(x[0].severity) if x[0].severity in order else 9, x[0].id))
            lines = [f"{f.severity}: {' '.join(f.title.split())} ({project})" for f, project in items[:20]]
            if len(items) > 20:
                lines.append(f"and {len(items) - 20} more")
            first = items[0][0]
            sent += notify(
                db, organization_id=org_id, event="finding.reminder", body="\n".join(lines), email_to=[email],
                title=f"{len(items)} open {'finding is' if len(items) == 1 else 'findings are'} assigned to {name or email}",
                url=f"/projects/{first.project_id}/findings/{first.id}", dedup_key=f"finding.reminder:{user_id}:{week}",
                data={"assignee_id": user_id, "finding_ids": [f.id for f, _ in items[:200]], "count": len(items)})
        return sent

    return _for_each("finding.reminder", send)
