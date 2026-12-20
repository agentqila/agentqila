//! Usage-pull connectors: read a provider's usage (and cost) aggregates on a schedule so reconciliation can run
//! without a hand-imported file. Rust decides everything here; the host (Python) only reads the clock, reads a secret
//! reference, makes the GET calls and writes rows.
//!
//! * [`plan`]: is a pull due, and which window of complete UTC days to read (first run: `backfill_days`; later runs:
//!   `lookback_days` back from the last pulled day, because providers revise recent days; today is never read, a partial
//!   day would only look like a mismatch).
//! * [`request`]: the exact GET for one request kind and page: URL, auth rule (the host reads the secret reference, the
//!   key is never carried here), fixed headers. Shapes follow the vendors' public Admin API references.
//! * [`page`]: whether a response has another page, and its cursor.
//! * [`settle`]: what one attempt's outcome means: retry with exponential backoff, honouring `Retry-After` on a 429
//!   (never sooner than the provider asked), or give up with a metadata-only reason.
//! * [`normalise`]: response pages into the cc-trust reconciliation input shape (day x model x tokens x cost); the
//!   table-driven parsers of `cc_trust::reconcile` do the reading, so a provider layout change is an alias there.
//!
//! Only aggregates are ever read: no prompt, response or file content exists in these APIs. No I/O, no clock.
use crate::egress::split;
use crate::retry::{retry_plan, Next, Outcome, Policy};
use serde_json::{json, Value};

/// The kinds of this family, in gallery order.
pub const KINDS: [&str; 2] = ["usage_pull_openai", "usage_pull_anthropic"];
/// Pages one pull may read at most per request kind (a runaway cursor ends here).
pub const MAX_PAGES: u32 = 60;
/// Days in one page (the providers' maximum for daily buckets).
pub const PAGE_DAYS: i64 = 31;
/// The most days one pull window may span.
pub const MAX_WINDOW_DAYS: i64 = 90;
/// The Anthropic API version header value (as shown in the vendor's Usage and Cost API examples).
pub const ANTHROPIC_VERSION: &str = "2026-10-21";
/// After a failed run the next try is no sooner than this (the schedule alone would wait a day).
pub const FAIL_BACKOFF_MS: i64 = 900_000;
/// A `Retry-After` longer than this is not waited for inside one pull: the run fails and the next schedule retries.
pub const MAX_RETRY_AFTER_MS: u64 = 120_000;

/// The provider word of a kind (the cc-trust spec id), its API host and the default base URL.
pub fn provider_of(kind: &str) -> Option<(&'static str, &'static str)> {
    match kind {
        "usage_pull_openai" => Some(("openai", "api.openai.com")),
        "usage_pull_anthropic" => Some(("anthropic", "api.anthropic.com")),
        _ => None,
    }
}

/// True for a kind of this family.
pub fn is_pull_kind(kind: &str) -> bool {
    KINDS.contains(&kind)
}

/// The hosts a kind may call (its own API host; a local install may also use a loopback stand-in).
pub fn allowed_hosts(kind: &str) -> Vec<&'static str> {
    provider_of(kind).map(|(_, h)| vec![h]).unwrap_or_default()
}

/// The base URL a kind calls: the configured `base_url` (checked at validation) or the provider's.
pub fn base_url(kind: &str, config: &Value) -> String {
    let given = config.get("base_url").and_then(Value::as_str).map(str::trim).filter(|s| !s.is_empty());
    match (given, provider_of(kind)) {
        (Some(u), _) => u.trim_end_matches('/').to_string(),
        (None, Some((_, host))) => format!("https://{host}"),
        _ => String::new(),
    }
}

/// Is `host` loopback (a local stand-in)?
fn loopback(host: &str) -> bool {
    host == "localhost" || host == "::1" || host.starts_with("127.")
}

