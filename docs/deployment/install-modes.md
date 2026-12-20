# Install modes: local and shared

AgentQila runs in one of two install modes, set by `CC_INSTALL_MODE` (`local` or `shared`; the default comes from
the proxy bind address, and local mode refuses a non-loopback bind).

## One rule

**All core features work in both modes. In shared mode they are scoped per workspace.**

Proxy, compression, the guard, cost and runs behave the same way in both modes. The difference is who may see what, and
where each request is attributed:

| | Local mode | Shared mode |
|---|---|---|
| Who it is for | One person, one machine, loopback only | A team or company; the Docker/server install |
| Proxy, compression, guard | Yes | Yes (same engine; settings can be set per workspace, with department and organization defaults above) |
| Cost | One total | Per workspace and per organization, with a budget per workspace |
| Runs | One list | Every run belongs to a workspace; members see only their own workspaces' runs |
| Sign-in | One admin account | Many users, roles, groups and single sign-on |
| Structure | One organization, one default workspace | Organization, departments, workspaces, catalogs and namespaces |
| Isolation between tenants | Not needed | Enforced (row-level security with a tenant database role) |
| Applications, embedded SDK, agent onboarding | Not available (`applications_need_shared_mode`) | Yes |
| Department policy, delegated governance | Not available (`department_shared_mode_required`) | Yes |
| Privacy modes and custody (telemetry schema) | Settings available per install | Per workspace, with custodians and dual-control re-identification |

## What shared mode requires

See [customer-guide.md](customer-guide.md) for the full list. In short:

- a database (shared mode does not start without `CC_METRICS_DSN`), and the tenant role created once by the database
  owner that isolates workspaces;
- every proxy request carries a workspace token, and the proxy holds the upstream API key;
- a checkpoint key (`CC_CHECKPOINT_KEY`) that is identical on every replica;
- a runtime signing key (`CC_RUNTIME_SIGNING_KEY`) for the embedded SDK control plane.

## Moving an existing local install to shared mode

Runs recorded in local mode carry no workspace attribution. Before the shared dashboard can show them, they are attached
to the default workspace (in the default department) by a one-off, idempotent migration, run after a database backup.
If a telemetry privacy mode other than `standard` is chosen, the existing stored person and session identifiers are then
converted to pseudonyms with the privacy migration job (`python -m context_compiler.privacy_migrate`). Pseudonymised
data is still personal data; it is never described as anonymous.

Clients that talk to the proxy (Claude Code, Codex, SDK agents) need a token that belongs to a workspace once the proxy
runs in shared mode.
