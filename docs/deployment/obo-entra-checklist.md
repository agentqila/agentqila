# Act as the caller with Microsoft Entra: real-tenant checklist

**Tested against a mock token endpoint, not yet a real tenant.** Work through this list once in a real Entra tenant and report anything that
differs. Until then treat "Act as the caller" as unproven against Entra.

**How to read this list.** Items tagged **[To confirm in your tenant]** come from general Microsoft Entra knowledge, not from this
repository's code or tests, and have not been verified here. Untagged statements describe what the gateway code enforces.

What it does: the gateway receives the user's access token, exchanges it at Entra (on-behalf-of, OBO) for a token for the upstream API,
and calls the MCP server with that token. The shared credential is never a fallback.

## Prerequisites

- **Upgrade every proxy replica before switching any server to Act as the caller.** An older replica ignores `credential_mode`, would call
  the server without the caller identity, and could quarantine it from an anonymous probe.
- **Single organisation only for now.** The subject check uses the default organisation's identity provider only. Users of an
  organisation with its own provider are refused (fail closed) in multi-org shared mode.

## 1. App registration for the gateway client

1. Entra admin center > App registrations > New registration. Name it for the gateway, **single tenant** (advice only; the gateway requires the token's issuer to be the one configured in AgentQila SSO). **[To confirm in your tenant]**
2. Note the **Application (client) id** (a GUID). This is the server's `exchange_client_id`.
3. Certificates & secrets > New client secret. Only a **client secret reference** is supported now (certificates are not). Store the value on
   the proxy and dashboard hosts as an environment variable `CC_MCP_SECRET_<NAME>` (or a file inside `CC_MCP_SECRETS_DIR`). In AgentQila
   enter only the reference: `env:CC_MCP_SECRET_<NAME>` or `file:<path>`. Never paste the secret.
4. Expose an API on this app (Application ID URI is fine) with a scope the calling app can request, so users can sign in to the calling app
   and obtain a token **for the gateway client app**. **[To confirm in your tenant]**

## 2. App registration for the upstream API

1. A second registration for the API the MCP server fronts, with **Expose an API** and at least one scope (for example `access_as_user`).
2. Note its client id GUID (`<upstream-client-id>`).
3. For Entra v2 the exchanged token's `aud` is usually that client id GUID, so set `exchange_audience` to
   `<upstream-client-id-guid>/.default`. **[To confirm in your tenant]**

## 3. Consent and pre-authorization

- On the gateway app: API permissions > add the upstream API's delegated scope, then **Grant admin consent** for the tenant (users otherwise
  get `exchange_denied`, which Entra reports as an interaction-required error). **[To confirm in your tenant]**
- Alternatively, on the upstream API: Expose an API > Authorized client applications > add the gateway client id and tick the scope
  (pre-authorization). **[To confirm in your tenant]**

- **Probe permission.** The dashboard probe is a client-credentials request for `<upstream>/.default` made by the gateway app itself (no
  user). On Entra that normally needs an **application permission (app role)** on the upstream API granted to the gateway app **with admin
  consent**, in addition to the delegated consent above. Without it the probe fails as `exchange_denied` (or `exchange_unavailable`). When the gateway's own probe fails with either code, the usual
  cause is a missing application permission or admin consent on the upstream API, and every caller of that server is then refused as
  `upstream_unavailable` even with valid delegated tokens. **[To confirm in your tenant]**
- **Scope in the answer.** If Entra returns `scope` as `api://...` while `exchange_audience` is configured as `<guid>/.default`, the answer is
  refused as `exchange_denied`. **[To confirm in your tenant]**

## 4. A test user

Use a normal user who is allowed to use the upstream API (assigned, if the API requires assignment) and has no special tenant roles, so you
can tell the user's own permissions from an admin's.

## 4a. What the gateway checks about the user token (enforced in code)

A call is accepted only when all of these hold; otherwise it is refused as `exchange_subject_invalid`:

1. Organization SSO is enabled in AgentQila with a configured **issuer**.
2. The user token is signed by **that** issuer (keys from its discovery JWKS), is not expired, and its `aud` equals this server's
   `exchange_client_id`.
3. The token's `oid` (else `sub`) is linked to the **authenticated, active AgentQila user (or service principal) making the call**. This is
   the same link SSO sign-in or SCIM writes, so the test user must have signed in through SSO (or be provisioned) first.

