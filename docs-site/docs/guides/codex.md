# Codex

The same proxy on port 8760 serves Codex and Claude Code through separate upstream rows.

!!! note
    Codex runs at level O0 (no compression). Request-time safety scanning stays on. Compaction history and tool
    definitions are scanned but not compressed.

## ChatGPT sign-in

1. In the dashboard open **Connect > Clients & routing > Upstreams**, or supply a file named by `CC_UPSTREAMS_FILE`.
   Add an `openai_responses` row named `chatgpt` with base `https://chatgpt.com/backend-api/codex` and enable it
   explicitly. Nothing is added automatically.
2. Restart the proxy; a saved table applies at the next restart.
3. Start a new Codex process through the launcher:

    ```bash
    python scripts/codex_monitored.py
    ```

The launcher defaults to port 8760, never reads or copies token files and does not change your saved Codex
configuration. Existing Codex conversations must be restarted to use it.

ChatGPT-account usage is always flagged **unpriced** in the dashboard: it is not an API bill and not proof of free usage.

## API-key mode

With the account row disabled or absent, keep an `openai` Responses row and run:

```bash
python scripts/codex_monitored.py --api-key
```

Codex reads `OPENAI_API_KEY`.

## What is supported

The integration carries `/v1/responses` and `/v1/responses/compact` over HTTP and server-sent events. Other account
endpoints and WebSocket upgrades are refused. The proxy does not control Codex's local command permissions.

Open **Runs** and filter by Codex to see its activity.
