# Claude Code

Claude Code goes through the proxy. Start the dashboard and proxy first ([Quick start](../getting-started/quick-start.md)).

## Local mode (one machine)

Point Claude Code at the proxy with one environment variable and start it:

```bash
export ANTHROPIC_BASE_URL=http://localhost:8760
claude
```

On PowerShell: `$env:ANTHROPIC_BASE_URL = "http://localhost:8760"`. Claude Code keeps using its own credentials; the
proxy forwards them unchanged. Your runs appear under **Runs**, filterable by client `claude_code`.

The proxy applies the guard's built-in rules (spend, turns, loops) to Claude Code traffic. Stored text stays off by
default. Per-client settings are described in `docs/client-profiles.md` in the repository.

## Shared mode (a team)

A shared proxy needs a workspace token and holds the provider key itself, so developers never have one.

1. In the dashboard open your workspace, then **Workspace settings > Tokens > Create token**. The token (`ccwt_...`) is shown
   once and always expires.
2. Either sign in from a terminal, which writes the Claude Code settings for you:

    ```bash
    agentqila login --dashboard https://cc.example.com
    ```

    (`--no-write` signs in without touching your settings file.)

3. Or paste the snippet the dashboard shows next to the token into Claude Code's `settings.json`:

    ```json
    {"env": {"ANTHROPIC_BASE_URL": "<proxy_url>", "ANTHROPIC_API_KEY": "<token>"}}
    ```

    With a subscription login, send the token as a header instead:

    ```json
    {"env": {"ANTHROPIC_BASE_URL": "<proxy_url>", "ANTHROPIC_CUSTOM_HEADERS": "X-CC-Token: <token>"}}
    ```

Optional headers go in `ANTHROPIC_CUSTOM_HEADERS` too: `X-CC-Project: prj_...` to work in a team project and
`X-CC-Conversation: <id>` to group requests.

## MCP servers

Tools from MCP servers appear as `mcp__<server>__<tool>`. In shared mode an admin can register a server and the proxy
then lists only the tools the person is allowed to use. See the dashboard's **Tools** page for the exact
`claude mcp add` command.

## Checking it works

```bash
agentqila doctor
```
