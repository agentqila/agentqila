# Troubleshooting

## Start with the doctor

```bash
agentqila doctor
```

It runs read-only health checks of the install and exits `0` (all pass), `1` (warnings) or `2` (failures). Useful
options:

```bash
agentqila doctor --json
agentqila doctor --network
agentqila doctor --mode shared
```

`--json` prints codes and names only, never values. `--network` also sends one HEAD request to the provider host. The
proxy's own `/__cc_status` answers on loopback only, so run the doctor on the proxy host. `aq doctor` checks a wired project; see the
[Quick start](getting-started/quick-start.md).

## Common problems

| Symptom | Likely cause and fix |
|---|---|
| `cc-dashboard` exits with code 2 and a list of problems | A non-loopback bind without `CC_ADMIN_PASSWORD`, `CC_SECRET_KEY` or `CC_DASHBOARD_ALLOWED_HOSTS`, or a default password. Set them, or bind loopback |
| "Host not allowed" in the browser | Add the name you use to `CC_DASHBOARD_ALLOWED_HOSTS` (loopback names are always accepted) |
| `aq up` says no Postgres is available | Install the embedded one (`pip install "agentqila[local]"`), start Docker, or pass `--dsn postgresql://USER:PASSWORD@HOST:PORT/postgres` |
| `aq up` says a port is in use | Another program holds 8741 or 8760 (often an older dashboard or proxy). Stop it, or pick `--dashboard-port` / `--proxy-port`; `aq init` and `aq status` follow what `aq up` recorded |
| `aq up` exits while starting | The last lines of `logs/dashboard.log` or `logs/proxy.log` in its state folder (`~/.context-compiler/up/`) say why; `aq status` shows what is up and `aq up` again starts what is missing |
| `import context_compiler.autowire` prints one warning and nothing is governed | It names the reason (not configured, dashboard unreachable, credential refused). `aq doctor` says what to fix; `CC_AUTOWIRE_STRICT=1` turns it into an exception |
| Calls go through ungoverned after the dashboard stopped | `CC_AUTOWIRE_ON_OUTAGE=allow` (the default for a loopback `CC_URL`): they are counted as degraded and governed again when it answers. Use `block` to refuse them instead |
| `aq init --undo` refuses | You changed a file since `aq init` wrote it. It names the files; review them, or `aq init --undo --force` restores the backups anyway |
| I lost the admin password | `cc-dashboard --reset-admin-password` on the same machine prints a new one |
| `ImportError` for `context_compiler._core` | The Rust extension is not built in this environment. Run the build again ([Quick start](getting-started/quick-start.md)) in the active virtual environment. A running process keeps the old module until restart |
| The proxy does not start in shared mode | Shared mode needs a database, a provider key, and a tool filter and budget book that can start. The proxy logs which one is missing |
| 401 `credential_required` | A shared proxy needs a workspace token (`ccwt_...`) in `x-api-key`, `Authorization: Bearer` or `X-CC-Token` |
| 503 on every request in shared mode | The proxy cannot check the token (database down, no usable cache). It forwards nothing rather than guess |
| 400 `budget_exhausted` | The workspace's blocking budget is spent. An admin can raise it; the client is told not to retry |
| 403 `tool_not_permitted` | The client forced a tool its workspace may not use |
| Embedded calls fail with `embedded_not_permitted` | The workspace placement is `proxy_only` (the default). An org admin must allow embedded use |
| `/api/runtime/*` answers `503 runtime_not_configured` | No usable signing key. Create one with `agentqila runtime-key init` and set `CC_RUNTIME_SIGNING_KEY` |
| `unsupported_client` from a framework helper | The framework object uses a model client the adapter does not govern. See [Agent frameworks](guides/frameworks.md) |
| Runs appear but show no text | Expected: stored text is off by default ([Privacy modes](concepts/privacy-modes.md)) |
| Codex usage shows as unpriced | ChatGPT-account usage is always flagged unpriced; it is not an API bill |
| Judge routes answer 404 | The judges feature is off, which is the default ([Judges and rules](guides/judges-and-rules.md)) |
| The proxy forgot its compression after a restart | Check the compile checkpoint with `agentqila checkpoint status` |

## Still stuck?

Open an issue with the output of `agentqila doctor --json` (it contains no secrets) and your operating system
and Python version.
