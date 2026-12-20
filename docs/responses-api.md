# The OpenAI Responses API (C3 R4)

The Responses API (`POST /v1/responses`) now gets the same controls as OpenAI chat completions and Anthropic
Messages: secret and PII scan, PII vault, content moderation, runaway guard, run attribution, compression and cost.
Before this release the proxy forwarded `/v1/responses` with none of them, and the embedded SDK refused it.

This page is for a developer who calls the API through AgentQila and an operator who reads the dashboard. The
rules behind it are RA1 to RA40 in `docs/superpowers/specs/2026-10-25-c3-r4-responses-api-design.md`.

## What a call gets, by placement

"Proxy" is the HTTP proxy. "Embedded Python" and "embedded Node" are the SDK runtimes
([embedded-sdk.md](embedded-sdk.md)); they run the same Rust code.

| Control | Proxy | Embedded Python | Embedded Node |
|---|---|---|---|
| Secret scan of the request (every text the API carries, tool inputs and tool outputs included) | yes | yes | yes |
| PII vault (tokens out, real values restored in the reply) | yes | yes | yes |
| Content moderation (request and reply) | yes | yes | yes |
| Compression of `POST /v1/responses` (same compressor as chat) | yes | yes | yes |
| Whole-reply scan, moderation and restore | yes | yes | yes |
| Streams held back and rebuilt | yes | yes | yes |
| Stored responses: retrieve, input items, cancel (scanned); delete (forwarded) | yes | yes | yes |
| Conversations API items | yes | yes | yes |
| Runs, turns, runaway guard | yes | yes | yes |
| Cost rows (cached tokens, streamed charging) | yes | yes | yes |
| Workspace `responses` policy | yes | yes | yes |

The three placements give the same refusals, the same `decision_summary` and, with compression off, the same forwarded
bytes. Node and Python embedded forward the same bytes with compression on. The embedded SDK reaches Responses calls
behind any base-URL prefix (`client.responses.create`, `.stream`, `.retrieve` and the rest).

### The request

Every row of the slot table is either compressed, scanned only, or on the published never-text list
(`cc_shape::responses::NEVER_TEXT`). The table is in spec section 3.1. In user terms:

| What you send | What happens |
|---|---|
| `instructions`, `system` and `developer` messages | Scanned. Compressed with lossless passes only. Not moderated. |
| `input` as a string, user message text | Scanned, moderated, compressed. |
| Earlier assistant messages you resend (stateless mode) | Scanned, compressed. |
| `function_call_output`, `custom_tool_call_output`, shell and patch outputs | Scanned, compressed, checked for indirect injection. Counted as tool output. |
| Tool inputs: `function_call.arguments`, `custom_tool_call.input`, shell commands, `apply_patch` diffs, `mcp_call.arguments` | Scanned only. Never rewritten except for a secret marker, PII mask or vault token. |
| Reasoning summaries, built-in call records (`web_search_call`, `file_search_call`, `code_interpreter_call`, `mcp_list_tools`) | Scanned only. |
| `prompt.variables` | Scanned, moderated. |
| Images, audio, file data, `encrypted_content`, screenshots | Not read. Files are counted, never extracted. |
| `tools[].description` | Not scanned (same as chat). |
| `mcp` tool `headers` and `authorization` | Never read, logged or scanned. Only the fact that they are present is kept. |
| Any other field (ids, `model`, `store`, `tools`, `include` ...) | Configuration. Not text. Unknown top-level fields are forwarded unchanged. |

An input item or content part of a type the walker does not know is **refused**, not forwarded: it may carry text the
guard never sees (400 `responses_item_unsupported`; the trace names the type, cut to `[a-z0-9_.]{1,64}`).

`POST /v1/responses/input_tokens` is scanned as the request it counts. It is not compressed and never charged.

### The reply

Whole replies are scanned over every output item (text, refusal, reasoning, tool inputs, built-in call records). A
blocked text is replaced by the guard's marker. A blocked tool input becomes a well-formed "withheld input" object.
Vault tokens are restored in output text, refusals, tool inputs, reasoning text and the echoed `instructions`.
`output_text.annotations` (citations) are re-based when restoring changes a length, and dropped when they overlap
withheld text. An output item of a type AgentQila does not know is replaced by a message item that says it was
withheld because it is not governed.

