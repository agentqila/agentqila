# Install administrators

Some things an AgentQila installation has only once, whatever the number of organizations it serves. In shared mode
with more than one organization only an **install administrator** may read or change them.

## The rule

| Install mode | Who may use the install-wide routes |
|---|---|
| local | any account with the admin role (unchanged) |
| shared, one organization | any org admin (unchanged: the org admin is the install admin) |
| shared, more than one organization | an **install administrator** only; another org admin gets 403 `install_admin_required` |

An install administrator is an account that:

- has the admin role;
- is named in `CC_INSTALL_ADMINS` (comma-separated account names, the dashboard sign-in name). Unset, the list is the
  bootstrap `admin` account, the one created at install (`CC_ADMIN_PASSWORD` or the one-time password). Setting the
  variable replaces the default: include `admin` if it should stay one;
- is a **local account**: made by the user store, not by an SSO sign-in (`cc_sso_accounts`), and not an identity
  provider, SCIM or service principal. An SSO user whose name equals an allow-listed name never inherits the install
  admin. (SSO sign-in already refuses to sign into a same-named local account: `username_conflict`.)

"More than one organization" means a row in `cc_organizations` other than `org_default`. It is checked per request.

The refusal body is always `{"error": "install_admin_required", "detail": "this covers the whole installation; ask an
install administrator"}`. The dashboard shows "This setting applies to the whole installation. Ask an installation
administrator." on every install-wide page.

## Install-wide routes (scope class `install`)

| Routes | Why install-wide |
|---|---|
| `GET /api/connect/provider-keys`, `PUT`/`DELETE /api/connect/provider-keys/{family}`, `POST /api/connect/provider-keys/check` | provider keys are stored once per installation and read by every proxy; the status lists every replica |
| `GET /api/settings/instance`, `PUT`/`DELETE /api/settings/instance/{name}`, `GET /api/settings/story`, `GET /api/switchboard` | every instance setting is one value per installation (environment variable > stored value > default) |
| `PUT /api/debug/setup/switch` | debug mode holds live requests on every proxy |
| `GET`/`PUT /api/auth/mfa-policy` | the MFA requirement is install-wide, and the read lists every organization's enrolled accounts (self-service enrol and confirm stay open to everyone) |
| `/api/connect/upstreams/*` (config read and write, validate, versions, revert, test) | the upstream table holds the upstream hosts and the credential references (env names, file paths) every organization's traffic uses: rebinding them is as good as reading the keys |
| `/api/connect/clients/*` (config read and write, validate, match, versions, revert), `GET /api/connect/routing` | the client profiles are one install-wide file, joined to the upstreams |
| `GET /api/features/control`, `POST /api/features/kill`, `/override`, `/overrides/clear`, `GET /api/features/requests`, `POST /api/features/requests/{id}/approve`, `/reject`, `/cancel` | feature switches, kill switches and override levels act on every organization |
| `POST /api/features/plan`, `POST /api/features/switch` | stay `org` (a department admin switches a workspace through delegated access); a switch that would **write an instance setting** needs an install administrator, checked in the handler |
| `GET /api/extensions`, `/provides`, `POST /api/extensions/validate`, `/install`, `/{id}/review`, `/enable`, `/disable`, `/remove`, `/kill`, `/unkill`, `/requests/{id}/approve`, `/reject`, `GET /api/community/catalog` | extensions are installed, enabled and killed for the whole installation |
| `PUT /api/usage/settings`, `GET /api/usage/pages` | page-use recording is install-wide; the counts cover every organization's people |

No delegated-administration route is an `install` route (a test keeps it so).

## User administration of an install administrator's account

In shared mode with more than one organization, these need an install administrator when the **target** account is an
install administrator's name (compared casefolded after NFKC, so `Admin` or a full-width lookalike counts):
password reset, MFA reset, `PATCH` (role or active), `DELETE`, and creating an account with that name. Otherwise any org
admin could reset the install admin's password, or delete and re-create the account, and take it over. The last install
administrator cannot be deleted, demoted or disabled (400 `last_install_admin`).

The names `api-key`, `push-token` and `local` (any case) are reserved in every mode: they are the principal ids of the
shared `CC_API_KEY`, the push token and a loopback peer. The shared `CC_API_KEY` principal is never an install
administrator unless named (do not name it).

## Personal API keys

An install administrator's personal API key (`aqk_...`) carries the same account name, so it acts as the install
administrator. Treat it as an install-level credential: give it an expiry and revoke it when it is not in use.

## Doctor

`aq doctor` check `install.admins` (shared mode): not applicable with one organization; a **warning** when there is
more than one and `CC_INSTALL_ADMINS` is unset (only `admin` reaches the install-wide pages); a **failure** when an
install administrator in force does not exist, is disabled, lacks the admin role or is an SSO-made account.

## Why

Principals have no organization of their own yet: the admin role is the default organization's admin, and an
organization added later is reached by people who are given the admin role. Without this rule any such admin could
read every proxy replica's key state, replace or delete the provider keys, redirect upstreams and change
installation-wide behaviour. A status scoped to "the caller's own organization" is not possible: these have no
organization. A named list of local install administrators with a safe default is the smallest explicit notion; it
is not a new role.

## Known limits

- The "last install administrator" count compares the allow-listed names with the user store only: it does not
  check that each remaining one is a local account, so an SSO-made namesake can count as the one that remains.
- The last-install-admin check and the write that follows are not under one lock: two concurrent changes can each
  see another install administrator and together remove both.
- An identity-provider role mapping that later changes an allow-listed account's role is not checked against the
  install-admin rules (the account simply stops being an install administrator when it loses the admin role).

## Org-scope routes judged tenant-local

The remaining `org` routes act on the default organization's own rows (catalog, workspaces, guard and safety rules,
audit, connectors scoped to an organization, identity administration). They stay `org`; when principals get an
organization of their own they move to that organization's admins.

## Upgrade note

Nothing changes for local and single-organization installs. On a shared install that already has a second
organization, after the upgrade only the `admin` account reaches the routes above unless `CC_INSTALL_ADMINS` is set.
Set it on every dashboard replica before the roll if they are managed by other accounts (an environment change needs a
dashboard restart), then run `aq doctor` and check `install.admins`.
