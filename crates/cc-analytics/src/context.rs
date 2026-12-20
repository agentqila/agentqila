//! Context analytics for one run: what reached the model, what is in the prompt, what is duplicated or stale.
//!
//! The proxy writes one `cc_telemetry` row per piece (system block, message, tool result) per request, so a
//! conversation's history is written again on every request. Summing those rows counts re-sent history once per
//! request. Telemetry stores no content hash, so a *piece* is identified by `(source_type, source_name,
//! CC content size before, size after)`. The database groups the rows by that identity (and by request); these
//! functions only see the grouped rows and count each piece once.
//!
//! Two units are never mixed: LLM tokens (`LlmRequest`, from `cc_llm_usage`) and CC content (AgentQila's
//! own size estimate of the pieces it handled, from `cc_telemetry`).

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Pieces smaller than this (CC content) are not reported as duplicates: tiny tool results ("ok", "1") share a
/// size by chance far more often than by content.
pub const MIN_DUPLICATE_CONTENT: i64 = 100;
/// Tool results at least this large (CC content) are candidates for "old and still in the prompt".
pub const MIN_STALE_CONTENT: i64 = 1_000;
/// A tool result first sent at least this many requests ago counts as old.
pub const STALE_AFTER_REQUESTS: i64 = 50;
/// A request whose total input falls to this share of the previous one, and stays below that level for the next
/// `COMPACTION_LOOKAHEAD` requests, is marked as a compaction (history was summarised or cleared).
pub const COMPACTION_DROP: f64 = 0.6;
/// Drops are only considered after a request at least this large (LLM tokens).
pub const COMPACTION_MIN_PREV: i64 = 50_000;
/// Requests after a drop that must all stay below the level. One run can interleave two conversations (a large
/// one and a side conversation): the large one comes back within a few requests, while a compacted history
/// takes hundreds of requests to grow back to 60 % of where it was.
pub const COMPACTION_LOOKAHEAD: usize = 100;
/// Fill (share of the model's window) from which the fill recommendations fire.
pub const HIGH_FILL_PCT: f64 = 80.0;
/// How many rows the ranked lists keep.
pub const TOP_N: usize = 15;

/// One distinct piece of a run, grouped in SQL over all of the run's telemetry rows.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct PieceRow {
    /// `source_type` (`system`, `llm_call`, `tool`, `mcp`, `rag`, ...).
    pub source_type: String,
    /// `source_name` (tool name, `user`, `assistant`, `system`, ...).
    #[serde(default)]
    pub source_name: String,
    /// CC content before compression (`input_tokens`).
    pub content: i64,
    /// CC content after compression (`output_tokens`).
    pub after: i64,
    /// Telemetry rows with this identity (each request that carried it, as often as it carried it).
    pub sends: i64,
    /// Requests that carried it.
    pub requests: i64,
    /// The most copies of it any one request carried.
    pub max_in_request: i64,
    /// First time it was seen (Unix ms).
    pub first_ms: i64,
    /// Last time it was seen (Unix ms).
    pub last_ms: i64,
}

/// One distinct piece of the selected request, grouped in SQL over that request's telemetry rows.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct RequestPieceRow {
    /// `source_type`.
    pub source_type: String,
    /// `source_name`.
    #[serde(default)]
    pub source_name: String,
    /// CC content before compression.
    pub content: i64,
    /// CC content after compression.
    pub after: i64,
    /// Copies of it in this request.
    pub count: i64,
    /// A telemetry packet of it in this request (for the what-if re-compression).
    #[serde(default)]
    pub packet_id: Option<String>,
    /// Whether that packet's text is stored (cc_content).
    #[serde(default)]
    pub stored: bool,
}

/// One LLM request of the run's own conversation (`cc_llm_usage`), in LLM tokens.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct LlmRequest {
    /// `request_id` (joins telemetry), when recorded.
    #[serde(default)]
    pub request_id: Option<String>,
    /// When the usage was recorded (Unix ms).
    pub t_ms: i64,
    /// Model id.
    #[serde(default)]
    pub model: String,
    /// Uncached input.
    pub input: i64,
    /// Cache read.
    pub cache_read: i64,
    /// Cache write (5m + 1h).
    pub cache_write: i64,
    /// The 1h part of the cache write.
    #[serde(default)]
    pub cache_write_1h: i64,
    /// Output.
    pub output: i64,
    /// The model's context window, when known.
    #[serde(default)]
    pub window: Option<i64>,
}

/// One compression strategy's figures over the run family's traced requests (`cc_trace_steps`).
#[derive(Debug, Clone, Default, PartialEq, Deserialize, Serialize)]
pub struct StrategyRow {
    /// Pipeline component (`html_extract`, `bm25_select`, `dedup`, ...).
    pub component: String,
    /// Pieces it changed (applied packets listed in the trace).
    #[serde(default)]
    pub changed: i64,
    /// CC content it removed (before − after over those packets).
    #[serde(default)]
    pub saved: i64,
    /// Piece checks it passed (looked at, left unchanged), summed per request.
    #[serde(default)]
    pub passed: i64,
    /// Piece checks it skipped, summed per request.
    #[serde(default)]
    pub skipped: i64,
    /// Of those, pieces it left alone because they are protected (user/system/assistant text, ...).
    #[serde(default)]
    pub protected: i64,
    /// Requests whose trace listed only part of the changed packets (the saved figure is a lower bound).
    #[serde(default)]
    pub truncated: i64,
}

