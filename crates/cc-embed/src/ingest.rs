//! The check of a batch of records an embedded host uploads (plan EM16–EM18): `check(batch, facts)`.
//!
//! `facts` are what the control plane proved from the presented credentials, never what the host says: `org`,
//! `workspace`, `principal` (the runtime's own) and `chain` (the runtime's chain, `principal` first), plus
//! `user_chain` when the upload also presented the person's token (`X-CC-User-Token`; that chain ends with the
//! runtime principal). Every accepted row is bound to them.
//!
//! The batch is a JSON array of records `{"kind", ...}`, at most [`MAX_BATCH_BYTES`] and [`MAX_BATCH_ROWS`] (else the
//! whole batch is refused `batch_too_large`). Each record is checked on its own, in this order, and either accepted or
//! refused with its index and one code:
//!
//! 1. not an object, or no known `kind` ([`KINDS`]) -> `unknown_kind`;
//! 2. scope claims: `org`, `workspace` must equal the facts; `chain` must equal `chain` or `user_chain`; `principal`
//!    must equal the chosen chain's origin; anything else (or a mistyped claim) -> `record_scope_mismatch`;
//! 3. a field outside the kind's allow-list -> `field_not_allowed` (no cost figure, no text, no free-form detail);
//! 4. usage without `model`, `input_tokens` or `output_tokens` -> `usage_incomplete`; another kind missing a
//!    required field -> `missing_field`;
//! 5. a value of the wrong type or shape -> `invalid_field`. Ids are 1..=128 bytes of `[A-Za-z0-9_.:-]` (principals
//!    may also hold `@`: they are user names); labels
//!    (rule ids, reasons, actions) at most 128 bytes, no control character, no leading, trailing or repeated
//!    whitespace; models `[A-Za-z0-9_.:/@+-]`, 1..=128 bytes; counts integers in `0..=10^12`. A string with content's
//!    shape (long, multi-line, whitespace runs) never fits any of them.
//! 6. a decision summary that does not parse as the canonical decision JSON (or names another principal or
//!    workspace in `identify`) -> `invalid_summary` (`record_scope_mismatch` for the names).
//!
//! An accepted row is the record with the scope set from the facts (`org`, `workspace`, `principal` = the chosen
//! chain's origin, `chain`), `index`, run ids namespaced as `ws:<workspace>/<run id>` (so a host can never append to
//! another workspace's run) and a decision summary replaced by its canonical text (`cc_telemetry` re-builds it).
//! Usage rows carry token counts only: the server prices them itself (EM15).
use crate::bundle::ContentMode;
use cc_safety::SafetyScanner;
use cc_telemetry::decision::decision_summary;
use std::sync::LazyLock;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};

/// The largest batch, in bytes of JSON text.
pub const MAX_BATCH_BYTES: usize = 1024 * 1024;
/// The most records in one batch.
pub const MAX_BATCH_ROWS: usize = 2_000;
/// The longest id, label or model, in bytes.
pub const MAX_ID_BYTES: usize = 128;
/// The largest count.
pub const MAX_COUNT: u64 = 1_000_000_000_000;
/// The latest timestamp (ms): 9999-12-31 23:59:59.999 UTC.
pub const MAX_TS_MS: u64 = 253_402_300_799_999;
/// The longest delegation chain.
pub const MAX_CHAIN: usize = 8;
/// The most entries in one list or count map of a record.
pub const MAX_LIST: usize = 4_096;

/// The record kinds an embedded host may upload.
pub const KINDS: [&str; 11] = [
    "run_begin",
    "run_end",
    "usage",
    "decision",
    "step",
    "tool_decision",
    "event",
    "outcomes",
    "run_state",
    "exec",
    "content",
];

/// The longest text of one `content` record, in bytes.
pub const MAX_CONTENT_BYTES: usize = 32 * 1024;

static SCANNER: LazyLock<SafetyScanner> = LazyLock::new(SafetyScanner::new);

/// The facts the control plane proved for one upload.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub struct Facts {
    /// The credential's org.
    pub org: String,
    /// The credential's workspace.
    pub workspace: String,
    /// The runtime's own principal.
    pub principal: String,
    /// The runtime's chain (`principal` first).
    pub chain: Vec<String>,
    /// The person's chain when the upload presented the person's token (ends with `principal`).
    #[serde(default)]
    pub user_chain: Option<Vec<String>>,
    /// Content storage is on for this workspace, as the control plane resolves it NOW (never the host's bundle).
    /// Absent: off.
    #[serde(default)]
    pub content_store: bool,
    /// The privacy mode the control plane resolved. Absent: Standard (with `content_store` false nothing is taken).
    #[serde(default)]
    pub content_mode: ContentMode,
}

/// One refused record.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Refused {
    /// Its index in the batch.
    pub index: usize,
    /// Why (a fixed code).
    pub code: &'static str,
}

/// The answer of [`check`].
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct IngestAnswer {
    /// The accepted rows, in batch order, bound to the facts.
    pub accepted: Vec<Value>,
    /// The refused records, in batch order.
    pub refused: Vec<Refused>,
}

/// What a field holds.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Ty {
    Id,
    /// An id namespaced by workspace on output.
    RunId,
    Label,
    Model,
    Count,
    Ts,
    Bool,
    Enum(&'static [&'static str]),
    /// 0..[`MAX_CHAIN`].
    Link,
    Summary,
    /// `{label: count}`.
    Counts,
    /// A whole number 0..=100.
    Pct,
    /// `{pending, in_progress, completed, other}` counts and nothing else: a plan's status tally. Any other key (a
    /// todo title is a label too) is refused, so no item text can ride in the keys.
    PlanCounts,
    /// `{id: count}`, at most 32 entries, keys ids (a step's numeric facts): no label-shaped key, no string value.
    Facts,
    /// A list of 1..=max distinct-or-repeated ids; repeats are dropped on output.
    IdList(usize),
    /// The one free-text field of the embedded upload (`content`): at most [`MAX_CONTENT_BYTES`], no control character
    /// but newline, tab and carriage return.
    Text,
}

