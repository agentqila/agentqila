# cursor adopter (status: queued, no fixture on purpose)

No `scenario.json` here: a fixture records what an adopter writes, and the cursor adopter writes nothing yet.

Why it stays queued: Cursor's custom OpenAI base URL ("Override OpenAI Base URL", Settings > Models > API Keys) is a
field in its settings UI. Neither the vendor pages we could reach nor third-party guides describe a `settings.json` key
for it; Cursor keeps such UI state in its own application database, which an adopter must not edit blind. VS Code
settings.json keys (the Cursor `User/settings.json` is VS Code-style) carry no base-URL key for Cursor's own models.

Evidence (read 2026-12-17):
- https://cursor.com/docs and https://docs.cursor.com/settings/api-keys : both redirect to the docs index; the
  official "API keys" page could not be fetched through the tool here (the cursor.com/docs/settings/api-keys URL
  redirected to an unrelated host, which was not followed). So the official wording is NOT confirmed first-hand.
- Third-party guides (UI field only, e.g. https://dev.to/amankumar_apiclaw/how-to-use-claude-in-cursor-and-cline-with-a-custom-openai-base-url-2026-setup-guide-5g0g)
  describe it as a Settings > Models field that applies to OpenAI-family models only, Tab/Composer excluded.

Detection already works (Rust table: Windows %APPDATA%/Cursor/User, macOS ~/Library/Application Support/Cursor/User,
Linux ~/.config/Cursor/User); `aq adopt plan cursor` refuses with `queued` and this reason. Owner action: when Cursor
documents a file-based setting (or a CLI/MCP-free way to set the override), record a fixture and flip the status.
Workaround today: set the base URL in Cursor's UI to `<proxy>/v1` and the key to the one-app proxy token.
