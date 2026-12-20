# Extensions and safety

An **extension** adds something to AgentQila that the core does not ship: a connector to your own system, a pack of
dashboards and presets, a judge, an enrichment. Anyone can write one. This page says what an extension can ask for, how
that is checked, and what no extension can ever do.

Extensions are **off by default** (the `extensions` feature). Out-of-process extensions, which call a server of their own, have
a second switch (`extensions_remote`) that is also off. Both are on the Admin **Features** page.

## Two tiers today

| Tier | What it is | Runs code here? | Calls the network? |
|---|---|---|---|
| **Declarative pack** | Data only: connector presets, dashboards, widgets (judge and rule definitions are stored but not applied yet) | No | No |
| **Out-of-process** | A small HTTP server you run; AgentQila calls it with signed requests | No: it runs in your process, not in this one | Only its declared hosts |

A third tier, sandboxed code (WebAssembly), is reserved and refused by this build.

## The manifest

Every extension has a `cc-extension.json` (YAML is accepted). Validation is strict: unknown fields are refused, and every problem
names its path and a stable code.

| Field | Meaning |
|---|---|
| `id` | `publisher.name`, lower case |
| `version` | semver; an update must be higher |
| `kind` | `pack`, `connector`, `judge` or `enrichment` |
| `compat` | the AgentQila versions it works with (`">=0.2 <1.0"`) and, for servers, the contract number |
| `permissions` | what it asks for, from a closed list (below) |
| `remote` | for servers: endpoint, the **reference** to its signing secret, timeout, failure mode |
| `integrity` | file hashes, a content hash, and an optional Ed25519 signature |

## Permissions

The set is closed: a permission that is not on this list does not exist. Risk is **computed by Rust from the permissions**, never
declared by the extension.

| Permission | Risky | What it allows |
|---|---|---|
| `data.read:<group>` | no | read figures of one group: `runs_metadata`, `cost`, `quality`, `latency`, `savings`, `guard_events`, `compression`, `tool_decisions` (metadata only) |
| `connector.<family>` | no | act as a `sink`, `alert`, `audit_stream`, `judge` or `enrichment` connector |
| `ui.widget`, `ui.nav` | no | provide a widget or a navigation entry (schema-driven; no script runs in the app) |
| `secret.ref:<ENV_NAME>` | no | use a named secret **reference**; the extension never sees the value |
| `egress:<host>` | **yes** | send data to one literal host |
| `content.read` | **yes** | read prompt and reply content (only if content capture is on and consented, and you grant it separately) |
| `action.write:<id>` | **yes** | perform one registry action |
| `code.sandbox` | **yes** | reserved for sandboxed code |

A risky permission needs a second administrator on a shared install (the same rule as risky feature switches). On a local install
the confirmation is the approval.

## What every extension goes through

1. **Validate.** Strict manifest check; incompatible versions are refused with the reason.
2. **Verify.** The content hash and file hashes must match. A signature, if present, must verify. A mismatch is **always** refused.
   An **unsigned** extension is allowed on a local install and labelled "Unsigned"; a shared install refuses it unless an
   administrator allows it.
3. **Review.** The permission list in plain words, the risk, the publisher and the integrity label.
4. **Enable per scope.** Instance, organization or workspace; a lower scope can only narrow what a higher one allows.
5. **Update.** A new version re-reviews only the **difference**: a new permission switches it off until you review it (and approve it,
   if risky); a removed permission needs nothing.
6. **Kill, disable, remove.** Always available, never need approval, never depend on a feature flag.

Every step writes its audit entry **first**, and the step is not applied if the entry cannot be written.

## What an extension can never do

- Run code inside this process or in the browser (no extension JavaScript in the app's origin).
- Read a prompt or a reply without `content.read`, content capture on, consent, and your separate grant. Without it, content-like
  keys are removed from every call before it leaves.
- Call a host it did not declare. Declared hosts still go through the connector egress rules: metadata addresses, link-local and
  (on a shared install) loopback and private ranges are refused, redirects are checked at every hop.
- Block the request path. A timeout, a refusal or an error is **fail-open**: the request carries on. Only an explicit fail-closed
  **audit sink** can refuse an audited action.
- Touch guards, the audit record, kill switches, security settings, role or approval controls, the feature switches or the
  extension controls themselves. Those action ids are not addressable.
- Receive a secret value. Manifests hold references (`env:NAME`); the host attaches the secret to the signature itself.
- Install itself, enable itself, or approve its own risky permissions.

## Trust

Signatures are Ed25519 over the content hash. An install lists the publisher keys it trusts in `CC_EXT_TRUSTED_KEYS`
(`key-id=public-key-hex`, comma separated). A signature by a key you do not trust is labelled as such; an invalid one is refused.

See [Build an extension](../guides/build-an-extension.md) to write one and [Build a connector](../guides/build-a-connector.md)
for the server contract.
