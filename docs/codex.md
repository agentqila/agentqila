# Monitor Codex with AgentQila

The shared proxy on port 8760 serves Claude Code and Codex through separate upstream rows. Configure rows in Connect → Clients & routing → Upstreams, or use CC_UPSTREAMS_FILE. A saved table applies at the next proxy restart. Without a table the legacy single CC_UPSTREAM behavior applies.

## ChatGPT sign-in

Add an openai_responses row named chatgpt with base https://chatgpt.com/backend-api/codex. Enable it explicitly; no account row is installed automatically. Leave its install key, named references and default families empty. Keep the Anthropic and OpenAI API rows and their defaults for other clients.

The built-in Codex profile uses an enabled account row when one exists. An explicit profile naming another upstream id takes precedence; use a separate API upstream id if API-key Codex must coexist. The first eligible account row in file order is selected. With no enabled account row, Codex uses its existing openai row.

```json
{"upstreams": [
  {"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]},
  {"id": "openai", "base": "https://api.openai.com", "family": "openai_responses", "default_for": ["openai_responses", "openai_chat"]},
  {"id": "chatgpt", "base": "https://chatgpt.com/backend-api/codex", "family": "openai_responses", "enabled": false}
]}
```

Change enabled to true when ready, then restart with the matching native core. Start a new Codex process with its existing ChatGPT sign-in:

```powershell
python scripts/codex_monitored.py
```

The launcher defaults to port 8760, supplies a Responses provider with requires_openai_auth=true, and disables request compression so the proxy receives inspectable JSON. It never reads or copies token files or changes saved Codex configuration. Existing conversations must be restarted to use the provider.

The account row forwards the client's bearer and ChatGPT-Account-ID unchanged. It holds no install credential; key references and key-injection auth modes are refused. Account credentials are refused on other providers; API-key credentials are refused on the account row. JWT claims classify routing hazards only: they do not authenticate a caller. OpenAI authenticates the forwarded token. Workspace-token mode is currently refused for account rows (auth_not_supported). Use local sign-in passthrough.

This integration carries /v1/responses and /v1/responses/compact over HTTP/SSE. Other account endpoints and WebSocket upgrades are refused. It does not implement the full modern gateway discovery or model-catalog protocol. Current OpenAI gateway guidance also describes /models; client versions requiring it need additional support. See [official gateway guidance](https://learn.chatgpt.com/docs/enterprise/connect-to-a-gateway). A fake-provider test does not establish account entitlement or a real inference turn.

## API-key mode

With the account row disabled or absent, keep an openai Responses row and run:

```powershell
python scripts/codex_monitored.py --api-key
```

Codex reads OPENAI_API_KEY; API credits are separate from ChatGPT plan usage. scripts/codex_proxy.py remains a deprecated compatibility launcher on its own port; it is not needed for the shared routing setup.

## Controls and dashboard

The Codex profile remains O0 (no compression). Request-time safety scanning stays on; content storage, debug logs and prompt scoring follow installation limits. Tool definitions and compaction history are scanned without compression, and opaque encrypted compaction content is preserved. The proxy does not control Codex's local command permissions.

Open Runs in the dashboard and filter by Codex. Provider usage is recorded by upstream id. ChatGPT-account usage is always flagged unpriced; it is not an API bill or proof of free usage. Unknown API models are also unpriced.

Embedded Python/Node clients continue to refuse compaction and direct account backends. This feature applies to routed HTTP proxy traffic.

## Compatibility check

`scripts/codex_compat_check.py` runs the installed Codex binary against a local proxy whose only upstream is a stub on
127.0.0.1 (dummy key, a throwaway `CODEX_HOME`; it never reads `~/.codex/auth.json` and sends nothing to the internet):
a single turn, a second turn in the same session (`codex exec resume`), a compaction replay of the item shapes from the
compaction reports, and one request carrying every item type found in the binary that the proxy does not know.

```
python scripts/codex_compat_check.py               # newest VS Code extension codex.exe
python scripts/codex_compat_check.py --codex PATH  # a specific binary
python scripts/codex_compat_check.py --no-codex    # only the replayed item shapes (no binary needed)
```

It prints scenario, proxy status and the item types the proxy refused, forwarded or withheld, and exits 0 only when
nothing was refused or withheld under the Codex profile. Run it before each deploy, and whenever
`/__cc_status.unknown_items` (or Connect > Clients & routing) reports a new Codex version.

## Workflow capture for Codex

Workflow capture records the agent definition of each proxied run (see [trust-boundaries.md](trust-boundaries.md), "Automatic workflow capture from the proxy"). It only sees requests that reach the proxy, so Codex must send its Responses traffic to it.

1. Turn capture on for the Codex client profile: Connect > Clients & routing, open the profile, Protection > Workflow capture = `metadata` (or `content`; content is refused under Sealed).
2. Point Codex at the proxy in `~/.codex/config.toml` with a provider entry that uses the Responses wire API. `aq init --proxy` and
   `aq adopt apply codex` write this for you (`model_provider = "agentqila"`, `base_url`, `wire_api = "responses"` and
   `http_headers = { "X-CC-Token" = "<proxy token>" }`, so no OpenAI key is needed). Do not use the top-level `openai_base_url`: with it
   Codex talks the Responses API over a WebSocket, which the proxy refuses. By hand, in API-key mode:

```toml
model_provider = "cc"

[model_providers.cc]
name = "AgentQila"
base_url = "http://127.0.0.1:8760/v1"
wire_api = "responses"
env_key = "OPENAI_API_KEY"   # API-key mode; for ChatGPT sign-in use requires_openai_auth = true instead
```

3. Keep request compression off (`codex --disable enable_request_compression`, as the launcher does) so the proxy receives readable JSON.
4. Restart Codex. A running session keeps the base URL it started with until it is restarted.

Things that bypass capture:

- A ChatGPT sign-in session with no `model_provider` override uses Codex's built-in provider, which goes straight to OpenAI and bypasses the proxy. Use `scripts/codex_monitored.py` (it supplies a provider with `requires_openai_auth = true`) or the entry above.
- A Responses turn chained with `previous_response_id` that leaves out `instructions` or `tools` is not captured (its definition is carried over by the server); the run is still recorded.

Check it worked: open Runs, filter by Codex, open a run and follow "Workflow version N"; the workflow history panel shows the version, its run count and the last run's counts.