/// Everything the run Context tab needs, as rows already grouped by the database.
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct ContextInput {
    /// The run's distinct pieces.
    pub pieces: Vec<PieceRow>,
    /// The selected request's distinct pieces.
    #[serde(default)]
    pub request_pieces: Vec<RequestPieceRow>,
    /// The selected request's id.
    #[serde(default)]
    pub request_id: Option<String>,
    /// When the selected request's pieces were last written (Unix ms).
    #[serde(default)]
    pub request_ms: Option<i64>,
    /// The run's own LLM requests, in time order.
    #[serde(default)]
    pub requests: Vec<LlmRequest>,
    /// Compression strategies over the run family.
    #[serde(default)]
    pub strategies: Vec<StrategyRow>,
}

/// A share of CC content by source.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct SourceShare {
    /// `system`, `history`, `tool`, `mcp`, or the raw source type.
    pub kind: String,
    /// Tool name (for `tool`), MCP server (for `mcp`), else empty.
    pub name: String,
    /// CC content.
    pub content: i64,
    /// Pieces.
    pub pieces: i64,
    /// Share of the total, in percent (one decimal).
    pub pct: f64,
}

/// Distinct content of the run: each piece counted once.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Distinct {
    /// Distinct pieces.
    pub pieces: i64,
    /// Their CC content, each counted once.
    pub content: i64,
    /// The same pieces after CC.
    pub after: i64,
    /// Telemetry rows (one per piece per request).
    pub rows: i64,
    /// CC content summed over every row: re-sent history counted once per request (the old, inflated figure).
    pub sent_content: i64,
    /// Share of the distinct content CC removed, percent (one decimal).
    pub saved_pct: f64,
    /// By source.
    pub by_source: Vec<SourceShare>,
}

/// One point of the per-request series (LLM tokens).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct RequestPoint {
    /// `request_id`.
    pub request_id: Option<String>,
    /// Unix ms.
    pub t_ms: i64,
    /// Model.
    pub model: String,
    /// Uncached input.
    pub input: i64,
    /// Cache read.
    pub cache_read: i64,
    /// Cache write, 5m part.
    pub cache_write_5m: i64,
    /// Cache write, 1h part.
    pub cache_write_1h: i64,
    /// Output.
    pub output: i64,
    /// Total input: uncached + cache read + cache write (never output).
    pub total_input: i64,
    /// Window, when known.
    pub window: Option<i64>,
    /// total_input / window in percent, when the window is known.
    pub pct: Option<f64>,
    /// Whether this request follows a compaction.
    pub compaction: bool,
}

/// A fill reading (one request).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Fill {
    /// `request_id`.
    pub request_id: Option<String>,
    /// Index in the series (0-based).
    pub index: usize,
    /// Unix ms.
    pub t_ms: i64,
    /// Model.
    pub model: String,
    /// Total input (LLM tokens).
    pub tokens: i64,
    /// Window, when known.
    pub window: Option<i64>,
    /// Percent of the window, when known.
    pub pct: Option<f64>,
}

/// A compaction: total input fell sharply and stayed down.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Compaction {
    /// Index in the series of the first request after it.
    pub index: usize,
    /// Unix ms of that request.
    pub t_ms: i64,
    /// `request_id` of that request.
    pub request_id: Option<String>,
    /// Total input of the request before.
    pub before: i64,
    /// Total input of the request after.
    pub after: i64,
}

/// What reached the model (section A): per request, latest, peak, compactions, cache totals.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ModelInput {
    /// Per request, time order.
    pub series: Vec<RequestPoint>,
    /// The latest request.
    pub latest: Option<Fill>,
    /// The fullest request (by share of the window when windows are known, else by tokens).
    pub peak: Option<Fill>,
    /// Compactions, time order.
    pub compactions: Vec<Compaction>,
    /// Sums over the series.
    pub totals: LlmTotals,
}

/// Sums of the four LLM token kinds.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct LlmTotals {
    /// Requests.
    pub requests: i64,
    /// Uncached input.
    pub input: i64,
    /// Cache read.
    pub cache_read: i64,
    /// Cache write 5m.
    pub cache_write_5m: i64,
    /// Cache write 1h.
    pub cache_write_1h: i64,
    /// Output.
    pub output: i64,
    /// cache_read / total input (0..1), None without input.
    pub hit_rate: Option<f64>,
}