### Streams (RA22 to RA27)

A stream is held back, scanned, then released. The same rule applies in all three placements.

- Text deltas (output text, refusal, reasoning summary and text, audio transcript) are held per output index and
  content index, scanned, and released up to the safe release point.
- Tool inputs (function, custom tool, MCP, code interpreter) are held whole until their `.done`, then emitted as one
  delta followed by the `.done`.
- Every event that repeats text (`*.done`, `output_item.done`, `response.completed`, `.incomplete`, `.failed`) is rebuilt
  from what was released. The provider's copy is never forwarded.
- `sequence_number` is renumbered 0, 1, 2 ... in emission order. This is why a streamed retrieve with `starting_after`
  is refused.
- A block emits one marker for that part, drops its later deltas, and the stream ends normally.
- An observer error cancels the upstream read, emits the marker for every open part, then a `response.incomplete` with
  `incomplete_details.reason: "content_filter"`.
- An event of an unknown type is dropped and counted.
- A core build without the Responses observer refuses a streaming create in block mode with 503
  `stream_guard_unavailable` before anything is forwarded.

Held-back text means the first visible token arrives a little later than the provider sent it. How much is measured in
the Task 14 report.

### Stored responses and the Conversations API

| Call | What AgentQila does |
|---|---|
| `GET /v1/responses/{id}` | Forwarded, reply scanned, moderated and restored. Never charged. |
| `GET /v1/responses/{id}/input_items` | Same, over the request rows in scan-only mode. Never charged. |
| `POST /v1/responses/{id}/cancel` | Same. Never charged. |
| `DELETE /v1/responses/{id}` | Forwarded. Attribution only. |
| `?stream=true` on a retrieve | Held and scanned like a create stream. |
| `?starting_after=` on a retrieve | Refused 400 `responses_resume_unsupported`. |
| `POST /v1/conversations` with `items`, `POST /v1/conversations/{id}/items` | Items go through the request guard, vault and moderation (scan-only). |
| `GET` conversation items, retrieve one item | Reply scanned and restored. |
| Other conversation paths (retrieve, update, delete a conversation) | Forwarded with attribution only. |
| `POST /v1/responses/compact` (HTTP proxy) | History scanned without local compression; visible reply text scanned, encrypted compaction state preserved; usage recorded. Embedded runtimes still refuse this endpoint. |
| Anything else under `/v1/responses/*` or `/v1/conversations*` | Refused 400 `responses_path_unsupported`. |

Nothing here is charged, even when the reply carries `usage`: that usage was charged at create. A secret withheld from a
stream at create time cannot be fetched back through AgentQila by retrieve or input items.

Conversation items are guarded but not compressed.

### Built-in tools are injection sources

Provider-executed tools (web search, file search, code interpreter, remote MCP) run on OpenAI's side inside one
response. AgentQila sees their records only after the model used them.

- **What can be stopped:** which tools may be used at all. The tool gate's grants apply to `web_search`, `file_search`,
  `code_interpreter`, `computer_use_preview`, `image_generation`, remote `mcp`, `local_shell`, `shell` and
  `apply_patch`. That is the preventive control.
- **What can be checked after the fact:** the texts AgentQila can see in a reply (file search results, MCP output
  and errors, MCP tool descriptions, code interpreter logs) get the secret guard and the indirect-injection rules. A hit
  is withheld from the client (marker) and counted as the run fact `request.indirect_injection`. A Guard rule on that
  fact stops the run's next turn ([guard-rules.md](guard-rules.md)). This also holds for streamed items.
- **What cannot be seen:** the web pages a web search read. They never appear in the response.
- **Client-executed built-ins** (`computer_call`, `local_shell_call`, `shell_call`, `apply_patch_call`) are ordinary tool
  calls: inputs in a reply are scanned, outputs in the next request are tool output.
- **Remote MCP servers:** the facts `request.mcp_authorization_present` and `request.mcp_server_ungoverned` show a server
  that is not an AgentQila MCP gateway route, so a rule can refuse it.