/// (name, type, required)
type Spec = &'static [(&'static str, Ty, bool)];

const FAMILIES: &[&str] = &["anthropic", "openai", "bedrock", "gemini", "cohere"];

const RUN_BEGIN: Spec = &[
    ("run_id", Ty::RunId, true),
    ("ts", Ty::Ts, true),
    ("parent_run_id", Ty::RunId, false),
    ("project", Ty::Id, false),
    ("conversation", Ty::Id, false),
    ("client", Ty::Label, false),
    // the agent framework that produced the run (an adopter id); the dashboard tags the run `framework:<id>`
    ("framework", Ty::Label, false),
];
const RUN_END: Spec = &[
    ("run_id", Ty::RunId, true),
    ("ts", Ty::Ts, true),
    ("outcome", Ty::Label, true),
    ("requests", Ty::Count, false),
];
const USAGE: Spec = &[
    ("request_id", Ty::Id, true),
    ("ts", Ty::Ts, true),
    ("model", Ty::Model, true),
    ("input_tokens", Ty::Count, true),
    ("output_tokens", Ty::Count, true),
    ("cache_read_tokens", Ty::Count, false),
    ("cache_write_tokens", Ty::Count, false),
    ("cache_write_1h_tokens", Ty::Count, false),
    ("lease_id", Ty::Id, false),
    ("run_id", Ty::RunId, false),
    ("family", Ty::Enum(FAMILIES), false),
    ("partial", Ty::Bool, false),
];
/// The content-free agent record of an embedded run (plan decision 24): ids, one label (the sub-agent type), counts and
/// a bool. No other string is accepted; plan item titles never fit (`PlanCounts` has four fixed keys).
const AGENT: Spec = &[
    ("run_id", Ty::RunId, true),
    ("ts", Ty::Ts, true),
    ("parent_run_id", Ty::RunId, false),
    ("subagent_type", Ty::Label, false),
    ("plan", Ty::PlanCounts, false),
    ("replans", Ty::Count, false),
    ("spawns", Ty::Count, false),
    ("depth", Ty::Count, false),
    ("tool_errors", Ty::Count, false),
    ("retries", Ty::Count, false),
    ("turns", Ty::Count, false),
    ("planned", Ty::Bool, false),
];
/// The score of one prompt on one dimension: a number and a label, keyed by run and turn. Never the prompt (plan
/// decision 25): no text field exists, and a string in `score` or an unknown key is refused. `clarity` is not a
/// dimension here: it is an LLM judge's score and nothing embedded produces it (AP25), so it is refused.
const PROMPT_SCORE: Spec = &[
    ("run_id", Ty::RunId, true),
    ("ts", Ty::Ts, true),
    ("turn_seq", Ty::Count, true),
    ("dimension", Ty::Enum(&["cost_cache", "compressibility"]), true),
    ("score", Ty::Pct, true),
];
const DECISION: Spec = &[
    ("request_id", Ty::Id, true),
    ("ts", Ty::Ts, true),
    ("summary", Ty::Summary, true),
    ("run_id", Ty::RunId, false),
];
const STEP: Spec = &[
    ("request_id", Ty::Id, true),
    ("ts", Ty::Ts, true),
    ("component", Ty::Label, true),
    ("action", Ty::Label, true),
    ("duration_us", Ty::Count, false),
    ("tokens_before", Ty::Count, false),
    ("tokens_after", Ty::Count, false),
    ("run_id", Ty::RunId, false),
    ("facts", Ty::Facts, false),
];
const TOOL_DECISION: Spec = &[
    ("request_id", Ty::Id, true),
    ("ts", Ty::Ts, true),
    ("key", Ty::Id, true),
    ("outcome", Ty::Enum(&["allowed", "withheld", "unregistered", "replaced"]), true),
    ("reason", Ty::Label, true),
    ("direction", Ty::Enum(&["request", "reply", "stream", "execute"]), true),
    ("asset_id", Ty::Id, false),
    ("chain_failed", Ty::Link, false),
    ("policy_version", Ty::Count, false),
    ("run_id", Ty::RunId, false),
    // the application use list (observe): the reason `enforce` would withhold for; and the registered agent
    ("would_deny", Ty::Label, false),
    ("agent", Ty::Id, false),
];
const EVENT: Spec = &[
    ("ts", Ty::Ts, true),
    ("family", Ty::Enum(&["guard", "budget", "moderation"]), true),
    ("action", Ty::Label, true),
    ("request_id", Ty::Id, false),
    ("rule_id", Ty::Label, false),
    ("category", Ty::Label, false),
    ("severity", Ty::Label, false),
    ("count", Ty::Count, false),
    ("run_id", Ty::RunId, false),
];
/// One run-state fact (`cc/run-state-event/v1`, ops slice O4): ids, enums, counts and times only. The contract's
/// `kind` is `event` here (the record's `kind` is `run_state`). No content field exists (no prompt, command, error
/// text or title); `correlation` is not accepted.
const RUN_STATE: Spec = &[
    ("run_id", Ty::RunId, true),
    ("ts", Ty::Ts, true),
    ("event", Ty::Enum(&["activity_start", "activity_end", "wait_start", "wait_end", "heartbeat", "progress", "terminal"]), true),
    ("source", Ty::Enum(&["embed", "host_hook", "a2a", "mcp_gateway", "proxy", "debug"]), true),
    ("seq", Ty::Count, true),
    ("basis", Ty::Enum(&["observed", "inferred"]), true),
    ("parent_run_id", Ty::RunId, false),
    ("epoch", Ty::Id, false),
    ("activity", Ty::Enum(&["model", "tool", "subagent"]), false),
    ("activity_id", Ty::Id, false),
    ("tool", Ty::Id, false),
    ("wait", Ty::Enum(&["user", "approval", "child", "capacity"]), false),
    ("wait_ref", Ty::Id, false),
    ("outcome", Ty::Enum(&["completed", "failed", "cancelled"]), false),
    ("progress_units", Ty::Count, false),
];
/// One execution lifecycle fact (`exec`, embedded auto-instrumentation): ids, enums, counts and short labels only. A stable
/// `event_id` makes the upload idempotent. Parentage is only what the host states (`parent_exec_id`, `links`); no tool
/// arguments, results, prompts or error text have a field. `exec_id`s are scoped by the stored row's workspace, not renamed.
const EXEC: Spec = &[
    ("v", Ty::Count, true),
    ("event_id", Ty::Id, true),
    ("run_id", Ty::RunId, true),
    ("ts", Ty::Ts, true),
    ("exec_id", Ty::Id, true),
    ("type", Ty::Enum(&["workflow", "team", "agent", "model_call", "tool", "approval", "custom"]), true),
    ("phase", Ty::Enum(&["started", "running", "waiting", "succeeded", "failed", "cancelled", "timed_out", "incomplete",
        "denied", "requested", "approved", "rejected", "resumed", "expired"]), true),
    ("parent_exec_id", Ty::Id, false),
    ("links", Ty::IdList(16), false),
    ("label", Ty::Label, false),
    ("op_id", Ty::Id, false),
    ("attempt", Ty::Count, false),
    ("retry_layer", Ty::Enum(&["sdk", "tool", "workflow"]), false),
    ("retry_reason", Ty::Label, false),
    ("backoff_ms", Ty::Count, false),
    ("error_class", Ty::Label, false),
    ("duration_ms", Ty::Count, false),
    ("request_id", Ty::Id, false),
    ("policy_request_id", Ty::Id, false),
    ("tool", Ty::Id, false),
    ("basis", Ty::Enum(&["observed", "explicit"]), false),
    ("decision_verified", Ty::Bool, false),
];
/// One captured, already redacted text of a call (embedded content capture, spec 2026-11-21): accepted only when the
/// control plane's own facts say content storage is on and the mode is not Sealed, only if no secret is found in it, and
/// with PII replaced again here. The only kind with a text field.
const CONTENT: Spec = &[
    ("request_id", Ty::Id, true),
    ("ts", Ty::Ts, true),
    ("seq", Ty::Count, true),
    ("role", Ty::Enum(&["system", "user", "assistant", "tool"]), true),
    ("text", Ty::Text, true),
    ("run_id", Ty::RunId, false),
    ("slot", Ty::Label, false),
    ("truncated", Ty::Bool, false),
];
const OUTCOMES: Spec = &[("minute", Ty::Count, true), ("counts", Ty::Counts, true)];

