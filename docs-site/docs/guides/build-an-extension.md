# Build an extension

You do not need to touch the AgentQila source to extend it. There are two ways, and the first needs no code.

| You want to... | Build | Language |
|---|---|---|
| ship connector presets, dashboards or widgets | a **declarative pack** | JSON only |
| send events to, or get scores or fields from, your own system | an **out-of-process extension** | any language that can serve HTTP |

Read [Extensions and safety](../concepts/extensions-and-safety.md) first: it says what an extension may ask for and what no
extension can do.

## 1. Scaffold

```bash
agentqila ext init my-pack --tier pack --id acme.starter
agentqila ext init my-sink --tier connector-python --id acme.my-sink
```

Tiers: `pack`, `connector-python` (a complete, standard-library-only server), and `connector-go` and `connector-rust`, which
are notes plus the manifest (the contract is plain HTTP; use any language).

## 2. Validate

```bash
agentqila ext validate my-pack
```

You get the permission review (what an administrator will see), the computed risk, and the integrity label. Fix any problem it
lists; each one has a path and a code, and none echoes a secret.

## 3. Test (servers)

Start your server (for the Python template, `python server.py` inside its directory), export its signing secret, and run the conformance suite:

```bash
export MY_EXT_SECRET=choose-a-long-random-secret
agentqila ext test my-sink
```

The suite checks the contract: health, a valid signed call, a bad signature, a missing signature, a stale timestamp, a body that is
not JSON, and an unknown contract version. The same suite runs in the extensions index CI. The secret is read from the
environment and never printed.

## 4. Pack and sign

```bash
agentqila ext keygen --out publisher.seed
agentqila ext pack my-pack --sign-key publisher.seed --key-id acme-2026
```

Run `keygen` once and keep the seed file private. `pack` writes `dist/<id>-<version>.zip` with the file hashes and the content hash sealed into the manifest, and an Ed25519
signature when you give a key. Unsigned packs install on a local install and are labelled; sign for anything you share.

## 5. Install and enable

```bash
export CC_EXTENSIONS=on
agentqila ext install my-pack/dist/acme.starter-0.1.0.zip
agentqila ext review acme.starter
agentqila ext enable acme.starter
agentqila ext list
```

A risky extension asks for `--yes` on `enable`. `disable`, `remove` and `kill` are always available. On a shared install use the
Admin **Extensions** API (or page): the same steps, per scope, with a second approver for risky permissions.

## Sharing

List it in the Community catalog with a pull request to the registry: see [Build on AgentQila](build-on-context-compiler.md).
You can also share the zip directly; whoever installs it sees the same review.
