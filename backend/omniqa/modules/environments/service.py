import ipaddress
import json
import re
from urllib.parse import urlsplit

from omniqa_contracts.enums import Operation
from omniqa_contracts.protocol import Account, ConnectionCheckInput
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.crypto import decrypt, encrypt
from ...core.errors import Invalid, NotFound
from ...core.ids import new_id
from ...db.models import AuditEvent, Environment, Repository, TestAccount, TestJob

_HOST = re.compile(r"^(?:\[[0-9a-f:.]+\]|(?=.{1,253}(?::|$))[a-z0-9_](?:[a-z0-9_.-]*[a-z0-9])?)(?::(\d{1,5}))?$")
_LOCAL_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home.arpa")


def looks_private(host: str) -> bool:
    """An early, friendly refusal only. The worker's network layer is what enforces this, after DNS."""
    host = host.strip("[]").rstrip(".").lower()
    if host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return "." not in host or host.replace(".", "").isdigit()


def check_url(url: str, *, via_agent: bool) -> str:
    try:
        u = urlsplit(url.strip())
        host, _ = u.hostname, u.port
    except ValueError:
        raise Invalid("This is not a valid URL.") from None
    if u.scheme not in ("http", "https") or not host:
        raise Invalid("Use a full URL that starts with http:// or https://.")
    if u.username or u.password:
        raise Invalid("Do not put a username or password in the URL. Add a test account instead.")
    if not via_agent and looks_private(host):
        raise Invalid("This address is not on the public internet. Connect a local agent to test it.",
                      code="private_address")
    return url.strip().rstrip("/")


def check_hosts(hosts: list[str], *, via_agent: bool) -> list[str]:
    out = []
    for h in (x.strip().lower() for x in hosts):
        found = _HOST.match(h)
        if not found or (found[1] and not 0 < int(found[1]) < 65536):
            raise Invalid(f"'{h}' is not a host name. Use example.com or example.com:8443, without wildcards.")
        name = h[: -len(found[1]) - 1] if found[1] else h
        if not via_agent and looks_private(name):
            raise Invalid(f"'{h}' is not on the public internet. Connect a local agent to test it.",
                          code="private_address")
        out.append(h)
    return sorted(set(out))


def host_of(url: str) -> str:
    return urlsplit(url).netloc.lower()


def put_account(db: Session, env: Environment, role: str, username: str, password: str, login: dict) -> TestAccount:
    row = db.scalar(select(TestAccount).where(TestAccount.environment_id == env.id, TestAccount.role == role))
    if row is None:
        row = TestAccount(id=new_id("acct"), organization_id=env.organization_id, environment_id=env.id, role=role)
        db.add(row)
    row.secret = encrypt(env.organization_id, f"account:{row.id}", json.dumps({"username": username, "password": password}))
    row.login = login
    db.flush()
    return row


def resolve_accounts(db: Session, environment_id: str, roles: list[str]) -> list[Account]:
    """Decrypts the accounts of `roles` for a leased job, in that order, and audits the access."""
    if not roles:
        return []
    found = {a.role: a for a in db.scalars(select(TestAccount).where(
        TestAccount.environment_id == environment_id, TestAccount.role.in_(roles)))}
    out = []
    for role in dict.fromkeys(roles):
        a = found.get(role)
        if a is None:
            raise NotFound(f"No test account is stored for the role '{role}'.", code="account_missing")
        secret = json.loads(decrypt(a.organization_id, f"account:{a.id}", a.secret))
        out.append(Account(role=role, username=secret["username"], password=secret["password"], **a.login))
        db.add(AuditEvent(organization_id=a.organization_id, actor_type="system", actor_id="jobs",
                          action="credential.accessed", target_type="test_account", target_id=a.id,
                          data={"environment_id": environment_id, "role": role}))
    return out


def start_check(db: Session, env: Environment) -> TestJob:
    """`apply_connection_result` stores the outcome in `env.state` when the job ends."""
    from ..jobs.service import enqueue

    env.state, env.state_detail = "validating", ""
    return enqueue(db, organization_id=env.organization_id, project_id=env.project_id, run_id=None,
                   environment_id=env.id, operation=Operation.CONNECTION_CHECK,
                   input=ConnectionCheckInput(base_url=env.base_url),
                   idempotency_key=f"check:environment:{env.id}:{new_id('n')}", agent_id=env.agent_id)


def apply_connection_result(db: Session, job: TestJob) -> None:
    """Called by the job queue when a connection.check job ends: updates the repository or environment it checked."""
    result = job.result or {}
    output = result.get("output") or {}
    reachable = bool(result.get("ok")) and output.get("reachable") is True
    repository_id = job.payload.get("_repository_id")
    if repository_id:
        target = db.get(Repository, repository_id)
    else:
        target = db.get(Environment, job.environment_id) if job.environment_id else None
    if target:
        target.state = "ready" if reachable else "unreachable"
        target.state_detail = "" if reachable else str(
            output.get("detail") or result.get("error") or "The check did not finish.")[:1000]
