"""What the application is for: its kind, purpose, roles, workflows and the services it depends on.

Every fact says where it comes from. What a person wrote or refused stays, whatever a later run finds.
"""

import hashlib
import json
import re
from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.enums import Confidence, DiscoverySource
from omniqa_contracts.quality import Provenance
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import Conflict, Invalid, LimitExceeded, NotFound
from ...core.ids import new_id
from ...db.models import ApplicationModel, BusinessRule, Feature, GraphNode, Project, TestRun
from .recognition import UNKNOWN, Domain, RiskPattern, Signal, applies, domains, recognize, vocabulary

MAX_FACTS = 200
# Packages that are clients of an outside service: package name -> service.
_SERVICES = {
    "stripe": "Stripe", "@stripe/stripe-js": "Stripe", "paypalrestsdk": "PayPal", "@paypal/checkout-server-sdk": "PayPal", "braintree": "Braintree",
    "adyen": "Adyen", "razorpay": "Razorpay", "twilio": "Twilio", "sendgrid": "SendGrid", "@sendgrid/mail": "SendGrid", "resend": "Resend",
    "mailgun.js": "Mailgun", "postmarker": "Postmark", "boto3": "Amazon Web Services", "aws-sdk": "Amazon Web Services", "openai": "OpenAI",
    "anthropic": "Anthropic", "@anthropic-ai/sdk": "Anthropic", "firebase": "Firebase", "firebase-admin": "Firebase", "algoliasearch": "Algolia",
    "auth0": "Auth0", "@auth0/nextjs-auth0": "Auth0", "@clerk/nextjs": "Clerk", "okta": "Okta", "slack-sdk": "Slack", "@slack/web-api": "Slack",
    "plaid": "Plaid", "plaid-python": "Plaid", "shopify": "Shopify", "elasticsearch": "Elasticsearch", "@elastic/elasticsearch": "Elasticsearch",
    "@supabase/supabase-js": "Supabase", "supabase": "Supabase", "google-cloud-storage": "Google Cloud Storage",
}


def get(db: Session, project_id: str) -> ApplicationModel:
    """The stored model, or an empty one that is not stored."""
    row = db.scalar(select(ApplicationModel).where(ApplicationModel.project_id == project_id))
    if row is not None:
        return row
    organization_id = db.scalar(select(Project.organization_id).where(Project.id == project_id))
    if organization_id is None:
        raise NotFound("Project not found")
    return ApplicationModel(organization_id=organization_id, project_id=project_id, domain=UNKNOWN, domain_confidence=Confidence.LOW,
                            domain_provenance=Provenance.UNVERIFIED, purpose="", facts=[], commit_sha=None)


def _stored(db: Session, project_id: str) -> ApplicationModel:
    row = get(db, project_id)
    if row not in db:
        db.add(row)
        db.flush()
    return row


def known_domain(row: ApplicationModel) -> Domain | None:
    if row.domain_confidence == Confidence.LOW and row.domain_provenance != Provenance.USER_SPECIFIED:
        return None
    return domains().get(row.domain)


def risk_patterns(db: Session, project_id: str) -> list[RiskPattern]:
    """Of the recognised or stated kind of application. Empty when the kind is not known: then the general techniques apply."""
    d = known_domain(get(db, project_id))
    return list(d.risks) if d else []


# ---------------------------------------------------------------- what is known from discovery and analysis
def _signals(nodes: list[GraphNode]) -> list[Signal]:
    out = []

    def path(kind: str, text: str, where: str) -> None:
        out.extend(Signal(kind, part, where) for part in text.split("/") if part and part[0] != "{" and part != "api")

    for n in nodes:
        if n.status == "rejected":
            continue
        if n.kind == "endpoint":
            path("api", n.key.partition(" ")[2], n.key)
        elif n.kind in ("page", "ui_route"):
            route = n.data.get("route") or (n.key if n.kind == "ui_route" else "")
            path("page", route, f"page {route}")
            for text in {n.data.get("heading"), n.label if n.kind == "page" else None} - {None, "", route}:
                out.append(Signal("text", str(text)[:120], f"page {route}"))
        elif n.kind == "form":
            out += [Signal("form", str(x), f"form {n.label}") for x in n.data.get("fields") or [] if x]
        elif n.kind == "model":
            out.append(Signal("model", n.label, f"model {n.label}"))
            out += [Signal("model", str(x), f"model {n.label}") for x in n.data.get("fields") or []]
        elif n.kind == "graphql_operation":
            out.append(Signal("api", n.label, f"GraphQL {n.label}"))
    return out


