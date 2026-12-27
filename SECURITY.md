# Security

Report a vulnerability privately to the repository owner. Do not open a public issue.

The main controls:

- **Tenants:** every query filters by organization, and PostgreSQL row-level security enforces it a second time.
- **Workers** have no database or storage credentials. Each job gets a token for that job only.
- **Customer code** is parsed, never executed, except to verify a repair. That happens in a container without network,
  root or host access. If the sandbox is unavailable the job fails.
- **Network:** test traffic goes through a proxy that allows only the environment's own hosts.
- **Secrets** are encrypted per organization, cannot be read back through the API, and are removed from evidence.
- **Page and repository content** is data. It cannot change permissions, scope or a verdict.

Details and open risks: [docs/security/THREAT_MODEL.md](docs/security/THREAT_MODEL.md). OmniQA has had no independent
security review or penetration test.
