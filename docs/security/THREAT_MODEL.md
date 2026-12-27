# Threat model

Scope: the control plane, its workers and the data they hold. "Open" marks a known gap.

## What we protect

1. Customer data: source code, findings, screenshots, traces.
2. Credentials: test accounts, GitHub access, webhook secrets, API keys, sessions.
3. Customers' systems: OmniQA can click, submit and send traffic, so it can also do harm.
4. Our own network and hosts, which run browsers against untrusted sites and code from untrusted repositories.

## Trust boundaries

    browser / API client -> API            session cookie + CSRF header, or scoped API key
    API -> PostgreSQL                      app role under FORCE RLS; system role only before the tenant is known
    worker -> API                          worker token to lease; then a token for one job and one lease
    worker -> tested application           filtering proxy, allow-list per job
    sandbox -> anything                    no network, no host access
    GitHub -> API                          HMAC-signed webhooks; signed state + user OAuth on connect
    LLM -> anything                        output is data: schema-checked, never able to call or confirm anything

## Threats and controls

| Threat | Controls |
| --- | --- |
| Reading another tenant's data | `Ctx.get` filters by organisation; RLS is the second barrier; other tenants' ids answer 404, not 403; storage keys and ciphertext are bound to the organisation |
| Password guessing | Argon2id; 5 failures lock the account for 15 minutes; rate limit per address; one answer for wrong password, unknown and locked account; equal work when the account does not exist |
| Finding out who has an account | Login and password reset do not reveal it. Registration does say "already exists"; it is rate-limited. Accepted |
| Session theft | Random 256-bit token, stored hashed; HttpOnly, SameSite=Lax, Secure over HTTPS; list and revoke; password change ends the other sessions, reset ends all |
| CSRF | SameSite cookie and a required custom header on every cookie-authenticated write; no CORS |
| Privilege escalation | Nobody can assign, create, edit, invite to or remove a role that exceeds their own permissions. API keys hold a subset of their creator's permissions, are cut down when the creator is, and are revoked when the creator leaves |
| Locking everyone out | The last owner cannot leave or be demoted. A row lock covers two owners doing it at once |
| Stolen invitation link | Works once, for 7 days, only for an account with the invited email. Without SMTP the link goes to the inviter |
| Claiming someone else's GitHub installation | The installation id in the callback is not trusted: the person's own GitHub authorisation must list it. State is signed, expires, is bound to the person and works once |
| Leaked GitHub token | Made per use, read-only, one repository, one hour. Never stored or put in a job payload |
| Credential exposure | AES-256-GCM, key per organisation, purpose bound as associated data; write-only in the API; decrypted only for a leased job that names the role, and audited; login URLs must be on the environment's allowed hosts |
| SSRF through tested URLs | Early check in the API; the real control is the worker's proxy: allow-list, one DNS resolution, address check, connect to the checked address |
| SSRF through webhooks | HTTPS only, ports 443 and 8443; every resolved address must be public; connects to the checked address; no redirects; the response body is not read or shown |
| Forged webhooks to customers | HMAC-SHA256 over timestamp and body; a delivery id for deduplication |
| Spam through notifications | Email goes only to members |
| Harm to a customer's production | Destructive, production and intrusive runs need approval. Turning off the production mark needs the same permission. Active security tests need `security:manage` and a recorded confirmation of authorisation |
| Malicious repository | Parsed, never executed, except `repair.verify` inside the sandbox; no fallback to the host |
| Prompt injection from pages or code | Permission checks run outside the model; LLM output cannot confirm a defect, change scope or call tools |
| Unlimited cost | Limits per run, project and plan. No paid usage without a spending cap that the customer set |
| Tampering with history | The app role cannot update or delete audit, event, usage or scenario-version rows; evidence is write-once with SHA-256 |
| Formula injection in CSV exports | Cells that start with a formula character are quoted |

## Open

- No MFA, SSO (SAML, OIDC), SCIM or IP restrictions.
- Rate limits stop working while Redis is down. Account lockout does not depend on Redis.
- Locking lets an attacker who knows an email block that account's sign-in for 15 minutes at a time.
- Behind a reverse proxy the API must be started with trusted proxy headers, or all clients share one address limit.
- `omniqa_system` bypasses RLS and can alter the audit log. Export the log to separate storage for stronger evidence.
- The master key has no rotation yet. Ciphertext carries a version prefix so that it can be added.
- Email confirmation is recorded but not required to create an organisation.
