# Planboard

Projects and tasks for teams, one workspace per customer: FastAPI, SQLite, server-rendered pages and a JSON API.

    pip install -r requirements.txt
    PLANBOARD_DB=planboard.db uvicorn planboard.main:app --port 8600

The database is created and seeded on first start.

## Roles

| | Member | Admin | Owner |
| --- | --- | --- | --- |
| Dashboard, projects, search, members | yes | yes | yes |
| Add, move and delete tasks | yes | yes | yes |
| Create, edit, archive, restore and delete projects | | yes | yes |
| Invite and remove people | | yes | yes |
| Invite or remove an owner, subscription | | | yes |

Seeded accounts: `owner@planboard.test`, `admin@planboard.test` and `member@planboard.test` in the workspace Alder Studio,
and `birch@planboard.test`, the owner of another workspace. The password of each is `Planboard-<role>-1`, for example
`Planboard-admin-1`.

## Rules

- A workspace never sees or changes data of another one. Unknown and foreign records both answer with 404.
- Plans limit active projects and seats: free 3 and 3, team 5 and 8, business 50 and 50. Members and open invitations take
  seats. Archived projects do not count, and restoring one needs a free place.
- A plan can only be changed to one that the workspace fits into.
- An address has at most one open invitation. An invitation is `pending`, then `accepted` or `revoked`, and its link works
  only while it is `pending`.
- Subscription: `trial` to `active`, `trial` or `active` to `cancelled`, `cancelled` to `active`. A cancelled workspace is
  read-only. Invitations can still be revoked.
- Removing a member keeps their tasks and makes them unassigned.
- Dashboard figures cover active projects only.
- A PATCH changes the fields that are sent and keeps the others.

## API

OpenAPI is at `/openapi.json`. `POST /api/token` returns a bearer token.

## Tests

    pytest

`PLANBOARD_TEST_TOKEN` enables `POST /__test__/reset` (header `X-Test-Token`), which restores the seed data.
