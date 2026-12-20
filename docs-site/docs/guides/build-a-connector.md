# Build a connector

There are two ways to add a connector.

- **Your own server (no fork).** Write a small HTTP server in any language and install it as an out-of-process extension. This is
  the way for almost everyone, and it is described first below.
- **A new built-in kind.** Add a kind to the Rust crate `crates/cc-integrations`. This is for connectors that belong in the product;
  it is described under [Add a built-in kind](#add-a-built-in-kind).

## Your own server (out-of-process)

AgentQila calls your server over HTTP with signed requests; your server decides what to do with the event. Nothing of yours runs
inside AgentQila, and it can only reach the hosts its manifest declares. Scaffold, test and install it with the `ext` commands:

```bash
agentqila ext init my-sink --tier connector-python --id acme.my-sink
agentqila ext test my-sink
```

See [Build an extension](build-an-extension.md) for the whole workflow and [Extensions and safety](../concepts/extensions-and-safety.md)
for what an extension can and cannot do.

### The contract, version 1

Your `remote.endpoint` is the base URL. All bodies are UTF-8 JSON.

| Call | Kind | Answer |
|---|---|---|
| `GET /v1/health` | all | `{"ok": true, "contract": 1}` |
| `POST /v1/event` | `connector` (sink, alert, audit stream) | `{"ok": true}` or `{"ok": false, "retry": true, "error": "..."}` |
| `POST /v1/judge` | `judge` | `{"ok": true, "score": 0.0-1.0, "label"?: "...", "reason"?: "..."}` |
| `POST /v1/enrich` | `enrichment` | `{"ok": true, "fields": {"key": "text, number or boolean"}}` (at most 20 fields; they appear as `ext.<id>.<key>`) |

**Request body**

```json
{"contract": 1, "kind": "connector", "call_id": "call-1700000000-ab12", "ts": 1700000000,
 "extension": "acme.my-sink", "group": "runs_metadata", "data": {"run_id": "...", "model": "...", "cost_usd": 0.0012}}
```

`data` is metadata only. Content-like keys (`prompt`, `completion`, `messages`, `content`, `text`, `input`, `output`, `response`, `system`,
`body`) are removed before the call unless the extension holds `content.read` and the install allows content. A `group` the manifest has
no `data.read:<group>` permission for is never sent.

**Signature.** Every call carries `X-CC-Contract: 1`, `X-CC-Timestamp` (unix seconds), `X-CC-Call-Id` and

```
X-CC-Signature: v1=<hex HMAC-SHA256(secret, "<timestamp>.<call id>.<body>")>
```

Your server **must** answer 401 for a missing or wrong signature and for a timestamp more than 300 seconds from now, 400 for a body that
is not JSON and for a contract other than 1, and must not act on any of them. Compare signatures in constant time. The secret is yours:
the manifest names it by reference (`env:MY_EXT_SECRET`), and AgentQila reads it from its own environment when it signs.

**Failures never block requests.** Timeouts are 100 ms to 10 s (default 2 s). If your server times out, errors or answers badly:

| Kind | What happens |
|---|---|
| judge, enrichment | skipped: the request carries on without the result |
| connector | retried with backoff, then written to a metadata-only dead letter |
| connector declared as an **audit sink** with `failure_mode: closed` | the audited action is refused after the retries (opt-in; only audit sinks may do this) |

**Egress.** `remote.endpoint`'s host must appear as `egress:<host>` in `permissions`. A call to any other host, or a redirect to one, is
refused. Declared hosts still pass the connector egress rules (no metadata or link-local addresses; on a shared install no loopback or
private ranges and https only).

### The conformance suite

`agentqila ext test <dir>` signs seven calls and grades your answers: `health`, `valid_call` (a correct answer, in time),
`bad_signature`, `missing_signature`, `stale_timestamp`, `malformed_json` and `wrong_contract`. A connector is not called "verified"
until it passes and is, for a named vendor, recorded against that vendor.

## Add a built-in kind

This page used to be a stub for this part; it is unchanged and is the contract for kinds that live in this repository.

## The contract

A connector kind is defined once, in Rust (`crates/cc-integrations`), and everything else follows from that definition.

| You provide | Where |
|---|---|
| An id, a family (a tab), a direction, the scopes it allows and the event classes it carries | `kind.rs` |
| Its config fields, each typed: text, URL, whole number, a fixed set (`choice`), a secret reference, headers as references, a slug | `kind.rs` |
| Whether it is an audit sink (the only kinds that may be `fail_closed`) and its default failure mode | `kind.rs` |
| An envelope: how an internal event becomes the destination's body, from an allow-listed set of fields | `envelope.rs` |
| A Test plan: the synthetic marker event and the target to send it to | `testop.rs` |

The framework gives every kind, without extra code: the schema endpoint and the Admin form, rejection of secret values,
the egress check, retry with backoff, the bounded buffer and fail-open or fail-closed admission, metadata-only dead
letters, health counters, audit entries and the `cc_integration_*` tables with their scope isolation.

## Rules a new kind must keep

1. **Rust decides.** Validation, the envelope, retry and health are in the Rust crate. Python only stores rows and does the
   network call.
2. **References, not values.** A secret field is a `secret_ref` or `header_refs` field.
3. **Allow-listed fields.** The envelope reads named fields of the event; message text and payloads are cut and redacted
   by the shared formatter, and content never leaves unless a privacy mode allows it.
4. **No new bypass.** A connector cannot turn off a guard, edit the audit record or block the request path (only a
   fail-closed audit sink may refuse an audited action).
5. **A stub test.** Test the kind against a local stub that plays the vendor, plus the Rust table tests for validation and
   the envelope. A connector is not called "verified" with a vendor until it has been run against that vendor and the run
   is recorded.

## Try it locally

Add a kind in `kind.rs`, run its Rust tests, rebuild the Python extension, and open **Admin > Integrations**: the new kind
appears with a form built from its fields.

```bash
cargo test -p cc-integrations
```

## Add a preset to the gallery

A preset is one entry in the `PRESETS` table of `crates/cc-integrations/src/presets.rs`. It needs no new code when the tool can be
reached with an existing kind (`siem_webhook`, `siem_splunk_hec`, `siem_file`, `otlp_export`, `alert_webhook`, ...).

1. Pick the `kind` and write the `template`: the kind's config as JSON text, with `{name}` placeholders for what the user supplies.
   Put the fixed parts (URL pattern, `format`, header names) in the template; headers hold a placeholder for a secret **reference**,
   never a value.
2. List the `asks`: for each placeholder a label, one sentence of help, and its input kind: `SecretRef` (a reference), `Url`
   (checked by the egress rules after substitution), `Token` (`[A-Za-z0-9._-]`, for ids placed in a path), `Text`, or `Choice`
   (a dropdown; use it for regions and sites so the URL host can only be one you listed).
3. Set `family`, `icon`, `sends`, `data_note`, `docs` (a page under `docs-site/docs`) and `tested`: `stub` only when a test delivers
   it to a local stand-in, otherwise `untested_live`. Never claim more.
4. Add the id to the golden list in `gallery_schema_golden` and run `cargo test -p cc-integrations`. The tests check that the preset
   builds with placeholders and validates against its kind (local and shared), that no template holds a key-looking value, that a
   pasted secret is refused and never echoed, and that a templated endpoint still meets the egress rules.
5. Write the recipe page it points to. The gallery, the CLI and the API pick it up from the schema; no dashboard change is needed.
