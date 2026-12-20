# Build on AgentQila

Anyone can add to AgentQila without touching its source, and anyone can share what they built. This page is the
whole path: pick what to build, scaffold it, check it, test it, sign it, and get it listed in the **Community** catalog
that every install can browse.

## What you can build

| You want to... | Catalog kind | You write | Language |
|---|---|---|---|
| show a figure or chart on a dashboard | **Widget** | a widget spec | JSON |
| ship a set of dashboards | **Dashboard pack** | dashboard specs | JSON |
| ship a ready setup for a built-in connector (Splunk, Slack, PagerDuty...) | **Connector preset** | a preset (kind and config) | JSON |
| send events to, or get scores or fields from, your own system | **Extension** | a small HTTP server | any |
| share judge definitions, guard rules or compliance mappings | **Judge pack**, **Guard rule pack**, **Compliance pack** | definitions | JSON |

Judge, guard rule and compliance packs are accepted and stored today; this build lists them as "stored, not applied yet"
until the pieces that apply them ship. Widgets, dashboards and connector presets are applied when the pack is enabled.

Nothing a widget ships is code: the app draws it from your schema, so no script of yours ever runs in the dashboard. An
extension is a server you run, not code inside this process. Read [Extensions and safety](../concepts/extensions-and-safety.md)
for what an extension may ask for and what none can ever do.

## 1. Scaffold

```bash
agentqila ext new widget my-widget --id acme.my-widget
agentqila ext new connector-preset my-preset --id acme.my-preset
agentqila ext new extension my-sink --id acme.my-sink
```

`--id` is `publisher.name` in lower-case letters, digits and dashes. Working examples of each kind are in `examples/community/`
in the repository.

## 2. Validate

```bash
agentqila ext validate my-widget
```

You see the permission review an administrator will see, the computed risk and the integrity label. Risk is computed from
what you ask for, never declared: ask for the least. Every problem names its path and a stable code.

## 3. Test (extensions)

Run your server, export its signing secret, then:

```bash
agentqila ext test my-sink
```

The conformance suite checks health, a valid signed call, a bad signature, a missing signature, a stale timestamp and the
response schema.

## 4. Pack and sign

```bash
agentqila ext keygen --out publisher.seed
agentqila ext pack my-widget --sign-key publisher.seed --key-id acme-2026
```

Keep the seed file private. Signing is what lets the registry mark you **Verified**.

## 5. List it in the Community catalog

The Community catalog is a static index in a public registry repository. Publishing is a pull request:

1. Add one file for your item: its catalog entry (title, one-line summary, kind, tags, screenshots with a description each,
   changelog) and your full `cc-extension.json` embedded as `manifest`.
2. The registry's checks run the same validator the product uses, the conformance suite for extensions, and the hash and
   signature checks. Fix what they report and push again.
3. A maintainer reviews it. When merged, the next release of the index includes your item, signed by the registry.

You never choose your own trust level. It is computed from evidence:

| Tier | What it means |
|---|---|
| **Official** | published by the AgentQila project |
| **Verified** | the registry verified the publisher, and your manifest signature verifies against your registered key |
| **Community** | everything else; untrusted until the administrator reviews what it asks for |

## What an administrator sees

Admin > Platform settings > Extensions > **Community** shows your item as a card: publisher, version, license, trust tier,
permissions with their computed risk. "Review and install" opens the same permission review as every extension, installs
it without enabling it, and enabling is a separate, audited, per-scope step (risky permissions need a second administrator
on a shared install). The catalog works offline from a bundled list; it fetches the public index only when remote
extensions are switched on, a URL is set, and the host is on the egress allowlist.

If an item is found to be unsafe, the registry revokes it: it cannot be installed any more, and an install that already has
it shows a red banner with the reason and the **Stop now** button.

## Ground rules

- Use a real license. The license in your manifest is the license of your item.
- Secrets are always references (`env:NAME`), never values. A manifest with a secret value is refused.
- Ask for the fewest permissions. A risky permission (`egress:<host>`, `content.read`, `action.write:<id>`) needs a second
  administrator to approve on a shared install, so it costs you installs.
- Be kind. The [code of conduct](https://github.com/agentqila/agentqila/blob/main/CODE_OF_CONDUCT.md) applies
  to issues, pull requests and the registry.

See also [Build an extension](build-an-extension.md) and [Build a connector](build-a-connector.md) for the details of the
two code-free and code tiers, and [Contributing](../contributing.md) for changes to AgentQila itself.
