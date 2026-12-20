# Context types (C3 R3, part 1)

AgentQila classifies each piece of text it compresses by **kind**, applies the passes for that kind, and
limits each item to a **budget**. Part 1 covers tool outputs, code and diffs, documents and structured data. Images,
RAG chunks, memory, MCP resources and A2A artifacts are R5 (programme spec section 16.14).

Evidence for the claims below (savings, needle retention, leaks, latency) is in the Task 16 report
(`ct-report.json`, written by `python demo/c3/context_types.py`), gates M1, M2, M5, M6, M9 and M10. Request time: the slice adds at most 5 ms (p95) to a non-streamed OpenAI
body up to 32 KB and at most 0.1 ms per KB above that; the added time is the compression itself, the same on Anthropic
and OpenAI. No figures are
copied here; read them from the report.

## Kinds

`json`, `html`, `code`, `diff`, `table`, `document`, `logs`, `yaml`, `text`.

- `diff`: `diff --git`, or `---`/`+++` followed by `@@ -` within the first 20 lines.
- `table`: at least 5 lines with a consistent delimiter (`,`, tab, `|`) or a Markdown pipe table. Checked before `yaml`.
- `document`: Markdown with enough headings and length, checked before `text`.
- `code` also covers `path:line: text` search output (grep, ripgrep). It keeps the passes it had as text (log collapse,
  BM25 selection, the tool budget) and gets no code fold.
- Every other item keeps the kind it had before. A test pins this for the whole determinism corpus.

## Passes

TOON for JSON and, for diffs, dropping the `index <sha>..<sha>` lines run at every level. HTML text extraction and log
collapse run at every level except O0 for tool and sub-agent output (O0 keeps those whole).

Lossy passes run only when all of these hold: the item is over its budget, its source is tool output, sub-agent output
or a document (never user-typed text or `system`), and the level is O2 or above (O3 halves the budget). BM25
selection of over-budget tool output is lossy too and runs from O1. The level contract is in
[compression.md](compression.md).

| Kind | Lossy pass over budget |
|---|---|
| diff | unchanged context beyond one line around each change is dropped (hunks are split and the `@@` lines rewritten, so the result is a valid unified diff); generated files (lock files, minified bundles, snapshots) collapse to one line. Changed lines of other files are never dropped. |
| code | function bodies of 6 lines or more are replaced by a marker with the line range, largest first until the budget fits; bodies that mention a word of the task are kept; imports, signatures and Read-style line numbers are kept. |
| document | the outline (every heading) is kept, plus the sections that rank highest by BM25 against the task; the others are replaced under their heading. HTML is extracted first, then folded by section if still over. |
| table (CSV, TSV, pipe, Markdown) | the header and column statistics (computed over all rows) are kept, plus as many rows as fit: task matches first, then the first and last rows. Sampled output is a Markdown pipe table, with `|` in cells escaped as `\|`. |
| JSON array of objects (or the largest such array field) | TOON first; if still over budget, sampled the same way into TOON. |
| text, logs, other | BM25 sentence selection (lines are the units when there are no sentence boundaries). |

Under budget the bytes of these kinds are unchanged by the lossy passes. Compression never turns non-empty text into
empty text: if a pass would, the input is kept.

## `[cc: ...]` notes

Every lossy pass adds one in-band note so the model knows something was folded and how to get it back, for example
`[cc: 412 unchanged lines folded in 9 hunks; re-read the file for full context]`,
`[cc: section "<heading>" (n tokens) folded]`, `[cc: K of N rows kept (M matched the task, ...); D dropped; ...]`,
`[cc: N function bodies folded (L lines); re-read the marked line ranges for the full code]`. Notes hold counts and
names already in the item, nothing else.

## Budgets

Defaults, in estimated tokens per item: tool output 6,000 (the old BM25 trigger, so tool output behaves as before),
code 4,000, document 6,000, table 2,000. JSON record arrays are tool output: they follow the tool budget (6,000 by default), not the table budget (a known deviation from the plan, recorded in the ledger).

### Per-workspace context budgets

A workspace can set `context_budgets`: `{"tool": {"*": n, "<tool name>": n}, "code": n, "document": n, "table": n}`.
Each value is 200 to 200,000, or `null` for off. A tool name overrides `"*"`, which overrides the default. A missing
key means the default. Shared mode only.

- Dashboard: workspace page, "Context budgets" tab. API: `GET` and `PUT /api/w/{workspace_id}/context-budgets`
  (members read, workspace admins write; out-of-range values answer 400; the write is audited).
