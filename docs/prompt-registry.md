# Prompt registry API

A prompt is a catalog asset of kind `prompt` in a namespace, with immutable, content-hashed versions and mutable
labels (`production`, `staging`, any `^[a-z][a-z0-9_-]{0,31}$`; `latest` is computed and never set). The rules, the
hashing, the next state and the audit event are Rust's (`cc-catalog` `prompts.rs`, catalog contract 8); the store
(`prompt_registry.py`) and routes (`prompt_api.py`) persist and expose them. Works in local and shared mode.

Guidance: register system prompts and domain/template prompts; never register user prompts (end-user text is data,
not configuration).

All routes need a dashboard session or token. The workspace is `X-CC-Workspace` (default `ws_default`). A prompt is
named by `name` plus `?namespace=<ns id>`. Reads need `read` on the prompt asset, writes need `manage` (org admins).
Someone who cannot even browse the prompt gets 404; someone who may browse but not act gets 403.

| Route | Purpose |
| --- | --- |
| `GET /api/prompts/schema` | Label rules, reserved labels, limits (`max_template_bytes`, `max_state_bytes`, `approx_max_versions_at_max_template`) |
| `GET /api/prompts?namespace=` | Prompts the caller may browse; versions and labels only for callers who may read |
| `POST /api/prompts` `{name, namespace_id}` | Register a prompt (manage on the namespace) |
| `GET /api/prompts/{name}?namespace=` | Version metadata (number, id, author, time, variables) and labels; never a body |
| `POST /api/prompts/{name}/versions` `{template, params?, base}` | Append a version |
| `PUT /api/prompts/{name}/labels/{label}` `{version, base}` | Point a label at a version |
| `POST /api/prompts/{name}/rollback?label=` `{to, base}` | Move a label to an earlier version |
| `POST /api/prompts/{name}/archive` `{upto, base}` | Move unlabelled versions `1..upto` to the append-only archive (manage); `{archived, upto}` |
| `GET /api/prompts/{name}/resolve?label=\|version=` | `{prompt_id, version, version_id, label, template, params}`; no selector = `latest` |

`base` is required on every write (compare-and-set): the latest version number for a new version, the version the label
points at now (0 if none) for a label or rollback. A stale `base` is 409 `stale_base` (with `latest`); two writers with
the same base never both succeed. The same content as an existing version is 200 `created: false` (idempotent).

Errors: 400 named core codes (`bad_placeholder`, `reserved_label`, ...), 401, 403, 404, 409, 413 (`request body too
large`, `body_too_large`, `prompt_state_too_large`), 415, 422 (`too_many_labels`), 429 (write cap, per process and per
principal, 120/minute), 503 (stale core without contract 8, or an engine failure).

Limits: body 64 KiB, request 256 KiB, 64 labels. The whole state is sent to the core on every write and resolve and the
core refuses a request over 4 MiB, so a write that would take the stored state over 3.5 MiB is refused with 413
`prompt_state_too_large` before anything is stored (about 56 versions at the largest body size; many more at typical
sizes). Existing versions stay readable. Archive old versions to free room: `POST .../archive {upto, base}` (`base` = the latest version number) moves the
unarchived versions `1..upto` to `cc_prompt_archive` (number, id, template, params, author, time) and leaves a hash-only
stub in the state (`archived: true`, number, id), so version ids stay recorded. Archiving removes the text from
serving: an archived version can no longer be resolved, rendered or labelled, and `cc_prompt_archive` is retention only
(there is no read route for it yet). Saving the same content as an archived version creates a fresh live version (the
same id, a new number); a live duplicate still dedupes. Refused: a labelled version in the range (409 `labelled_version`), the latest version (422
`cannot_archive_latest`), nothing left to archive (409 `nothing_to_archive`; a replay of an archive request that already ran gets this answer), an unknown `upto` (404). An archived
version cannot be labelled, rolled back to or resolved (409 `archived_version`). The op is audited (`prompt_archive`,
server clock). The archive is append-only like the events and is removed with the asset by `prompt_registry.erase`.

Storage: `cc_prompt_state` (the state exactly as the core returned it) and the append-only `cc_prompt_events` (no
UPDATE, DELETE or TRUNCATE). Removing an asset or namespace goes through `prompt_registry.erase`, the one audited
removal path (`prompt_events_erased`; the audit row's resource_id lists every erased id when they fit 255 characters,
else `first..last (+n)`, and its detail always lists every id). The erase function is SECURITY DEFINER with
`search_path = public, pg_temp`; the trigger honours its erase flag only for the function's owner. This guards against
accidents and ordinary roles (the tenant role has no DELETE, and a role granted DELETE by mistake cannot use the flag);
it does not bind the table owner, which can set the flag or drop the trigger. Events and audit rows never contain a prompt body.