def _fact(kind: str, name: str, text: str, provenance: Provenance, basis: list[str]) -> dict[str, Any]:
    return {"key": f"{kind}:{name}"[:200], "kind": kind, "text": text[:1000], "provenance": str(provenance), "basis": basis[:10], "rejected": False}


def _role_facts(db: Session, project_id: str, nodes: list[GraphNode]) -> list[dict[str, Any]]:
    out = {}
    for n in nodes:
        if n.kind == "page":
            for role in n.data.get("roles") or []:
                out.setdefault(role, []).append(f"page {n.data.get('route') or n.key}")
    facts = [_fact("role", role.lower(), f"{role}: reaches {len(pages)} {'page' if len(pages) == 1 else 'pages'}", Provenance.OBSERVED, sorted(pages))
             for role, pages in sorted(out.items())]
    named = defaultdict(list)
    for d in db.scalars(select(BusinessRule.definition).where(BusinessRule.project_id == project_id, BusinessRule.kind == "permission",
                                                              BusinessRule.status.not_in(["rejected", "outdated"]))):
        for role in d.get("roles") or []:
            named[role.lower()].append(d.get("operation", ""))
    known = {r.lower() for r in out}
    facts += [_fact("role", role, f"{role}: named in the access checks of {len(ops)} {'operation' if len(ops) == 1 else 'operations'}",
                    Provenance.SOURCE_DERIVED, sorted(ops)) for role, ops in sorted(named.items()) if role not in known]
    return facts


def _workflow_facts(db: Session, project_id: str, features: list[Feature]) -> list[dict[str, Any]]:
    children = defaultdict(list)
    for f in features:
        if f.parent_id:
            children[f.parent_id].append(f)
    out = []
    for area in features:
        parts = sorted(children.get(area.id, ()), key=lambda f: f.key)
        if len(parts) < 2:
            continue
        seen = any({DiscoverySource.UI, DiscoverySource.API} & set(f.sources) for f in parts)
        out.append(_fact("workflow", area.key, f"{area.name}: {', '.join(f.name.lower() for f in parts[:12])}",
                         Provenance.OBSERVED if seen else Provenance.SOURCE_DERIVED, [f.key for f in parts]))
    for r in db.scalars(select(BusinessRule).where(BusinessRule.project_id == project_id, BusinessRule.kind == "transitions",
                                                   BusinessRule.status.not_in(["rejected", "outdated"])).order_by(BusinessRule.key)):
        if r.definition.get("allowed"):
            out.append(_fact("workflow", f"states:{r.key}", r.statement, Provenance(r.provenance), [f"rule {r.key}"]))
    return out


def _dependency_facts(db: Session, run: TestRun) -> list[dict[str, Any]]:
    from ..knowledge_graph.service import latest_bundle

    out: dict[str, dict[str, Any]] = {}
    found = latest_bundle(db, run.project_id)
    for d in found[1].dependencies if found else ():
        if service := _SERVICES.get(d.get("name", "").lower()):
            fact = out.setdefault(service.lower(), _fact("dependency", service.lower(), f"Uses {service}", Provenance.SOURCE_DERIVED, []))
            fact["basis"] = sorted({*fact["basis"], f"package {d['name']} in {d.get('manifest', '')}"})[:10]
    for origin in ((run.summary.get("discovery") or {}).get("external_origins") or [])[:50]:
        host = urlsplit(origin if "//" in origin else f"//{origin}").hostname or ""
        if host:
            out.setdefault(host, _fact("dependency", host, f"Its pages load from {host}", Provenance.OBSERVED, [f"request to {host}"]))
    return list(out.values())


