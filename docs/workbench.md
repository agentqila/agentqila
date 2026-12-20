# Controlled context investigations

For application-managed encrypted workflow history, authenticated revision review, user-prompt/response storage and `run-version`, see [Encrypted workflow storage](encrypted-workflows.md). The local file workflow below remains a separate explicit diagnostic path.

The first supported adapter answers a bounded question: does preserving one supplied context unit improve a reviewed case when the model, checker and tool fixtures stay fixed?

This is a local command-line workflow. It does not reconstruct a production run from metadata, execute live tools, change proxy policy, deploy a fix or establish enterprise release readiness. A source request/run ID is an operator-supplied correlation reference, not verified provenance. Use the existing workspace-scoped `/api/context-diff?a=...&b=...` to investigate metadata before preparing a case. Its suspected-context flag is a hypothesis, not a causal finding.

## Prepare, review, run

In the dashboard, open **Quality → Compare setups → Investigate a context failure**, or expand **Investigate this request's context** in a selected request trace. Enter two request UUIDs to inspect the existing metadata comparison. It shows delivery status, per-unit estimated tokens/actions, suspected flags and stage deltas, with explicit missing/loading/error states. Requests are made only after Compare context is pressed. This does not capture content or create cases.

After the local workflow below, expand **Test the hypothesis with a local investigation** and choose the generated report. It is parsed in the browser and never uploaded. Imported results are labelled operator-supplied, not authenticated evidence; they do not create an approval or change production policy.

Use a native core built from this branch. From a source checkout, set `PYTHONPATH` to its `python` directory and use `python -m context_compiler.workbench`; an installed wheel also supplies `cc-workbench`.

1. Copy `examples/workbench/context-case.json` to a private directory outside the repository. Supply authorized, already shareable test content, the source correlation IDs, actual model endpoint and prices. `before` means the operator-supplied authorized context before the suspected transformation; it does **not** grant permission to restore blocked material. `after` is the baseline context. Only `preserve_unit` changes between arms. Both arms run through the same chosen endpoint; use the policy-enforcing gateway if policy enforcement is required. Endpoint-side configuration must remain fixed during the experiment.
2. Create a local key, prepare the redacted artifact, and have a second operator review its complete contents. Redaction changes the reproduction: verify that it still exercises the hypothesis. Known-pattern redaction is not a guarantee that arbitrary confidential information is removed.
3. Review seals the entire case configuration, including model, endpoint, prices, budgets, limits, checker, fixtures and context. Changing anything requires a fresh preparation/review. Review is a **local attestation** with distinct author/reviewer names; it is not authenticated identity, separation-of-duties enforcement or an enterprise approval signature.
4. Opt in separately to model calls. Results contain scores, counts, fixed reason codes, timing and token usage; model output and fixture contents are not saved in results or printed.

```powershell
$env:PYTHONPATH = 'C:\cc-wt-workbench\python'
python -m context_compiler.workbench --key .\investigation.workbench.key init-key
python -m context_compiler.workbench --key .\investigation.workbench.key --allow-content prepare --input .\capture.json --out .\case.workbench-case.json
python -m context_compiler.workbench --key .\investigation.workbench.key --allow-content review --case .\case.workbench-case.json --reviewer engineer-b --out .\case.workbench-review.json
python -m context_compiler.workbench --key .\investigation.workbench.key --allow-content run --case .\case.workbench-case.json --review .\case.workbench-review.json --allow-model-calls --out .\trial.workbench-report.json
```

For an authenticated HTTPS endpoint, set `CC_WORKBENCH_API_KEY` through your existing secret-management mechanism. Never put credentials in the artifact, URL, command line or Git. Keys are refused over plaintext HTTP. The secret file must be private: POSIX creation uses mode 0600; Windows inherits directory ACLs, so use an operator-private directory. Keep the key locally, never in an exported diagnostic package. Outputs use exclusive creation and cannot overwrite an existing investigation.

The model endpoint is validated routing configuration: a usable IP literal is retained, while credentials, query strings, fragments, control characters and redactable material elsewhere in the URL are refused during preparation. Context and fixtures are redacted separately. The endpoint is pinned by the review and is not included in the score-only report.

## Execution and evidence

The adapter supports UTF-8/BPE Chat Completions models accepting `temperature=0`, `max_tokens`, function tool calls and a non-streaming reply. It sends a system message assembled from the supplied ordered units, then one user input. This is a diagnostic reproduction, not arbitrary multi-agent or filesystem replay. Exact reference checks reuse the existing Rust evaluation engine; there is no new LLM judge or scoring formula.

Each model tool call must match the **next** recorded fixture's name and JSON arguments. Object key order does not matter; argument values, extra keys, list order and fixture order do. Each trial starts at fixture zero. Missing/divergent fixtures stop the whole experiment before another model call; tools are never dispatched to a shell, Python function, filesystem or network target. Unused fixtures are allowed when the model answers without calling a tool.

Baseline and candidate each get 1–20 trials. Execution alternates which arm runs first. A step limit and 30-second timeout per model request bound execution. Before the first call, Rust reserves the worst-case configured input/output allowance across every permitted step and trial, and refuses a reservation above `max_run_usd`. Requests also have a conservative UTF-8 byte allowance plus protocol margin. Prices and model tokenizer compatibility are operator assertions: this is an estimated reservation, **not a provider billing guarantee**, and does not cover provider fees outside token prices. Missing/invalid usage remains unknown rather than being treated as free.

`candidate_improved_this_case` means more candidate trials passed the exact checker on this one case. It does not establish that compression caused the original failure or that the candidate generalizes. Repeated trials remain **one independent case**. Every report has `promotion_allowed: false` and `release_gate: insufficient_independent_cases`. Blocked or unfinished experiments report `incomplete`, without converting unscored work into a failed quality check. Exit code 2 means a refusal or incomplete experiment; a completed comparison exits 0 even if the candidate regresses, because this command does not perform CI promotion.

## Privacy and current boundary

Content is opt-in twice: local artifacts require `--allow-content`; network execution also requires `--allow-model-calls`. Preparation scrubs textual keys and values through the native privacy protector before saving, and seals the redacted artifact with a private workspace-bound keyed BLAKE3 digest. No original-content sidecar is written. There is no automatic recorder, background export or database write. Shared mode and any mode except `standard` in the local process's privacy resolver are refused. A standalone CLI uses its configured environment floor (`CC_PRIVACY_MODE`) and does not connect to the production database to discover its settings. This is an operator tool for separately supplied test material, not a replacement for workspace authorization, production client-storage policy or client consent; it cannot prove that supplied text was authorized for capture or model transmission. Metadata-only manifests provide no content to replay.

New files use the suffixes `.workbench-case.json`, `.workbench-review.json`, `.workbench-report.json` for leakage classification. Store them only in the private investigation directory. The key has no diagnostic export role. Automatic retention, artifact encryption, authenticated review, source ownership verification, dashboard case management, generalized agent execution, production canaries and release gates remain separate work. The next shared-service slice must use the planned ProtectionContext gate rather than treating this local attestation as authorization.
