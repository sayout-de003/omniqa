# Fernwood

Small online shop for garden supplies: FastAPI, SQLite, server-rendered pages and a JSON API. Payment is built in and
moves no money.

    pip install -r requirements.txt
    FERNWOOD_DB=fernwood.db uvicorn fernwood.main:app --port 8600

The database is created and seeded on first start.

## Roles

| | Guest | Customer | Support | Manager |
| --- | --- | --- | --- | --- |
| Browse products | yes | yes | yes | yes |
| Cart, checkout, own orders and invoices | | yes | yes | yes |
| See every order, move it forward, refund | | | yes | yes |
| Manage products, sales report | | | | yes |

Seeded accounts: `customer@fernwood.test`, `support@fernwood.test`, `manager@fernwood.test` and `jo@fernwood.test`, a
second customer. The password of each is `Fernwood-<role>-1`, for example `Fernwood-support-1`.

## Rules

- Shipping costs 4.90. It is free when the items cost 50.00 or more after the discount.
- 1 to 20 pieces of a product per order, never more than the stock.
- One coupon per order, once per customer. `GIFT15` needs items worth 60.00. The conditions hold until checkout.
- One checkout makes one order and one payment, also when the form is sent twice.
- Status: `paid`, `packed`, `shipped`, `delivered`. Only `paid` and `packed` orders can be cancelled. Cancelling refunds the
  payment and returns every item to stock.
- Refunds are for delivered orders and never add up to more than the total. A full refund makes the order `refunded`.
- Revenue in the sales report leaves out cancelled orders. Net revenue is revenue less refunds.
- A product form that was opened before somebody else saved the product is not accepted.
- Card numbers that end in 0002 are declined. Nothing is charged, and the cart stays.
- An order of another customer is answered with 404.

## API

OpenAPI is at `/openapi.json`. `POST /api/token` returns a bearer token. Amounts are in cents.

## Tests

    pytest

`FERNWOOD_TEST_TOKEN` enables `POST /__test__/reset` (header `X-Test-Token`), which restores the seed data.