fn spec_of(kind: &str) -> Option<Spec> {
    Some(match kind {
        "run_begin" => RUN_BEGIN,
        "run_end" => RUN_END,
        "usage" => USAGE,
        "decision" => DECISION,
        "step" => STEP,
        "tool_decision" => TOOL_DECISION,
        "event" => EVENT,
        "outcomes" => OUTCOMES,
        "agent" => AGENT,
        "prompt_score" => PROMPT_SCORE,
        "run_state" => RUN_STATE,
        "exec" => EXEC,
        "content" => CONTENT,
        _ => return None,
    })
}

const SCOPE_KEYS: [&str; 4] = ["org", "workspace", "principal", "chain"];

/// Whether `s` is an id: 1..=128 bytes of `[A-Za-z0-9_.:-]`.
pub fn is_id(s: &str) -> bool {
    (1..=MAX_ID_BYTES).contains(&s.len())
        && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
}

/// Whether `s` is a principal id: a user name (the control plane's `USERNAME_RE`, an email or UPN keeps its `@`) or
/// an id, so 1..=128 bytes of `[A-Za-z0-9_.:@-]`.
pub fn is_principal(s: &str) -> bool {
    (1..=MAX_ID_BYTES).contains(&s.len())
        && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'@' | b'-'))
}

/// Whether `s` is a label: 1..=128 bytes, no control character, no leading, trailing or repeated whitespace.
pub fn is_label(s: &str) -> bool {
    if !(1..=MAX_ID_BYTES).contains(&s.len()) || s.starts_with(char::is_whitespace) || s.ends_with(char::is_whitespace) {
        return false;
    }
    let mut prev_ws = false;
    for c in s.chars() {
        if c.is_control() {
            return false;
        }
        let ws = c.is_whitespace();
        if ws && prev_ws {
            return false;
        }
        prev_ws = ws;
    }
    true
}

/// Whether `s` is a model name: 1..=128 bytes of `[A-Za-z0-9_.:/@+-]`.
pub fn is_model(s: &str) -> bool {
    (1..=MAX_ID_BYTES).contains(&s.len())
        && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'/' | b'@' | b'+' | b'-'))
}

fn count(v: &Value, max: u64) -> bool {
    v.as_u64().is_some_and(|n| n <= max)
}

fn valid_chain(c: &[String]) -> bool {
    (1..=MAX_CHAIN).contains(&c.len()) && c.iter().all(|s| is_principal(s))
}

impl Facts {
    fn valid(&self) -> bool {
        is_id(&self.org)
            && is_id(&self.workspace)
            && is_principal(&self.principal)
            && valid_chain(&self.chain)
            && self.chain.first() == Some(&self.principal)
            && self.user_chain.as_ref().is_none_or(|u| {
                valid_chain(u) && u.len() >= 2 && u.last() == Some(&self.principal)
            })
    }
}

/// The scope a record is bound to: the chain it acts for (the runtime's, or the person's when it claims it).
fn scope<'a>(o: &Map<String, Value>, f: &'a Facts) -> Option<&'a [String]> {
    let same = |k: &str, want: &str| o.get(k).is_none_or(|v| v.as_str() == Some(want));
    if !same("org", &f.org) || !same("workspace", &f.workspace) {
        return None;
    }
    let chain: &[String] = match o.get("chain") {
        None => &f.chain,
        Some(Value::Array(a)) => {
            let claimed: Option<Vec<&str>> = a.iter().map(Value::as_str).collect();
            let claimed = claimed?;
            let eq = |c: &[String]| c.len() == claimed.len() && c.iter().zip(&claimed).all(|(x, y)| x == y);
            if eq(&f.chain) {
                &f.chain
            } else if f.user_chain.as_deref().is_some_and(eq) {
                f.user_chain.as_deref()?
            } else {
                return None;
            }
        }
        Some(_) => return None,
    };
    same("principal", chain.first()?).then_some(chain)
}