/// The validation problem for a `base_url`, if any: its host must be the provider's own; a local install may also use a
/// loopback stand-in (tests and gateways on this machine).
pub fn base_url_problem(kind: &str, url: &str, shared: bool) -> Option<&'static str> {
    let Some((_, host, _)) = split(url) else { return Some("this is not a valid address") };
    let allowed = allowed_hosts(kind);
    if allowed.iter().any(|h| h.eq_ignore_ascii_case(&host)) || (!shared && loopback(&host)) {
        None
    } else {
        Some("this address is not on the allowed list for this provider")
    }
}

// ------------------------------------------------------------------------------------------------ calendar

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (yoe + era * 400 + if m <= 2 { 1 } else { 0 }, m, d)
}

/// `YYYY-MM-DD` to days since 1970-01-01 (UTC); `None` when it is not a valid day.
pub fn day_number(day: &str) -> Option<i64> {
    let b = day.as_bytes();
    if day.len() != 10 || b[4] != b'-' || b[7] != b'-' {
        return None;
    }
    let (y, m, d): (i64, i64, i64) = (day[0..4].parse().ok()?, day[5..7].parse().ok()?, day[8..10].parse().ok()?);
    if !(1970..=2200).contains(&y) || !(1..=12).contains(&m) || !(1..=31).contains(&d) {
        return None;
    }
    (civil_from_days(days_from_civil(y, m, d)) == (y, m, d)).then(|| days_from_civil(y, m, d))
}

/// Days since 1970-01-01 to `YYYY-MM-DD`.
pub fn day_string(n: i64) -> String {
    let (y, m, d) = civil_from_days(n);
    format!("{y:04}-{m:02}-{d:02}")
}

fn u(v: &Value, k: &str, default: i64) -> i64 {
    v.get(k).and_then(Value::as_i64).unwrap_or(default)
}

fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v.get(k).and_then(Value::as_str).unwrap_or("")
}

// ------------------------------------------------------------------------------------------------ plan

/// The interval of a schedule, in milliseconds (`daily` default, `every_6h`).
pub fn interval_ms(schedule: &str) -> i64 {
    match schedule {
        "every_6h" => 6 * 3_600_000,
        _ => 24 * 3_600_000,
    }
}

/// Is a pull due, and what window? Input `{kind, config, now_ms, last_run_ms, through}`: `last_run_ms` is the start of the
/// last finished run (0 = never), `through` the last day a run pulled completely (`""` = none).
/// Answer `{ok, due, reason, window{start_day, end_day}, requests[], max_pages}`; `end_day` is exclusive (today, UTC).
pub fn plan(v: &Value) -> Value {
    let kind = s(v, "kind");
    if !is_pull_kind(kind) {
        return json!({"ok": false, "error": "unknown_kind"});
    }
    let cfg = v.get("config").unwrap_or(&Value::Null);
    let now = u(v, "now_ms", 0);
    let last = u(v, "last_run_ms", 0);
    let today = now.div_euclid(86_400_000);
    let lookback = u(cfg, "lookback_days", 3).clamp(1, 31);
    let backfill = u(cfg, "backfill_days", 30).clamp(1, MAX_WINDOW_DAYS);
    let start = match day_number(s(v, "through")) {
        Some(t) => (t + 1 - lookback).max(today - MAX_WINDOW_DAYS),
        None => today - backfill,
    };
    let force = v.get("force").and_then(Value::as_bool).unwrap_or(false);
    let waiting = now < u(v, "retry_at_ms", 0);
    let due = force || (!waiting && (last == 0 || now - last >= interval_ms(s(cfg, "schedule"))));
    let requests: Vec<&str> = if provider_of(kind).map(|p| p.0) == Some("anthropic") { vec!["usage", "cost"] } else { vec!["usage"] };
    json!({"ok": true, "due": due, "reason": if force { "manual" } else if due { if last == 0 { "first_run" } else { "schedule" } } else if waiting { "backoff" } else { "not_yet" },
           "window": {"start_day": day_string(start), "end_day": day_string(today)}, "requests": requests, "max_pages": MAX_PAGES,
           "fail_backoff_ms": FAIL_BACKOFF_MS, "provider": provider_of(kind).map(|p| p.0).unwrap_or(""), "through_day": day_string(today - 1),
           "probe_window": {"start_day": day_string(today - 1), "end_day": day_string(today)}})
}

