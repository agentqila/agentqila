//! The data sheet a security reviewer signs off: every field that can leave through the OpenTelemetry export, its
//! class, level, kind and allowed values; what never leaves; and the separate, user-configured notification
//! channel. Rendered from the catalog (docs/telemetry-datasheet.md is this output, committed; a test fails when
//! they differ).
use crate::catalog::{
    Catalog, Field, CATALOG_VERSION, EMBEDDED_UPLOAD, LEVELS, LEVEL_TABLE, NEVER_LEAVES, NOTIFY_CHANNEL, SCOPE, SIGNALS,
};

fn kind_help(kind: &str) -> &'static str {
    match kind {
        "int" => "integer",
        "float" => "number",
        "bool" => "true / false",
        "enum_list" => "a list of the values below",
        "pseudonym" => "16 hex characters: HMAC-SHA256 of the local value with this installation's key",
        "model_name" => "a model in the price table (dated or bracketed variants map to it, unlisted Claude family \
                         members to the family); anything else is sent as `other`",
        "slug" => "[a-z0-9][a-z0-9._-]{0,63}",
        "version" => "[0-9][0-9A-Za-z.+-]{0,31}",
        "identifier" => "a code identifier (an exception type name)",
        "tool" => "a built-in tool name, mcp:<server> ([a-z0-9_-]{1,32}, at most 16 servers per \
                   exporter (each export guard keeps its own set until restart), later ones as mcp:other), mcp:other or other",
        "guard_rule" => "a built-in guard rule id, else `custom`",
        "field_name" => "a catalogued field name, or `uncatalogued`",
        _ => "",
    }
}

fn esc(s: &str) -> String {
    s.replace('|', "\\|")
}

fn values(f: &Field) -> String {
    if f.kind == "enum" || f.kind == "enum_list" {
        f.values.iter().map(|v| format!("`{v}`")).collect::<Vec<_>>().join(", ")
    } else {
        kind_help(f.kind).to_string()
    }
}

fn order(f: &Field) -> (usize, &str) {
    (SIGNALS.iter().position(|s| *s == f.signal).unwrap_or(9), f.name)
}

/// The delivery-accounting section: prose emitted verbatim. It describes the proxy's `OtelExporter.status()`
/// counters (`python/context_compiler/otel.py`).
pub const DELIVERY_ACCOUNTING: [&str; 7] = [
    "Proxy OpenTelemetry status includes `exported`, `failed` and `dropped` per trace/log signal.",
    "Spans and logs use bounded application-owned queues; an overflow increments `dropped` immediately,",
    "while backend rejection increments `failed`. Queueing never waits on network I/O. These counters are",
    "process-local and reset on restart; they are not a durable delivery ledger. Metrics are aggregated",
    "by the SDK rather than queued as individual trace/log records, so they report `recorded`, `exported` and",
    "`failed` data points but no queue-drop count. Fields removed by the field catalog are reported separately",
    "as `dropped_fields`, and the settings UI shows queue drops, failures and privacy-filtered fields apart.",
];