fn typed(v: &Value, ty: Ty) -> bool {
    match ty {
        Ty::Id | Ty::RunId => v.as_str().is_some_and(is_id),
        Ty::Label => v.as_str().is_some_and(is_label),
        Ty::Model => v.as_str().is_some_and(is_model),
        Ty::Count => count(v, MAX_COUNT),
        Ty::Ts => count(v, MAX_TS_MS),
        Ty::Bool => v.is_boolean(),
        Ty::Enum(words) => v.as_str().is_some_and(|s| words.contains(&s)),
        Ty::Link => count(v, MAX_CHAIN as u64 - 1),
        Ty::Summary => v.is_object(),
        Ty::Counts => v.as_object().is_some_and(|m| {
            m.len() <= 64 && m.iter().all(|(k, n)| is_label(k) && count(n, MAX_COUNT))
        }),
        Ty::Facts => v.as_object().is_some_and(|m| {
            m.len() <= 32 && m.iter().all(|(k, n)| is_id(k) && count(n, MAX_COUNT))
        }),
        Ty::Text => v.as_str().is_some_and(|t| {
            t.len() <= MAX_CONTENT_BYTES && t.chars().all(|c| !c.is_control() || matches!(c, '\n' | '\t' | '\r'))
        }),
        Ty::Pct => count(v, 100),
        Ty::IdList(max) => v.as_array().is_some_and(|a| a.len() <= max && a.iter().all(|x| x.as_str().is_some_and(is_id))),
        Ty::PlanCounts => v.as_object().is_some_and(|m| {
            m.iter().all(|(k, n)| matches!(k.as_str(), "pending" | "in_progress" | "completed" | "other") && count(n, MAX_COUNT))
        }),
    }
}

