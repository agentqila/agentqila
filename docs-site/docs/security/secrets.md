# How secrets are handled

## Secrets in your traffic

The proxy scans requests for secrets (API keys, tokens, passwords) and personal data (emails, social security numbers,
credit cards, phone numbers) before they reach the provider.

- **Secrets** are replaced one way: the original is not kept anywhere and cannot be restored.
- **Personal data** is replaced with vault tokens such as `[EMAIL_1]`. With `CC_ENCRYPTION_KEY` set, an admin can
  restore an original through an audited action. Without it there are no vault values and no restore.
- `CC_VAULT=0` turns the vault off. `CC_VAULT_TYPES` chooses which personal-data types are tokenised.
- Content moderation runs by default (`CC_MODERATION=0` turns it off). `CC_MODERATION_FAIL=closed` blocks a request on
  any moderation error instead of letting it pass.

## Secrets the product holds

| Secret | Where it lives |
|---|---|
| Admin password | Hashed with scrypt in `~/.context-compiler/dashboard-users.json`; printed once on first start |
| Token signing key | `CC_SECRET_KEY` or `~/.context-compiler/dashboard-secret.key` |
| Provider keys (shared mode) | In the proxy's environment, or referenced from `cc.config.json` as `{"env": NAME}` or `{"file": PATH}`. Teams never hold them |
| Workspace tokens | Shown once at creation; always expire |
| Stored instance secrets (for example the incident webhook URL) | Encrypted at rest and shown masked |
| Upstream credentials for MCP, A2A and gateways | Held as references (`env:` or `file:`); the agent never has them |
| Embedded runtime signing key | Created by `agentqila runtime-key init`, owner-only; the key is never printed |

## Rules the code follows

- A token, key or password is never logged, never uploaded in telemetry and never written to a disk cache.
- Files that hold secrets are created owner-only on Linux and macOS.
- Production Docker installs use Docker secrets: files mounted at `/run/secrets`, turned into environment variables by
  the image entrypoint. `docker-compose.prod.yml` holds no secret.
- Judges send scrubbed text only, and only when you have allowed it ([Judges and rules](../guides/judges-and-rules.md)).

## Your part

- Do not put real keys in `cc.config.json` that you commit. The repository's `cc.config.example.json` has placeholders
  only.
- Set your own admin password and secret key on any install reachable from a network.