/// One piece in a ranked list.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct PieceOut {
    /// Source kind (see SourceShare).
    pub kind: String,
    /// Source name.
    pub name: String,
    /// CC content before.
    pub content: i64,
    /// CC content after.
    pub after: i64,
    /// Copies (in the request, or the most in one request for run lists).
    pub count: i64,
    /// Rows written for it over the run.
    pub sends: i64,
    /// Requests that carried it.
    pub requests: i64,
    /// Content the extra copies or re-sends add (see each list).
    pub extra: i64,
    /// First seen (Unix ms), when known.
    pub first_ms: Option<i64>,
    /// Requests since it was first seen, when known.
    pub age_requests: Option<i64>,
    /// A packet of it (selected request lists only).
    pub packet_id: Option<String>,
    /// Whether that packet's text is stored.
    pub stored: bool,
}

/// What is in the selected request's prompt (section B), CC content.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Prompt {
    /// The request.
    pub request_id: Option<String>,
    /// Unix ms.
    pub t_ms: Option<i64>,
    /// Pieces (copies counted).
    pub pieces: i64,
    /// CC content (copies counted: this is what the request carried).
    pub content: i64,
    /// By source.
    pub by_source: Vec<SourceShare>,
    /// Largest pieces.
    pub largest: Vec<PieceOut>,
}

/// Duplicates and stale content (section D), CC content.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Waste {
    /// In the selected request: pieces carried more than once (extra = content × (count − 1)).
    pub request_duplicates: Vec<PieceOut>,
    /// How many such pieces the selected request has (the list is capped).
    pub request_duplicate_count: i64,
    /// Content of their extra copies.
    pub request_duplicate_extra: i64,
    /// Over the run: pieces some request carried more than once (extra = content × (max copies − 1)).
    pub run_duplicate_count: i64,
    /// Pieces re-sent the most (extra = content × (sends − 1): what re-sending them cost in CC content).
    pub resent: Vec<PieceOut>,
    /// In the selected request: the oldest large tool results still there.
    pub stale: Vec<PieceOut>,
    /// Content of all old large tool results in the selected request.
    pub stale_content: i64,
}

/// A recommendation, only from a measured fact.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Recommendation {
    /// Stable key.
    pub key: String,
    /// `high` / `medium` / `low`.
    pub severity: String,
    /// What was measured.
    pub fact: String,
    /// What to do.
    pub fix: String,
}

/// The whole Context tab payload computed from grouped rows.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ContextReport {
    /// Section A (LLM tokens).
    pub model_input: ModelInput,
    /// Distinct content of the run (CC content).
    pub distinct: Distinct,
    /// Section B (CC content).
    pub prompt: Prompt,
    /// Section C strategies, most saved first, with share of the strategies' total.
    pub strategies: Vec<StrategyOut>,
    /// Section D (CC content).
    pub waste: Waste,
    /// From the facts above.
    pub recommendations: Vec<Recommendation>,
    /// The model's replies as CC scanned them (`assistant_response`): output, kept out of every prompt figure.
    pub response: ResponseContent,
}

/// Response-scan pieces of the run, CC content.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ResponseContent {
    /// Distinct pieces.
    pub pieces: i64,
    /// Their CC content, each counted once.
    pub content: i64,
}

/// One strategy with its share.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct StrategyOut {
    /// The row.
    #[serde(flatten)]
    pub row: StrategyRow,
    /// Share of the strategies' saved total, percent.
    pub pct: f64,
}

/// The name the proxy's response scan gives the model's reply (`llm_call/assistant_response`).
pub const RESPONSE_NAME: &str = "assistant_response";

/// `(kind, name)` of a piece: `llm_call/assistant_response` is the reply (`response`, not prompt); `llm_call` is conversation history; tools named `mcp__server__tool` are MCP.
pub fn source_kind(source_type: &str, source_name: &str) -> (String, String) {
    if source_name == RESPONSE_NAME && matches!(source_type, "" | "llm_call" | "history") {
        return ("response".into(), String::new());
    }
    match source_type {
        "" | "llm_call" | "history" => ("history".into(), String::new()),
        "system" => ("system".into(), String::new()),
        "mcp" => ("mcp".into(), mcp_server(source_name)),
        "tool" if source_name.starts_with("mcp__") => ("mcp".into(), mcp_server(source_name)),
        "tool" => ("tool".into(), source_name.to_string()),
        other => (other.to_string(), String::new()),
    }
}

fn mcp_server(name: &str) -> String {
    let rest = name.strip_prefix("mcp__").unwrap_or(name);
    rest.split("__").next().unwrap_or(rest).to_string()
}

fn pct(part: i64, whole: i64) -> f64 {
    if whole <= 0 {
        0.0
    } else {
        (part as f64 / whole as f64 * 1000.0).round() / 10.0
    }
}

