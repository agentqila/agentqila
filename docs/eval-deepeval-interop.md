# DeepEval and Confident AI interop

Two directions, both offline-friendly and both content-safe by default.

## Import a finished DeepEval run

`agentqila eval import-run .deepeval/.latest_test_run.json --out report.json`, or pass `deepeval:<path>` anywhere
`eval gate` / `eval compare` takes a report. Judge reasons are dropped; only ids, metric names and numbers are kept.

## Export recorded gateway runs as test cases

`agentqila eval export-traces --format confident --out goldens.json` samples recent runs with the same sampler and the
same privacy gate as the trace datasets (`eval_trace_datasets`).

| Format | File shape |
| --- | --- |
| `confident` | `{"goldens": [{"name", "input", "actual_output", "expected_output", "retrieval_context", "tools_called": [{"name"}]}]}` |
| `deepeval_conversational` | `{"conversational_goldens": [{"name", "scenario", "turns": [{"role": "user" or "assistant", "content"}]}]}` |
| `deepeval`, `ragas`, `langsmith`, `openai_evals` | as for `eval export` |

Recorded runs export as structure-only skeletons: the `input` is a small JSON object that says `text_stored: false` (no prompt
or answer text is kept in the metadata tier), `tools_called` is the recorded tool sequence (names only, never arguments), and
`additional_metadata` repeats `{"tier": "metadata", "text_stored": false}`. Each row has a stable `name` derived from a hash of
the run id, so uploading again de-duplicates. They suit tool-sequence checks, not question/answer evaluation.

Privacy and scope: the CLI exports the metadata tier only; `--tier content` is refused with `content_off` and nothing is
written (the CLI has no privacy gate of its own). The content tier is on the dashboard route below. Nothing is stored by the
export: no dataset and no review drafts, and each run reflects the current traces. The CLI reads the workspace you name over
the connection you give it (operator access, no namespace scoping).

### In the dashboard

Offline evaluation > Datasets has two buttons next to "Create dataset from traces".

* **Export runs for DeepEval / Confident AI** (admin): the format is a dropdown whose options are the server's own list
  (`export_formats` in `GET /api/eval/review/options`, which is `EXPORT_FORMATS`, itself the list Rust's `export_formats`
  returns); the tier, window, client and agent are dropdowns or a number. It calls `POST /api/eval/export-traces` (permission
  `config`, the same as dataset-from-traces; audited first with ids and counts only) and downloads the file. Nothing is stored.
* **Import DeepEval run** (anyone who can read): pick a DeepEval test run `.json`. `POST /api/eval/import-run` (permission
  `read`; it computes and stores nothing) answers with the run block, the case count, per metric the scored and unscored counts
  and the mean, and the unmapped metric names with their reason codes. Judge reasons are dropped. To gate or compare the run,
  use the CLI (`eval gate --candidate deepeval:FILE`).

The route derives the privacy gate itself (the workspace's judging switch, privacy mode, content storage and the organisation
ceiling, the same answer `from-traces` uses); nothing in the request body can open it. The content tier copies the user's request,
scrubbed of secrets and PII, and never the answer. It is refused with `content_off` (HTTP 403, with the blockers as `reasons`,
before anything is audited or read) unless the effective mode is `content`; a client whose profile does not set `store_content`
(or has no profile entry), content that is sealed or not stored readable, and any scrub failure skip that run. If every run is
skipped the answer is `no_runs` (404). The row shapes are built in Rust (`export_row` in `cc-observe` `eval::interop`, reached
through `eval_op("export_rows")`); Python only writes the file.

Upload the file with Confident AI's dataset import. Loading it with DeepEval's own loaders has not been verified against a real
DeepEval install.
