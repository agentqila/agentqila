# Single sign-on, provisioning, service principals and `agentqila login`

This page covers the identity features of a **shared install** (`CC_INSTALL_MODE=shared`). In local mode none of the
routes below exist (they answer 404) and nothing changes.

| Feature | What it does | Where an admin sets it up |
|---|---|---|
| **Single sign-on (OIDC)** | People sign in to the dashboard with the company identity provider (Microsoft Entra, Okta, Google). The account is created on first sign-in. | Account console > Identity |
| **SCIM provisioning** | The provider creates, updates and disables users and groups on its own (SCIM 2.0). | Identity > SCIM token, then the provider |
| **Group mappings** | A provider group grants a workspace role or an organization role. | Identity > Group mappings, Role mappings |
| **Service principals** | A non-human identity (CI, a script) that trades a client id and secret for a 15-minute workspace token. | Identity > Service principals |
| **`agentqila login`** | A developer signs in from a terminal and Claude Code is pointed at the proxy. | Nothing to set up; the developer runs it |

Everything is decided in Rust (`crates/cc-identity`: ID-token validation, SCIM filters and patches, mapping
decisions, secret comparison); the Python modules (`oidc_api.py`, `scim_api.py`, `oauth_api.py`,
`identity_admin_api.py`, `idp_store.py`) read and write rows and call it.

## Set up Microsoft Entra

You need to be an org admin of the dashboard and able to register applications in the Entra tenant. `<dashboard>` is
the public host name of the dashboard, for example `cc.example.com`.

### 1. Register the application (sign-in)