fn shares<I: Iterator<Item = (String, String, i64, i64)>>(items: I) -> Vec<SourceShare> {
    let mut by: BTreeMap<(String, String), (i64, i64)> = BTreeMap::new();
    for (kind, name, content, n) in items {
        let e = by.entry((kind, name)).or_default();
        e.0 += content;
        e.1 += n;
    }
    let total: i64 = by.values().map(|v| v.0).sum();
    let mut out: Vec<SourceShare> = by
        .into_iter()
        .map(|((kind, name), (content, pieces))| SourceShare {
            pct: pct(content, total),
            kind,
            name,
            content,
            pieces,
        })
        .collect();
    out.sort_by(|a, b| {
        b.content
            .cmp(&a.content)
            .then_with(|| a.kind.cmp(&b.kind))
            .then_with(|| a.name.cmp(&b.name))
    });
    out
}

/// Distinct content: every piece once, and the old per-row sum for comparison.
pub fn distinct_content(pieces: &[PieceRow]) -> Distinct {
    let pos = |v: i64| v.max(0);
    let content: i64 = pieces.iter().map(|p| pos(p.content)).sum();
    let after: i64 = pieces.iter().map(|p| pos(p.after)).sum();
    Distinct {
        pieces: pieces.len() as i64,
        content,
        after,
        saved_pct: pct((content - after).max(0), content),
        rows: pieces.iter().map(|p| pos(p.sends)).sum(),
        sent_content: pieces.iter().map(|p| pos(p.content) * pos(p.sends)).sum(),
        by_source: shares(pieces.iter().map(|p| {
            let (k, n) = source_kind(&p.source_type, &p.source_name);
            (k, n, pos(p.content), 1)
        })),
    }
}

fn total_input(r: &LlmRequest) -> i64 {
    r.input.max(0) + r.cache_read.max(0) + r.cache_write.max(0)
}

fn fill_pct(tokens: i64, window: Option<i64>) -> Option<f64> {
    window
        .filter(|w| *w > 0)
        .map(|w| (tokens as f64 / w as f64 * 1000.0).round() / 10.0)
}

/// Requests after which total input fell to `COMPACTION_DROP` of the previous request (itself at least
/// `COMPACTION_MIN_PREV`) and the next `COMPACTION_LOOKAHEAD` requests stay below that level too (small
/// requests between large ones are another conversation of the same run, not a compaction).
pub fn compactions(requests: &[LlmRequest]) -> Vec<Compaction> {
    let t: Vec<i64> = requests.iter().map(total_input).collect();
    let mut out = Vec::new();
    for i in 1..t.len() {
        let prev = t[i - 1];
        let level = (prev as f64 * COMPACTION_DROP) as i64;
        if prev >= COMPACTION_MIN_PREV
            && t[i] <= level
            && t[i + 1..]
                .iter()
                .take(COMPACTION_LOOKAHEAD)
                .all(|n| *n <= level)
        {
            out.push(Compaction {
                index: i,
                t_ms: requests[i].t_ms,
                request_id: requests[i].request_id.clone(),
                before: prev,
                after: t[i],
            });
        }
    }
    out
}

/// Section A: the per-request series, latest and peak fill, compactions, token totals.
pub fn model_input(requests: &[LlmRequest]) -> ModelInput {
    let comps = compactions(requests);
    let marked: std::collections::HashSet<usize> = comps.iter().map(|c| c.index).collect();
    let series: Vec<RequestPoint> = requests
        .iter()
        .enumerate()
        .map(|(i, r)| {
            let total = total_input(r);
            let cw = r.cache_write.max(0);
            let cw1h = r.cache_write_1h.max(0).min(cw);
            RequestPoint {
                request_id: r.request_id.clone(),
                t_ms: r.t_ms,
                model: r.model.clone(),
                input: r.input.max(0),
                cache_read: r.cache_read.max(0),
                cache_write_5m: cw - cw1h,
                cache_write_1h: cw1h,
                output: r.output.max(0),
                total_input: total,
                window: r.window.filter(|w| *w > 0),
                pct: fill_pct(total, r.window),
                compaction: marked.contains(&i),
            }
        })
        .collect();
    let fill = |i: usize| {
        let p = &series[i];
        Fill {
            request_id: p.request_id.clone(),
            index: i,
            t_ms: p.t_ms,
            model: p.model.clone(),
            tokens: p.total_input,
            window: p.window,
            pct: p.pct,
        }
    };
    let any_window = series.iter().any(|p| p.pct.is_some());
    // The first of equal maxima: the request where the peak was first reached.
    let mut peak: Option<usize> = None;
    for (i, p) in series.iter().enumerate() {
        let better = match peak {
            None => true,
            Some(j) if any_window => p.pct.unwrap_or(-1.0) > series[j].pct.unwrap_or(-1.0),
            Some(j) => p.total_input > series[j].total_input,
        };
        if better {
            peak = Some(i);
        }
    }
    let sum = |f: fn(&RequestPoint) -> i64| series.iter().map(f).sum::<i64>();
    let (input, cache_read) = (sum(|p| p.input), sum(|p| p.cache_read));
    let (cw5, cw1) = (sum(|p| p.cache_write_5m), sum(|p| p.cache_write_1h));
    let all_in = input + cache_read + cw5 + cw1;
    ModelInput {
        latest: if series.is_empty() {
            None
        } else {
            Some(fill(series.len() - 1))
        },
        peak: peak.map(fill),
        compactions: comps,
        totals: LlmTotals {
            requests: series.len() as i64,
            input,
            cache_read,
            cache_write_5m: cw5,
            cache_write_1h: cw1,
            output: sum(|p| p.output),
            hit_rate: if all_in > 0 {
                Some((cache_read as f64 / all_in as f64 * 10_000.0).round() / 10_000.0)
            } else {
                None
            },
        },
        series,
    }
}

