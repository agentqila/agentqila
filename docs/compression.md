# Compression and truncation: what each level does

AgentQila changes request text in two different ways, and they should not be confused:

- **Compression** rewrites text into fewer tokens and keeps its content: JSON arrays re-encoded as TOON, runs of
  identical progress lines collapsed to a count, dictionary and shorthand substitution on prose, the compiler's dedup
  and whitespace passes. HTML extraction is lossy (markup, scripts and page chrome are dropped, the text is kept).
- **Truncation** drops content to fit a token budget. Tool output over its budget (6,000 tokens by default) is cut to
  the budget by BM25 selection, and large code, tables, JSON records and documents are folded (bodies and rows
  replaced by a marker). What is dropped is not sent to the model.

On large tool results almost all of the saving is truncation. The 2026-12-14 benchmark measured a 150 KB tool result
going from 150,101 to 23,794 bytes, about 37,500 to 6,000 estimated tokens (bytes / 4; ~84%), in 1 to 2 ms, all of it
from the cut
(diagnosis).

## Levels

The level is set by `ContextInterceptor(level=...)` (the proxy uses `O2`), by the `level` option of the embedded
`compress_body`, and can be lowered per request by a client profile's level cap.

| Level | Prompts and messages | Tool and agent output | Lossy? |
|---|---|---|---|
| O0 | Unchanged (secrets and PII scan only) | Kept whole. Only a JSON value is re-encoded as TOON and a diff's `index` header dropped, both lossless. Adaptive O0 (below): cut at 25% of the window | No (adaptive: above the ceiling) |
| O1 | Compiler O1 passes (whitespace, boilerplate) | Noise collapse and HTML extraction; over the budget: **truncated** by BM25 selection | Tool output: yes, above the budget |
| O2 (default) | Compiler O2 passes (dedup, relevance) | O1, plus the type folds: code bodies, table rows, JSON records, document sections, diff context | Yes, above the budget |
| O3 | Compiler O3 passes | O2 with half the tool budget (3,000 tokens by default) | Yes, more |

The built-in client profiles use O1 for Codex, the embedded SDK and the default profile (the cut without folds; they
used O0 before revision 9, when O0 still cut tool output) and O2 for Claude Code. `agentqila doctor` warns
(`compression.level_o0`) about profiles still set to O0 and lists them by name.

**Safety ceiling, every level.** One tool or agent result never goes on over min(the model's window, 200,000)
estimated tokens, O0 and a null budget included. Over it the result is cut by the same selection to the ceiling and
the marker starts `[AQ: safety ceiling; ...`. The core enforces 200,000; the Python interceptor hands it the model's
window when that is known and lower.

**Adaptive mode.** With `context_window` set, the interceptor picks the level from the request's pressure (size over
the model's window): below 0.4 it runs at O0, so tool output is forwarded whole; 0.4 to 0.7 is O1; above, O2. A hard
ceiling applies at adaptive O0: a single tool result over 25% of the model's window (50,000 tokens when the window is
unknown) is cut to that ceiling as at O1. An explicit O0 level cap is not ceilinged.

Facts that hold at every level:

- Tool output under its budget is never cut. A task text is needed for selection; code is never selected, only folded.
- Bytes never grow from one level to the next (tested in `crates/cc-compiler/tests/levels.rs`). On a plain log O1 and
  O2 give the same output, because no fold applies to a log; on code O0 and O1 give the same output, because code is
  only folded.
- Dictionary and shorthand substitution never touch tool output or `system` text.

## What survives a cut

BM25 selection keeps units in this order until the budget is full, then returns them in their original order:

