# Stockroom

Small inventory and order tracking app: FastAPI, SQLite, server-rendered pages and a JSON API.

    pip install -r requirements.txt
    STOCKROOM_DB=stockroom.db uvicorn stockroom.main:app --port 8600

The database is created and seeded on first start.

## Roles

| | Staff | Manager | Admin |
| --- | --- | --- | --- |
| View products, place orders, see own orders | yes | yes | yes |
| Create, edit and delete products, upload attachments | | yes | yes |
| See and ship every order | | yes | yes |
| Manage users, view reports | | | yes |

Seeded accounts: `admin@stockroom.test`, `manager@stockroom.test`, `staff@stockroom.test`, `sam@stockroom.test`.
The password of each is `Stockroom-<role>-1`, for example `Stockroom-admin-1` (`sam` is staff).

## API

OpenAPI is at `/openapi.json`. `POST /api/token` returns a bearer token.

## Tests

    pytest

`STOCKROOM_TEST_TOKEN` enables `POST /__test__/reset` (header `X-Test-Token`), which restores the seed data.