1. Entra admin center > **App registrations** > **New registration**. Name it, choose *single tenant*.
2. **Redirect URI**: platform *Web*, value `https://<dashboard>/auth/oidc/callback`. It must be exactly that URL and
   https (the dashboard builds the redirect URI from the address the browser used; see
   [Behind a reverse proxy](#behind-a-reverse-proxy)).
3. **Certificates & secrets** > **New client secret**. Copy the value now.
4. Hold the secret on the dashboard host, in one of two forms (nothing else is accepted):
   - an environment variable whose name starts with `CC_OIDC_`, for example `CC_OIDC_ENTRA`, referenced as
     `env:CC_OIDC_ENTRA`; or
   - a file inside the directory named by `CC_OIDC_SECRETS_DIR`, referenced as `file:<path>` (a relative path is
     taken from that directory; symlinks are resolved and the real path must stay inside it).

   The secret itself is never entered in the dashboard, never stored in the database and never logged: the database
   holds only the reference.
5. **Overview**: copy the *Application (client) ID* and the *Directory (tenant) ID*. The issuer is
   `https://login.microsoftonline.com/<tenant-id>/v2.0`.
6. Optional: **Token configuration** > add the `email` and `preferred_username` optional claims (used to suggest a
   username; the person is identified by the `oid` claim, never by name or email).

### 2. Configure the dashboard

Account console > **Identity** (or `PUT /api/account/identity/settings`):

| Field | Value |
|---|---|
| Provider name | `entra` (a short label; it is the `source` of every principal the provider creates) |
| Issuer | `https://login.microsoftonline.com/<tenant-id>/v2.0` |
| Client ID | the application (client) ID |
| Client secret reference | `env:CC_OIDC_ENTRA` or `file:entra.secret` |
| Scopes | `openid profile email` |

Rules the dashboard enforces when you save:

- The issuer must be an **https** URL. Plain http is accepted only for a loopback host (`localhost`, `127.0.0.0/8`,
  `::1`), for a provider on the same machine.
- The secret reference must be `env:CC_OIDC_<NAME>` (upper-case letters, digits, underscore) or a `file:` path
  inside `CC_OIDC_SECRETS_DIR`. Anything else is refused: an org admin cannot make the server read an arbitrary
  environment variable or file.
- **Enabling** SSO needs issuer, client id and secret reference (`sso_incomplete`), and a break-glass account (below).
- The provider name and issuer cannot change once principals from that provider exist (`provider_in_use`).

Turn **Enable SSO** on. The sign-in page now shows the provider button. The flow is authorization code with PKCE
(S256), `state` and `nonce`; the ID token is validated for signature (RS256 against the provider's JWKS), issuer,
audience, expiry, `nonce` and `kid`. Any failure shows a plain page that names the check and writes an `sso_failed`
audit row.

### 3. Provisioning (SCIM)

1. In the dashboard, Identity > **SCIM token** > *Create*. The token (`scim_...`) is **shown once**; creating a new
   one revokes the previous token.
2. Entra admin center > **Enterprise applications** > your application > **Provisioning** > *Automatic*.
   - **Tenant URL**: `https://<dashboard>/scim/v2`
   - **Secret Token**: the SCIM token from the Identity page.
   - *Test connection*.
3. **Mappings** > *Provision Microsoft Entra ID Users*. Keep these:

   | Entra attribute | SCIM attribute |
   |---|---|
   | `objectId` | `externalId` (the immutable key; this is what identifies the person) |
   | `userPrincipalName` | `userName` |
   | `Switch([IsSoftDeleted], , "False", "True", "True", "False")` | `active` |
   | `mail` | `emails[type eq "work"].value` |
   | `displayName` | `displayName` |

   Attributes the dashboard does not store (`name.givenName`, `name.familyName`, `title`, phone numbers, addresses,
   `locale`, ...) are accepted and ignored, so Entra's default mappings can stay.
4. **Mappings** > *Provision Microsoft Entra ID Groups*: keep the defaults (`displayName`, `members`, `objectId` to
   `externalId`).
5. **Users and groups**: assign the people or groups to provision, then turn provisioning **On**.

SCIM behaviour:

- A user is never deleted. `DELETE`, or `active: false`, **disables** the user: their workspace tokens are revoked and
  access is withdrawn, and the change waits for the proxy replicas to acknowledge it before the answer returns.
- Only users and groups whose `source` is the configured provider are visible to SCIM. Local accounts and groups made by
  hand cannot be read or changed through it.
- Membership of provider groups belongs to the provider (the next sync replaces it). Workspace memberships that came
  from a mapping are marked `mapping:...` and are the only ones a recompute ever adds or removes; a membership an
  admin added by hand is never removed by SCIM.
- Group members must be users the provider itself provisioned.
- **Disable people in the identity provider, not in the dashboard.** A dashboard disable or delete of a provisioned
  user takes effect at once (their workspace tokens are revoked and access is withdrawn), but the next provisioning
  cycle sends `active: true` for anyone still assigned in the provider and the principal is enabled again (their old
  tokens stay revoked; they sign in again and mint new ones).
- Provider groups belong wholly to the provider: adding or removing their members by hand in the dashboard is refused
  (`409 idp_owned_group`). Hand-made groups can be edited, and each edit brings the member's mapped workspace access
  and organization role in line at once.
- Errors are RFC 7644 bodies with fixed messages.

### 4. Map groups to access

Identity page, or the API under `/api/account/identity/`:

- **Group mappings** (`PUT group-mappings/{group_id}/{workspace_id}` with `ws_role` `user` or `admin`): members of
  the group become members of the workspace with that role. Several groups can map to one workspace; the highest
  role wins.
- **Role mappings** (`PUT role-mappings/{group_id}` with `role` `admin`, `operator` or `viewer`): members of the group
  get that organization role. A person in no mapped group gets the lowest role.

Mappings take effect at once for people already provisioned and at sign-in for the rest; removing a mapping removes
only what the mapping granted.

### Preview a mapping change, and see drift

Mapping edits on the Identity page are **staged**, not saved at once. The draft box lists what you changed; **Preview
impact** asks the server (`POST /api/account/identity/mappings/preview`, org admins, read-only, nothing is written or
audited) who would gain access, lose access or change role, node by node (the organization and each workspace), with the
role before and after. **Save changes** stays off until the exact draft on screen has been previewed; any further edit
asks for a new preview. An unchanged draft has nothing to save.

How the answer is worked out (all in Rust, `crates/cc-catalog/src/idp_preview.rs`, from the stored provider groups):

- *Before* is the stored state; *after* is the mappings with your edit applied. The organization role of an account the
  provider made (or of a person with no account) is the highest role any of their groups maps to; a **hand-made account
  keeps its own role**, so a mapping never changes it.
- A workspace role from a mapping is **capped by the person's organization role** (an operator cannot be workspace admin,
  a viewer is at most viewer; org admins are admin everywhere). A capped row says so ("mapped admin, capped to viewer by
  the org role"). A person in two mapped groups gets the strongest role of the two, then the cap.
- Only memberships the mappings made are replaced; a **hand-made workspace membership is never touched**.
- The list shows the first 200 affected people; the counts cover everyone. A read of more than 8000 people is marked
  partial.
- Delegations, grants and custom roles are not changed by a group mapping and are not part of the preview.

The **Drift** tab (`GET /api/account/identity/drift`) lists where the stored state differs from what today's mappings
give, each row with the reason and a suggested action: a hand-made account or workspace row that differs from the
group's role (manual override), a provider-synced role or membership that is out of date, a stored workspace role above
what the organization role allows, provider-made people with no mapped role or workspace, mapped groups with no members,
and mappings that point at an archived or missing workspace. It changes nothing.

### Okta, Google and other providers

Any OpenID Connect provider works through the issuer URL: the dashboard reads
`<issuer>/.well-known/openid-configuration`. Register a Web application with the same redirect URI
(`https://<dashboard>/auth/oidc/callback`), put its client id in *Client ID*, the secret behind a `CC_OIDC_` reference,
and set the issuer (Okta: `https://<org>.okta.com` or the authorization server URL; Google:
`https://accounts.google.com`). The provider must sign ID tokens with RS256 and include an `oid` or `sub` claim.
SCIM is a standard protocol: Okta can use the same Tenant URL and bearer token; Google has no SCIM client, so use JIT
sign-in only.

## Break-glass accounts

SSO moves everyone to the provider, so the dashboard keeps a way in when the provider is down or misconfigured: a
**break-glass** account is a local dashboard admin that may still sign in with a password while SSO is on.

- SSO **cannot be enabled** unless at least one break-glass account is an active dashboard admin. On the first enable
  the dashboard's existing admin users are marked break-glass; if there is none, enabling is refused with
  `no_break_glass` (400).
- While SSO is on, the **last** active-admin break-glass account cannot be removed from the list, disabled, demoted
  or deleted: the answer is `409 last_break_glass`. Add a second one first, or turn SSO off.
- While SSO is on, a **password sign-in is refused for every user who is not break-glass**. The answer is the same
  body and status as a wrong password, so it does not reveal which accounts exist.
- If the identity tables cannot be read, a password sign-in is refused with 503 (it fails closed) rather than
  skipping the check.
- Manage them at Identity > Break-glass, or `GET/PUT/DELETE /api/account/identity/break-glass[/{username}]`.

Keep break-glass passwords long, unique and in a vault.

## Behind a reverse proxy

Set **`CC_DASHBOARD_PUBLIC_URL`** to the address browsers use, scheme and host with an optional port only (for example
`https://dashboard.example.com`; https unless the host is loopback; no path, query or fragment). It is read once at
startup, and a value outside those rules refuses the start with a message naming the variable. It is an environment
setting only, never an organization setting. When set it decides:

- the OIDC `redirect_uri` (`<public URL>/auth/oidc/callback`, the value to register in the provider);
- the device flow's `verification_uri` and `verification_uri_complete`;
- SCIM `Location` headers and `meta.location`;
- the `Origin` that `POST /api/auth/oidc/exchange` accepts (the request's own address is then refused if different);
- the `Secure` flag of every cookie the dashboard sets (the session cookies, including after a password sign-in,
  `cc_oidc` and `cc_sso_bind`): Secure exactly when the public URL is https.

When it is unset, these follow each request's own URL as before, and a shared-mode dashboard logs one warning at
startup. The dashboard starts uvicorn with `proxy_headers=False` on purpose (the client address used for rate limiting
must be the TCP peer, never an `X-Forwarded-For` value), so it never reads `X-Forwarded-Proto` or `X-Forwarded-Host`:

- Behind a proxy that terminates TLS and forwards plain http, set `CC_DASHBOARD_PUBLIC_URL`. Without it the dashboard
  sees `http://`: the `redirect_uri` is http (the provider refuses it), the cookies are not Secure and the exchange's
  Origin check fails, so sign-in does not complete.
- Terminating TLS on the dashboard itself (`--ssl-cert` and `--ssl-key`) also works; the proxy must then **preserve
  the `Host` header** the browser used, or set the public URL anyway.
- The query string of `/auth/oidc/callback` (the authorization code) is written as `?[redacted]` in the access log.
- OIDC exchange codes are held in memory in one dashboard process (60 s, single use). Run the dashboard as a
  **single process**; a second process or restart between callback and exchange makes the code invalid and the person
  signs in again.
- Rate limits are per client address (the TCP peer): failed SCIM bearer attempts, failed `/oauth/token` client
  authentications, and `/oauth/device` starts (20 per minute). Behind one proxy address the whole organization
  shares them. A valid SCIM token or client credential is **always accepted**, even from a throttled address; the
  limit only slows invalid guesses.

## Service principals

A service principal is a non-human identity for CI or scripts.

1. Identity > **Service principals** > *Create* (a name). The **client id** (`ccsp_<16 hex>`) and **client secret**
   are shown **once**; only a SHA-256 hash of the secret is stored.
2. Add the service principal to a workspace like any member.
3. Trade the credential for a token:

   ```bash
   curl -s https://<dashboard>/oauth/token \
     -d grant_type=client_credentials -d workspace=<workspace-id> \
     -d client_id=ccsp_... -d client_secret=...
   # or HTTP Basic: -u 'ccsp_...:<secret>' -d grant_type=client_credentials -d workspace=<workspace-id>
   ```

   The credential goes in the form body **or** in a Basic header (not both: `invalid_request`). The answer is
   `{"access_token": "ccwt_...", "token_type": "Bearer", "expires_in": 900}`.
4. Use the token as `X-CC-Token: <access_token>` at the proxy, like any workspace token.

Limits: the token lives **15 minutes** and works in **one workspace**. A principal holds at most **20 live tokens per
workspace**; the 21st request answers `429 temporarily_unavailable` until one expires or is revoked. A disabled
principal, or one that is not a member of the workspace, gets no token.

**Revoke** (Identity > Service principals, or `DELETE /api/account/identity/service-principals/{client_id}`): the
credential is revoked, its live tokens stop working, and the call waits for the proxy replicas to acknowledge.

## `agentqila login`

```bash
agentqila login --dashboard https://cc.example.com
```

1. The command asks the dashboard for a device code (`POST /oauth/device`) and prints a verification URL and a code
   such as `BCDF-GHJK`.
2. Open the URL in a browser, sign in (SSO or password), choose the workspace and approve. Codes expire after 10
   minutes; the command polls every 5 seconds and slows down when told to.
3. The command receives a workspace token and the proxy URL (the org's `proxy_public_url`, set in the Account
   console) and merges them into `~/.claude/settings.json` (`--settings PATH` chooses another file; `--no-write`
   signs in and prints the summary but does not write the file):
   `env.ANTHROPIC_BASE_URL` is the proxy URL and `env.ANTHROPIC_CUSTOM_HEADERS` gets the line `X-CC-Token: <token>`.

Details: other keys in the file and other custom header lines are kept; only an existing `X-CC-Token` line is
replaced. The file is written atomically (temporary file, then rename) with mode `0600`, because it holds a token. A
file that is not valid JSON is refused before anything is asked. `https` is required for the dashboard and the proxy
URL, except loopback hosts. The command prints only the `ccwt_<id>` prefix of the token, never the secret part. A code
can be redeemed once.

## MFA for password sign-in (local accounts)

Local accounts (the bootstrap admin, break-glass accounts, any account created under *Account › Users*) can use a
time-based one-time password (RFC 6238: SHA-1, 6 digits, 30 s, one step of drift either way, the code accepted once).
Everything that decides a code (TOTP, recovery codes, constant-time comparison) is in the Rust core; the dashboard
stores the record and runs the sign-in step.

1. **Enrol** with `POST /api/auth/mfa/enrol` `{username, password}`: the answer carries the secret and an `otpauth://`
   URI **once** (draw the QR code from the URI). The secret is stored sealed and pending.
2. **Confirm** with `POST /api/auth/mfa/confirm` `{username, password, otp}`: a valid code from the authenticator
   activates MFA and returns ten recovery codes, **once**. Only their SHA-256 hashes are stored; a used code is removed.
3. **Sign in** with `POST /api/auth/login` `{username, password, otp}`. An enrolled account without `otp` gets
   401 `{"error": "mfa_required"}` (not counted as a failure); a wrong code is 401 `invalid_otp`. `otp` is a TOTP code
   or a recovery code.
4. **Require it** with `PUT /api/auth/mfa-policy` `{"required": true}` (admin). An account without MFA then gets 403
   `mfa_enrolment_required` after a correct password and enrols through the two routes above (they authenticate with the
   password, so no half-session exists). Local password accounts all belong to the default org, so the policy is one
   installation setting kept in the users file.
5. **Lost device**: an admin runs `POST /api/auth/users/{name}/mfa-reset` (audited), or on the host
   `cc-dashboard --reset-mfa NAME`. The account enrols again.

Wrong passwords, wrong codes and wrong recovery codes all count in the sign-in failure limiter (10 a minute per address
and per account, then refused for a minute). A TOTP code is spent at its time step: replaying it is refused, including
by two sign-ins racing on one code.

**Storage**: per user in the users file (`mfa` object, format version 1): `secret` is `mfa1:<marker>:<AES-256-GCM
ciphertext>` with marker `e` (key `CC_ENCRYPTION_KEY`, the installation key the encryption manager uses elsewhere) or
`k` (a key derived from the installation token secret, used when no `CC_ENCRYPTION_KEY` is set). A secret sealed under
one key is not read under the other: after adding or changing `CC_ENCRYPTION_KEY`, enrolled users sign in with a
recovery code (or an admin resets them). A KMS or envelope key adds a marker without migrating older records.

**SSO users** rely on the identity provider's MFA. To make the dashboard check that it happened, an admin turns on
`require_mfa_claim` (`PUT /api/account/identity/sso-policy`): an OIDC ID token must carry an `amr` of `mfa`, `ngcmfa` or
`mca`, or an `acr` of `mfa`; a SAML assertion must carry a known multi-factor `AuthnContextClassRef`
(`http://schemas.microsoft.com/claims/multipleauthn`, `MobileTwoFactorContract`, `urn:okta:loa:2fa:any`, ...), or Entra's
`authnmethodsreferences` attribute saying `multipleauthn`. Otherwise the sign-in fails with `mfa_not_asserted`. The
lists are in `crates/cc-identity/src/mfa.rs`.

## SAML 2.0 single sign-on (Entra, Okta, Ping)

SP-initiated, HTTP-Redirect request and HTTP-POST response. Shared mode only (404 otherwise). Group membership comes
from SCIM exactly as for OIDC; assertion attributes only name the person (`emailaddress`/`mail`, `displayname`, `upn`).

1. In *Account › Identity* (API: `POST /api/account/identity/saml/metadata` with `{"xml": "<IdP metadata>"}`) import the
   IdP metadata: entity id, the HTTP-Redirect SSO URL and the signing certificates are read and pinned. Then
   `PUT /api/account/identity/saml` `{"saml_enabled": true}` (needs a break-glass admin, as for OIDC).
2. At the IdP create an application with the service-provider metadata from `GET /auth/saml/metadata`: entity id
   `<public URL>/auth/saml/metadata` (or your own `sp_entity_id`), ACS URL `<public URL>/auth/saml/acs`, NameID persistent
   or email, **signed assertion** (or signed response). Do not require signed AuthnRequests.
3. Optional: `subject_attr` is the attribute that carries the immutable object id (Entra: 
   `http://schemas.microsoft.com/identity/claims/objectidentifier`), so a SAML sign-in lands on the principal SCIM
   provisioned. Without it the NameID is the key.

`CC_DASHBOARD_PUBLIC_URL` must be the https address browsers use: the request cookie is `SameSite=None; Secure` because
the IdP posts back cross-site. Checks, in Rust (`crates/cc-identity/src/saml.rs`), each a fixed code on the failure page
and an `sso_failed` audit row: well-formed XML with no DOCTYPE or entity; `Response` version, `Destination` = our ACS
URL, `InResponseTo` = the request we sent (an IdP-initiated response is refused: `state_mismatch`/`wrong_in_response_to`);
status Success; exactly one `Assertion`; every `ds:Signature` directly under the Response or the Assertion, RSA with
SHA-256/384/512 over exclusive c14n (SHA-1 refused) against a pinned certificate, its single `Reference` pointing at its
own parent by an `ID` unique in the document (signature wrapping), the assertion covered by its own or the Response's
signature; issuer; bearer `SubjectConfirmation` with our ACS as `Recipient`, our request id, unexpired (60 s skew);
`Conditions` window (at most an hour ahead), an `AudienceRestriction` naming our entity id, no unknown condition;
a persistent or email NameID (transient is refused); an `AuthnStatement`. The assertion id is then claimed once in the
shared single-use table, so a replay on any replica is `assertion_replayed`.

Not supported (follow-ups): encrypted assertions, ECDSA signing keys, signed AuthnRequests, single logout, group
claims from assertion attributes, signature verification of the metadata document itself (the pinned certificates are
what the admin reviews).

## Workload identity (callers on AWS, Azure, GCP)

Agents and SDKs running in a cloud authenticate to the control plane with their platform identity and receive the normal
15-minute `sp_access` workspace token from `POST /oauth/token`: no AgentQila secret is stored on the workload.
An admin maps each identity to a service principal and one workspace
(`POST /api/account/identity/workload-mappings`, `users` permission; revoke with `DELETE`). The service principal must be
a member of the workspace.

**AWS IAM** (`grant_type=urn:cc:params:oauth:grant-type:aws-iam`; Vault's AWS auth pattern). The workload presigns an
STS `GetCallerIdentity` request with its role credentials, adds a signed `X-CC-Audience` header equal to the
installation's audience (`CC_WORKLOAD_AUDIENCE`, else the public URL; shown by `GET .../workload-mappings`), and posts
`iam_request_url`, `iam_request_body`, `iam_request_headers` (standard base64; headers as a JSON object). The server
replays it to STS and trusts only AWS's answer. Mapping: `{"provider": "aws_iam", "match": "arn:aws:iam::<account>:role/<name>",
"session_match": "ci-*"}` (the role is exact; an assumed-role ARN is normalised to the role ARN; only the session name
may be a pattern). Allow-list, decided in Rust before any network call: `https://sts.<region>.amazonaws.com/` only (the
global endpoint and every other host are refused; China regions are not supported), POST, the exact
`Action=GetCallerIdentity&Version=2011-06-15` body, SigV4 scope service `sts` in the endpoint's region, audience header
signed, `X-Amz-Date` within 5 minutes, only headers STS needs forwarded; the replay uses `outbound_url.pinned_opener`
(no redirects, 64 KiB cap, 8 at a time). A presigned request works once. IAM users are refused (roles only).

**Azure managed identity / Entra workload tokens and GCP ID tokens** (`grant_type=urn:cc:params:oauth:grant-type:workload-oidc`,
`subject_token=<JWT>`): mapping `{"provider": "oidc", "issuer": "https://...", "audience": "...", "match": "<sub pattern>"}`.
The token is validated in Rust (RS256, issuer, audience, expiry) against the issuer's JWKS with the same cache as OIDC
sign-in; `sub` is matched (Entra managed identity: `sub` is the service principal's object id; GCP: the service
account's numeric id). The token is a bearer credential valid until it expires: no replay cache.

Failed attempts are `invalid_client` and count in the token endpoint's per-address limiter; `503` means STS or the
issuer could not be reached (not a refusal). Revoking a mapping stops new tokens; tokens already issued live out their
15 minutes.

## Ending a person's dashboard sessions

Dashboard sign-in tokens are signed and stateless, so each account carries a session version (`token_version`, default 0, kept in the users file next to the role). A token carries the version it was issued under (`ver`); a token below the stored version is refused with 401. The version is bumped in the same locked write as an admin password reset, a deactivation (dashboard, SCIM or SSO) and a role change, so a failed write (503) changes nothing. A token with no `ver` counts as version 0 and works until the first bump; sign in again afterwards. Verification reads the account from the users store, which re-reads the file when it changes (a stat per request, no database query), so another process sees a bump on its next request. Push, service and workspace tokens have their own revocation and are not affected.

## Security summary

See also [security.md](security.md#identity-sso-scim-service-principals).

- **Secrets**: the SCIM token, service-principal secrets and device codes are stored as SHA-256 hashes; the OIDC
  client secret is held only as a reference. None is logged or written to the audit log; each is shown once.
- **Refusal codes** are fixed strings (no driver text):

  | Where | Code | Meaning |
  |---|---|---|
  | `PUT identity/settings` | 400 `no_break_glass` | SSO cannot turn on without a break-glass admin |
  | | 400 `sso_incomplete` | issuer, client id or secret reference missing |
  | | 400 `provider_in_use` | provider name / issuer cannot change once principals exist |
  | | 400 invalid issuer / secret reference | not https, or reference not `env:CC_OIDC_*` / `file:` in the secrets dir |
  | break-glass, users routes | 409 `last_break_glass` | would leave SSO without a way in |
  | `/oauth/token` | 400 `invalid_request`, `unsupported_grant_type`, `invalid_grant`, `unauthorized_client` | malformed, unknown grant, bad or used code, not a workspace member |
  | | 401 `invalid_client` | unknown client, wrong secret, disabled principal |
  | | 400 `authorization_pending`, `slow_down`, `access_denied`, `expired_token` | device flow states |
  | | 429 `temporarily_unavailable` | throttled address, or 20 live tokens |
  | `/scim/v2` | 401 | missing or wrong token (audited `scim_auth_failed`) |
  | | 429 | too many failed attempts from this address |
  | SSO callback page | `state_mismatch`, `missing_code`, `provider_error`, `token_exchange_failed`, `discovery_failed`, `jwks_failed`, `client_secret_unavailable`, `no_subject`, `invalid_identity`, `not_a_user`, `account_disabled`, `username_conflict`, `read_only`, `sign_in_unavailable`, plus the ID-token check that failed | named on the page; `sso_failed` audit row |
  | `/api/auth/oidc/exchange` | 415, 403 cross-origin, 413, 400 `invalid or expired code` | |

- **Fail closed**: no database, a read-only dashboard, an unreadable identity table, an unreadable client secret, a failed ID-token check, a throttled address with an invalid credential, a non-active or
  non-member principal, a user whose token the proxy cannot verify, and a break-glass check that cannot be made all
  refuse instead of admitting.
- **Audit**: `sso_login`, `sso_failed`, `scim_auth_failed`, `oauth_token_issued`, `oauth_auth_failed`,
  `device_approve`, `device_deny`, `scim_token_create`, `service_principal_create`, `service_principal_revoke` and the
  settings, mapping and break-glass changes. Audit rows are written after the change commits and never raise: if the
  audit insert fails the change still stands.

## Live check list (run once an Entra tenant exists)

The automated tests use a mock provider; nothing here has been run against a real Entra tenant yet. Tick each item:

- [ ] **Sign-in**: the provider button appears; sign in as a non-admin; land on the dashboard with the expected role; an
      `sso_login` audit row exists; the ID-token signature check passes against the real JWKS.
- [ ] **JIT**: a person never provisioned signs in and gets an account; a second sign-in reuses it (keyed by `oid`).
- [ ] **SCIM create**: assign a user in Entra, provision on demand; the user appears in the Account console.
- [ ] **SCIM disable**: unassign or disable the user in Entra; their token stops working at the proxy within a minute
      and a sign-in is refused (`account_disabled`).
- [ ] **SCIM group add and remove**: add a user to a group and then remove them; membership follows both ways.
- [ ] **Mapping effect**: map the group to a workspace; the user gains access to it and its runs; remove the mapping
      or the membership and access goes; an org-role mapping changes the dashboard role.
- [ ] **Service principal through the proxy**: create one, request a token, call the proxy with `X-CC-Token`, revoke,
      confirm the call fails.
- [ ] **`agentqila login` end to end**: run it against the public dashboard URL, approve in the browser,
      confirm `~/.claude/settings.json` has the proxy URL and header (mode 0600) and Claude Code works.
- [ ] **Break-glass under an IdP outage**: block the dashboard's access to the provider (or break the issuer); SSO
      sign-in fails with a clear page, the break-glass admin still signs in with a password, and a normal user's
      password is refused.
- [ ] **Behind your proxy**: the `redirect_uri` shown by the provider is https, the device page shows an https URL, the
      exchange step completes (no cross-origin refusal).

## Real-tenant verification (mapping preview and drift)

**NOT DONE.** The preview and the drift report are tested against fixtures and a mock provider only. Nothing below has
been run against a real Microsoft Entra tenant, because none was available. An owner with a tenant must run these and
tick them; until then do not rely on the preview matching reality for a real tenant.

- [ ] **Group claim**: sign in as a person in two Entra groups; confirm the groups the dashboard stores for them (Account
      console > Groups) are the groups Entra shows, including for a person in more than 200 groups (Entra sends an
      overage link instead of the list; confirm what the dashboard does) and for nested groups (Entra does not expand them).
- [ ] **SCIM create**: assign a user and a group in Entra, provision on demand; the person and the group's members appear.
- [ ] **SCIM patch**: add and remove a member in Entra, and rename the group; membership and the group name follow, and
      the person's mapped workspace roles and organization role are recomputed.
- [ ] **SCIM deactivate**: disable the user in Entra; sessions and tokens end, the person's hand-made assignments stay
      visible, and the Drift tab does not list a deactivated person.
- [ ] **Mapping preview against reality**: stage a mapping change, note the preview (who gains, loses, changes, and the
      capped rows); save it; compare each listed person's real access (Users > person > effective access) with the
      preview. Any difference is a defect in the preview.
- [ ] **Drift against reality**: make a hand-made role change for one person whose group maps to another role; the Drift
      tab lists them as a manual override with the right expected and stored role; remove a mapped workspace's mapping
      target (archive the workspace) and confirm the mapping is flagged.
