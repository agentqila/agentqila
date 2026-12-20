# Environment variables

Settings that are secrets, paths or bind addresses are environment-only. (Editable instance settings are listed on
[Settings](settings.md).) "Where" says which process reads the variable.

## `AQ_` and `CC_` names

Every setting below is written `CC_<NAME>`. Each also works as `AQ_<NAME>` (for example `AQ_METRICS_DSN`): at start the
package copies every `AQ_<NAME>` into `CC_<NAME>`. When both are set, the `AQ_` value wins. Nothing else changes:
logs, audit rows and error messages keep naming the `CC_` form.

## Core

| Name | Where | Default |
|---|---|---|
| `CC_INSTALL_MODE` | dashboard, proxy | unset: `local` on a loopback bind, `shared` otherwise |
| `CC_METRICS_DSN` | dashboard | unset: no database (local mode) |
| `CC_FEATURES_SOLO_APPROVAL` | dashboard | unset: a risky feature switch needs a second administrator on a shared install; `1` lets the only administrator approve their own, audited as SELF-APPROVED (see [Turning features on and off](../guides/turning-features-on-and-off.md)) |
| `CC_PROXY_DSN` | proxy | unset |
| `CC_UPSTREAM` | proxy | `https://api.anthropic.com` |
| `CC_UPSTREAMS_FILE` | proxy | unset: the single `CC_UPSTREAM` |
| `CC_PROXY_HOST`, `CC_PROXY_PORT` | proxy | `127.0.0.1`, `8760` |
| `CC_DASHBOARD_HOST`, `CC_DASHBOARD_PORT` | dashboard | `127.0.0.1`, `8741` |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | proxy (shared mode) | the provider key the proxy injects |

## Dashboard sign-in and access

| Name | Default |
|---|---|
| `CC_ADMIN_PASSWORD` | unset: a random one-time password on loopback. Required off loopback, 12+ characters, no defaults |
| `CC_SECRET_KEY` | unset: a key file is created on loopback. Required off loopback, 32+ characters |
| `CC_DASHBOARD_SECRET_PATH` | `~/.context-compiler/dashboard-secret.key` |
| `CC_DASHBOARD_USERS_PATH` | `~/.context-compiler/dashboard-users.json` |
| `CC_DASHBOARD_ALLOWED_HOSTS` | unset: loopback names only. Required off loopback |
| `CC_DASHBOARD_READ_ONLY` | off (`1` turns it on) |
| `CC_DASHBOARD_PUSH_TOKEN` | unset. Lets remote proxies push live events |
| `CC_TRUSTED_PROXIES` | unset: the TCP peer is the client |
| `CC_OUTBOUND_PROXY` | unset: direct |

## Proxy behaviour

| Name | Default |
|---|---|
| `CC_PROXY_STORE_CONTENT` | off. `1` stores protected request text |
| `CC_PROXY_DEBUG_LOG`, `CC_PROXY_DEBUG_LOG_MAX_MB` | off, 50 |
| `CC_PROXY_TRACE` | on (`0` turns the execution trace off) |
| `CC_PROXY_GUARD` | on (`0` turns the runaway guard and guard rules off) |
| `CC_PROXY_TOOL_DECISIONS` | on (`0` turns tool decision recording off) |
| `CC_PROXY_CHECKPOINT` | on (`0` turns the compile checkpoint off) |
| `CC_CHECKPOINT_KEY`, `CC_CHECKPOINT_KEY_FILE` | local: created under `~/.context-compiler/`; shared: required and identical on every replica |
| `CC_CHECKPOINT_STORE`, `CC_CHECKPOINT_DIR`, `CC_CHECKPOINT_TTL_S` | `file` (local) or `postgres` (shared); `~/.context-compiler/checkpoint`; 7200 |
| `CC_MODERATION` | on (`0` turns content moderation off) |
| `CC_MODERATION_FAIL` | unset: fail open. `closed` blocks the request on any moderation error |
| `CC_MODERATION_LEXICON` | unset: built-in lexicon only |
| `CC_POLICY_PATH` | unset: a policy YAML for online evaluation |

## Secrets, vault and encryption

| Name | Default |
|---|---|
| `CC_VAULT` | on (`0` turns the PII vault off) |
| `CC_VAULT_KEY`, `CC_VAULT_KEY_PATH` | unset: the key file `~/.context-compiler/vault.key` |
| `CC_VAULT_TYPES` | Claude Code: `email,ssn,credit_card`; other clients: all PII types |
| `CC_ENCRYPTION_KEY` | unset: no vault values and no restore; required for Encrypted privacy mode |
| `CC_PRIVACY_MODE` | the privacy floor when no settings row exists |

Any variable `NAME` that holds a secret can also be given as `NAME_FILE`, a path to a file holding the value; the
Docker entrypoint relies on this for Docker secrets.

## Embedded SDK

| Name | Where | Default |
|---|---|---|
| `CC_URL`, `CC_TOKEN` | your application | unset: the SDK stays in local mode. Set only one of URL or credential and the import raises |
| `CC_CLIENT_ID`, `CC_CLIENT_SECRET`, `CC_WORKSPACE` | your application | a service principal's client credentials, as an alternative to `CC_TOKEN` |
| `CC_RUNTIME` | your application | `embedded` routes the vendor clients through the runtime when `context_compiler.auto` is imported |
| `CC_RUNTIME_SIGNING_KEY` | dashboard | unset: `/api/runtime/*` answers `503 runtime_not_configured` |
| `CC_RUNTIME_SECRETS_DIR`, `CC_RUNTIME_ISSUER` | dashboard | unset; `inst_default` |
| `CC_EGRESS_STRICT` | your application | unset: record only. Set to refuse provider requests that bypass the governed path |

## Python SDK (zero-code mode)

`CC_LEVEL` (`O0`, `O1`, `O2`; default `O2`), `CC_AGENT_ID`, `CC_SAFETY`, `CC_DICT`, `CC_DEDUP`.

## Gateways, MCP and A2A (shared mode)

These follow a pattern: `CC_MCP_*`, `CC_A2A_*` and `CC_GW_*` variables name credentials, allowed hosts and signing keys
for the MCP gateway, the A2A gateway and the Portkey and LiteLLM gateway integration. Each has an
`..._ALLOW_LOOPBACK_HTTP` switch that is for tests and demos only. The complete list with defaults is the "Settings
reference" in `docs/security.md` in the repository.
