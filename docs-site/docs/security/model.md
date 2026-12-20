# Security model

Two promises:

1. Nobody who can reach the dashboard can read your data or change settings without signing in with a password that is
   not a default.
2. The proxy does not keep your prompts, replies or tool output on disk unless you ask it to, and then only redacted.

## On your own machine

`cc-dashboard` binds `127.0.0.1`. On first start it prints a one-time admin password. The password is stored hashed
(scrypt) under `~/.context-compiler/`, and so is the token-signing secret. On Linux and macOS the files are owner-only;
on Windows they inherit your user profile's permissions. A proxy on the same machine pushes live events without a
token. The proxy listens on loopback by default; binding anything else logs a warning.

## On a shared install

- A dashboard that is reachable from the network refuses to start without `CC_ADMIN_PASSWORD`, `CC_SECRET_KEY` and
  `CC_DASHBOARD_ALLOWED_HOSTS` (a defence against DNS rebinding). It exits with code 2 and lists every problem.
- Clients carry a workspace token. The proxy strips it and injects the provider key, so teams never hold provider keys.
- Tokens always expire, act in one workspace only, and work only while the holder is an active member.
- Workspaces are isolated by row-level security on the tenant database role. A resource you cannot see answers 404,
  the same as one that does not exist.
- Revoking a token, removing a member or archiving a workspace takes effect on the next request on every proxy
  replica. When the proxy cannot check a token it answers 503 and forwards nothing.
- Single sign-on (OpenID Connect) and SCIM provisioning are supported; a break-glass admin keeps password access.

## What the proxy stores

By default: a redacted run title and a redacted preview of up to 200 characters, plus counts, token usage, decisions
and costs. Full prompt and reply text is stored only if `CC_PROXY_STORE_CONTENT` is on, and then only as protected
text. See [Privacy modes](../concepts/privacy-modes.md). Tool decisions are recorded as classes (approved, rejected,
denied, failed, command class), never command text or tool content.

## Roles

Every dashboard route declares one permission. Permissions are actions registered in the Rust core and checked there.
See [Roles](../guides/roles.md).

## Guarantees and limits

- **Fail closed where it matters.** A shared proxy that cannot check a token, the tool policy or a blocking budget
  refuses the request rather than forwarding it. Where the guard itself errors, requests pass unchanged, by design,
  and the error is reported.
- **The proxy sees plaintext in memory** while it forwards a request. The privacy modes control storage, not memory.
- **An embedded application can bypass its own SDK.** It holds its own provider key. To enforce rules against the
  application's owner, use the proxy and give the application no key.
- **Compression is lossy at higher levels.** Levels above O1 can remove content; quality scores are heuristics, not
  proof of equivalence.

The complete list of known limits is in `docs/security.md` in the repository.

## Reporting a vulnerability

See `SECURITY.md` at the root of the repository.