def refresh(db: Session, run_id: str) -> None:
    """Called when the features of a run are known. Repeating it changes nothing."""
    run = db.get(TestRun, run_id)
    if run is None:
        raise NotFound("Run not found")
    row = _stored(db, run.project_id)
    nodes = list(db.scalars(select(GraphNode).where(GraphNode.project_id == run.project_id, GraphNode.kind.in_(
        ["endpoint", "page", "ui_route", "form", "model", "graphql_operation"])).order_by(GraphNode.id)))
    signals = _signals(nodes)
    basis: list[str] = []
    if row.domain_provenance != Provenance.USER_SPECIFIED:
        match = recognize(signals)
        row.domain, row.domain_confidence, basis = match.domain, match.confidence, match.basis
        row.domain_provenance = Provenance.INFERRED if match.domain != UNKNOWN else Provenance.UNVERIFIED
    features = [f for f in db.scalars(select(Feature).where(Feature.project_id == run.project_id).order_by(Feature.key))
                if f.review not in ("excluded", "merged")]
    facts = [*_role_facts(db, run.project_id, nodes), *_workflow_facts(db, run.project_id, features), *_dependency_facts(db, run)]
    row.commit_sha = run.commit_sha or row.commit_sha
    purpose = _purpose(db, run, row, features, facts, basis)
    _merge(row, [*purpose, *facts])
    _suggest_rules(db, row, signals)
    db.flush()


def _merge(row: ApplicationModel, facts: list[dict[str, Any]]) -> None:
    kept = {f["key"]: f for f in row.facts if f.get("rejected") or f.get("provenance") == Provenance.USER_SPECIFIED}
    fresh = [f for f in facts if f["key"] not in kept]
    row.facts = [*kept.values(), *fresh][:max(MAX_FACTS, len(kept))]
    purpose = next((f for f in row.facts if f["kind"] == "purpose" and not f.get("rejected")), None)
    row.purpose = purpose["text"] if purpose else ""


def _purpose(db: Session, run: TestRun, row: ApplicationModel, features: list[Feature], facts: list[dict[str, Any]],
             basis: list[str]) -> list[dict[str, Any]]:
    old = next((f for f in row.facts if f["kind"] == "purpose"), None)
    if old and (old.get("rejected") or old.get("provenance") == Provenance.USER_SPECIFIED):
        return []
    areas = [f.name for f in features if f.parent_id is None and not f.key.startswith("auth.") and f.key != "home"]
    if not areas:
        return []
    d = known_domain(row)
    offers = ", ".join(areas[:6]) + (" and more" if len(areas) > 6 else "")
    text = f"Probably an {d.name}" if d and d.name[0] in "aeiou" else f"Probably a {d.name}" if d else "The kind of application is not known"
    plain = _fact("purpose", "text", f"{text}. It offers: {offers}.", Provenance.INFERRED, basis or [f"feature {a}" for a in areas[:8]])

    context = {"kind": d.name if d else UNKNOWN, "features": [{"name": f.name, "roles": sorted(f.roles), "risk": f.risk} for f in features[:150]],
               "workflows": [f["text"] for f in facts if f["kind"] == "workflow"][:60], "roles": [f["text"] for f in facts if f["kind"] == "role"][:20],
               "services": [f["text"] for f in facts if f["kind"] == "dependency"][:20]}
    # How often a role was seen and in which order things were found is not a new content.
    content = hashlib.sha256(json.dumps({**context, "roles": sorted(re.sub(r":.*", "", r) for r in context["roles"])}, sort_keys=True).encode()).hexdigest()
    if old and old.get("content_hash") == content:
        return [old]  # also when a model wrote it: unchanged content is not sent again
    if not run.config.get("use_llm", True):
        return [plain]
    from ...agents import runner
    from ...agents.contracts import APPLICATION_PURPOSE

    if not runner.available():
        return [plain]
    try:
        reply = runner.run_agent(db, APPLICATION_PURPOSE, context, organization_id=run.organization_id, project_id=run.project_id, run_id=run.id)
    except LimitExceeded:
        reply = None
    if reply is None or not reply.purpose.strip():
        return [plain]
    return [{**plain, "text": reply.purpose.strip()[:1000], "basis": [*plain["basis"][:8], "written by a language model"], "content_hash": content}]