## Through the gateway (X-AQ-Prompt)

The proxy puts a registry prompt into a request only when the request asks for it. It never rewrites messages on its
own. A request opts in with the header below, or an upstream route row opts every request routed to it in (next).

- `X-AQ-Prompt: <name>@<label>` (for example `greeter@production`, `greeter@latest`) or `<name>:v<N>` (`greeter:v3`).
  The header must be ASCII, at most 100 characters, and sent exactly once. Anything else (unicode, NUL, CR/LF, spaces,
  a second header) is 400 `prompt_header_invalid`.
- `X-AQ-Prompt-Vars: {"customer": "ACME"}` (optional) supplies the template variables as one JSON object of at most
  16 KiB, with no repeated key and only string, number or boolean values. The core substitutes them and never re-scans
  a value. A missing or unused variable is 400 `prompt_variables_invalid`.
- **Route opt-in.** An upstream row (Connect > Clients & routing, or the `CC_UPSTREAMS_FILE` table) may carry an optional
  `prompt` field with the same `name@label` / `name:vN` grammar. The Rust validator checks it (a bad value refuses the
  table with the content-free code `bad_prompt` and the row index; the value is never echoed). Every request routed to
  that row is treated exactly as if the client had sent that `X-AQ-Prompt`: same resolver, same permission decision,
  same refusals and trace stamp. A request that also sends `X-AQ-Prompt` with a different value is 400 `prompt_conflict`;
  an equal value is fine; `X-AQ-Prompt-Vars` still supplies the variables; `X-AQ-Prompt-Used` on such a request is
  400 `prompt_header_conflict`. The row applies to every POST it serves, so a row with a `prompt` refuses a call
  that cannot carry a system prefix (for example embeddings) with 400 `prompt_unsupported_route`: give the prompt to a
  row that serves only Messages, Chat Completions or Responses traffic. Like the rest of the table it is read at
  proxy start.
- Both headers are read by the proxy and never forwarded (every `X-AQ-*` header is stripped, as `X-CC-*` is).

The prompt is looked up by name in the caller's authenticated workspace (the credential's workspace, never a header).
The core then decides `read` on the prompt asset for the authenticated principal chain and renders the version in one
call (`prompt_render`, contract 8). A prompt that does not exist and one the caller may not read both get the same
404 `prompt_not_found`, so a refusal never confirms that a prompt exists.

Placement: the text goes first in the request's own system text, which is kept after it.
- Anthropic Messages: `system` (a string becomes `<prompt>\n\n<system>`; a block list gets a text block first).
- OpenAI Chat Completions: one `{"role": "system"}` message first.
- OpenAI Responses (`POST /v1/responses`): `instructions`.

Any other route is 400 `prompt_unsupported_route`. The text goes in before the tool filter, budget, compression and
guards run, so it is ordinary system text: it counts toward size, budget and limits, it is compressed like any system
text, and it is never treated as tool output.

