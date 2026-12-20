# Docker

Docker is how you run the **shared** (team) install. The repository ships two compose files and two images.

| File | Purpose |
|---|---|
| `docker-compose.yml` | Postgres plus the dashboard in shared mode, for trying a team install on one machine |
| `docker-compose.prod.yml` | Production layout: nginx with TLS in front of proxy replicas and dashboard replicas, over Postgres |
| `Dockerfile.dashboard` | The dashboard image (port 8741). Builds the Rust extension in a Rust image and installs the wheel into a plain Python image |
| `Dockerfile.proxy` | The proxy image (port 8760) |

## Try a team install on one machine

A shared dashboard refuses to start until it has real secrets. Set them in your shell first (generate your own random
values; never reuse a default):

- `CC_SECRET_KEY`: 32 or more random characters
- `CC_ADMIN_PASSWORD`: 12 or more characters, not a default

Then:

```bash
docker compose up --build postgres dashboard
```

The dashboard is on <http://localhost:8741> in shared mode, with Postgres behind it. Postgres is published on
`127.0.0.1` only. Sign in as `admin` with your `CC_ADMIN_PASSWORD`.

The repository's `docker-compose.yml` does not include the proxy. To run one against this stack, set
`CC_METRICS_DSN` and `CC_PROXY_DSN` for the proxy and start it as in the [quick start](../getting-started/quick-start.md);
shared mode needs a database and a provider key on the proxy host (`ANTHROPIC_API_KEY` or `OPENAI_API_KEY`).

## Production

The production compose file is documented in its own header comment. The sequence is:

```bash
sh deploy/prod/init-secrets.sh
cp deploy/prod/env.example .env.prod
docker compose -f docker-compose.prod.yml --env-file .env.prod build
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --scale proxy=2 --scale dashboard=2
```

1. `init-secrets.sh` writes random secrets under `./secrets/` (mode 600, never committed).
2. Edit `.env.prod`: host names, allowed hosts and the upstream. It holds no secrets.
3. Only nginx publishes ports. Secrets are Docker secrets, mounted as files and turned into environment variables by
   the image's entrypoint.

Production shared mode also needs the one-time tenant database role (`agentqila db setup-roles`, see
[Command line](../reference/cli.md)), a checkpoint key identical on every replica and a runtime signing key for the
embedded SDK. The step-by-step walk-through for one organization, with what was and was not verified, is
[Deploy for your organization](deploy-for-your-organization.md); the multi-replica layout is `docs/deployment/customer-guide.md` in the repository.

## Healthchecks

Both images have a healthcheck. The proxy answers `/__cc_status` on loopback only, so run `agentqila doctor` on
the proxy host.
