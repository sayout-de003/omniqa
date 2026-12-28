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
    GitLab, Bitbucket, Jira, Linear,
    deployment pipelines -> API            /hooks/<id>: one address and secret per connection, signature checked first
    API -> customer's GitLab, trackers     HTTPS through the SSRF-safe client; the credential stays on one host
    identity provider -> API               signed answer to one request of one browser; speaks only for its organisation
    SCIM client -> API                     a token per organisation; can add and remove members, never owners
    payment provider -> API                signed webhook; amount and currency must match our record
    LLM -> anything                        output is data: schema-checked, never able to call or confirm anything

## Threats and controls

| Threat | Controls |
| --- | --- |
| Reading another tenant's data | `Ctx.get` filters by organisation; RLS is the second barrier; other tenants' ids answer 404, not 403; storage keys and ciphertext are bound to the organisation |
| Password guessing | Argon2id; 5 failures lock the account for 15 minutes; rate limit per address; one answer for wrong password, unknown and locked account; equal work when the account does not exist |
| Stolen password | TOTP or passkey as a second factor; an organisation can require it. A code works once; 5 wrong ones lock the factor for 15 minutes, counted in PostgreSQL. Recovery codes are stored hashed and work once. Passkeys are bound to the dashboard's host name |
| Hijacked session used for lasting damage | Settings that decide who gets in, keys, roles, export and deletion need a proof from the last 15 minutes. With MFA the password alone is not enough for it |
| Resetting someone's MFA to take over their account | Only a person whose permissions cover the member's; refused when the account also opens another organisation and the email domain is not verified; ends all sessions; mails the person; audited |
| An identity provider that signs in as someone else's member | It speaks only for email domains that its organisation proved by DNS, and a domain has one holder. Its sessions open only that organisation and cannot touch the account, its password or its factors. People are matched by the provider's subject, not again by email |
| Accounts registered in advance with someone's address | If nobody confirmed the mailbox, the password and factors are removed when the domain's owner vouches for the person |
| Forged or replayed OIDC answers | PKCE, single-use state bound to browser and connection, nonce, exact issuer, audience and `azp`; asymmetric algorithms only; keys from the issuer over the SSRF-safe client |
| Forged SAML: wrapping, XXE, replay | The document is reduced to one shape before the library sees it: no DTD, one response, one assertion, unique ids, signature directly in the assertion and covering it, SHA-256 or better. Afterwards audience, recipient, InResponseTo and times are required. A request is answered once. Every connection has its own audience |
| Login CSRF through SSO | The answer counts only in the browser that started, checked by an HttpOnly cookie. SAML posts arrive without cookies, so they wait until the browser returns with it |
| Stolen SCIM token | Stored hashed; one organisation; only its verified domains; cannot make an owner, change one's role or remove the last one; a group gives a role only after an owner mapped it. It can still remove everyone else: revoke it at once |
| Someone who left keeps access | Deactivation through SCIM ends the membership, the organisation's sessions and that person's API keys in one transaction. SSO does not let removed people back in |
| Going around IP rules | Checked on every request of people and API keys. X-Forwarded-For counts only from configured proxies, read from the right |
| Locking an organisation out by policy | IP rules must include one's own address, required MFA needs it oneself, required SSO needs a tested connection and an owner with MFA, who can always use a password |
| Leaked master key | Versioned keys and a rotation command that can resume. Enterprise customers can use their own AWS KMS key, with the organisation as encryption context |
| Fake or repeated payment messages | Signature over the raw body, age limit (Stripe), row lock, "paid" is final, amount and currency must match. Plans change only then |
| Card data | Typed on the provider's page only. OmniQA stores an id, an amount and a status |
| Finding out who has an account | Login and password reset do not reveal it. Registration does say "already exists"; it is rate-limited. Accepted |
| Session theft | Random 256-bit token, stored hashed; HttpOnly, SameSite=Lax, Secure over HTTPS; list and revoke; password change ends the other sessions, reset ends all |
| CSRF | SameSite cookie and a required custom header on every cookie-authenticated write; no CORS |
| Privilege escalation | Nobody can assign, create, edit, invite to or remove a role that exceeds their own permissions. API keys hold a subset of their creator's permissions, are cut down when the creator is, and are revoked when the creator leaves |
| Locking everyone out | The last owner cannot leave or be demoted. A row lock covers two owners doing it at once |
| Stolen invitation link | Works once, for 7 days, only for an account with the invited email. Without SMTP the link goes to the inviter |
| Claiming someone else's GitHub installation | The installation id in the callback is not trusted: the person's own GitHub authorisation must list it. State is signed, expires, is bound to the person and works once |
| Leaked GitHub token | Made per use, read-only, one repository, one hour. Never stored or put in a job payload |
| Leaked GitLab or Bitbucket token | Encrypted at rest; OAuth tokens last two hours; never in a job payload. These services cannot narrow a token, so the worker that clones gets the connection's own one. Use a project or repository access token to limit it to one repository, or `read` access |
| SSRF through a self-managed GitLab | Public HTTPS address only, checked again on every request; connects to the checked address; no redirects; links to another host are refused |
| Forged incoming webhooks | HMAC over the raw body, compared in constant time; age limit for Linear, deployment triggers and GitLab signatures; events of another repository are ignored; a repeated delivery finds the same run. GitLab before 19.0 sends a plain token instead of a signature |
| Pull requests from forks | Never start without a person's approval. The fork's code is not fetched, and jobs get no test account or other secret, whatever queued them. A newer push replaces the waiting run; at most 20 wait per repository |
| A fork's branch named like ours | Merges count only for the pull request that OmniQA opened, in the same repository. OmniQA has no code that merges |
| Closing a security finding from an issue tracker | Not possible. For other findings a closed issue only claims a fix, which a later run has to verify |
| Page text that adds markup to an issue or message | Plain text nodes in Jira and Teams, code blocks in Linear |
| Credential exposure | AES-256-GCM, key per organisation, purpose bound as associated data; write-only in the API; decrypted only for a leased job that names the role, and audited; login URLs must be on the environment's allowed hosts |
| SSRF through tested URLs | Early check in the API; the real control is the worker's proxy: allow-list, one DNS resolution, address check, connect to the checked address |
| SSRF through webhooks | HTTPS only, ports 443 and 8443; every resolved address must be public; connects to the checked address; no redirects; the response body is not read or shown |
| Forged webhooks to customers | HMAC-SHA256 over timestamp and body; a delivery id for deduplication |
| Spam through notifications | Email goes only to members |
| Harm to a customer's production | Destructive, production and intrusive runs need approval. Turning off the production mark needs the same permission. Active security tests need `security:manage` and a recorded confirmation of authorisation |
| Harm through a database check | The server enforces a read-only transaction (PostgreSQL, MySQL) or a read-only file (SQLite); 15-second limit per query; row limits. Results hold names, counts and numeric or UUID keys, never other values |
| Leaked database credential | Encrypted, write-only, given to a worker only at lease time for `database.check`, audited, never in a payload, log or evidence. Driver messages are not passed on |
| Reaching private databases from the cloud | A cloud worker resolves the host once, refuses private addresses, needs TLS, and accepts no driver options. Private databases need a local agent started with `--database` |
| Load tests used as an attack | Off until a person approves users, rate and time for one address; production also needs approval of each run and of its exact load; the worker enforces the limits; a separate monthly budget; withdrawing the approval stops a running test |
| Package names sent to a third party | Off by default; `security:manage` turns it on; packages from private registries are left out |
| Malicious repository | Parsed, never executed, except `repair.verify` inside the sandbox; no fallback to the host |
| Escape from the repair sandbox | A rootless Docker daemon of its own, never the host's socket; no credentials and no route to our services in its container; limits on the daemon; meant for a dedicated machine. It still shares that machine's kernel, unless Kata or gVisor is used |
| Stolen or altered backup | Checksums over every file and object; the master key is not in it; a restore never overwrites and refuses the wrong key. Backups are not encrypted by OmniQA: use an encrypted target |
| Data leaking into monitoring | Spans pass an allow-list of attributes: no path, query, body or message. The metrics endpoint is off by default, on a port of its own, and closed by network policy |
| Hostile text in reports | Escaped in HTML and PDF, no remote resources, sandboxed by CSP |
| Prompt injection from pages or code | Permission checks run outside the model; LLM output cannot confirm a defect, change scope or call tools |
| Unlimited cost | Limits per run, project and plan. No paid usage without a spending cap that the customer set |
| Tampering with history | The app role cannot update or delete audit, event, usage or scenario-version rows; evidence is write-once with SHA-256 |
| Formula injection in CSV exports | Cells that start with a formula character are quoted |

## Open

- SSO, SCIM, payments and KMS were tested with stand-ins, not with real providers.
- IP rules do not cover SCIM, worker connections or incoming webhooks. These have credentials of their own.
- Workers of a shared pool see jobs of all organisations. Dedicated pools are set by the operator.
- SAML requests are not signed, and there is no single logout. A sign-out at the provider ends OmniQA sessions only through SCIM.
- Sessions that start with SSO last until they expire. Set `session_hours`, or use SCIM.
- An organisation without a second owner or MFA depends on the operator's recovery commands.
- Rate limits stop working while Redis is down. Account lockout does not depend on Redis.
- Locking lets an attacker who knows an email block that account's sign-in for 15 minutes at a time.
- `OMNIQA_TRUSTED_PROXIES` must match the installation. If it is empty behind a proxy, all clients share one address; if it is too wide, clients can choose theirs.
- `omniqa_system` bypasses RLS and can alter the audit log. Export the log to separate storage for stronger evidence.
- Email confirmation is recorded but not required to create an organisation.