1. the first and the last line;
2. error lines, within 75% of the budget (when the shares leave budget unused, as in an all-error log, the
   remaining error lines fill it, still front and back alternately). An error line has a whole word `error`,
   `errors`, `exception`, `exceptions`, `traceback`, `fatal`, `critical`, `failure`, `failures`, `panic` or
   `panicked` (any case, so the log levels `CRITICAL` and `FATAL` too), an exception type (`ValueError`,
   `NullPointerException`), or `failed` that is not a zero count. Identifiers and zero counters are not errors
   (`error_count=0`, `errors: 0`, `errors=none`, `failed: false`, `on_error`, `handleError`, `error_handler`,
   `0 failed`); only a literal `0`, `0.0`, `none` or `false` after `=` or `:` is a zero count, so
   `Error: 0x80070005` and `errors: 3` are errors. When the error lines do not
   all fit their share, they are taken alternately from the front and the back: the first and the last errors
   survive and **the errors in the middle of the output are dropped**;
3. the stack frames of the kept errors: indented lines directly after an error line, ending at the first non-indented
   line, at most 12 per error: the first 12 lines, except after `Traceback (most recent call last):` (Python lists
   the raising frame last), where a frame is a `File "...", line N, in f` line with the code lines under it (an
   indented `raise X(...)` included, never split), and the first 3 and the last 9 frames are kept; the exception line
   after a traceback is an error line itself, and so is each `Traceback` header of a chained exception. Frames take at most 25% of the budget, out of what the errors leave of their 75%;
4. warnings (`warn`, `warning`, `warnings`, same rules);
5. everything else, by relevance to the task text (BM25), earlier lines first on ties. Error and frame lines that did
   not fit their share are not taken here either: the rest of the budget goes to context.

Units are lines when the text looks line-oriented, otherwise sentences. Line-oriented is a heuristic: at least 20
non-empty lines, half or more of them starting with a digit, `[`, `{` or indentation, or naming a log level.

On a 150 KB log with 159 short ERROR lines and stack frames, the error lines and the first and last line survive at
O2 within 6,000 tokens, with frames in what the 75% share leaves (`crates/cc-compiler/tests/error_retention.rs`).

## Rule order and the omission marker

What a cut removes is removed in this order, and the marker says so:

1. **Repeats** (O1 and above): runs of the same kind of progress line (passing tests, build steps, downloads, 2xx
   access lines) collapse to their first two and last line plus `[... N more similar lines (kind) ...]`. This runs
   before any budget and is reported as `collapsed N repeated lines`.
2. **Severity** (log-like text only): INFO, DEBUG and TRACE lines are filled last, after every line without a level.
   Error lines and their frames are kept first (within the 75% share above), then warnings. Dropped low-severity lines
   are reported as `omitted N INFO/DEBUG lines`.
3. **Structure folds** (O2 and above): code bodies, table rows, JSON records, document sections and diff context are
   folded by their own passes, each with its own in-band note; a folded item is not selected, so no `[AQ: ...]`
   marker is added to it.
4. **Relevance** last: what still does not fit is dropped by BM25 relevance to the task and reported as
   `cut by relevance: N lines` (or sentences), so it is never mistaken for a rule.

Each cut leaves exactly one marker line, before the first dropped line:

`[AQ: omitted D of M lines (lines A-B); collapsed R repeated lines; omitted S INFO/DEBUG lines; kept all N ERROR lines and frames; cut by relevance: C lines]`

ASCII only; categories always in this order, only the non-zero ones; counts exact (thousands separated by commas,
`1 line`, `2 lines`). `M` and the range `A-B` are line numbers of the ORIGINAL tool output (1-based, every physical
line counted, blank ones and the lines a collapse note stands for included), so `sed -n A,Bp` on the original shows
what was dropped; the range only when one contiguous run of lines was dropped; when the error share was full it reads `kept K of N
ERROR lines and F of G frames`. It holds numbers and fixed words only, never dropped text. It counts against the
budget (64 tokens are kept free for it, a quarter of budgets under 256, and the rendered text, line joins included,
is measured and trimmed so it never exceeds the budget), it is identical across runs, and when an output that
already carries a marker is cut again the old marker is merged into the new one (one marker, the original total
kept) and is never counted as content or as an error line. Free text without lines is counted in sentences and
reports only the relevance cut.

## Turning the cut off

Set the tool budget to `null` in the workspace's context budgets (`{"tool": {"*": null}}`, or per tool name), or run at
O0. Budgets are described in [context-types.md](context-types.md).