Refusals (in the client's error shape, `error.code`): 400 `prompt_header_invalid`, `prompt_variables_invalid`,
`prompt_label_unknown` (names the label), `prompt_version_unknown`, `prompt_ambiguous` (two prompts of that name in the
workspace that the caller may read), `prompt_unsupported_route`, `prompt_body_invalid`; 401
`prompt_identity_required` (no AgentQila credential bound to a workspace); 404 `prompt_not_found`; 413
`prompt_too_large`; 503 `prompt_registry_unavailable`. A request that opts in is never sent on without its prompt. The
503 covers a core without contract 8, an unreachable database, a missing snapshot or missing principal facts, and a
proxy started without a database. A request without the header is never touched.

Caching: the prompt rows of a name are kept for each (workspace, name) for at most 5 s, and dropped on every `cc_auth`
notification. While that holds, a request reads no row. The policy decision is made on every request, using the tool
gate's policy snapshot and principal facts, which `cc_auth` keeps fresh. A revoked reader is refused at the next request
after the notification (or within the facts TTL when the listener is unhealthy). A moved label is seen within 5 s.

Recording: the trace gets a `prompt` step with detail `prompt_id`, `prompt_version`, `prompt_label` and `prompt_hash`
(the version's content hash). The prompt text is never logged, traced or returned in an error. An eval run records
the same fields in `target_config.prompt` (`EvalConfig.prompt`). The eval gate shows them as `prompt_version`
(`<prompt_id> v<N> (<label>)`) for the baseline and the candidate, and the trace view shows them on a request span.

Things to know:
- **Anthropic prompt cache.** The prompt's text block comes before the client's own `system` blocks and their
  `cache_control` breakpoints, so the cached prefix includes it. That prefix stays stable while the version is
  unchanged. Moving the label to another version changes the prefix and invalidates the client's prompt cache once.
- **OpenAI reasoning models.** Chat Completions gets a `system` message. Some o-series models reject `system` or expect
  the `developer` role, and the gateway does not translate it. Use Responses (`instructions`) for those models.
- **Duplicate text.** A client that already sends the prompt's text in its own system text gets it twice: the
  gateway does not de-duplicate. Send either the header or the text, not both. A retried request is built from the
  client's original body, so a retry never stacks the prompt.
- **Candidates.** Shared mode looks only at namespaces of catalogs bound to the caller's workspace (at most 16 prompts
  of the name). A prompt the policy snapshot does not know yet (just created) is skipped until the snapshot catches up,
  and does not fail the request. Under an outage a missing name and an existing one both answer 503.
- **Variables.** `NaN`, `Infinity` and numbers that overflow (`1e400`) are refused with 400 `prompt_variables_invalid`.
- **Local mode.** An identity without a role is resolved as the local admin (single-user loopback install).

## Reference mode and the secret scan (Task 8b)

**What to register.** System prompts and domain/template prompts. Never user prompts (per-request end-user text): they
are data, not configuration, and would put personal data in a long-lived, widely readable registry. Nothing technical
stops it; it is a rule.

**Modes.** `POST /api/prompts {"name", "namespace_id", "mode"}` with `mode` `inline` (default: the registry keeps the
text) or `reference` (the text stays in your own git or secrets store). The mode is fixed for the prompt's life: no
route takes it afterwards, and the core treats a stored state whose versions do not match its mode as `corrupt_state`.
To move a prompt between modes, register a new prompt; the content hashes agree, so history can be compared.

**Reporting a reference version.** Your CI computes the hash and variables from the text, locally:

```python
from context_compiler import prompt_registry
prompt_registry.content_hash(open("prompts/billing.txt").read())  # {"content_hash": "<64 hex>", "variables": [...]}
```

(the same SHA-256 an inline version of that text gets, domain tag `aq-prompt-v1`), then
`POST /api/prompts/{name}/versions?namespace= {"content_hash", "variables", "ref_label"?, "base"}`. `ref_label` is an
optional source reference (a git tag or commit, `[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,127}`). Errors: `invalid_hash`
(not 64 lower-case hex), `hash_conflict` (the hash exists with other variables), `duplicate_version` (answered 200
`created: false`), `text_in_reference_mode` (a template sent to a reference prompt), `not_reference_mode` (a hash
sent to an inline prompt), the usual variable-grammar codes and `stale_base` (409).

**Resolve** of a reference prompt answers `{"prompt_id", "version", "version_id", "label", "mode": "reference",
"content_hash", "variables", "ref_label"}` and never text. Labels and rollback work as for inline prompts.

**Gateway.** `X-AQ-Prompt` naming a reference prompt is 409 `prompt_reference_mode` (nothing is sent). To record the
version your app used, send `X-AQ-Prompt-Used: <name>:v<N>` (an exact version; a label could move between your fetch
and the request). It is decided like a read, never changes the request, is never forwarded upstream, and the trace
step `prompt` (`passed`) gets `prompt_id`, `prompt_version`, `prompt_hash`, `prompt_mode`, `prompt_recorded: true`.
It cannot be combined with `X-AQ-Prompt` or `X-AQ-Prompt-Vars` (400 `prompt_header_conflict`). Naming a prompt the
caller may not read is 404 `prompt_not_found` (nothing is recorded, the request is not sent). The header is the app's
claim: a caller can record a readable version it did not actually use. It is a separate header
so that one header never means both "inject" and "do not inject". It also works for inline prompts.

**Secret scan.** Every save is scanned before anything is stored: an inline template, its params (for example a
`metadata_schema` default), a label name (label and rollback routes) and a `ref_label`, in every install mode (see the
Ruling in the spec and `docs/decisions.md`). The detector is the guard's secret patterns (Rust,
`cc_safety::secret_findings`; the same list the guard and storage protection use), per line, with zero-width
characters removed and fullwidth letters folded, keys split across two lines and base64-wrapped keys found.

Detected kinds: `aws_key`, `github_token`, `anthropic_key`, `openai_key`, `xai_key`, `groq_key`, `perplexity_key`,
`fireworks_key`, `generic_secret` (`password = "..."` style), `url_credentials`, `bearer_token`, `pem_private_key`
(the `-----BEGIN ... PRIVATE KEY-----` header), `stripe_key` (`sk_live_`, `rk_live_`, `pk_live_`, `sk_test_`,
`rk_test_`), `slack_token` (`xox[abprs]-`), `google_api_key` (`AIza` + 35), `jwt` (`eyJ...` header and payload).
Placeholders such as `sk-your-key-here`, `sk_test_xxxx...` and `xoxb-your-token-here` are not flagged; nor are UUIDs,
SHA-1/SHA-256 hex, public keys or certificates.

