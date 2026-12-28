"""Commands for the operator of a server: python -m omniqa.admin <command>. They need the system database URL.

    rotate-keys [--check]                       re-encrypt stored secrets with the current master key; can be repeated
    set-plan --organization ID --plan KEY       for contracts such as Enterprise
    clear-ip-rules --organization ID            when an organisation locked itself out
    clear-sso-required --organization ID        when no owner with MFA is left to do it
"""

import argparse
import sys
from collections import Counter

from sqlalchemy import select

from .core import rotation
from .core.config import get_settings
from .core.policies import Policies
from .core.tenancy import system_session
from .db.models import AuditEvent, Organization, OrganizationKey, Subscription
from .modules.usage.plans import PLANS


def rotate_keys(check: bool) -> int:
    s = get_settings()
    current = f"v2:{s.master_key_version}:"
    failed: Counter = Counter()
    if not check:
        changed: Counter = Counter()
        for table, c, f in rotation.reencrypt():
            changed[table] += c
            failed[table] += f
            print(f"{table}: {changed[table]} re-encrypted, {failed[table]} failed", flush=True)
    left = rotation.remaining()
    with system_session() as db:
        own = {f"v3:{k}:" for k in db.scalars(select(OrganizationKey.id).where(OrganizationKey.active))}
    old = {k: n for k, n in left.items() if k != current and k not in own}
    print(f"Current key: version {s.master_key_version}. Values that still need another key: {sum(old.values())}")
    for k, n in sorted(old.items()):
        print(f"  {k} {n}")
    if not old:
        print("The previous master keys can be removed from OMNIQA_MASTER_KEYS_PREVIOUS. "
              "Keep them with the backups that were made before today.")
    return 1 if old or sum(failed.values()) else 0


def _organization(db, org_id: str) -> Organization:
    org = db.scalar(select(Organization).where(Organization.id == org_id).with_for_update())
    if org is None:
        sys.exit("No organization has this id.")
    return org


def _audit(db, org_id: str, action: str, **data) -> None:
    db.add(AuditEvent(organization_id=org_id, actor_type="system", actor_id="operator", action=action,
                      target_type="organization", target_id=org_id, data=data))


def change_policy(org_id: str, **values) -> int:
    with system_session() as db:
        org = _organization(db, org_id)
        new = Policies.model_validate(Policies.of(org.settings).model_dump(mode="json") | values)
        org.settings = org.settings | {"policies": new.model_dump(mode="json")}
        _audit(db, org_id, "organization.policies_changed", changed=values)
    print("Done.")
    return 0


def set_plan(org_id: str, plan: str) -> int:
    with system_session() as db:
        _organization(db, org_id)
        sub = db.scalar(select(Subscription).where(Subscription.organization_id == org_id).with_for_update())
        old, sub.plan, sub.next_plan, sub.change_at = sub.plan, plan, None, None
        _audit(db, org_id, "billing.plan_changed", old=old, new=plan)
    print(f"{old} -> {plan}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="omniqa.admin", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("rotate-keys").add_argument("--check", action="store_true", help="only count, change nothing")
    for name in ("set-plan", "clear-ip-rules", "clear-sso-required"):
        p = sub.add_parser(name)
        p.add_argument("--organization", required=True)
        if name == "set-plan":
            p.add_argument("--plan", required=True, choices=sorted(PLANS))
    a = parser.parse_args(argv)
    if a.command == "rotate-keys":
        return rotate_keys(a.check)
    if a.command == "set-plan":
        return set_plan(a.organization, a.plan)
    return change_policy(a.organization, **({"ip_allowlist": []} if a.command == "clear-ip-rules" else {"sso_required": False}))


if __name__ == "__main__":
    sys.exit(main())