type Key = (String, String, i64, i64);

fn key_of(source_type: &str, source_name: &str, content: i64, after: i64) -> Key {
    (
        source_type.to_string(),
        source_name.to_string(),
        content,
        after,
    )
}

/// Requests in `requests` (time order) after `from_ms` and up to `to_ms`.
fn requests_between(times: &[i64], from_ms: i64, to_ms: i64) -> i64 {
    let lo = times.partition_point(|t| *t <= from_ms);
    let hi = times.partition_point(|t| *t <= to_ms);
    hi.saturating_sub(lo) as i64
}

/// The whole report.
pub fn context_report(input: &ContextInput) -> ContextReport {
    let is_response = |st: &str, sn: &str| source_kind(st, sn).0 == "response";
    let (response, prompt_pieces): (Vec<PieceRow>, Vec<PieceRow>) =
        input.pieces.iter().cloned().partition(|p| is_response(&p.source_type, &p.source_name));
    let request_pieces: Vec<RequestPieceRow> = input
        .request_pieces
        .iter()
        .filter(|p| !is_response(&p.source_type, &p.source_name))
        .cloned()
        .collect();
    let input = &ContextInput { pieces: prompt_pieces, request_pieces, ..input.clone() };
    let response = ResponseContent {
        pieces: response.len() as i64,
        content: response.iter().map(|p| p.content.max(0)).sum(),
    };
    let a = model_input(&input.requests);
    let distinct = distinct_content(&input.pieces);
    let run: BTreeMap<Key, &PieceRow> = input
        .pieces
        .iter()
        .map(|p| {
            (
                key_of(&p.source_type, &p.source_name, p.content, p.after),
                p,
            )
        })
        .collect();
    let mut times: Vec<i64> = input.requests.iter().map(|r| r.t_ms).collect();
    times.sort_unstable();
    let at = input.request_ms;

    let piece_out = |p: &RequestPieceRow, extra: i64| {
        let (kind, name) = (
            source_kind(&p.source_type, &p.source_name).0,
            p.source_name.clone(),
        );
        let r = run.get(&key_of(&p.source_type, &p.source_name, p.content, p.after));
        let first = r.map(|r| r.first_ms);
        PieceOut {
            kind,
            name,
            content: p.content.max(0),
            after: p.after.max(0),
            count: p.count.max(0),
            sends: r.map_or(0, |r| r.sends),
            requests: r.map_or(0, |r| r.requests),
            extra,
            first_ms: first,
            age_requests: match (first, at) {
                (Some(f), Some(t)) => Some(requests_between(&times, f, t)),
                _ => None,
            },
            packet_id: p.packet_id.clone(),
            stored: p.stored,
        }
    };

    // B: the selected request.
    let rp = &input.request_pieces;
    let mut largest: Vec<&RequestPieceRow> = rp.iter().collect();
    largest.sort_by(|x, y| {
        y.content
            .cmp(&x.content)
            .then_with(|| x.source_name.cmp(&y.source_name))
    });
    let prompt = Prompt {
        request_id: input.request_id.clone(),
        t_ms: at,
        pieces: rp.iter().map(|p| p.count.max(0)).sum(),
        content: rp.iter().map(|p| p.content.max(0) * p.count.max(0)).sum(),
        by_source: shares(rp.iter().map(|p| {
            let (k, n) = source_kind(&p.source_type, &p.source_name);
            (k, n, p.content.max(0) * p.count.max(0), p.count.max(0))
        })),
        largest: largest
            .iter()
            .take(TOP_N)
            .map(|p| piece_out(p, 0))
            .collect(),
    };

    // D: duplicates in the request, over the run, re-sends, stale tool results.
    let mut dups: Vec<PieceOut> = rp
        .iter()
        .filter(|p| p.count > 1 && p.content >= MIN_DUPLICATE_CONTENT)
        .map(|p| piece_out(p, p.content * (p.count - 1)))
        .collect();
    dups.sort_by(|x, y| y.extra.cmp(&x.extra).then_with(|| x.name.cmp(&y.name)));
    let request_duplicate_extra = dups.iter().map(|d| d.extra).sum();
    let request_duplicate_count = dups.len() as i64;
    dups.truncate(TOP_N);
    let run_duplicate_count = input
        .pieces
        .iter()
        .filter(|p| p.max_in_request > 1 && p.content >= MIN_DUPLICATE_CONTENT)
        .count() as i64;
    let mut resent: Vec<PieceOut> = input
        .pieces
        .iter()
        .filter(|p| p.sends > 1)
        .map(|p| {
            let (kind, name) = (
                source_kind(&p.source_type, &p.source_name).0,
                p.source_name.clone(),
            );
            PieceOut {
                kind,
                name,
                content: p.content.max(0),
                after: p.after.max(0),
                count: p.max_in_request,
                sends: p.sends,
                requests: p.requests,
                extra: p.content.max(0) * (p.sends - 1),
                first_ms: Some(p.first_ms),
                age_requests: None,
                packet_id: None,
                stored: false,
            }
        })
        .collect();
    resent.sort_by(|x, y| y.extra.cmp(&x.extra).then_with(|| x.name.cmp(&y.name)));
    resent.truncate(TOP_N);
    let mut stale: Vec<PieceOut> = rp
        .iter()
        .filter(|p| {
            matches!(p.source_type.as_str(), "tool" | "mcp") && p.content >= MIN_STALE_CONTENT
        })
        .map(|p| piece_out(p, 0))
        .filter(|p| p.age_requests.is_some_and(|a| a >= STALE_AFTER_REQUESTS))
        .collect();
    stale.sort_by(|x, y| {
        x.first_ms
            .cmp(&y.first_ms)
            .then_with(|| y.content.cmp(&x.content))
    });
    let stale_content = stale.iter().map(|p| p.content * p.count.max(1)).sum();
    stale.truncate(TOP_N);
    let waste = Waste {
        request_duplicates: dups,
        request_duplicate_count,
        request_duplicate_extra,
        run_duplicate_count,
        resent,
        stale,
        stale_content,
    };

    // C: strategies.
    let total_saved: i64 = input.strategies.iter().map(|s| s.saved.max(0)).sum();
    let mut strategies: Vec<StrategyOut> = input
        .strategies
        .iter()
        .map(|s| StrategyOut {
            pct: pct(s.saved.max(0), total_saved),
            row: s.clone(),
        })
        .collect();
    strategies.sort_by(|x, y| {
        y.row
            .saved
            .cmp(&x.row.saved)
            .then_with(|| x.row.component.cmp(&y.row.component))
    });

    let recommendations = recommend(&a, &waste);
    ContextReport {
        model_input: a,
        distinct,
        prompt,
        strategies,
        waste,
        recommendations,
        response,
    }
}

