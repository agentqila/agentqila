# Hierarchy demo

`scripts/seed_hierarchy_demo.py` fills a scratch Postgres database with one organization (Acme Corp), departments,
workspaces, a data tree, users, applications, a department evaluation policy, a privacy-mode workspace and sample
runs, so the dashboard's hierarchy can be tried in shared mode. See the script's docstring for the exact contents.

1. Set `CC_HIER_DEMO_ADMIN_DSN` (a privileged DSN of a lab Postgres, never the live database) and run
   `python scripts/seed_hierarchy_demo.py` from the repo root. New users' passwords are printed once and stored nowhere
   (the user store keeps hashes in `<temp>/cc_hier_demo/dashboard-users.json`). Re-running is safe;
   `--reset-passwords` issues new ones.
2. Start a dashboard against that database with `CC_INSTALL_MODE=shared`, `CC_METRICS_DSN=<scratch dsn>`,
   `CC_DASHBOARD_USERS_PATH` and `CC_DASHBOARD_SECRET_PATH` pointing at the same temp folder, and
   `CC_RUNTIME_SIGNING_KEY=file:<key>` (made with `agentqila runtime-key init`), on a port other than 8741.

## Personas

Besides `demo-admin` (organization admin: sees every workspace), the seed creates accounts that each see the product from a
different level. A persona is a `viewer` account plus a delegated scope or a workspace membership:

| User | Account role | Scope | Sees |
|---|---|---|---|
| demo-admin | admin | organization | everything, all departments and workspaces |
| eng-lead | operator | workspace admin of eng-prod, eng-dev | the Engineering workspaces only |
| eng-dept-admin | viewer | department admin of Engineering | the Engineering department in the Organization tree |
| support-app-owner | viewer | application owner of ticket-triage, member of support-bot | one application |
| auditor | viewer | organization auditor | read-only audit view across the organization |
| finance-analyst | viewer | member of finance-reports | one Finance workspace |
| support-agent | viewer | member of support-bot | one workspace, read only |
| privacy-custodian | custodian | member of support-bot | re-identification approvals only |

`GET /api/workspaces` lists only the workspaces a person is a member of; a department admin finds theirs through the
Organization tree (`/api/account/org-tree`).