/// The data sheet as Markdown (LF line ends, trailing newline).
pub fn render_md(cat: &Catalog) -> String {
    let mut exportable: Vec<&Field> = cat.fields.iter().filter(|f| f.export_class != "local_only" && f.export_class != "restricted").collect();
    let mut local: Vec<&Field> = cat.fields.iter().filter(|f| f.export_class == "local_only" || f.export_class == "restricted").collect();
    exportable.sort_by(|a, b| order(a).cmp(&order(b)));
    local.sort_by(|a, b| order(a).cmp(&order(b)));
    let mut o: Vec<String> = vec![
        "# AgentQila telemetry data sheet".into(),
        "".into(),
        "Generated from the field catalog in `crates/cc-telemetry` by `agentqila telemetry datasheet`. Do not \
         edit by hand: a test fails when this file and the catalog differ."
            .into(),
        "".into(),
        format!("Catalog version: {CATALOG_VERSION}"),
        "".into(),
        "## Scope".into(),
        "".into(),
        SCOPE.into(),
        "".into(),
        "Data leaves this machine in two ways, both off by default: the OpenTelemetry export governed by this sheet, and the guard's notification \
         channels, a separate channel you configure yourself (see \"Notification channels\" below)."
            .into(),
        "".into(),
        "## What can leave this machine".into(),
        "".into(),
        "Telemetry leaves only through OpenTelemetry export (OTLP), which is off by default \
         (`\"otel\": {\"enabled\": false}` in cc.config.json). Postgres keeps what it keeps today; this sheet governs \
         only what leaves."
            .into(),
        "".into(),
        "Only the fields below may be exported. Any other field is dropped before it reaches the OpenTelemetry SDK \
         and counted in `cc.otel.dropped`. A value that does not match its kind is dropped and counted too."
            .into(),
        "".into(),
        "### Levels".into(),
        "".into(),
        format!(
            "`otel.level` (one of {}, default `info`) changes how much is sent, never what kind of data: a \
             `local_only` field is not sent at `debug` either. `cc.turn.summary` is one record per request \
             (group by `cc.turn.seq`).",
            LEVELS.iter().map(|l| format!("`{l}`")).collect::<Vec<_>>().join(", ")
        ),
        "".into(),
        "| level | logs | traces | metrics |".into(),
        "|---|---|---|---|".into(),
    ];
    o.extend(LEVEL_TABLE.iter().map(|(l, logs, traces)| format!("| {l} | {} | {} | yes |", esc(logs), esc(traces))));
    o.extend([
        "".into(),
        "### Classes".into(),
        "".into(),
        "- `public`: product facts (model, provider, token counts, costs, component names, actions, outcomes).".into(),
        "- `pseudonymized`: correlation ids, sent only as `HMAC-SHA256(key, value)` truncated to 16 hex characters. \
         The key is 32 random bytes in `~/.context-compiler/telemetry.key`, created once with user-only permissions; \
         it is never exported, logged or returned by an API. Pseudonyms are stable per installation. Deleting the \
         file rotates the key, which breaks correlation with older exports. When the key cannot be read or written, \
         pseudonymized fields are dropped, never sent in clear."
            .into(),
        "- `restricted`: person and host identifiers; dropped like `local_only` unless an export rule names the field, and then sent only as pseudonym, mask, generalised value or ciphertext."
            .into(),
        "- `local_only`: stays on this machine; never exported at any level.".into(),
        "".into(),
        "### Fields".into(),
        "".into(),
        "| signal | field | class | from level | kind | allowed values | description |".into(),
        "|---|---|---|---|---|---|---|".into(),
    ]);
    o.extend(exportable.iter().map(|f| {
        format!("| {} | `{}` | {} | {} | {} | {} | {} |", f.signal, f.name, f.export_class, f.level, f.kind,
                esc(&values(f)), esc(f.description))
    }));
    o.extend(["".into(), "### Metrics".into(), "".into(), "Sent at every level.".into(), "".into(),
              "| metric | instrument | unit | attributes | description |".into(), "|---|---|---|---|---|".into()]);
    o.extend(cat.metrics.iter().map(|m| {
        format!("| `{}` | {} | {} | {} | {} |", m.name, m.instrument, esc(m.unit),
                m.attrs.iter().map(|a| format!("`{a}`")).collect::<Vec<_>>().join(", "), esc(m.description))
    }));
    o.extend(["".into(), "### Log events".into(), "".into(), "| event | from level | description |".into(),
              "|---|---|---|".into()]);
    o.extend(cat.events.iter().map(|e| format!("| `{}` | {} | {} |", e.name, e.level, esc(e.description))));
    o.extend(["".into(), "### Span and event names".into(), "".into()]);
    o.extend(Catalog::span_names().iter().map(|n| format!("- span `{n}`")));
    o.push("- span event `cc.step`".into());
    o.extend(["".into(), "## Delivery accounting".into(), "".into()]);
    o.extend(DELIVERY_ACCOUNTING.iter().map(|l| l.to_string()));
    o.extend(["".into(), "## What never leaves".into(), "".into(),
              "None of the following leaves through the OpenTelemetry export, at any level. Where a guard `notify` \
               channel you configure carries one of them, the line says so."
                  .into(),
              "".into()]);
    o.extend(NEVER_LEAVES.iter().map(|l| format!("- {l}")));
    o.extend(["".into(), "Catalogued `local_only` fields (dropped and counted if anything tries to export them):".into(), "".into()]);
    o.extend(local.iter().map(|f| format!("- `{}` ({}): {}", f.name, f.signal, f.description)));
    o.extend(["".into(), "## Notification channels (configured by you, outside this catalog)".into(), "".into()]);
    o.extend(NOTIFY_CHANNEL.iter().map(|l| format!("- {l}")));
    o.extend(["".into(), "## Embedded SDK upload (to your own control plane, outside this catalog)".into(), "".into()]);
    o.extend(EMBEDDED_UPLOAD.iter().map(|l| format!("- {l}")));
    o.join("\n") + "\n"
}

/// The catalog as JSON text (the data sheet's `--format json`).
pub fn render_json(cat: &Catalog) -> String {
    serde_json::to_string_pretty(&cat.to_json()).unwrap_or_default() + "\n"
}
