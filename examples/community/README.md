# Community examples

One small, working manifest per kind of thing you can publish to the Community catalog. Each one passes
`agentqila ext validate`, and a test keeps it that way.

| Folder | Catalog kind | What it shows |
|---|---|---|
| `widget/` | Widget | a declarative widget pack: two widgets drawn from a schema, no code |
| `connector-preset/` | Connector preset | a preset for a built-in connector, secrets as `env:` references |
| `extension/` | Extension | an out-of-process connector: your own HTTP server receives signed events |

Try one:

```
agentqila ext validate examples/community/widget
agentqila ext pack examples/community/widget
```

To start your own, scaffold instead of copying: `agentqila ext new widget my-widget --id acme.my-widget`
(kinds: `widget`, `connector-preset`, `pack`, `extension`). The guide "Build on AgentQila" in the documentation
covers testing, signing and listing it.
