# How we count

Every token and dollar figure in the dashboard is one of three things: something the proxy **read from the provider's own
reply**, something a client **told us**, or an **estimate**. Each figure carries a small badge that says which. This page
says how each number is computed, where it comes from, how to check it against an invoice, and, just as important, what none
of this can prove.

## How each metric is computed

| Metric | Computed from | Source of truth |
|---|---|---|
| Input, output, cache-read and cache-write tokens | The `usage` block of the provider's reply (for a stream, its final event), one row per call in `cc_llm_usage` | The provider's reply, read by the proxy |
| Cost | Those recorded tokens priced with the current price table (`cc-rules`); a model with no price is counted **unpriced** and never charged a default | Recorded tokens x the price table |
| Savings (tokens and dollars) | What the compression pipeline removed before the request left, priced at the blended input price | The compressor's own count: a counterfactual, not a measurement |
| Embedded runs | The same fields, uploaded by the SDK in batches; the control plane prices the tokens itself | What the client reported |

Days are UTC calendar days everywhere. A cost is never a bill: it is recorded tokens times a price table, and the table can be
older than the invoice.

## Trust labels

The label of a number is decided in Rust from where the run came in and what the metric is. The dashboard only shows it.

| Label | Meaning |
|---|---|
| `proxy_observed` | The proxy saw the provider's usage figures on the wire. |
| `client_reported` | An embedded client uploaded it and the batch carried a valid signature. |
| `client_reported_unsigned` | An embedded client (or a gateway) uploaded it without a valid signature: treat it as a claim. |
| `estimated` | Not measured: a counterfactual saving, a usage figure the proxy had to estimate (a stream that ended without usage), or a cost for a model the price table does not know (flagged `unpriced`). |
| `shadow_measured` | Measured by re-sending a sampled request uncompressed. |

A total that adds up runs of several paths is as weak as its weakest part. A run written by signed and unsigned batches is
`mixed` and is labelled unsigned. Savings are always `estimated` unless a shadow run measured them.

## Reconciling with an invoice

Download the usage export from your provider and compare it with what was recorded, per day and per model. Nothing is
fetched: the file is the only input, and only days, models, token counts and dollars are stored (not the file).

```bash
agentqila reconcile import usage.csv --provider anthropic
agentqila reconcile report
```

The page is **Admin console > Data and telemetry > Reconciliation**. Supported layouts: Anthropic usage and cost report
(CSV or JSON), OpenAI usage export (CSV or JSON), and AWS Bedrock as Cost Explorer JSON or CSV grouped by usage type or a Cost
and Usage Report CSV. The parsers are tables of column aliases, so a layout we do not know yet is an alias to add, not new code.
These layouts were built from the providers' public documentation; check the first import of each against your own export.

Each day and model gets a status from the difference between the recorded total and the invoice:

| Status | Difference | Setting |
|---|---|---|
| `ok` | up to 1% | `CC_RECONCILE_OK_PCT` |
| `review` | above 1%, up to 5% | `CC_RECONCILE_REVIEW_PCT` |
| `mismatch` | above 5% | |

The report shows the absolute and percent difference for tokens and, when the export carries a cost, dollars. Recorded rows
outside the invoice's period, and rows of other providers' models, are left out and counted.

## Shadow runs

An estimate of what compression saved is a counterfactual. A **shadow run** measures it: a sampled request is also sent to
the provider uncompressed and the real difference in billed input tokens is recorded beside the estimate (`agrees`,
`overstated` or `understated`). It is a second provider call that you pay for, so it is **off by default** and needs all of:

- `CC_SHADOW_RUNS` on (an installation ceiling: the environment can forbid it),
- `CC_SHADOW_CONSENT` on (the owner's explicit consent),
- a sample rate `CC_SHADOW_SAMPLE_PCT` above zero,
- room under the workspace's daily cap `CC_SHADOW_CAP_CENTS`, and
- a model: the **Shadow run** role bound under Model connections (there is no shadow-model setting; with no binding, or a
  model without a price, no call is made).

The decision is Rust's and runs before any call; the money is held before the provider is called, so concurrent workers
cannot pass the cap together; `CC_SHADOW_KILL` stops every call at once; a cap or the kill switch writes an audited event. An
unpriced model is never shadowed.

**Status.** The gate, caps, recording and the measurement are built and tested with a fake provider
(`python/context_compiler/shadow_runs.py`). The live proxy is **not** wired to it: the proxy's request path does not yet call
`maybe_shadow` after a compressed request completes, and nothing sends a shadow request in a normal install. What remains is
to call it from the proxy's post-response hook with the uncompressed body and the compressor's saved-token estimate, behind
the same settings, and to show the measured saving next to the estimate.

## Signed batches

An embedded client signs each usage batch before upload: an HMAC-SHA256 over the batch's canonical bytes (keys sorted, no
whitespace), the host id and a per-host sequence number, keyed from the credential the client already holds. The control plane
verifies it in Rust and records the verdict:

| Verdict | Result |
|---|---|
| valid signature, next sequence number | accepted; rows are `client_reported` |
| valid signature, a gap or a late number | accepted and flagged `out_of_sequence` |
| the same signed sequence number again | refused (`batch_replayed`); an exact retry of one upload is an ordinary idempotent replay |
| a signature that does not verify | refused (`batch_signature_invalid`); nothing is written |
| no signature (a legacy client) | accepted; rows are `client_reported_unsigned` |
| no signature from a host that signed before | accepted and flagged `missing_signature` |

## What this cannot prove

- **Client-reported numbers can be forged without signing, and signing is not proof of honesty.** A signature shows a batch is
  what a holder of the credential produced and that it was not altered or replayed afterwards. Anyone holding the credential,
  or a modified SDK, can sign anything. Unsigned batches carry no proof at all.
- **A counterfactual saving is an estimate unless a shadow run measured it.** What would have been sent without compression
  is not observed. Even a measured saving is a sample, not every request.
- **The price table can be stale.** Cost is recorded tokens times today's table. A price change, a negotiated rate or a model
  the table does not know makes the cost differ from the bill. An unpriced model is flagged, never given a default price.
- **The proxy only counts what passes through it.** Traffic that bypasses it is not recorded and will show as a shortfall
  against the invoice.
- **An invoice mismatch is not always an error on either side.** Common causes:
    - *cache pricing*: cache writes and reads are billed at different rates and, for some providers, with different token
      definitions (an input count that includes cached tokens on one side and not the other);
    - *batch and flex discounts*, committed-use and credits, which change the dollar total but not the tokens;
    - *timezone and day boundaries*: we count UTC days; a provider that buckets in another zone moves tokens between days;
    - *the same model billed by two accounts* (for example Claude directly and through Bedrock): a recorded row cannot say
      which account billed it, so the comparison is by model family and can double-count;
    - *requests that failed or were retried*, which a provider may bill and the proxy may not have recorded;
    - *usage that ended without a usage report* (a stream cut off), which the proxy estimates and labels `estimated`.

See also [Budgets](budgets.md) for how recorded spend is enforced and [Runs](runs.md) for what a run carries.