A token that belongs to a different person than the AgentQila credential is refused.

## 5. How the calling app gets and sends the user's token

1. The calling app signs the user in (MSAL or similar) and requests an access token **for the gateway client app**, for example scope
   `api://<gateway-app>/<scope>`.
2. It sends that token on every MCP call in the header `X-CC-Subject-Token`, next to its normal AgentQila credential
   (`Authorization: Bearer <workspace token>`).

**IMPORTANT, Entra v2 audience.** The subject token's `aud` claim must equal the server's `exchange_client_id` (the gateway app's client id
GUID); this is enforced by the gateway. To get a GUID `aud` from Entra, set `requestedAccessTokenVersion` to 2 in the gateway app manifest
so `aud` is the GUID, not an `api://...` URI. **[To confirm in your tenant]** Tokens whose `aud` is an `api://` audience, and tokens from multi-tenant issuers (`common`, `organizations`), are
refused as `exchange_subject_invalid`.

## 6. Server settings in the dashboard

Account > Tools > MCP gateway > Register server, Credential: **Act as the caller**.

| Field | Value |
| --- | --- |
| Exchange style | Microsoft Entra (on-behalf-of) |
| Token endpoint | `https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/token` (https only) |
| Audience / scope | `<upstream-client-id-guid>/.default` |
| Gateway client id | the gateway app's client id GUID |
| Client secret reference | `env:CC_MCP_SECRET_<NAME>` |
| Allow opaque tokens | off (an opaque token's audience cannot be verified) |

## 7. Expected claims

The claim names below are general Entra knowledge. **[To confirm in your tenant]** each one by decoding a real token.

- Subject token (sent by the calling app): `aud` = gateway client id; `iss` = `https://login.microsoftonline.com/<tenant-id>/v2.0`; `tid` =
  your tenant; not expired; `sub` / `oid` identify the user.
- Exchanged token (received by the upstream API): `aud` = upstream client id GUID (or its Application ID URI); `oid` / `sub` = the same user;
  `appid` / `azp` = the gateway client id; `scp` includes the scope you consented.

## 8. Verify with the probe

Save the server. The dashboard probes it with the **gateway client's own token** (shown as "gateway client"), not a user's. Read the answer:

- `observed`: the gateway can reach Entra and the server; review the tools and approve.
- `probe_skipped`: the probe did not run because the server's gateway client id or client secret reference is not set. A token request that fails shows as `exchange_denied` or `exchange_unavailable` instead.
- `exchange_denied`: Entra refused the gateway client (wrong client id, secret, or audience).
- `exchange_unavailable`: Entra could not be reached or answered unusably.

Then call the gateway as the test user and check the upstream API's logs show the user's `oid`, not a service account.

## 9. Reading the refusal codes

| Code | Meaning | Usual fix |
| --- | --- | --- |
| `exchange_subject_missing` | No `X-CC-Subject-Token` on the call | The calling app must send the user's token |
| `exchange_subject_invalid` | The user token was not accepted | SSO not enabled or no issuer; token not signed by the configured issuer; expired; wrong `aud` (must be the gateway client id GUID); `api://` audience; multi-tenant issuer; `oid`/`sub` not linked to the calling AgentQila user, or that user inactive |
| `exchange_denied` | Entra refused the exchange | Missing admin consent / pre-authorization; user not allowed; wrong `exchange_audience`; bad secret |
| `exchange_unavailable` | Entra unreachable or unusable answer | Retry; check network and the token endpoint |
| `exchange_view_mismatch` | The caller's tool view differs from the approved one | Review and approve the server again |
| `server_quarantined` | Definitions changed after approval | An admin reviews and approves |

For the RFC 8693 style, `audience` is sent in the request and some providers ignore it; the call then fails closed.

## 10. Revocation

A revoked or disabled AgentQila user is refused at the **next request**, even if an exchanged token for that user is still cached: the proxy
re-reads the server's status on every request and `cc_auth` invalidates the credential on revocation. The 300 second cache cap is the
backstop for the cached exchanged token itself (a cached exchanged token is never reused past it). The upstream API still honors a token
it has already been given until that token's own expiry, which the gateway cannot shorten.
