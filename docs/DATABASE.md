# Database

PostgreSQL 16 is the source of truth. Models: `backend/omniqa/db/models.py`. Migrations: `backend/migrations`. Files such
as screenshots and traces are in object storage; the database keeps their key, size and SHA-256.

## Roles

| Role | Row-level security | Used by |
| --- | --- | --- |
| Owner | - | Migrations only |
| `omniqa_app` | Enforced | Everything that acts for one organization (`tenant_session`) |
| `omniqa_system` | Bypassed | Work before the tenant is known: sign-in, job leases, maintenance (`system_session`) |

`scripts/db_roles.sql` creates both runtime roles. A table with `organization_id` must have a policy; a security test
fails if one is missing. Without a tenant set, `omniqa_app` sees no rows. It cannot update or delete history tables such
as the audit log.

## Tables

| Area | Tables |
| --- | --- |
| Identity | organizations, users, sessions, one-time tokens, roles, memberships, invitations, API keys, audit events |
| Projects | workspaces, projects, applications and versions, environments, test accounts, database connections, load approvals, check settings, mobile builds and settings, proofs of site ownership, integrations, worker agents, repositories and snapshots |
| Intelligence | project questions, features, graph nodes and edges, scenarios and versions, suites |
| Execution | schedules, test runs, jobs, scenario executions, execution events, evidence, visual baselines |
| Results | findings and their evidence, repair proposals and executions, regression results, reports |
| Commercial | usage events, subscriptions, invoices, notification deliveries |

## Rules

- Ids carry a type prefix and sort by creation time, so lists page by id.
- A scenario version never changes. An execution points to the exact version it ran.
- Graph rows store origin, confidence, verification status, commit and last observation.
- Usage events and jobs have unique idempotency keys, so a repeated message is counted once.
- Backup and restore are not automated. Back up the database, object storage and `OMNIQA_MASTER_KEY` separately: without
  the key, stored credentials cannot be read.
