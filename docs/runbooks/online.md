# OmniQA online, on one server

You need a Linux server with Docker and Compose (8 GB of memory or more), a domain whose A record points to it, and open
ports 80 and 443. No provider is preferred.

```sh
git clone <this repository> omniqa && cd omniqa
python3 infrastructure/online.py up omniqa.example.com
```

The first run writes `.env` with new secrets, builds the images and gets a certificate. **Copy `.env` to a safe place away
from the server.** Without `OMNIQA_MASTER_KEY`, stored passwords cannot be read, not even from a backup.

- **Update:** `git pull`, then the same command. Secrets and data stay.
- **Email:** set `OMNIQA_SMTP_URL` in `.env`, or nobody gets confirmation and password links.
- **Desktop apps:** `python3 infrastructure/online.py apps <folder with the installers>`. Everybody finds them under *This computer*.
- **Backups:** `docs/runbooks/backup.md`. Add `-f infrastructure/docker/compose.online.yml` to the Compose commands.

## What is open to the internet

Only Caddy, on 80 and 443. It passes on the dashboard, `/api` and `/internal/v1`. The last one is what desktop apps and
other local agents talk to; each call needs a worker's token. Databases and Temporal have no route from outside.

Anybody who opens the page can register. Forms, security and load tests run only on sites the person proved to own.
`OMNIQA_REQUIRE_SITE_PROOF=false` turns that off: never do so where strangers can register.

## Limits

- One server: when it is down, OmniQA is down. Temporal runs as a single process with a file.
- The proof covers the site of the environment's address, not the extra hosts that a person allowed there.
- Not tried on a real domain yet.
