# Runbook: sign-in, keys and payments

Commands run in a control-plane container, for example
`docker compose --env-file .env -f infrastructure/docker/docker-compose.yml exec api python -m omniqa.admin --help`.

## Someone cannot get in

| Situation | What to do |
| --- | --- |
| Lost phone, still has a recovery code | They use the code instead of the app, then set up a new one |
| Lost phone and codes | Someone with `members:manage` resets it in the member list. If the account also belongs to another organization and the email domain is not verified, only a recovery code helps |
| The identity provider is down and SSO is required | An owner signs in with password and MFA and turns the policy off |
| No owner with MFA is left | `omniqa.admin clear-sso-required --organization org_...` |
| Wrong IP rules | `omniqa.admin clear-ip-rules --organization org_...` |

Before you run a `clear-` command, check who is asking through a channel you already trust. It is written to the audit log.

## Behind a reverse proxy

IP rules, rate limits and the audit log need the real client address. Set `OMNIQA_TRUSTED_PROXIES` to the addresses of every
proxy in front of the API, the dashboard container included. Each proxy has to append to `X-Forwarded-For`.
With Docker Compose the default covers the dashboard container (172.30.77.10). With another proxy on the host, add the address
under which the dashboard sees it. Check the result: `your_ip` in `GET /api/v1/organizations/{id}/policies`.
Never list addresses from which clients connect directly: they could then choose their own address.

## Single sign-on

1. Put the organization on the Enterprise plan: `omniqa.admin set-plan --organization org_... --plan enterprise`.
2. An owner adds the email domain and creates the TXT record that is shown.
3. The owner creates the connection and copies the values under `setup` to the identity provider.
4. The owner tests the connection, then turns it on. Requiring SSO is a separate policy.

A failed sign-in shows the person a short code. The reason is in the connection's `last_error`.

- Microsoft Entra ID does not send `email_verified`. Turn on `trust_unverified_email` only if nobody but your administrators can
  change email addresses there, and use the issuer with your tenant id, not `common`.
- SAML: assertions must be signed with SHA-256 or better and not encrypted. NameID must be persistent or an email address.
  OmniQA does not sign its requests. Sign-in has to start at OmniQA, not at the provider's portal.
- Before a SAML certificate ends (`certificate_expires_at`), add the new one next to the old one.
- SAML needs the program `xmlsec1` in the control-plane image. The Dockerfile installs it.

SCIM uses a token of its own and is not subject to IP rules, because the provider's cloud has no fixed address.

## Change the master key

Values name the key they need, so old and new keys work side by side. Example from version 1 to 2:

1. Back up the database and both keys, apart from each other.
2. Set, for the API **and** the control worker:
   `OMNIQA_MASTER_KEY=<new>`, `OMNIQA_MASTER_KEY_VERSION=2`, `OMNIQA_MASTER_KEYS_PREVIOUS={"1": "<old>"}`.
   Stop both, change the settings, then start both. A process with the old settings cannot read what a new one writes.
3. `python -m omniqa.admin rotate-keys`. You can stop it and start it again at any time.
4. `python -m omniqa.admin rotate-keys --check` has to report 0 values. If some fail, an organization's own KMS key may be off.
5. Remove the old key from `OMNIQA_MASTER_KEYS_PREVIOUS`, and restart. Keep it as long as you keep backups from before step 3.

If the key leaked, also replace the stored credentials themselves: rotation does not help against someone who has a copy of the
database and the old key.

## Customers' own keys (AWS KMS)

Set `OMNIQA_CUSTOMER_KEYS=aws_kms` and give the control plane AWS credentials (an instance or pod role) that may call
`kms:GenerateDataKey` and `kms:Decrypt`. The customer allows that role in the key policy; `GET .../encryption-key` shows the
statement. The key protects stored credentials, not test results or screenshots.
If the customer turns the key off, their runs that need credentials fail within five minutes. That is intended.
Do not set the option back to `none` while organizations use their own key.

## Payments

| | Razorpay | Stripe |
| --- | --- | --- |
| `OMNIQA_PAYMENT_PROVIDER` | `razorpay` | `stripe` |
| Settings | `OMNIQA_RAZORPAY_KEY_ID`, `_KEY_SECRET`, `_WEBHOOK_SECRET` | `OMNIQA_STRIPE_SECRET_KEY`, `_WEBHOOK_SECRET` |
| Webhook address | `https://<dashboard>/api/v1/billing/webhooks/razorpay` | `https://<dashboard>/api/v1/billing/webhooks/stripe` |
| Events | `payment_link.paid`, `.cancelled`, `.expired` | `checkout.session.completed`, `.async_payment_succeeded`, `.async_payment_failed`, `.expired` |

Try it with test keys first. When you change provider, keep the old one's settings for a day, so that open payments still arrive.

- A higher plan starts when its first month is paid. Later months are invoiced at their end and are due after 7 days.
- Overdue: runs go on for 14 days (`past_due`), then new runs stop (`suspended`). Payment ends both at once. Nothing is deleted.
- A lost webhook is made up for by the daily check, or by `POST /billing/payments/{id}/refresh`.
- `payment_duplicate` or `payment_amount_mismatch` in the log: look at the payment at the provider and refund it there. OmniQA does
  not refund by itself.
- Invoices show amounts before tax. They are not tax invoices.

## A worker pool for one organization

`OMNIQA_DEDICATED_WORKER_KEYS={"org_...": "<key of at least 32 characters>"}` for the API. Start workers with that key as
`OMNIQA_WORKER_TOKEN`. The organization's cloud jobs then run only there, and wait if no such worker is up.