/// One record, or its refusal code.
fn record(v: &Value, f: &Facts) -> Result<Map<String, Value>, &'static str> {
    let o = v.as_object().ok_or("unknown_kind")?;
    let kind = o.get("kind").and_then(Value::as_str).ok_or("unknown_kind")?;
    let spec = spec_of(kind).ok_or("unknown_kind")?;
    let chain = scope(o, f).ok_or("record_scope_mismatch")?;
    if kind == "content" && !(f.content_store && f.content_mode != ContentMode::Sealed) {
        return Err("content_not_permitted"); // fail closed: off, sealed, or unknown is never stored
    }
    for k in o.keys() {
        if k != "kind" && !SCOPE_KEYS.contains(&k.as_str()) && !spec.iter().any(|(n, _, _)| n == k) {
            return Err("field_not_allowed");
        }
    }
    for (name, _, required) in spec {
        if *required && o.get(*name).is_none_or(Value::is_null) {
            let usage_part = matches!(*name, "model" | "input_tokens" | "output_tokens");
            return Err(if kind == "usage" && usage_part { "usage_incomplete" } else { "missing_field" });
        }
    }
    let principal = chain.first().ok_or("record_scope_mismatch")?;
    let mut out = Map::new();
    out.insert("kind".into(), Value::String(kind.into()));
    out.insert("org".into(), Value::String(f.org.clone()));
    out.insert("workspace".into(), Value::String(f.workspace.clone()));
    out.insert("principal".into(), Value::String(principal.clone()));
    out.insert("chain".into(), json!(chain));
    for (name, ty, _) in spec {
        let Some(x) = o.get(*name).filter(|x| !x.is_null()) else { continue };
        if !typed(x, *ty) {
            return Err("invalid_field");
        }
        let value = match ty {
            Ty::RunId => Value::String(format!("ws:{}/{}", f.workspace, x.as_str().unwrap_or_default())),
            Ty::Summary => Value::String(canonical_summary(x, &f.workspace, principal)?),
            Ty::IdList(_) => {
                let mut seen: Vec<&Value> = Vec::new();
                for id in x.as_array().into_iter().flatten() {
                    if !seen.contains(&id) {
                        seen.push(id);
                    }
                }
                json!(seen)
            }
            Ty::Text => {
                // defence in depth: the host's redaction is not trusted
                let text = x.as_str().unwrap_or_default();
                if !SCANNER.scan_pii_and_secrets(text).secrets.is_empty() {
                    return Err("content_unredacted");
                }
                Value::String(SCANNER.scan_and_redact_pii(text).0)
            }
            _ => x.clone(),
        };
        out.insert((*name).into(), value);
    }
    if kind == "exec" {
        // cross-field checks: only schema version 1; an execution is never its own parent
        if o.get("v").and_then(Value::as_u64) != Some(1) || o.get("parent_exec_id") == o.get("exec_id") && o.contains_key("parent_exec_id") {
            return Err("invalid_field");
        }
    }
    Ok(out)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Identify {
    outcome: String,
    principal: Option<String>,
    workspace: Option<String>,
    project: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct WithheldIn {
    key: String,
    reason: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ToolsIn {
    allowed: Vec<String>,
    withheld: Vec<WithheldIn>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct BudgetIn {
    action: String,
    reason: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PolicyIn {
    action: String,
    rules: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SummaryIn {
    identify: Option<Identify>,
    tools: Option<ToolsIn>,
    budget: Option<BudgetIn>,
    guard: Option<PolicyIn>,
    moderation: Option<PolicyIn>,
    forwarded: bool,
}

/// The decision summary re-built by `cc_telemetry` from its parts (so its bytes are the canonical ones), after every
/// string was checked to be a label and `identify` was checked to name this principal and workspace.
fn canonical_summary(v: &Value, workspace: &str, principal: &str) -> Result<String, &'static str> {
    const BAD: &str = "invalid_summary";
    let s: SummaryIn = serde_json::from_value(v.clone()).map_err(|_| BAD)?;
    let label = |x: &str| if is_label(x) { Ok(()) } else { Err(BAD) };
    let labels = |xs: &[String]| {
        if xs.len() > MAX_LIST {
            return Err(BAD);
        }
        xs.iter().try_for_each(|x| label(x))
    };
    let mut steps = Vec::new();
    if let Some(i) = &s.identify {
        label(&i.outcome)?;
        if i.workspace.as_deref().is_some_and(|w| w != workspace)
            || i.principal.as_deref().is_some_and(|p| p != principal)
        {
            return Err("record_scope_mismatch");
        }
        if i.project.as_deref().is_some_and(|p| !is_id(p)) {
            return Err(BAD);
        }
        steps.push(json!({"component": "identify", "action": i.outcome,
                          "detail": {"principal": i.principal, "workspace": i.workspace, "project": i.project}}));
    }
    if let Some(t) = &s.tools {
        // tool keys as the gate shows them (an invalid key is masked to a valid one there)
        let key = |x: &str| if cc_catalog::tool_key_valid(x) { Ok(()) } else { Err(BAD) };
        if t.allowed.len() > MAX_LIST || t.withheld.len() > MAX_LIST {
            return Err(BAD);
        }
        t.allowed.iter().try_for_each(|x| key(x))?;
        let mut withheld = Vec::with_capacity(t.withheld.len());
        for w in &t.withheld {
            key(&w.key)?;
            label(&w.reason)?;
            withheld.push(json!({"key": w.key, "reason": w.reason}));
        }
        steps.push(json!({"component": "tool_filter", "action": "applied",
                          "detail": {"allowed": t.allowed, "withheld": withheld}}));
    }
    if let Some(b) = &s.budget {
        label(&b.action)?;
        if let Some(r) = &b.reason {
            label(r)?;
        }
        steps.push(json!({"component": "budget", "action": b.action, "detail": {"reason": b.reason}}));
    }
    for (name, p) in [("guard", &s.guard), ("moderation", &s.moderation)] {
        if let Some(p) = p {
            label(&p.action)?;
            labels(&p.rules)?;
            steps.push(json!({"component": name, "action": p.action, "detail": {"rules": p.rules}}));
        }
    }
    if s.forwarded {
        steps.push(json!({"component": "forward", "action": "forwarded"}));
    }
    decision_summary(&Value::Array(steps).to_string()).map_err(|_| BAD)
}

/// Check one batch (JSON text: an array of records) against the facts. Errors (the whole batch refused):
/// `batch_too_large` (over [`MAX_BATCH_BYTES`] or [`MAX_BATCH_ROWS`]), `invalid_facts`, `invalid_batch` (not a JSON
/// array).
pub fn check(batch_json: &str, facts: &Facts) -> Result<IngestAnswer, &'static str> {
    if batch_json.len() > MAX_BATCH_BYTES {
        return Err("batch_too_large");
    }
    if !facts.valid() {
        return Err("invalid_facts");
    }
    let rows: Vec<Value> = serde_json::from_str(batch_json).map_err(|_| "invalid_batch")?;
    if rows.len() > MAX_BATCH_ROWS {
        return Err("batch_too_large");
    }
    let mut out = IngestAnswer { accepted: Vec::new(), refused: Vec::new() };
    for (index, r) in rows.iter().enumerate() {
        match record(r, facts) {
            Ok(mut row) => {
                row.insert("index".into(), json!(index));
                out.accepted.push(Value::Object(row));
            }
            Err(code) => out.refused.push(Refused { index, code }),
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn native_usage_families_match_runtime_records() {
        let facts = Facts { org: "org_a".into(), workspace: "ws_a".into(),
            principal: "sp_app".into(), chain: vec!["sp_app".into()], user_chain: None, ..Default::default() };
        for family in ["anthropic", "openai", "bedrock", "gemini", "cohere", "unknown"] {
            let batch = json!([{"kind": "usage", "request_id": "rq_1", "ts": 5,
                "model": "gemini-2.5-flash", "family": family,
                "input_tokens": 100, "output_tokens": 20}]).to_string();
            let answer = check(&batch, &facts).unwrap();
            if family == "unknown" {
                assert_eq!(answer.refused.len(), 1);
                assert!(answer.accepted.is_empty());
            } else {
                assert!(answer.refused.is_empty(), "{family}: {:?}", answer.refused);
                assert_eq!(answer.accepted[0]["family"], family);
            }
        }
    }

    #[test]
    fn shapes() {
        assert!(is_id("req_01:a.b-c"));
        assert!(!is_id(""));
        assert!(!is_id(&"a".repeat(129)));
        assert!(!is_id("a b"));
        assert!(!is_id("ws:a/run"));
        assert!(!is_id("alice@corp.example"));
        assert!(is_principal("alice@corp.example"));
        assert!(is_principal("sp_app"));
        assert!(!is_principal("a b"));
        assert!(!is_principal(&"a".repeat(129)));
        assert!(is_label("Block big spend"));
        assert!(!is_label("two  spaces"));
        assert!(!is_label(" lead"));
        assert!(!is_label("line\nbreak"));
        assert!(!is_label(&"x".repeat(257)));
        assert!(is_model("openai/gpt-4o-mini@2024+x"));
        assert!(!is_model("model name"));
    }

    #[test]
    fn deep_or_odd_input_never_panics() {
        let f = Facts {
            org: "org_a".into(),
            workspace: "ws_a".into(),
            principal: "sp_app".into(),
            chain: vec!["sp_app".into()],
            user_chain: None, ..Default::default()
        };
        let deep = format!("[{}{}]", "[".repeat(5000), "]".repeat(5000));
        assert!(check(&deep, &f).is_err());
        let odd = r#"[1, "x", null, {"kind": 3}, {"kind": "decision", "request_id": "r", "ts": 1, "summary": {"forwarded": "yes"}}]"#;
        let a = check(odd, &f).unwrap();
        assert_eq!(a.refused.len(), 5);
    }

    #[test]
    fn ingest_agent_record_content_free() {
        let f = Facts {
            org: "org_a".into(),
            workspace: "ws_a".into(),
            principal: "sp_app".into(),
            chain: vec!["sp_app".into()],
            user_chain: None, ..Default::default()
        };
        let ok = r#"[{"kind": "agent", "run_id": "run_1", "ts": 5, "parent_run_id": "run_0", "subagent_type": "Explore",
            "plan": {"pending": 1, "in_progress": 1, "completed": 2, "other": 0}, "replans": 1, "spawns": 2, "depth": 1,
            "tool_errors": 0, "retries": 0, "turns": 3, "planned": true}]"#;
        let a = check(ok, &f).unwrap();
        assert!(a.refused.is_empty(), "{:?}", a.refused);
        let row = &a.accepted[0];
        assert_eq!(row["run_id"], "ws:ws_a/run_1");
        assert_eq!(row["parent_run_id"], "ws:ws_a/run_0");
        assert_eq!(row["plan"]["completed"], 2);
        let refused = |rec: &str| -> &'static str {
            let a = check(&format!("[{rec}]"), &f).unwrap();
            assert!(a.accepted.is_empty(), "{rec}");
            a.refused[0].code
        };
        let base = r#""kind": "agent", "run_id": "run_1", "ts": 5"#;
        // a todo title as a plan key, a title field, a text field, a non-count value, a non-bool: all refused
        assert_eq!(refused(&format!(r#"{{{base}, "plan": {{"rotate the production token": 1}}}}"#)), "invalid_field");
        assert_eq!(refused(&format!(r#"{{{base}, "plan": {{"pending": "rotate the token"}}}}"#)), "invalid_field");
        assert_eq!(refused(&format!(r#"{{{base}, "todo_title": "rotate the token"}}"#)), "field_not_allowed");
        assert_eq!(refused(&format!(r#"{{{base}, "plan_text": "x"}}"#)), "field_not_allowed");
        assert_eq!(refused(&format!(r#"{{{base}, "spawns": "two"}}"#)), "invalid_field");
        assert_eq!(refused(&format!(r#"{{{base}, "planned": 1}}"#)), "invalid_field");
        assert_eq!(refused(&format!(r#"{{{base}, "subagent_type": "two  spaces"}}"#)), "invalid_field");
        assert_eq!(refused(r#"{"kind": "agent", "ts": 5}"#), "missing_field");
    }

    #[test]
    fn ingest_prompt_score_labels_only() {
        let f = Facts {
            org: "org_a".into(),
            workspace: "ws_a".into(),
            principal: "sp_app".into(),
            chain: vec!["sp_app".into()],
            user_chain: None, ..Default::default()
        };
        let ok = r#"[{"kind": "prompt_score", "run_id": "run_1", "ts": 5, "turn_seq": 2, "dimension": "cost_cache", "score": 87}]"#;
        let a = check(ok, &f).unwrap();
        assert!(a.refused.is_empty(), "{:?}", a.refused);
        assert_eq!(a.accepted[0]["run_id"], "ws:ws_a/run_1");
        let code = |rec: &str| -> &'static str {
            let a = check(&format!("[{rec}]"), &f).unwrap();
            assert!(a.accepted.is_empty(), "{rec}");
            a.refused[0].code
        };
        let base = r#""kind": "prompt_score", "run_id": "run_1", "ts": 5, "turn_seq": 1, "dimension": "cost_cache", "score": 50"#;
        assert_eq!(code(&format!(r#"{{{base}, "text": "fix the login bug"}}"#)), "field_not_allowed");
        assert_eq!(code(&format!(r#"{{{base}, "prompt": "x"}}"#)), "field_not_allowed");
        assert_eq!(code(&format!(r#"{{{base}, "findings": ["x"]}}"#)), "field_not_allowed");
        assert_eq!(code(r#"{"kind": "prompt_score", "run_id": "r", "ts": 1, "turn_seq": 1, "dimension": "cost_cache", "score": 101}"#), "invalid_field");
        // clarity is an LLM judge's score: nothing embedded produces it, so it is refused
        assert_eq!(code(r#"{"kind": "prompt_score", "run_id": "r", "ts": 1, "turn_seq": 1, "dimension": "clarity", "score": 50}"#), "invalid_field");
        assert_eq!(code(r#"{"kind": "prompt_score", "run_id": "r", "ts": 1, "turn_seq": 1, "dimension": "cost_cache", "score": "high"}"#), "invalid_field");
        assert_eq!(code(r#"{"kind": "prompt_score", "run_id": "r", "ts": 1, "turn_seq": 1, "dimension": "fix the login bug", "score": 5}"#), "invalid_field");
        assert_eq!(code(r#"{"kind": "prompt_score", "run_id": "r", "ts": 1, "dimension": "cost_cache", "score": 5}"#), "missing_field");
    }

    #[test]
    fn ingest_run_state_facts_only() {
        let f = Facts {
            org: "org_a".into(),
            workspace: "ws_a".into(),
            principal: "sp_app".into(),
            chain: vec!["sp_app".into()],
            user_chain: None, ..Default::default()
        };
        let ok = r#"[{"kind": "run_state", "run_id": "run_1", "ts": 5, "event": "activity_start", "source": "embed", "seq": 3,
                      "basis": "observed", "epoch": "p1", "activity": "tool", "activity_id": "tu_1", "tool": "cargo"},
                     {"kind": "run_state", "run_id": "run_1", "ts": 6, "event": "heartbeat", "source": "embed", "seq": 0, "basis": "observed"},
                     {"kind": "run_state", "run_id": "run_1", "ts": 7, "event": "wait_start", "source": "host_hook", "seq": 4,
                      "basis": "observed", "wait": "child", "wait_ref": "run_2", "parent_run_id": "run_0"},
                     {"kind": "run_state", "run_id": "run_1", "ts": 8, "event": "terminal", "source": "embed", "seq": 5, "basis": "observed", "outcome": "failed"}]"#;
        let a = check(ok, &f).unwrap();
        assert!(a.refused.is_empty(), "{:?}", a.refused);
        assert_eq!(a.accepted.len(), 4);
        assert_eq!(a.accepted[0]["run_id"], "ws:ws_a/run_1");
        let code = |rec: &str| -> &'static str {
            let a = check(&format!("[{rec}]"), &f).unwrap();
            assert!(a.accepted.is_empty(), "{rec}");
            a.refused[0].code
        };
        let base = r#""kind": "run_state", "run_id": "run_1", "ts": 5, "event": "progress", "source": "embed", "seq": 1, "basis": "observed""#;
        assert_eq!(code(&format!(r#"{{{base}, "prompt": "x"}}"#)), "field_not_allowed");
        assert_eq!(code(&format!(r#"{{{base}, "title": "x"}}"#)), "field_not_allowed");
        assert_eq!(code(&format!(r#"{{{base}, "error": "boom"}}"#)), "field_not_allowed");
        assert_eq!(code(&format!(r#"{{{base}, "tool": "rm -rf /"}}"#)), "invalid_field");
        assert_eq!(code(&format!(r#"{{{base}, "wait": "lunch"}}"#)), "invalid_field");
        assert_eq!(code(r#"{"kind": "run_state", "run_id": "r", "ts": 1, "event": "nap", "source": "embed", "seq": 1, "basis": "observed"}"#), "invalid_field");
        assert_eq!(code(r#"{"kind": "run_state", "run_id": "r", "ts": 1, "event": "progress", "source": "browser", "seq": 1, "basis": "observed"}"#), "invalid_field");
        assert_eq!(code(r#"{"kind": "run_state", "run_id": "r", "ts": 1, "event": "progress", "source": "embed", "basis": "observed"}"#), "missing_field");
        assert!(KINDS.contains(&"run_state"));
    }

    #[test]
    fn ingest_exec_accepts_lifecycle_facts() {
        let f = Facts { org: "org_a".into(), workspace: "ws_a".into(),
            principal: "sp_app".into(), chain: vec!["sp_app".into()], user_chain: None, ..Default::default() };
        let batch = json!([
            {"kind": "exec", "v": 1, "event_id": "e1", "run_id": "run_1", "ts": 1, "exec_id": "x_wf", "type": "workflow", "phase": "started"},
            {"kind": "exec", "v": 1, "event_id": "e2", "run_id": "run_1", "ts": 2, "exec_id": "x_team", "type": "team", "phase": "running", "parent_exec_id": "x_wf", "label": "Research team"},
            {"kind": "exec", "v": 1, "event_id": "e3", "run_id": "run_1", "ts": 3, "exec_id": "x_ag", "type": "agent", "phase": "succeeded", "parent_exec_id": "x_team", "links": ["x_other", "x_other", "x_third"], "duration_ms": 40},
            {"kind": "exec", "v": 1, "event_id": "e4", "run_id": "run_1", "ts": 4, "exec_id": "x_mc", "type": "model_call", "phase": "succeeded", "parent_exec_id": "x_ag", "request_id": "rq_1", "basis": "explicit"},
            {"kind": "exec", "v": 1, "event_id": "e5", "run_id": "run_1", "ts": 5, "exec_id": "x_tool", "type": "tool", "phase": "failed", "parent_exec_id": "x_ag",
             "error_class": "TimeoutError", "attempt": 1, "retry_layer": "tool", "op_id": "op_1", "retry_reason": "timeout", "backoff_ms": 200,
             "policy_request_id": "rq_9", "tool": "search"},
            {"kind": "exec", "v": 1, "event_id": "e6", "run_id": "run_1", "ts": 6, "exec_id": "x_ap", "type": "approval", "phase": "requested", "parent_exec_id": "x_tool", "decision_verified": true},
            {"kind": "exec", "v": 1, "event_id": "e7", "run_id": "run_1", "ts": 7, "exec_id": "x_c", "type": "custom", "phase": "timed_out"}
        ]).to_string();
        let a = check(&batch, &f).unwrap();
        assert!(a.refused.is_empty(), "{:?}", a.refused);
        assert_eq!(a.accepted.len(), 7);
        assert_eq!(a.accepted[0]["run_id"], "ws:ws_a/run_1");
        assert_eq!(a.accepted[2]["links"], json!(["x_other", "x_third"]));
        assert_eq!(a.accepted[4]["retry_layer"], "tool");
        assert!(KINDS.contains(&"exec"));
        assert_eq!(KINDS.len(), 11);
    }

    #[test]
    fn ingest_exec_refuses_content() {
        let f = Facts { org: "org_a".into(), workspace: "ws_a".into(),
            principal: "sp_app".into(), chain: vec!["sp_app".into()], user_chain: None, ..Default::default() };
        let code = |rec: &str| -> &'static str {
            let a = check(&format!("[{rec}]"), &f).unwrap();
            assert!(a.accepted.is_empty(), "{rec}");
            a.refused[0].code
        };
        let base = r#""kind": "exec", "v": 1, "event_id": "e1", "run_id": "r1", "ts": 1, "exec_id": "x1", "type": "tool", "phase": "failed""#;
        assert_eq!(code(&format!(r#"{{{base}, "error": "boom"}}"#)), "field_not_allowed");
        assert_eq!(code(&format!(r#"{{{base}, "args": "{{}}"}}"#)), "field_not_allowed");
        assert_eq!(code(&format!(r#"{{{base}, "prompt": "x"}}"#)), "field_not_allowed");
        assert_eq!(code(r#"{"kind": "exec", "v": 1, "event_id": "e1", "run_id": "r1", "ts": 1, "exec_id": "x1", "type": "nap", "phase": "started"}"#), "invalid_field");
        assert_eq!(code(r#"{"kind": "exec", "v": 2, "event_id": "e1", "run_id": "r1", "ts": 1, "exec_id": "x1", "type": "tool", "phase": "started"}"#), "invalid_field");
        assert_eq!(code(r#"{"kind": "exec", "v": 1, "run_id": "r1", "ts": 1, "exec_id": "x1", "type": "tool", "phase": "started"}"#), "missing_field");
        let seventeen: Vec<String> = (0..17).map(|i| format!("x{i}")).collect();
        assert_eq!(code(&format!(r#"{{{base}, "links": {}}}"#, json!(seventeen))), "invalid_field");
        assert_eq!(code(&format!(r#"{{{base}, "links": ["bad id"]}}"#)), "invalid_field");
        assert_eq!(code(&format!(r#"{{{base}, "parent_exec_id": "x1"}}"#)), "invalid_field");
    }

    #[test]
    fn ingest_step_facts_are_numbers_only() {
        let f = Facts {
            org: "org_a".into(),
            workspace: "ws_a".into(),
            principal: "sp_app".into(),
            chain: vec!["sp_app".into()],
            user_chain: None, ..Default::default()
        };
        let base = r#""kind": "step", "request_id": "r1", "ts": 5, "component": "compiler", "action": "applied", "duration_us": 120, "tokens_before": 900, "tokens_after": 400"#;
        let one = |rec: &str| check(&format!("[{{{rec}}}]"), &f).unwrap();
        let ok = one(&format!(r#"{base}, "facts": {{"items": 3, "applied": 2}}"#));
        assert!(ok.refused.is_empty(), "{:?}", ok.refused);
        assert_eq!(ok.accepted[0]["facts"]["applied"], 2);
        assert_eq!(ok.accepted[0]["duration_us"], 120);
        let code = |facts: &str| one(&format!(r#"{base}, "facts": {facts}"#)).refused[0].code;
        // a string value, free text as a key, a nested value, a float, a negative number, a non-object: all refused
        assert_eq!(code(r#"{"items": "CANARY-secret-text"}"#), "invalid_field");
        assert_eq!(code(r#"{"CANARY secret text": 1}"#), "invalid_field");
        assert_eq!(code(r#"{"items": {"a": 1}}"#), "invalid_field");
        assert_eq!(code(r#"{"items": 1.5}"#), "invalid_field");
        assert_eq!(code(r#"{"items": -1}"#), "invalid_field");
        assert_eq!(code(r#""CANARY""#), "invalid_field");
        let many: Map<String, Value> = (0..33).map(|i| (format!("k{i}"), json!(1))).collect();
        assert_eq!(code(&Value::Object(many).to_string()), "invalid_field");
        // no other kind takes facts
        let usage = one(r#""kind": "usage", "request_id": "r1", "ts": 5, "model": "m", "input_tokens": 1, "output_tokens": 1, "facts": {"a": 1}"#);
        assert_eq!(usage.refused[0].code, "field_not_allowed");
        // and nothing of a refused record is accepted
        let refused = one(&format!(r#"{base}, "facts": {{"items": "CANARY"}}"#));
        assert!(refused.accepted.is_empty() && !serde_json::to_string(&refused.accepted).unwrap().contains("CANARY"));
    }

    fn content_facts(store: bool, mode: ContentMode) -> Facts {
        Facts { org: "org_a".into(), workspace: "ws_a".into(), principal: "sp_app".into(), chain: vec!["sp_app".into()],
            user_chain: None, content_store: store, content_mode: mode }
    }

    fn content_one(f: &Facts, extra: &str) -> IngestAnswer {
        let rec = format!(r#"{{"kind": "content", "request_id": "r1", "ts": 5, "seq": 1, "role": "user", {extra}}}"#);
        check(&format!("[{rec}]"), f).unwrap()
    }

    #[test]
    fn content_is_refused_unless_the_control_plane_says_on_and_not_sealed() {
        for (store, mode) in [(false, ContentMode::Standard), (false, ContentMode::Encrypted), (true, ContentMode::Sealed), (false, ContentMode::Sealed)] {
            let a = content_one(&content_facts(store, mode), r#""text": "hello CANARY_TEXT""#);
            assert!(a.accepted.is_empty(), "{store} {mode:?}");
            assert_eq!(a.refused[0].code, "content_not_permitted");
        }
        // the default facts (an old caller) are off
        assert_eq!(content_one(&Facts { org: "org_a".into(), workspace: "ws_a".into(), principal: "sp_app".into(),
            chain: vec!["sp_app".into()], ..Default::default() }, r#""text": "x""#).refused[0].code, "content_not_permitted");
    }

    #[test]
    fn content_on_is_checked_redacted_and_bounded() {
        let f = content_facts(true, ContentMode::Standard);
        let ok = content_one(&f, r#""text": "line one\nline two", "slot": "text""#);
        assert!(ok.refused.is_empty(), "{:?}", ok.refused);
        assert_eq!(ok.accepted[0]["text"], "line one\nline two");
        // a secret the host failed to redact is refused, never stored
        let key = format!("{}{}", "AKIA", "IOSFODNN7EXAMPLE");
        let bad = content_one(&f, &format!(r#""text": "use {key} now""#));
        assert_eq!(bad.refused[0].code, "content_unredacted");
        assert!(bad.accepted.is_empty());
        // PII the host left in is replaced here
        let pii = content_one(&f, r#""text": "mail canary.person@example.com please""#);
        assert!(pii.refused.is_empty());
        assert!(!pii.accepted[0]["text"].as_str().unwrap().contains("canary.person@example.com"));
        // size, control characters, wrong types
        let big = "a".repeat(MAX_CONTENT_BYTES + 1);
        assert_eq!(content_one(&f, &format!(r#""text": "{big}""#)).refused[0].code, "invalid_field");
        assert_eq!(content_one(&f, r#""text": "a\u0000b""#).refused[0].code, "invalid_field");
        assert_eq!(content_one(&f, r#""text": 5"#).refused[0].code, "invalid_field");
    }

    #[test]
    fn no_other_kind_gains_a_text_field_when_content_is_on() {
        let f = content_facts(true, ContentMode::Standard);
        let rec = r#"[{"kind": "step", "request_id": "r1", "ts": 5, "component": "forward", "action": "passed", "text": "CANARY"}]"#;
        let a = check(rec, &f).unwrap();
        assert_eq!(a.refused[0].code, "field_not_allowed");
        let rec = r#"[{"kind": "usage", "request_id": "r1", "ts": 5, "model": "m", "input_tokens": 1, "output_tokens": 1, "text": "CANARY"}]"#;
        assert_eq!(check(rec, &f).unwrap().refused[0].code, "field_not_allowed");
    }
}
