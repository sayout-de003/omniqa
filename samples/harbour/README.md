# Harbour

Room bookings with a prepaid balance for a sports and meeting centre: FastAPI, SQLite, server-rendered pages and a JSON
API.

    pip install -r requirements.txt
    HARBOUR_DB=harbour.db uvicorn harbour.main:app --port 8600

The database is created and seeded on first start.

## Roles

| | Member | Staff | Manager |
| --- | --- | --- | --- |
| Book, cancel, top up, send money, own statement | yes | yes | yes |
| See every booking and statement, check in, complete, extras | | yes | yes |
| Change prices, room report | | | yes |

Seeded accounts: `member@harbour.test`, `staff@harbour.test`, `manager@harbour.test` and `kim@harbour.test`, a second member.
The password of each is `Harbour-<role>-1`, for example `Harbour-staff-1`.

## Rules

- Open from 8 to 22, times in UTC. 1 to 4 full hours, in the future and at most 30 days ahead.
- Bookings of one room never overlap. One may start in the hour in which another ends.
- Status: `confirmed`, `checked_in`, `completed`, or `confirmed` to `cancelled`. Nothing else is possible. Checking in does
  not compare the clock.
- Cancelling refunds the price once: all of it until 24 hours before the start, half of it later, nothing after the start.
  Extras are not refunded.
- The balance is the sum of the statement and never falls below zero.
- Transfers go to another member, never to oneself: at least 1.00, and 300.00 a day in total. A form that is sent twice makes
  one transfer. In the API every request is a transfer of its own.
- The total spent on the statement covers all entries, not one page.
- The room report counts each booking once and leaves out cancelled ones. Income includes extras.
- Members get 404 for bookings and statements of others.

## API

OpenAPI is at `/openapi.json`. `POST /api/token` returns a bearer token. Amounts are in cents.

## Tests

    pytest

`HARBOUR_TEST_TOKEN` enables `POST /__test__/reset` (header `X-Test-Token`), which restores the seed data.