- Stored in the nullable `cc_workspace_runtime.context_budgets` column (additive; `NULL` means all defaults).
- The proxy reads it from the policy snapshot; a change reaches every replica through the snapshot notification.
  Embedded hosts get it in the next bundle (`context_budgets`, versioned `v: 1`). A bundle field that does not parse is
  refused, never silently replaced by defaults.
- The budget also sets where BM25 selection starts on tool output. Both placements apply the same budget (tested with
  the same Bash case in both).

## What is lossy, and when

Lossy means the model no longer sees the dropped text. It happens only for a tool, sub-agent or document item over
its budget at O1 or above, and always leaves a note. Secrets are counted on the text before any fold, so a secret in
a dropped region still triggers the secret guard (the marker replaces the whole slot). Binary documents (base64 PDFs,
OpenAI `file` parts) are never extracted or changed; they are counted as `document_binary` and extraction is R5.
The new scan-only places (list `system` text blocks, list `tool_result` items, text and content `document` blocks,
earlier `tool_use.input` strings, OpenAI history `tool_calls` arguments) get the secret guard and PII redaction but are
never compressed (compressing list `system` would move provider-cache breakpoints; R4 decides, with a cache measure).

## Governance

- Tool outputs: an output whose tool is not granted (the tool gate's withheld set) is recorded as ungranted and exposed
  as the rule fact `request.tool_outputs_ungranted`. Default is record only; a Guard rule can block.
- Code and diffs: the secrets floor above.
- Documents and structured data: kind facts only. Label checks wait for R4.
- Facts for Guard rules: `request.context_tokens_<kind>`, `request.context_items_<kind>`,
  `request.tool_outputs_ungranted`, `request.document_binary`. They are counts, computed by one function
  (`cc_compiler::request::context_summary`) for both the proxy and embedded hosts, and carried in the existing
  `runaway_guard` step detail. No new trace component and no change to `decision_summary`.

## OpenAI parity

OpenAI chat completions now get the same controls as Anthropic Messages, in the proxy and in the embedded SDK: slot
walking through the shared `cc-shape` crate, secret guard, PII vault, content moderation, runaway guard, runs and cost
attribution, whole-reply and stream holdback, and compression with the same passes. The proxy compresses each OpenAI slot
through the interceptor (reuse scope, checkpoint pins), keyed on the run's conversation key. Embedded Python and Node
call one Rust `compress_body`, so they are byte-equal to each other, and to the proxy for the same body with compression
off. A moderation block answers 400 in the OpenAI error shape (`code: content_moderation`).

Behaviour changes for OpenAI clients: compressed user strings gain the compiler's trailing newline (as Anthropic's do);
the OpenAI goldens c07-c10, c12, c20 and e04 are re-recorded for the new steps. Anthropic goldens are
byte-identical. OpenAI paths reach a provider only when `CC_UPSTREAM` points at OpenAI or an outbound gateway (one
upstream host per install). The Responses API (`/v1/responses`) is the third family, governed in C3 R4: see [responses-api.md](responses-api.md).
It compresses through the same passes, with its own slot table (scan-only slots are never compressed) and, for a chained
turn that sends only `previous_response_id`, only the new input as a slot.

## Accepted behaviours

- **The reuse-scope hit keeps its first bytes whatever the budget is.** Once an item has been compiled in a
  conversation, later requests reuse those bytes even if the workspace budget changed mid-conversation. Byte stability
  for provider-cache recovery beats applying a mid-conversation budget change. A new conversation uses the new budget.
- **Orphan tool results count as ungranted under a tool policy (fail closed).** A tool result whose originating call is
  not in the request cannot be resolved to a tool, so with a tool policy in force it is counted in
  `tool_outputs_ungranted` and never treated as granted. Its budget falls under `tool["*"]`, then the default.
- **Task-dependent folds re-pin on checkpoint restore.** The checkpoint pin stores the level and kept positions, not the
  task. A fold that depended on the task (code bodies kept for task words, section ranking, row matching) is not replayed
  from the pin; if the recompiled bytes differ from the saved keyed digest, the item compiles again and `pins_mismatched`
  counts it. That is a cache miss, never a wrong prefix.

## Upgrade

`PIPELINE_REVISION` is 6 and the checkpoint compatibility fingerprint has a `types` component: a conversation pinned
before the upgrade starts a new epoch once (one cold compile, one provider-cache miss). See the CHANGELOG.