Known gaps (not detected): passphrases with spaces (`generic_secret` skips a quoted value with whitespace, so prose is
not flagged); a key split across three or more lines or interleaved with other text; base64 nested more than one level;
confusable letters other than fullwidth (for example Cyrillic `А` for `A`); generic high-entropy strings (no entropy
rule: precision first, a UUID or hash must never block a save); vendor formats not in the list above. The scan is a
guard rail, not a guarantee: keep keys in a secrets store.

A finding is 422:

```json
{"error": "secret_in_prompt", "count": 1, "findings": [{"kind": "aws_key", "line": 2, "via": "plain", "where": "template"}], "hint": "..."}
```

kinds and line numbers only, never the value (not in the answer, a log, an event or the audit row). For `where:
"params"` each key and string value is scanned on its own: `field` is its dotted path in your params (for example
`metadata_schema.region.default`; a key that is itself secret-shaped is shown as `[secret]`) and `line` is the line
within that value. A save is refused 503 `secret scan unavailable` when the core lacks the detector (fail closed). A caller who may
not change the prompt gets 403/404 first, never a scan answer. False positives: prose such as "our password policy"
matches nothing; `password: "..."` style assignments are ignored when the quoted value has a space or a `{{`
placeholder. Everything else is the guard's behaviour.

**Override.** Instance setting `CC_PROMPT_SECRET_SCAN_OVERRIDE` (Settings > Extras, off by default, admin-only;
environment variable locks it). When on, a save with findings goes through, and **the key is stored**: it is kept in
the prompt state (`cc_prompt_state`), returned by `/resolve` to every reader of the prompt, and sent upstream in every
request that uses the prompt through `X-AQ-Prompt`. What never holds it: the audit row
`prompt_secret_scan_overridden` (who, when, which prompt, kinds, lines, where), the prompt events and the server logs.
The 200 answer carries `"secret_scan": "overridden"` and the findings (kinds and lines) so the author knows. The
setting's own changes are audited as every instance setting is. The Prompts page shows this warning in the editor
while the override is on.

**Mode on the wire.** A missing `mode` means inline. A stored reference state with versions whose `mode` was removed
is `corrupt_state` (its versions have no text); an empty one becomes inline. Only a direct database edit can do that.

## The Prompts page (dashboard)

Context catalog › Browse › **Prompts** (`/prompts`, or `/w/<workspace>/prompts` in a workspace; the Prompts link under the Browse tree
opens it too). It works in a local and a shared install.

- **Pick a namespace** (a dropdown of `catalog › namespace`), then a prompt. Everyone who may read the prompt sees its labels, its
  versions (number, author, time, variables) and can open a version's text in the viewer or compare it with the version before (a
  line diff). The text appears only in the viewer and the diff, never in a list, a toast or an error message.
- **Versions are immutable.** A new version never changes an old one; saving text that equals an existing version returns that version.
- **Labels are movable pointers** (`production`, `staging`, any label of the server's rules; `latest` is computed and cannot be set). The
  label choices come from `GET /api/prompts/schema` plus the labels already in use, with "Another label…" for a new, checked name.
- **Rollback** is a confirm dialog: it moves a label back to an earlier version (a dropdown of earlier versions only). It deletes
  nothing: every version stays and the label can move forward again.
- **Roles.** Write controls (New prompt, New version, Move, Set label, Roll back) show only for an org admin whom the server also reports
  as `can_manage` (the same `manage` decision a write makes; the list and detail answers carry it). Read-only users see none. The server
  decides every write: a refusal says "You don't have permission to change prompts in this namespace." (403).
- **Writes use `base`.** The page sends the version count (new version) or the version the label points at now (label, rollback). If
  someone else changed the prompt first the page closes the dialog, says "Someone else changed this — reload." and reloads; it never resends
  the write with the refreshed base (a new-version draft is kept). A text over the limit shows
  the real limit (`max_template_bytes`); a prompt at its stored-state limit shows `max_state_bytes` and the approximate version count.
- **Editor.** The new-version editor shows `{{name}}` variables as you type with the same closed grammar as the core (read-only: it
  highlights and lists, never edits), the size against the limit, and why a text cannot be saved.
- **Header example.** The page builds the `X-AQ-Prompt: <name>@<label>` line (and `X-AQ-Prompt-Vars` when the version has variables) with
  a copy button; see "Through the gateway" above.