def _suggest_rules(db: Session, row: ApplicationModel, signals: list[Signal]) -> None:
    """The usual rules of this kind of application, as open questions for a person. They are only ever `inferred`."""
    from ..business_rules.service import suggest

    d, seen = known_domain(row), vocabulary(signals)
    found = [(f"domain:{d.key}:{r.key}", r.statement) for r in d.typical_rules if applies(r.applies_to, seen)] if d else []
    suggest(db, organization_id=row.organization_id, project_id=row.project_id, source="domain", statements=found)


# ---------------------------------------------------------------- what people correct
def correct(db: Session, project_id: str, changes: dict[str, Any]) -> ApplicationModel:
    row = _stored(db, project_id)
    if "domain" in changes:
        domain = changes["domain"]
        if domain is None:
            row.domain, row.domain_confidence, row.domain_provenance = UNKNOWN, Confidence.LOW, Provenance.UNVERIFIED
        elif domain != UNKNOWN and domain not in domains():
            raise Invalid(f"Choose one of: {', '.join([*domains(), UNKNOWN])}")
        else:
            row.domain, row.domain_confidence, row.domain_provenance = domain, Confidence.HIGH, Provenance.USER_SPECIFIED
    if "purpose" in changes:
        others = [f for f in row.facts if f["kind"] != "purpose"]
        text = (changes["purpose"] or "").strip()
        row.facts = [{**_fact("purpose", "text", text, Provenance.USER_SPECIFIED, []), "text": text}, *others] if text else others
        row.purpose = text
    db.flush()
    return row


def add_fact(db: Session, project_id: str, kind: str, text: str) -> ApplicationModel:
    row = _stored(db, project_id)
    if len(row.facts) >= 2 * MAX_FACTS:
        raise Conflict("There are too many facts. Remove some first.")
    if any(f["kind"] == kind and f["text"].casefold() == text.casefold() and not f.get("rejected") for f in row.facts):
        raise Conflict("This is already known")
    row.facts = [{**_fact(kind, new_id("fact"), text, Provenance.USER_SPECIFIED, []), "text": text}, *row.facts]
    db.flush()
    return row


def _find(row: ApplicationModel, key: str) -> dict[str, Any]:
    fact = next((f for f in row.facts if f["key"] == key), None)
    if fact is None:
        raise NotFound("Fact not found")
    return fact


def edit_fact(db: Session, project_id: str, key: str, text: str) -> ApplicationModel:
    row = _stored(db, project_id)
    _find(row, key)
    row.facts = [{**f, "text": text, "provenance": str(Provenance.USER_SPECIFIED), "rejected": False} if f["key"] == key else f for f in row.facts]
    if key.startswith("purpose:"):
        row.purpose = text
    db.flush()
    return row


def refuse_fact(db: Session, project_id: str, key: str) -> ApplicationModel:
    """What a person wrote is removed. What was found is kept as refused, so that the next run does not bring it back."""
    row = _stored(db, project_id)
    fact = _find(row, key)
    own = fact["provenance"] == Provenance.USER_SPECIFIED and key.split(":", 1)[1].startswith("fact_")
    row.facts = [{**f, "rejected": True} if f["key"] == key else f for f in row.facts if not (own and f["key"] == key)]
    if key.startswith("purpose:"):
        row.purpose = ""
    db.flush()
    return row