fn tok(n: i64) -> String {
    let s = n.abs().to_string();
    let mut out = String::new();
    for (i, c) in s.chars().enumerate() {
        if i > 0 && (s.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(c);
    }
    if n < 0 {
        format!("-{out}")
    } else {
        out
    }
}

/// Recommendations from measured facts only: window fill, duplicates in the prompt, old large tool results.
pub fn recommend(a: &ModelInput, w: &Waste) -> Vec<Recommendation> {
    let mut out = Vec::new();
    if let Some(p) = a
        .peak
        .as_ref()
        .filter(|p| p.pct.is_some_and(|v| v >= HIGH_FILL_PCT))
    {
        let compacted = a.compactions.iter().any(|c| c.index > p.index);
        out.push(Recommendation {
            key: "peak_fill".into(),
            severity: if p.pct.unwrap_or(0.0) >= 95.0 { "high" } else { "medium" }.into(),
            fact: format!(
                "Request {} reached {}% of the context window ({} of {} tokens){}.",
                p.index + 1,
                p.pct.unwrap_or(0.0),
                tok(p.tokens),
                tok(p.window.unwrap_or(0)),
                if compacted { "; a compaction followed" } else { "" }
            ),
            fix: "Compact (/compact) or start a fresh session at a natural break before the window fills; a full \
                  window forces an automatic compaction at a moment you do not choose."
                .into(),
        });
    }
    if let Some(l) = a
        .latest
        .as_ref()
        .filter(|l| l.pct.is_some_and(|v| v >= HIGH_FILL_PCT))
    {
        if a.peak.as_ref().map(|p| p.index) != Some(l.index) {
            out.push(Recommendation {
                key: "latest_fill".into(),
                severity: "medium".into(),
                fact: format!("The latest request uses {}% of the context window ({} tokens).", l.pct.unwrap_or(0.0), tok(l.tokens)),
                fix: "The next turns will push it fuller: compact or hand off to a fresh session now.".into(),
            });
        }
    }
    if w.request_duplicate_count > 0 && w.request_duplicate_extra >= 2_000 {
        out.push(Recommendation {
            key: "duplicates".into(),
            severity: "low".into(),
            fact: format!(
                "The selected request carries {} piece(s) more than once ({} CC content in extra copies; same source, \
                 name and size).",
                w.request_duplicate_count,
                tok(w.request_duplicate_extra)
            ),
            fix: "Avoid re-reading the same file or re-running the same command; refer back to the earlier result.".into(),
        });
    }
    if w.stale_content >= 20_000 {
        out.push(Recommendation {
            key: "stale_tool_results".into(),
            severity: "low".into(),
            fact: format!(
                "Tool results first sent {}+ requests ago still make up {} CC content of the selected request.",
                STALE_AFTER_REQUESTS,
                tok(w.stale_content)
            ),
            fix: "Old tool output is re-sent on every request. Compact, or start a new session once that output is no \
                  longer needed."
                .into(),
        });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn piece(st: &str, sn: &str, content: i64, sends: i64, max: i64, first: i64) -> PieceRow {
        PieceRow {
            source_type: st.into(),
            source_name: sn.into(),
            content,
            after: content,
            sends,
            requests: sends / max.max(1),
            max_in_request: max,
            first_ms: first,
            last_ms: first,
        }
    }

    fn req(t: i64, total: i64, window: Option<i64>) -> LlmRequest {
        LlmRequest {
            request_id: Some(format!("r{t}")),
            t_ms: t,
            model: "m".into(),
            input: 10,
            cache_read: total - 30,
            cache_write: 20,
            cache_write_1h: 5,
            output: 7,
            window,
        }
    }

    fn rpiece(st: &str, sn: &str, content: i64, count: i64) -> RequestPieceRow {
        RequestPieceRow {
            source_type: st.into(),
            source_name: sn.into(),
            content,
            after: content,
            count,
            packet_id: Some(format!("p-{sn}-{content}")),
            stored: false,
        }
    }

    #[test]
    fn distinct_counts_each_piece_once_not_once_per_request() {
        // A 22,843 system prompt re-sent on 159 requests and a 1,000 tool result on 3.
        let pieces = vec![
            piece("system", "system", 22_843, 159, 1, 0),
            piece("tool", "Read", 1_000, 3, 1, 0),
        ];
        let d = distinct_content(&pieces);
        assert_eq!((d.pieces, d.content, d.rows), (2, 23_843, 162));
        assert_eq!(d.sent_content, 22_843 * 159 + 3_000);
        assert_eq!(d.saved_pct, 0.0);
        let mut shrunk = pieces[1].clone();
        shrunk.after = 250;
        assert_eq!(distinct_content(&[shrunk]).saved_pct, 75.0);
        assert_eq!(d.by_source[0].kind, "system");
        assert_eq!(d.by_source[1].name, "Read");
        assert_eq!(d.by_source[0].pct + d.by_source[1].pct, 100.0);
    }

    #[test]
    fn source_kinds_label_history_tools_and_mcp() {
        assert_eq!(
            source_kind("llm_call", "user"),
            ("history".into(), String::new())
        );
        assert_eq!(source_kind("tool", "Bash"), ("tool".into(), "Bash".into()));
        assert_eq!(
            source_kind("tool", "mcp__claude_ai_Gamma__generate"),
            ("mcp".into(), "claude_ai_Gamma".into())
        );
        assert_eq!(
            source_kind("mcp", "github"),
            ("mcp".into(), "github".into())
        );
        assert_eq!(source_kind("system", "system").0, "system");
        assert_eq!(source_kind("rag", "docs").0, "rag");
        assert_eq!(source_kind("llm_call", "assistant_response").0, "response");
        assert_eq!(source_kind("tool", "assistant_response").0, "tool");
    }

    #[test]
    fn peak_latest_and_compactions() {
        let w = Some(1_000_000);
        let reqs = vec![
            req(1, 100_000, w),
            req(2, 903_000, w),
            req(3, 108_000, w), // side call: the next request is large again
            req(4, 897_000, w),
            req(5, 967_947, w),
            req(6, 126_438, w), // compaction: stays low
            req(7, 130_000, w),
            req(8, 500_000, w),
        ];
        let a = model_input(&reqs);
        let peak = a.peak.unwrap();
        assert_eq!(
            (peak.index, peak.tokens, peak.pct),
            (4, 967_947, Some(96.8))
        );
        let latest = a.latest.unwrap();
        assert_eq!((latest.index, latest.pct), (7, Some(50.0)));
        assert_eq!(a.compactions.len(), 1);
        assert_eq!(
            (a.compactions[0].index, a.compactions[0].before),
            (5, 967_947)
        );
        assert!(a.series[5].compaction && !a.series[2].compaction);
        assert_eq!(a.series[0].cache_write_5m + a.series[0].cache_write_1h, 20);
        assert_eq!(a.totals.requests, 8);
        assert!(a.totals.hit_rate.unwrap() > 0.99);
    }

    #[test]
    fn an_interleaved_side_conversation_is_not_a_compaction() {
        let w = Some(1_000_000);
        // 900k conversation, then three small requests of another conversation, then the 900k one again.
        let mut reqs = vec![
            req(1, 900_000, w),
            req(2, 108_000, w),
            req(3, 109_000, w),
            req(4, 110_000, w),
        ];
        reqs.push(req(5, 901_000, w));
        assert!(compactions(&reqs).is_empty());
        // The large one only comes back after the lookahead: still not a compaction while it is in range.
        let mut late: Vec<LlmRequest> = vec![req(0, 900_000, w)];
        late.extend((1..=50).map(|t| req(t, 120_000, w)));
        late.push(req(51, 902_000, w));
        assert!(compactions(&late).is_empty());
    }

    #[test]
    fn compaction_at_the_last_request_and_none_for_small_runs() {
        let reqs = vec![req(1, 60_000, None), req(2, 10_000, None)];
        assert_eq!(compactions(&reqs).len(), 1);
        let small = vec![req(1, 40_000, None), req(2, 1_000, None)];
        assert!(compactions(&small).is_empty());
    }

    #[test]
    fn unknown_window_peaks_by_tokens_and_has_no_pct() {
        let a = model_input(&[
            req(1, 5_000, None),
            req(2, 9_000, None),
            req(3, 7_000, None),
        ]);
        let p = a.peak.unwrap();
        assert_eq!((p.index, p.pct), (1, None));
        assert!(model_input(&[]).latest.is_none());
    }

    #[test]
    fn report_prompt_duplicates_stale_and_recommendations() {
        let mut reqs: Vec<LlmRequest> =
            (1..=60).map(|t| req(t, 850_000, Some(1_000_000))).collect();
        reqs.push(req(61, 900_000, Some(1_000_000)));
        let input = ContextInput {
            pieces: vec![
                piece("tool", "Read", 30_000, 60, 1, 0), // first seen before every request
                piece("system", "system", 450, 300, 6, 0),
                piece("tool", "Bash", 3, 50, 4, 0),
                piece("llm_call", "user", 500, 10, 1, 55),
            ],
            request_pieces: vec![
                rpiece("tool", "Read", 30_000, 1),
                rpiece("system", "system", 450, 6),
                rpiece("tool", "Bash", 3, 4), // too small to call a duplicate
                rpiece("llm_call", "user", 500, 1),
            ],
            request_id: Some("r61".into()),
            request_ms: Some(61),
            requests: reqs,
            strategies: vec![
                StrategyRow {
                    component: "dedup".into(),
                    changed: 2,
                    saved: 100,
                    ..Default::default()
                },
                StrategyRow {
                    component: "html_extract".into(),
                    changed: 5,
                    saved: 300,
                    ..Default::default()
                },
            ],
        };
        let r = context_report(&input);
        assert_eq!(r.prompt.content, 30_000 + 450 * 6 + 12 + 500);
        assert_eq!(r.prompt.largest[0].name, "Read");
        assert_eq!(
            r.prompt
                .by_source
                .iter()
                .find(|s| s.kind == "history")
                .unwrap()
                .pieces,
            1
        );
        assert_eq!(r.waste.request_duplicate_count, 1);
        assert_eq!(r.waste.request_duplicate_extra, 450 * 5);
        assert_eq!(r.waste.run_duplicate_count, 1);
        assert_eq!(r.waste.resent[0].name, "Read");
        assert_eq!(r.waste.resent[0].extra, 30_000 * 59);
        assert_eq!(r.waste.stale.len(), 1);
        assert_eq!(r.waste.stale[0].age_requests, Some(61));
        assert_eq!(
            r.prompt
                .largest
                .iter()
                .find(|p| p.name == "user")
                .unwrap()
                .age_requests,
            Some(6)
        );
        assert_eq!(r.strategies[0].row.component, "html_extract");
        assert_eq!(r.strategies[0].pct, 75.0);
        let keys: Vec<&str> = r.recommendations.iter().map(|x| x.key.as_str()).collect();
        assert_eq!(keys, vec!["peak_fill", "duplicates", "stale_tool_results"]);
        assert_eq!(r.recommendations[0].severity, "medium");
    }

    #[test]
    fn no_facts_no_recommendations() {
        let input = ContextInput {
            pieces: vec![],
            request_pieces: vec![],
            request_id: None,
            request_ms: None,
            requests: vec![req(1, 10_000, Some(1_000_000))],
            strategies: vec![],
        };
        let r = context_report(&input);
        assert!(r.recommendations.is_empty());
        assert_eq!(r.distinct.content, 0);
        assert!(r.waste.stale.is_empty());
    }

    #[test]
    fn the_response_scan_is_kept_out_of_the_prompt() {
        let input = ContextInput {
            pieces: vec![piece("llm_call", "assistant_response", 70, 98, 98, 0), piece("tool", "Bash", 114, 1, 1, 0)],
            request_pieces: vec![rpiece("llm_call", "assistant_response", 70, 98), rpiece("tool", "Bash", 114, 1)],
            request_id: Some("r".into()),
            request_ms: Some(1),
            requests: vec![],
            strategies: vec![],
        };
        let r = context_report(&input);
        assert_eq!((r.distinct.pieces, r.distinct.content), (1, 114));
        assert_eq!((r.response.pieces, r.response.content), (1, 70));
        assert_eq!((r.prompt.pieces, r.prompt.content), (1, 114));
        assert_eq!(r.waste.request_duplicate_count, 0);
        assert!(r.waste.resent.is_empty());
    }

    #[test]
    fn thousands_separator() {
        assert_eq!(tok(967_947), "967,947");
        assert_eq!(tok(12), "12");
        assert_eq!(tok(-1_000), "-1,000");
    }
}
