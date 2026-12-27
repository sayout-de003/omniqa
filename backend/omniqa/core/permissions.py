"""Permission names and default roles. Roles are rows, so organisations can change them; these are only the
values a new organisation starts with."""

PERMISSIONS: dict[str, str] = {
    "org:read": "View the organization",
    "org:manage": "Change organization settings and policies",
    "org:delete": "Delete or export the organization",
    "members:read": "View members",
    "members:manage": "Invite, change and remove members and roles",
    "projects:read": "View projects, features, scenarios and runs",
    "projects:write": "Create and change projects",
    "projects:delete": "Delete projects",
    "integrations:manage": "Connect repositories, applications and agents",
    "environments:manage": "Change environments and execution policies",
    "credentials:manage": "Store and rotate test credentials",
    "scenarios:write": "Create, edit and archive scenarios",
    "scenarios:approve": "Approve scenarios and visual baselines",
    "runs:execute": "Start, pause and cancel test runs",
    "runs:approve_sensitive": "Approve destructive, production or intrusive runs",
    "findings:write": "Triage findings",
    "security:manage": "Run security tests and triage security findings",
    "repairs:propose": "Request repair proposals",
    "repairs:approve": "Approve repairs and open pull requests",
    "reports:read": "View reports and evidence",
    "audit:read": "View the audit log",
    "billing:read": "View usage and invoices",
    "billing:manage": "Change the plan and spending limits",
    "apikeys:manage": "Create and revoke API keys",
}

_READ = {"org:read", "members:read", "projects:read", "reports:read"}
_QA = _READ | {"projects:write", "environments:manage", "credentials:manage", "scenarios:write",
               "scenarios:approve", "runs:execute", "findings:write", "repairs:propose"}

DEFAULT_ROLES: dict[str, set[str]] = {
    "owner": set(PERMISSIONS),
    "admin": set(PERMISSIONS) - {"org:delete", "billing:manage"},
    "engineering_lead": _QA | {"integrations:manage", "runs:approve_sensitive", "repairs:approve",
                               "apikeys:manage", "security:manage"},
    "qa_engineer": _QA,
    "developer": _READ | {"runs:execute", "findings:write", "repairs:propose"},
    "security_engineer": _READ | {"runs:execute", "findings:write", "security:manage", "scenarios:write"},
    "viewer": _READ,
    "auditor": _READ | {"audit:read"},
    "billing_admin": {"org:read", "billing:read", "billing:manage"},
}
