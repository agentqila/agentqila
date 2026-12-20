# Quick start

This is the one page that holds the setup commands. Every other page links here instead of repeating them.

You need Python 3.9 or newer. You do not need Rust, Docker, Node or a clone of the repository: the wheel carries the
compiled core, the dashboard, the proxy and an embedded Postgres.

## The one-command path

After installing (step 1), one command does steps 3 to 5:

```bash
aq quickstart
```

It starts the stack, shows one diff of every file it will touch, asks once (`--yes` skips only the question,
`--dry-run` stops after the diff), sends one request through the proxy and prints
`governed: yes  mode: observe  run: <url>`, then a one-time sign-in link (valid 5 minutes, this machine only). The default is
observe only: nothing is blocked. `aq quickstart --undo` restores your files byte for byte and stops the stack. If the proof
fails it prints `governed: no`, the `aq doctor` check that covers it and the fix, and exits 1. The steps below are the same
thing done by hand.

## 1. Install

`pip install agentqila` is **not published yet**. Until it is, build the wheel once from a checkout (needs the
[install prerequisites](install.md)) and install that:

```bash
python python/build_wheel.py
pip install "dist/<the wheel it printed>[local]"
```

Once published, this is the whole step:

```bash
pip install "agentqila[local]"
```

The `local` extra is what `aq up` needs on a bare machine: the dashboard's web stack, an embedded Postgres (`pgserver`)
and the Anthropic SDK that `aq demo` drives. It gives you the commands `cc`, `context-compiler`, `cc-dashboard`.

## 2. See it work (no key, no spend)

```bash
aq demo
```

This starts a throwaway stack (a real dashboard, a real proxy, a scratch database), sends a few requests through the
real pipeline to a clearly labelled **scripted provider**, prints what was measured (tokens before and after, the secret
guard acting, the agents it found) and opens the dashboard showing that data. Press Enter to remove everything. From
`pip install` to data on screen takes a few minutes, most of it the first start of the embedded database.

## 3. Run your own stack

```bash
aq up
```

`aq up` starts the database, the dashboard and the proxy in that order, waits for each, and prints the dashboard URL
(<http://127.0.0.1:8741>) and where the one-time admin password is stored (an owner-only file; it is never printed to a
log). Run it again at any time: it only starts what is not running. `aq status` shows what is up and `aq down` stops it.

**Before `aq up`, export the provider key the proxy should use** (`export ANTHROPIC_API_KEY=...`, and `OPENAI_API_KEY` for OpenAI
clients). The proxy takes it from the shell that runs `aq up`; without one, a client that sends only its proxy token gets
`503 provider_key_missing`. `aq up` and `aq doctor` warn when no key is visible. (The embedded path keeps your application's own key and needs
none here.)

The first start sets up the embedded database and can take a few minutes (on a slow disk or with antivirus scanning, more: up to
15 minutes are allowed, `CC_PG_INITDB_TIMEOUT=<seconds>` changes that; an interrupted first start is cleaned up and `aq up` is safe to repeat).
`aq up` also turns embedded mode on for the Default workspace (runtime signing key and placement "proxy or embedded"), so you do not
need an admin to do it. Those manual steps are only for a shared or Docker install (see [Choose a mode](modes.md)).

Prefer one command? `aq quickstart` runs `aq up`, the key check and `aq init` (it asks before writing anything) and tells you what to
look at in the dashboard.

Database: an embedded Postgres by default (nothing to install), or Docker when `pgserver` is not installed and Docker is
running, or a Postgres you run (`aq up --dsn postgresql://USER:PASSWORD@HOST:PORT/postgres`). If none is available, `aq up`
says so and lists the three ways out.

## 4. Wire your app and your tools

```bash
aq init
aq doctor
```

`aq init` finds the stack `aq up` started, detects Claude Code, Codex and the SDKs in your project, shows the exact diff of
every file it would change (secrets masked), asks, backs the files up, and then mints the credentials. It edits only
`.env`, `~/.claude/settings.json` and `~/.codex/config.toml`. `aq init --undo` restores them (and refuses files you have
edited since). `aq doctor` checks every link of the wiring and says what to fix; it exits `0`, `1` or `2`.

Then, for a Python app, the whole integration is one line:

```python
import context_compiler.autowire
```

Every OpenAI, Anthropic, Cohere, google-genai and Bedrock client created from then on is governed, including clients your
application created *before* that line. If the stack is not reachable at start-up, it warns once and your app runs unchanged.
Claude Code and Codex are pointed at the proxy by `aq init`; restart them after it.

Open the dashboard and sign in as `admin`: the requests you just made are under **Runs**.

## Without `aq up`

The pieces are separate commands when you want them separate (for example a dashboard on a server):

```bash
cc-dashboard
aq proxy
```

`cc-dashboard` needs a Postgres (`--dsn` or `CC_METRICS_DSN`); `aq proxy` is the proxy in this terminal (settings are `CC_PROXY_*`
environment variables). From a source checkout, `python proxy/cc_proxy.py` is the same proxy.

Check that an install is healthy at any time:

```bash
agentqila doctor
```

It is read-only and exits `0` (all good), `1` (warnings) or `2` (failures). See [Troubleshooting](../troubleshooting.md).

## More

See [Autowire](../../../docs/autowire.md) for the full guide (modes, what happens when the dashboard goes away, streaming,
async, worker processes).
