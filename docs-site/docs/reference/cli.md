# Command line

The package installs three commands.

| Command | What it is |
|---|---|
| `cc-dashboard` | Starts the dashboard (port 8741) |
| `context-compiler` | Administration: sign-in, health checks, keys, database tasks, evaluations |
| `cc-workbench` | The workbench tool |

The proxy is not a console script. It is started with `python proxy/cc_proxy.py` from the repository root.

## cc-dashboard

```bash
cc-dashboard --port 8741
```

| Option | Meaning |
|---|---|
| `--port`, `--host` | Where to listen. Defaults `8741` and `127.0.0.1`. A non-loopback host needs `CC_ADMIN_PASSWORD`, `CC_SECRET_KEY` and `CC_DASHBOARD_ALLOWED_HOSTS` |
| `--dsn` | PostgreSQL DSN |
| `--ssl-cert`, `--ssl-key` | Serve HTTPS |
| `--reset-admin-password` | Set a new random password for `admin`, print it once, then exit |
| `--reset-mfa USER` | Remove multi-factor authentication from a local account, then exit |
| `--purge DAYS` | Delete data older than DAYS days, then exit |
| `--redact-legacy-content` | Redact, in place, stored content written before content protection, then exit |
| `--version` | Print the version |

A start the dashboard refuses (a non-loopback bind without secrets, a default password) exits with code 2 and lists every
problem.

## context-compiler

| Subcommand | What it does |
|---|---|
| `doctor` | Read-only health checks of this install. Exit 0 ok, 1 warnings, 2 failures. Options: `--json`, `--only`, `--mode local\|shared`, `--proxy-url`, `--dashboard-url`, `--dsn`, `--network` (one HEAD to the provider), `--backup-dir` |
| `login --dashboard URL` | Sign in to a dashboard and point Claude Code at the proxy. `--no-write` skips the settings file |
| `capabilities list` and `capabilities explain ID` | What is switched on or off (providers, frameworks, gateways, passes, pages) and which rule decided it. These are the **feature switches** (the dashboard's Features page); the CLI keeps the name `capabilities`, which is not the CapMesh registry's capabilities |
| `models list`, `models explain ROLE` and `models test TARGET` | The model behind each role (judge, classifier, compressor, upstream, router, embedder), why, what it may be sent, and a content-free connectivity test. See [Model connections](../concepts/model-connections.md) |
| `ext init`, `ext validate`, `ext test`, `ext pack`, `ext keygen`, `ext install`, `ext list`, `ext review`, `ext enable`, `ext disable`, `ext remove`, `ext kill`, `ext unkill` | Build, check, test, sign and manage extensions (declarative packs and out-of-process connectors). See [Build an extension](../guides/build-an-extension.md) and [Extensions and safety](../concepts/extensions-and-safety.md). |
| `compliance list`, `compliance scan <framework>`, `compliance report <framework>` | List the compliance frameworks, scan this install against one, print a readiness report (text, JSON or CSV). Readiness against the controls we can check; not a certification |
| `features plan ID[:off]`, `features enable ID`, `features disable ID` | Preview an admin switch (what else turns on or stops); `enable` and `disable` apply it only with `--yes`, audit first. See [Turning features on and off](../guides/turning-features-on-and-off.md) |
| `config check FILE` and `config show --client ID` | Validate a client profile file; print a client's effective profile |
| `checkpoint status` and `checkpoint clear` | Inspect or delete the proxy's compile checkpoint |
| `runtime-key init` | Write a new signing key file for the embedded runtime. It never prints the key |
| `db setup-roles` | Create the tenant database role and policies (once, as a privileged user) |
| `db erase-workspace --workspace ID` | Delete one workspace's recorded activity. A dry run unless `--yes` |
| `db rollup-backfill` | Build the hourly trace rollup from raw steps (safe to re-run) |
| `telemetry datasheet` | Print the data sheet of what may leave this machine |
| `eval ...` | Evaluation commands. Run `agentqila eval --help` |
| `--version` | Print the version |

Every subcommand supports `--help`.

## Not yet available

The shorter `cc` command (`aq init`, `aq doctor`, `aq demo`) is described on the
[Quick start](../getting-started/quick-start.md).
