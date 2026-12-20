# Local and shared mode

An install runs in one of two modes, set by `CC_INSTALL_MODE` (`local` or `shared`). When it is unset, the mode comes
from the bind address: loopback is local, anything else is shared. Local mode refuses a non-loopback bind.

**All core features work in both modes. In shared mode they are scoped per workspace.**

| | Local | Shared |
|---|---|---|
| For | One person on one machine | A team or company; the Docker or server install |
| Database | None needed | PostgreSQL required; it does not start without one |
| Sign-in | One admin account | Many users, roles, groups, single sign-on |
| Proxy, compression, guard | Yes | Yes, with settings per workspace |
| Cost | One total | Per workspace and organization, with budgets |
| Runs | One list | Each belongs to a workspace; members see only their own |
| Structure | One organization, one default workspace | [Organization, departments, workspaces, applications, agents](hierarchy.md) |
| Client credential | None | A workspace token (`ccwt_...`); the proxy holds the provider key |
| Embedded SDK, applications, agent onboarding | Not available | Yes |
| Tenant isolation | Not needed | Enforced with row-level security |

## Local mode

The default. `cc-dashboard` and the proxy bind `127.0.0.1`. The proxy forwards a client's own provider credentials
exactly as before.

## Shared mode

Every proxy request needs a workspace token, supplied in `x-api-key`, `Authorization: Bearer` or `X-CC-Token`. The proxy
resolves it, strips it and injects the provider key, which only the proxy holds. Revoking a token, removing a member or
archiving a workspace stops the next request on every proxy replica. When the proxy cannot check a token it answers 503
and forwards nothing.

A shared dashboard also refuses to start until `CC_SECRET_KEY` (32+ random characters), `CC_ADMIN_PASSWORD` (12+
characters, not a default) and `CC_DASHBOARD_ALLOWED_HOSTS` are set.

## Moving from local to shared

Runs recorded in local mode carry no workspace. A one-off, idempotent migration attaches them to the default workspace.
Take a database backup first. See `docs/deployment/migrate-local-to-shared.md` in the repository.
