# vscode adopter fixture (status: preview)

Recorded by hand from the vendor documentation, not from a real install (owner action: verify on a real VS Code with
Copilot BYO-key before `ga`).

Documentation this rests on (read 2026-12-17):
- https://code.visualstudio.com/docs/agent-customization/model-providers : "Chat: Manage Language Models" > Custom
  Endpoint opens `chatLanguageModels.json`; a group is `{name, vendor: "customendpoint", apiKey, models: [{id, name,
  url, toolCalling, requestHeaders, ...}]}`; `requestHeaders` supports `${apiKey}` substitution. The legacy
  `github.copilot.chat.customOAIModels` settings.json key is mentioned only as migrating to this file.
- https://code.visualstudio.com/docs/copilot/customization/language-models : model management; no base-URL settings key.

Finding: VS Code documents NO settings.json key for a base URL. The documented file-based BYO endpoint is
`chatLanguageModels.json` in the user settings directory (the page does not state its path or whether it allows
comments). The adopter therefore edits that file, in the same per-OS user directory the Rust detection table names
(Linux ~/.config/Code/User; macOS ~/Library/Application Support/Code/User; Windows %APPDATA%\Code\User), and treats a
file with comments (JSONC), read-only, or not a list as "skip with a reason" rather than rewriting it.

before/ = a user who already has a gateway group (kept untouched). after/ = the AgentQila proxy group added. The model
`id` is a placeholder; the user changes it to a model their provider serves.