Rule facts and metrics for built-ins (`request.builtin_calls_<tool>`, `request.indirect_injection`) are listed in
[guard-rules.md](guard-rules.md#metrics).

## Runs, turns and the chain map

A Responses call that creates a response is a counted call and belongs to a run. The conversation key is, in order:

1. the `X-CC-Conversation` header;
2. the `conversation` id (hashed);
3. the chain map's key for `previous_response_id`;
4. the first user text of `input` (not `instructions`, `system` or `developer`).

Each reply's `id` is written to the chain map: reply id hash to (conversation key, run id). A later turn that sends only
`previous_response_id` joins the same run. In the proxy with Postgres that holds on any replica; the embedded runtime's chain map is an in-process static (per workspace, 100k entries, least recently used out), so a chain is joined only inside one process. The proxy's chain map is the table `cc_response_chain`
([data-map.md](data-map.md)): hashes and ids only, no content, 30-day expiry (OpenAI's default retention).

A turn starts when `input` is a string or its last item is a user message. An input of only tool outputs continues the
turn. The runaway guard sees `function_call`, `custom_tool_call` and client-executed built-in calls as tool starts and
their outputs as results. A provider-executed built-in call in a reply counts as one start and one result. A block is
400 `runaway_guard` in the OpenAI error shape.

## Cost

Two cost bugs are fixed.

| Bug | Before | Now |
|---|---|---|
| F1: cached tokens | A non-streamed Responses usage object was read as Anthropic's. The cached share read 0 and cached input was priced as fresh input: **overcharged**. | Input = `input_tokens` minus cached; cache read = `input_tokens_details.cached_tokens` (never above `input_tokens`); output = `output_tokens` (reasoning tokens are already inside it). The mapping is Rust-only. |
| F2: streamed calls | A streamed Responses call recorded no usage and no budget charge. | Charged once, from `response.usage` of the first terminal event (`completed`, `incomplete` or `failed`). |

Rows written before this release keep their old figures: historic non-streamed Responses rows were overcharged on
cached tokens, and historic streamed ones were never charged. They are not rewritten.

**The `estimated` mark.** A streamed create is always charged. If the stream ends with no terminal event carrying usage,
or the upstream connection breaks, the call is charged on an estimate (input = forwarded body bytes / 4, output = bytes
of streamed text / 4, no cache read). The `cc_llm_usage` row has `estimated = TRUE` and the `usage_record` trace step
carries `estimated: true`.

**Built-in tool fees are counted, not priced.** Per-call fees (web search, file search) and code interpreter container
sessions are not in token usage. The usage step records how many built-in calls were made per tool. Responses cost rows
exclude those fees. Pricing them is a later change.

Retrieve, input items, cancel, delete, count and Conversations calls are never charged.

## Workspace policy: `responses`

Per workspace, set in the dashboard tab "Responses API" (Account > workspace) or with
`GET` / `PUT /api/w/{id}/responses-policy`. Absent means both switches are `allow`.

| Switch | Values | Effect of the stricter value |
|---|---|---|
| `server_history` | `allow` (default), `refuse` | A request with `previous_response_id`, `conversation`, an `item_reference` or a stored `prompt` is refused 400 `responses_server_history_refused` before forwarding. Under `refuse`, every conversation write (create even without items, add items, update) is refused the same way; reads and deletes are allowed. |
| `store` | `allow` (default), `no_store` | An explicit `store: true` is refused 400 `responses_store_refused`. An absent `store` gets `"store": false` added to the forwarded body, and the trace says `forced_off`. |

`background: true` is always refused (400 `responses_background_unsupported`). In shared mode, if the policy snapshot has
never loaded, the request is refused 503 `responses_policy_unavailable` rather than forwarded unchecked.

## What AgentQila cannot see

State kept on OpenAI's side is outside the guard. This is the exact statement of what that history contains when every
turn went through AgentQila (rule RA11):

> What that history contains when every turn went through AQ: each earlier request as AQ forwarded it (after the guard,
> the vault and compression), and each earlier reply **as the provider produced it**, including any text AQ's reply
> guard withheld from the client (OpenAI keeps its own copy). Built-in tool results were never visible to AQ.

| State | What this means |
|---|---|
| `previous_response_id` | The model reads earlier inputs, outputs, reasoning and built-in tool results OpenAI holds. Not scanned, not compressed. |
| `conversation` | Same. |
| Stored `prompt` (`prompt.id`) | The template itself is held by OpenAI. Only `variables` are scanned. |
| `item_reference` | Counted; the referenced item is not read. |
| `store` (default: stored) | OpenAI keeps the response. `no_store` is the control. |
| Vault tokens from an earlier turn | A reply that quotes a token this request did not mint shows the token to the client. It is counted (`vault_unrestored`); the safe failure is a token, never a value. |

Each request records whether it relied on server-held history (trace step detail `history: server_held`, rule fact
`request.server_history`), so a "passed" guard step is never read as "the whole context was checked". A workspace that
needs every token inspected sets `server_history` to `refuse`.

## Refusal codes

All refusals use the OpenAI error object. Nothing is forwarded when a refusal is sent.

| Code | Status | When |
|---|---|---|
| `responses_item_unsupported` | 400 | An input item or content part of an unknown type, or an item that is not an object. |
| `responses_path_unsupported` | 400 | A `/v1/responses/*` or `/v1/conversations*` path no rule governs (deeper unknown paths; compaction in embedded runtimes). |
| `responses_resume_unsupported` | 400 | A streamed retrieve with `starting_after`. |
| `responses_background_unsupported` | 400 | `background: true` on a create. |
| `responses_server_history_refused` | 400 | Server-held history under `server_history: refuse`, or a Conversations write under it. |
| `responses_store_refused` | 400 | `store: true` under `store: no_store`. |
| `responses_policy_unavailable` | 503 | Shared mode, the workspace policy snapshot has never loaded. Retry-After 5. |
| `invalid_body` | 400 | `input` is neither a string nor a list; a body that is not an object; a body on a stored-response path (any method); invalid JSON, NaN, Infinity or a lone surrogate; a Conversations `metadata` that is not an object of string values with plain-identifier keys; a body that cannot be read. |
| `responses_metadata_key_refused` | 400 | A `metadata` key (Responses create or any Conversations write) that the secret guard would change. Nothing is forwarded. |
| `content_moderation` | 400 | Request moderation floor match (OpenAI shape). |
| `runaway_guard` | 400 | The run's tool loop guard blocks the call. |
| `stream_guard_unavailable` | 503 | A streaming call in block mode on a core without the Responses stream observer, or a streamed reply that cannot be read. Retry-After 5. |
| `secret_guard_unavailable` | 503 | The text could not be scanned (core missing or failed), or a stored reply is encoded and cannot be read. Retry-After 5. |

(Statuses read from `proxy/cc_proxy.py` and the Rust constants. Not verified one by one: which exact bodies produce
`invalid_body`; the list above is the ones the ledger and code comments name.)

## Accepted behaviours and open items

Each was a decision taken while building. "Cost if wrong" is what a mistaken ruling would cost.

| Behaviour | Ruling | Cost if wrong |
|---|---|---|
| A short string `input` can gain a trailing newline after compression, as on chat (CT20). The never-grow guard sometimes keeps the original. The same in every placement. | Accepted. | None. Bytes differ from the client's by one newline. |
| A Responses conversation and a chat or Anthropic conversation in the same workspace with the same first user text share a conversation key and merge into one run. | Accepted: namespacing the key would change every existing chat key (goldens, checkpoints). | Two unrelated conversations that start with identical text are attributed to one run. |
| A chained turn (`previous_response_id`) resends no history, so identical prompt text sent again is read as a retry and does not bump the turn count. | Accepted. | A turn counter off by one for an exact repeat. |
| Annotation indices (`start_index`, `end_index`) are read as Unicode code points, end exclusive. The test fixture is hand-assembled: no provider key was available to record one. | Accepted. **Re-record against a real provider before relying on it.** | Misplaced citation spans. Never a leak: the aligner drops an annotation on failure. |
| Conversation delete replies are not scanned (same as Responses). Request `metadata` is scanned (see the next row). | Accepted. | A secret in a delete reply is not caught on this path. |
| **Fixed (commits 61f8e262, f1aef249):** the Conversations non-item secret-scan gap. Every string position of a Conversations write is scanned or refused. Known fields are create `items` and `metadata`, add-items `items`, update `metadata`; any other top-level field is refused 400 `responses_item_unsupported`. `metadata` must be an object of string values with plain-identifier keys (else 400 `invalid_body`); its values are scanned, and a key the guard would change (a secret in block mode, PII under one-way redaction) is refused 400 `responses_metadata_key_refused`. A DELETE with a body, or a GET with one, is refused 400 `invalid_body`; invalid JSON is 400 `invalid_body` in both placements. | Fixed. Same behaviour in the proxy and the embedded runtime. | None. |
| Conversation items are guarded but not compressed. | Accepted. | Some token savings missed. |
| **Fixed:** duplicate JSON keys. A Responses create or count, or a Conversations write, whose body repeats a key in any object at any depth (compared after unescaping, so `"a"` and `"a"` match) is refused 400 `invalid_body` before anything is scanned or forwarded (`cc_shape::dupkeys`, called by the embedded runtime and by the proxy through `_core.shape_has_duplicate_keys`). | Fixed. Chat and Anthropic routes are unchanged (follow-up, see the ledger). | None for Responses. The same crafted body on a chat or Anthropic route is still scanned last-wins and forwarded as the original bytes. |
| RA7: unknown top-level fields and configuration fields (`text`, `user`, `tools`, and so on) of a Responses create are forwarded unscanned. Their names are recorded as the fact `responses_unknown_fields`, never their values. | Kept as specified (spec 3.1). **Owner decision pending**; changing it is a spec change. | A secret a client puts in an unknown or configuration field reaches OpenAI. |
| The embedded loop built-in does not note tool calls (same gap as chat). Loop and web-search trips are covered through the runtime guard and the JSON host. | Accepted gap. A fix needs a new host contract. | An embedded agent loop's tool calls are not counted by the loop built-in. |
| The embedded runtime cannot see the HTTP method. It tells stored routes by path shape and refuses any non-empty body on them (400 `invalid_body`). | Accepted: the host adapters only send GET and DELETE without a body there. | A POST to a stored path is refused instead of forwarded. Fails closed. |
| A stale core answers a GET on a stored path with 400, not 503. | Accepted. | None. Nothing is forwarded. |
| The embedded surface shows no step detail for `vault_unrestored` (visible to Rust tests only). | Accepted by design. | None. |
| The proxy keeps `_conversation_kind`, a regex copy of the Rust conversation path table. | Accepted. Candidate for the Rust-first debt list. | If they drift, only the governed-versus-refused split changes. |
| Parity runs set `CC_PROXY_CHECKPOINT=0`. No parity run covers Responses with checkpointing on. | Accepted. | A checkpoint interaction would not be caught by the parity run. |
| Streamed fetched text (file search, MCP, code interpreter items) is injection-checked from `output_item.done` and the terminal snapshot, once per distinct text. A hit counts at stream end in embedded and when the observer reports in the proxy. | Implemented in Task 13. | The run fact can lag the stream by the length of the stream. |
| A text `.done` or `content_part.done` with no deltas releases an empty text. The provider text is scanned and counted as a mismatch, not adopted. | Deferred, minor. Real providers always send deltas. | A provider that sends only done events loses benign text. |
| `top_logprobs` alternatives are not scanned. They are not part of the released text (chat behaves the same). | Deferred, minor. | A secret fragment could appear as an alternative token. |
| Tool input character count is recomputed per delta (capped at 4M characters). | Deferred, minor. | Slow huge tool inputs. |
| The stale-core probe builds a throwaway stream guard per streamed request. | Deferred, minor. | Microseconds per request. |
| The cost estimate counts `response.audio.delta` base64 bytes. Both placements agree. | Deferred, minor. | Audio streams without usage are over-estimated. |
| A streamed `response.incomplete` fallback uses the next sequence number after the last emitted frame. | Accepted. Rust tests cover 0, 1 and many frames. | None. |
| The echoed `instructions` in a streamed `response` object are vault-restored as the whole-reply path does. | Accepted. | None. |
| New trace step `responses_store` touches the trace component list, the flow graph and the committed dashboard bundle. | Accepted: RA14 needs a visible step. | One more bundle rebuild at merge. |
| `history: server_held` rides on the `secret_guard` step, not a second row. | Accepted. | None. |
| The workspace policy routes are `/api/w/{id}/responses-policy`, like every workspace-scoped route. | Accepted. | None. |
| An `mcp_call` the workspace has not granted: the tool gate withholds the call before the reply scan runs, so no injection is counted. | Accepted. | None. |
| In the embedded runtime, refusals record the proxy's step order, and a stored-response call records no cache, runaway or usage step and opens no run. | Accepted, so `decision_summary` is byte-equal in every placement. | None. |
| `PIPELINE_REVISION` stays 6: Responses compression changes no existing golden digest. | Accepted. | Stale cache keys, if wrong. |
| `test_compress_slots_match_loop.py[e02]` can fail once when run after other test files (the lexicon loads once per process). | Pre-existing order dependence. | One flaky case in a combined run. |

Not verified in this document: the measure results below were taken from the Task 14 report, not re-run here.

### Measure results (Task 14)

Numbers are counts only, no content. Harness: `python/tests/ra/`, `demo/c3/responses_api.py`; full report in `.superpowers/sdd/2026-10-25-c3-r4-responses-api-plans/task-14-report.md`.

| Gate | Measured | Verdict |
|---|---|---|
| RM1 stream leaks | 1470 cases (proxy observer and embedded Python), 0 failures; 7 live-HTTP streams, 0 leaks; benign 20 KB stream whole | Pass |
| RM2 request leaks | 168 block-mode cases (84 with a secret): 0 secrets or e-mails forwarded, 0 clean bodies changed | Pass |
| RM3 coverage | 38 places, all slots covered; 6 unknown item types all refused 400 `responses_item_unsupported`, none forwarded | Pass |
| RM4 spend | 32-object usage corpus exact by family and shape (Python, Rust, Node); 17 traffic cases whole and streamed (34 calls) exact; each streamed call charged once | Pass |
| RM5 attribution | 10 calls in 3 runs, all attributed, $0 unattributed (`test_responses_runs_pg.py`) | Pass |
| RM8 savings | 30 conversations, 270 paired slots, 270 identical; savings ratio to chat 1.0 | Pass |
| RM9 latency | Stream first text after 257 one-char deltas (holdback 256), equal to chat and Anthropic: pass. Non-stream added latency: not stable (below) | Stream pass; non-stream not stable |
| RM10 honesty | With the `ra-off` build, RM1 failed 1470/1470, RM2 leaked in 84 (proxy) and 126 (embedded) of 168, RM4 mis-mapped 27 rows and left 17 streamed calls uncharged | Pass (the gates fail when the feature is off, as intended) |

RM9 honesty note: non-stream added latency for bodies over 32 KB flapped between 0.06 and 0.19 ms/KB against the 0.1 ms/KB limit on a loaded machine (about 83% CPU from other processes); the last direct run failed at 0.166 ms/KB. The time is mostly the compression step, shared with chat. The limit was not relaxed. To be re-run on a quiet machine.

Not measured:

- Real-provider time-to-first-token (no key; fake upstream only).
- A Node `ra-off` child (Node RM1/RM2 run only as the existing Node test files).
- Python RM1 uses 5 offsets per secret (every offset runs in the Rust observer test).

The `ra-off` cargo feature (cc-shape, cc-embed, cc-python) is test-only and off by default; without it `ra_off()` is a constant false.

## Upgrade notes

- No checkpoint epoch changes. `PIPELINE_REVISION` is unchanged.
- One new table, `cc_response_chain`, and one additive column, `cc_llm_usage.estimated`. Both are created by the schema setup (`ensure_schema`).
- Clients that used the unscanned `/v1/responses` path before now see the refusals above. The ones most likely to
  matter: unknown input item types, `compact`, `background: true` and `starting_after`.