// ------------------------------------------------------------------------------------------------ request

fn enc(s: &str) -> String {
    s.bytes().map(|b| if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') { (b as char).to_string() } else { format!("%{b:02X}") }).collect()
}

/// The GET for one request. Input `{kind, config, request: usage|cost|probe, window{start_day,end_day}, page?}`.
/// Answer `{ok, url, auth{header, prefix, field}, headers{name: value}}` (the host reads `config[auth.field]`), or
/// `{ok:false, error}`. A page cursor is percent-encoded.
pub fn request(v: &Value) -> Value {
    let kind = s(v, "kind");
    let Some((provider, _)) = provider_of(kind) else { return json!({"ok": false, "error": "unknown_kind"}) };
    let cfg = v.get("config").unwrap_or(&Value::Null);
    let w = v.get("window").unwrap_or(&Value::Null);
    let (Some(a), Some(b)) = (day_number(s(w, "start_day")), day_number(s(w, "end_day"))) else { return json!({"ok": false, "error": "bad_window"}) };
    if b <= a || b - a > MAX_WINDOW_DAYS {
        return json!({"ok": false, "error": "bad_window"});
    }
    let kind_of = s(v, "request");
    let probe = kind_of == "probe";
    let cost = kind_of == "cost";
    if cost && provider == "openai" {
        return json!({"ok": false, "error": "no_cost_request"});
    }
    let limit = if probe { 1 } else { PAGE_DAYS };
    let base = base_url(kind, cfg);
    let page = v.get("page").and_then(Value::as_str).filter(|p| !p.is_empty()).map(|p| format!("&page={}", enc(p))).unwrap_or_default();
    let (url, auth, headers) = match provider {
        "openai" => (
            format!("{base}/v1/organization/usage/completions?start_time={}&end_time={}&bucket_width=1d&group_by=model&limit={limit}{page}", a * 86_400, b * 86_400),
            json!({"header": "Authorization", "prefix": "Bearer ", "field": "admin_key"}),
            json!({"User-Agent": "ContextCompiler-usage-pull/1"}),
        ),
        _ => {
            let (path, group) = if cost { ("cost_report", "description") } else { ("usage_report/messages", "model") };
            (
                format!("{base}/v1/organizations/{path}?starting_at={}T00:00:00Z&ending_at={}T00:00:00Z&bucket_width=1d&group_by[]={group}&limit={limit}{page}", day_string(a), day_string(b)),
                json!({"header": "x-api-key", "prefix": "", "field": "admin_key"}),
                json!({"anthropic-version": ANTHROPIC_VERSION, "User-Agent": "ContextCompiler-usage-pull/1"}),
            )
        }
    };
    json!({"ok": true, "url": url, "auth": auth, "headers": headers})
}

// ------------------------------------------------------------------------------------------------ paging

/// Does a response have another page? Input `{body}` (the response text). Answer `{ok, has_more, next_page, buckets}`;
/// `{ok:false, error_class:"bad_response"}` when it is not the documented shape. `has_more` without a cursor is a bad
/// response (it would loop).
pub fn page(v: &Value) -> Value {
    let Ok(d) = serde_json::from_str::<Value>(s(v, "body")) else { return json!({"ok": false, "error_class": "bad_response"}) };
    let Some(data) = d.get("data").and_then(Value::as_array) else { return json!({"ok": false, "error_class": "bad_response"}) };
    let more = d.get("has_more").and_then(Value::as_bool).unwrap_or(false);
    let next = d.get("next_page").and_then(Value::as_str).filter(|p| !p.is_empty());
    if more && next.is_none() {
        return json!({"ok": false, "error_class": "bad_response"});
    }
    json!({"ok": true, "has_more": more, "next_page": if more { json!(next) } else { Value::Null }, "buckets": data.len()})
}

// ------------------------------------------------------------------------------------------------ settle

/// What one attempt's outcome means. Input `{attempt, outcome, retry_after_s?, first_at_ms, now_ms, jitter_seed, policy?}`.
/// Answer `{next: done|retry|give_up, delay_ms, error_class, reason}`. A 429 waits at least the provider's `Retry-After`
/// (and never less than the backoff); a `Retry-After` beyond [`MAX_RETRY_AFTER_MS`] gives up for this run.
pub fn settle(v: &Value) -> Value {
    let g = |k: &str, d: u64| v.get("policy").and_then(|p| p.get(k)).and_then(Value::as_u64).unwrap_or(d);
    let p = Policy { max_attempts: g("max_attempts", 5).clamp(1, 20) as u32, base_ms: g("base_ms", 1000).min(60_000), cap_ms: g("cap_ms", 60_000).min(3_600_000),
                     jitter_pct: g("jitter_pct", 20).min(100), max_age_ms: g("max_age_ms", 600_000) };
    let outcome = Outcome::parse(s(v, "outcome"));
    let attempt = u(v, "attempt", 1).clamp(1, 1000) as u32;
    let class = outcome.error_class();
    let (first, now, seed) = (u(v, "first_at_ms", 0).max(0) as u64, u(v, "now_ms", 0).max(0) as u64, u(v, "jitter_seed", 0).max(0) as u64);
    let retry_after_ms = (v.get("retry_after_s").and_then(Value::as_f64).unwrap_or(0.0).clamp(0.0, 86_400.0) * 1000.0) as u64;
    match retry_plan(&p, attempt, outcome, first, now, seed) {
        Next::Done => json!({"next": "done", "delay_ms": 0, "error_class": "", "reason": ""}),
        Next::Retry { delay_ms, .. } => {
            if outcome == Outcome::Http(429) && retry_after_ms > MAX_RETRY_AFTER_MS {
                return json!({"next": "give_up", "delay_ms": 0, "error_class": class, "reason": "retry_after_too_long"});
            }
            let delay = if outcome == Outcome::Http(429) { delay_ms.max(retry_after_ms) } else { delay_ms };
            json!({"next": "retry", "delay_ms": delay, "error_class": class, "reason": ""})
        }
        Next::DeadLetter(reason) => json!({"next": "give_up", "delay_ms": 0, "error_class": class, "reason": reason}),
    }
}

// ------------------------------------------------------------------------------------------------ normalise

/// Response pages to canonical lines. Input `{kind, usage:[body..], cost:[body..]}`; answer as `cc_trust::reconcile::normalise_pages`
/// plus `{ok:true}`, or `{ok:false, error_class:"bad_response"}` (the pages' text is never echoed).
pub fn normalise(v: &Value) -> Value {
    let Some((provider, _)) = provider_of(s(v, "kind")) else { return json!({"ok": false, "error_class": "unknown_kind"}) };
    let texts: Vec<&str> = ["usage", "cost"].iter().flat_map(|k| v.get(*k).and_then(Value::as_array).into_iter().flatten().filter_map(Value::as_str)).collect();
    match cc_trust::reconcile::normalise_pages(provider, &texts) {
        Ok(mut o) => {
            o["ok"] = json!(true);
            o
        }
        Err(_) => json!({"ok": false, "error_class": "bad_response"}),
    }
}

/// What a preset or the drawer shows about a kind: what is read, the permission, and the key advice (honest wording).
pub fn facts(kind: &str) -> Value {
    let common = "Your billing key is powerful. Use a read-only or usage-only key if the provider offers one, keep it in an environment variable or a file the server can read, and rotate it on your usual schedule. AgentQila only sends GET requests and never stores the key.";
    match kind {
        "usage_pull_openai" => json!({
            "reads": "Daily token counts per model from your OpenAI organization usage report (completions). No prompts, responses or file content. Dollar amounts are not pulled: the costs report has no per-model breakdown, so reconciliation compares tokens.",
            "permission": "An OpenAI organization Admin key (created by an organization owner) with read access to usage. A project API key does not work.",
            "key_advice": common, "hosts": ["api.openai.com"]}),
        "usage_pull_anthropic" => json!({
            "reads": "Daily token counts per model (usage report) and daily cost per model (cost report) for your Anthropic organization. No prompts, responses or file content.",
            "permission": "An Anthropic Admin API key (sk-ant-admin...) from the Claude Console; an organization admin creates it. A workspace API key does not work, and the Admin API is not available on Team or individual accounts.",
            "key_advice": common, "hosts": ["api.anthropic.com"]}),
        _ => Value::Null,
    }
}

/// The connectors that are not built, each with the reason (shown in the gallery as "coming", never as a guessed preset).
pub fn coming() -> Value {
    json!([
        {"id": "azure_cost_management", "title": "Azure OpenAI (Cost Management)", "purpose": "pull",
         "reason": "Needs a Microsoft Entra ID client-credentials token exchange and a subscription-scoped Cost Management Reader role; the token flow is not built yet."},
        {"id": "aws_cost_explorer", "title": "AWS Bedrock (Cost Explorer)", "purpose": "pull",
         "reason": "Cost Explorer requests must be signed with AWS Signature Version 4 using IAM credentials; signing is not built yet."},
        {"id": "gcp_billing_bigquery", "title": "Google Cloud Billing export (BigQuery)", "purpose": "pull",
         "reason": "Reads a BigQuery table with a service-account token and a SQL query; that auth flow and query shape are not built yet."},
    ])
}

/// One entry point for the `usage_pull_*` ops.
pub fn op(name: &str, v: &Value) -> Option<Value> {
    Some(match name {
        "pull_plan" => plan(v),
        "pull_request" => request(v),
        "pull_page" => page(v),
        "pull_settle" => settle(v),
        "pull_normalise" => normalise(v),
        "pull_target" => json!(base_url(s(v, "kind"), v.get("config").unwrap_or(&Value::Null))),
        _ => return None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    // Recorded shapes, as in the vendors' API references (values invented).
    const ANTHROPIC_USAGE: &str = r#"{"data":[
      {"starting_at":"2026-11-20T00:00:00Z","ending_at":"2026-11-21T00:00:00Z","results":[
        {"model":"claude-sonnet-4-5-20250929","uncached_input_tokens":1500,"output_tokens":500,"cache_read_input_tokens":200,
         "cache_creation":{"ephemeral_1h_input_tokens":10,"ephemeral_5m_input_tokens":20},"workspace_id":null,"api_key_id":null,
         "server_tool_use":{"web_search_requests":0}}]},
      {"starting_at":"2026-11-21T00:00:00Z","ending_at":"2026-11-22T00:00:00Z","results":[]}],
      "has_more":true,"next_page":"page_AbC=/x"}"#;
    const ANTHROPIC_COST: &str = r#"{"data":[
      {"starting_at":"2026-11-20T00:00:00Z","ending_at":"2026-11-21T00:00:00Z","results":[
        {"amount":"123.45","currency":"USD","cost_type":"tokens","model":"claude-sonnet-4-5-20250929","token_type":"output_tokens","description":"x"},
        {"amount":"100.00","currency":"USD","cost_type":"tokens","model":"claude-sonnet-4-5-20250929","token_type":"uncached_input_tokens","description":"y"},
        {"amount":"50.00","currency":"USD","cost_type":"web_search","model":null,"description":"Web search"}]}],
      "has_more":false,"next_page":null}"#;
    const OPENAI_USAGE: &str = r#"{"object":"page","data":[{"object":"bucket","start_time":1763596800,"end_time":1763683200,"results":[
        {"object":"organization.usage.completions.result","input_tokens":1000,"output_tokens":500,"num_model_requests":5,"input_cached_tokens":400,"model":"gpt-4o-2024-08-06","project_id":null}]}],
      "has_more":false,"next_page":null}"#;

    fn cfg() -> Value {
        json!({"admin_key": "env:K"})
    }

    #[test]
    fn calendar_round_trips() {
        for d in ["1970-01-01", "2024-02-29", "2026-11-23", "2100-12-31"] {
            assert_eq!(day_string(day_number(d).unwrap()), d);
        }
        assert_eq!(day_number("2026-02-30"), None);
        assert_eq!(day_number("26-1-1"), None);
        assert_eq!(day_number(""), None);
    }

    #[test]
    fn plan_windows_and_schedule() {
        let now = day_number("2026-11-23").unwrap() * 86_400_000 + 3_600_000;
        let p = plan(&json!({"kind": "usage_pull_anthropic", "config": cfg(), "now_ms": now}));
        assert_eq!((p["due"].as_bool(), p["reason"].as_str()), (Some(true), Some("first_run")));
        assert_eq!(p["window"], json!({"start_day": "2026-10-24", "end_day": "2026-11-23"}));
        assert_eq!(p["requests"], json!(["usage", "cost"]));
        // later run: look back 3 days from the last pulled day, today (partial) is never read
        let p = plan(&json!({"kind": "usage_pull_openai", "config": cfg(), "now_ms": now, "last_run_ms": now - 25 * 3_600_000, "through": "2026-11-22"}));
        assert_eq!((p["due"].as_bool(), p["window"]["start_day"].as_str(), p["window"]["end_day"].as_str()), (Some(true), Some("2026-11-20"), Some("2026-11-23")));
        assert_eq!(p["requests"], json!(["usage"]));
        // not due before the interval; every_6h is due after 6 h
        let c6 = json!({"admin_key": "env:K", "schedule": "every_6h", "lookback_days": 1});
        assert_eq!(plan(&json!({"kind": "usage_pull_openai", "config": cfg(), "now_ms": now, "last_run_ms": now - 3_600_000, "through": "2026-11-22"}))["due"], false);
        let p = plan(&json!({"kind": "usage_pull_openai", "config": c6, "now_ms": now, "last_run_ms": now - 7 * 3_600_000, "through": "2026-11-22"}));
        assert_eq!((p["due"].as_bool(), p["window"]["start_day"].as_str()), (Some(true), Some("2026-11-22")));
        // a very old cursor is capped at the maximum window
        let p = plan(&json!({"kind": "usage_pull_openai", "config": cfg(), "now_ms": now, "last_run_ms": 1, "through": "2026-01-01"}));
        assert_eq!(p["window"]["start_day"], "2026-08-25");
        // a failed run waits its backoff; Pull now ignores the schedule
        let w = |extra: Value| { let mut b = json!({"kind": "usage_pull_openai", "config": cfg(), "now_ms": now, "last_run_ms": now - 3_600_000, "through": "2026-11-22"}); b.as_object_mut().unwrap().extend(extra.as_object().unwrap().clone()); plan(&b) };
        assert_eq!(w(json!({"force": true}))["reason"], "manual");
        assert_eq!(w(json!({"last_run_ms": 1, "retry_at_ms": now + 1000}))["reason"], "backoff");
        assert_eq!(w(json!({"last_run_ms": 1, "retry_at_ms": now - 1000}))["due"], true);
        assert_eq!(plan(&json!({"kind": "nope"}))["ok"], false);
    }

    #[test]
    fn requests_follow_the_vendor_references() {
        let w = json!({"start_day": "2026-11-20", "end_day": "2026-11-23"});
        let r = request(&json!({"kind": "usage_pull_anthropic", "config": cfg(), "request": "usage", "window": w, "page": "page_AbC=/x"}));
        assert_eq!(r["url"], "https://api.anthropic.com/v1/organizations/usage_report/messages?starting_at=2026-11-20T00:00:00Z&ending_at=2026-11-23T00:00:00Z&bucket_width=1d&group_by[]=model&limit=31&page=page_AbC%3D%2Fx");
        assert_eq!((r["auth"]["header"].as_str(), r["auth"]["prefix"].as_str(), r["auth"]["field"].as_str()), (Some("x-api-key"), Some(""), Some("admin_key")));
        assert_eq!(r["headers"]["anthropic-version"], ANTHROPIC_VERSION);
        let c = request(&json!({"kind": "usage_pull_anthropic", "config": cfg(), "request": "cost", "window": w}));
        assert!(c["url"].as_str().unwrap().contains("/v1/organizations/cost_report?") && c["url"].as_str().unwrap().contains("group_by[]=description"));
        let o = request(&json!({"kind": "usage_pull_openai", "config": {"admin_key": "env:K", "base_url": "http://127.0.0.1:9/"}, "request": "usage", "window": w}));
        assert_eq!(o["url"], "http://127.0.0.1:9/v1/organization/usage/completions?start_time=1795132800&end_time=1795392000&bucket_width=1d&group_by=model&limit=31");
        assert_eq!((o["auth"]["header"].as_str(), o["auth"]["prefix"].as_str()), (Some("Authorization"), Some("Bearer ")));
        let pr = request(&json!({"kind": "usage_pull_openai", "config": cfg(), "request": "probe", "window": {"start_day": "2026-11-22", "end_day": "2026-11-23"}}));
        assert!(pr["url"].as_str().unwrap().ends_with("&limit=1"));
        assert_eq!(request(&json!({"kind": "usage_pull_openai", "config": cfg(), "request": "cost", "window": w}))["ok"], false);
        assert_eq!(request(&json!({"kind": "usage_pull_openai", "config": cfg(), "request": "usage", "window": {"start_day": "2026-11-23", "end_day": "2026-11-20"}}))["ok"], false);
        // no key value is ever in the plan
        assert!(!r.to_string().contains("env:K"));
    }

    #[test]
    fn paging_and_bad_responses() {
        let p = page(&json!({"body": ANTHROPIC_USAGE}));
        assert_eq!((p["ok"].as_bool(), p["has_more"].as_bool(), p["next_page"].as_str(), p["buckets"].as_u64()), (Some(true), Some(true), Some("page_AbC=/x"), Some(2)));
        assert_eq!(page(&json!({"body": ANTHROPIC_COST}))["has_more"], false);
        assert_eq!(page(&json!({"body": "<html>"}))["error_class"], "bad_response");
        assert_eq!(page(&json!({"body": r#"{"data":[],"has_more":true}"#}))["ok"], false, "has_more without a cursor would loop");
        assert_eq!(page(&json!({"body": r#"{"error":{"type":"x"}}"#}))["ok"], false);
    }

    #[test]
    fn settle_backs_off_and_honours_retry_after() {
        let base = |outcome: &str, attempt: u64, ra: f64| settle(&json!({"attempt": attempt, "outcome": outcome, "retry_after_s": ra, "first_at_ms": 0, "now_ms": 1000, "jitter_seed": 0}));
        assert_eq!(base("ok", 1, 0.0)["next"], "done");
        let r = base("http:503", 1, 0.0);
        assert_eq!((r["next"].as_str(), r["delay_ms"].as_u64(), r["error_class"].as_str()), (Some("retry"), Some(1000), Some("server_error")));
        assert_eq!(base("http:503", 2, 0.0)["delay_ms"], 2000);
        // a 429 waits at least Retry-After
        let r = base("http:429", 1, 7.0);
        assert_eq!((r["next"].as_str(), r["delay_ms"].as_u64(), r["error_class"].as_str()), (Some("retry"), Some(7000), Some("rate_limited")));
        // never less than the backoff
        assert_eq!(base("http:429", 3, 0.5)["delay_ms"], 4000);
        // too long a wait fails this run (the next schedule retries)
        let r = base("http:429", 1, 600.0);
        assert_eq!((r["next"].as_str(), r["reason"].as_str()), (Some("give_up"), Some("retry_after_too_long")));
        // auth and bad requests are not retried; attempts run out
        assert_eq!((base("http:401", 1, 0.0)["next"].as_str(), base("http:401", 1, 0.0)["error_class"].as_str()), (Some("give_up"), Some("auth")));
        assert_eq!(base("http:400", 1, 0.0)["reason"], "not_retryable");
        assert_eq!(base("timeout", 5, 0.0)["reason"], "attempts_exhausted");
        assert_eq!(base("refused", 1, 0.0)["reason"], "refused");
    }

    #[test]
    fn anthropic_pages_normalise_to_day_model_tokens_and_cost() {
        let n = normalise(&json!({"kind": "usage_pull_anthropic", "usage": [ANTHROPIC_USAGE], "cost": [ANTHROPIC_COST]}));
        assert_eq!(n["ok"], true, "{n}");
        let lines = n["lines"].as_array().unwrap();
        assert_eq!(lines.len(), 1, "{n}");
        let l = &lines[0];
        assert_eq!((l["day"].as_str(), l["input_tokens"].as_u64(), l["output_tokens"].as_u64(), l["cache_read_tokens"].as_u64(), l["cache_write_tokens"].as_u64()),
                   (Some("2026-11-20"), Some(1500), Some(500), Some(200), Some(30)));
        // cents to dollars, the modelless web-search cost is left out
        assert!((l["cost_usd"].as_f64().unwrap() - 2.2345).abs() < 1e-9, "{l}");
        assert_eq!((n["has_tokens"].as_bool(), n["has_cost"].as_bool()), (Some(true), Some(true)));
    }

    #[test]
    fn openai_usage_normalises_and_removes_the_cached_part_from_input() {
        let n = normalise(&json!({"kind": "usage_pull_openai", "usage": [OPENAI_USAGE]}));
        assert_eq!(n["ok"], true, "{n}");
        let l = &n["lines"][0];
        assert_eq!((l["day"].as_str(), l["input_tokens"].as_u64(), l["cache_read_tokens"].as_u64(), l["output_tokens"].as_u64()), (Some("2025-11-20"), Some(600), Some(400), Some(500)));
        assert_eq!(n["has_cost"], false);
    }

    #[test]
    fn empty_pages_and_garbage() {
        let quiet = r#"{"data":[{"starting_at":"2026-11-20T00:00:00Z","results":[]}],"has_more":false,"next_page":null}"#;
        let n = normalise(&json!({"kind": "usage_pull_anthropic", "usage": [quiet]}));
        assert_eq!((n["ok"].as_bool(), n["lines"].as_array().map(Vec::len)), (Some(true), Some(0)));
        let bad = normalise(&json!({"kind": "usage_pull_anthropic", "usage": ["<html>secret-xyz</html>"]}));
        assert_eq!(bad["error_class"], "bad_response");
        assert!(!bad.to_string().contains("secret-xyz"));
        assert_eq!(normalise(&json!({"kind": "nope"}))["ok"], false);
    }

    #[test]
    fn base_urls_are_limited_to_the_provider_host() {
        assert_eq!(base_url_problem("usage_pull_openai", "https://api.openai.com", true), None);
        assert!(base_url_problem("usage_pull_openai", "https://evil.example.com", true).is_some());
        assert!(base_url_problem("usage_pull_openai", "https://api.anthropic.com", false).is_some());
        assert_eq!(base_url_problem("usage_pull_openai", "http://127.0.0.1:9", false), None);
        assert!(base_url_problem("usage_pull_openai", "http://127.0.0.1:9", true).is_some());
    }
}
