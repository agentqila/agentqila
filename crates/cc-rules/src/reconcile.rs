//! Gateway cost reconciliation (C3 R3 gateways, decisions G17–G23). No I/O.
//!
//! - [`reply_facts`]: what CC keeps from a gateway's reply headers — the gateway call id (LiteLLM
//!   `x-litellm-call-id`, Portkey `x-portkey-trace-id`), LiteLLM's provisional cost header and Portkey's cache status.
//! - [`parse_logs`]: one page of a gateway's log API (LiteLLM `/spend/logs/v2` JSON, Portkey log export JSONL)
//!   reduced to allow-listed fields ([`GwRow`]). Prompts, responses, other metadata, user ids, key aliases and key
//!   hashes are never read into the result (G22).
//! - [`reconcile`]: CC's usage rows priced with [`Prices`] against the gateway's rows: matching (G19),
//!   classification (G21 order), totals and the window verdict (`ok` within 1% and ≥ 99% matched on each side).
//!
//! Money is integer micro-dollars throughout. Gateway figures are converted from their decimal text, never through
//! float arithmetic: LiteLLM USD rounds half away from zero to micros, Portkey cents are × 10,000 (G20). Nothing here
//! panics on any input; errors are fixed codes that never echo input.
use crate::cost::{Prices, UsageRow};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use serde_json::Value;
use std::borrow::Cow;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

/// The largest log page (or export) read, in bytes (G24).
pub const MAX_PAGE_BYTES: usize = 64 * 1024 * 1024;
/// The most rows on each side of one reconciliation, and in one parsed page.
pub const MAX_ROWS: usize = 1_000_000;
/// The largest JSON text of rows given to [`reconcile_json`] per side, in bytes.
pub const MAX_ROWS_BYTES: usize = 512 * 1024 * 1024;
/// The largest cost of one request, in micro-dollars ($1,000,000); a larger gateway cost is `invalid_cost`.
pub const MAX_COST_MICROS: i64 = 1_000_000_000_000;
/// The largest token count of one field of one request.
pub const MAX_TOKENS: i64 = 1_000_000_000_000;
/// How far apart a CC row and a gateway row may be to match by fingerprint, in milliseconds (either way, inclusive).
pub const FINGERPRINT_WINDOW_MS: i64 = 30_000;
/// The most discrepancies listed in a [`Report`] (largest first); `classes` still counts every one.
pub const MAX_DISCREPANCIES: usize = 500;
/// The longest id (request id, call id, trace id, gateway row id), in bytes.
pub const MAX_ID_BYTES: usize = 128;
/// The longest model name, in bytes.
pub const MAX_MODEL_BYTES: usize = 256;
/// A per-request difference at or below this many micro-dollars is never a discrepancy (G21).
pub const FLOOR_MICROS: i64 = 2;

const MAX_HEADERS: usize = 512;
const MAX_HEADER_NAME: usize = 256;
const MAX_HEADER_VALUE: usize = 16 * 1024;
const MAX_NUMBER_TEXT: usize = 64;
const MAX_ERROR_CODE: usize = 64;
/// The longest LiteLLM row `metadata` given as a JSON string (LiteLLM stores it with `safe_dumps`).
const MAX_METADATA_TEXT: usize = 1024 * 1024;
/// 9999-12-31T23:59:59.999Z.
const MAX_AT_MS: i64 = 253_402_300_799_999;

/// The gateway product.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    /// A LiteLLM proxy.
    Litellm,
    /// Portkey (hosted or self-hosted).
    Portkey,
}

impl Kind {
    /// `litellm` or `portkey`; anything else is `None`.
    pub fn from_name(name: &str) -> Option<Kind> {
        match name {
            "litellm" => Some(Kind::Litellm),
            "portkey" => Some(Kind::Portkey),
            _ => None,
        }
    }
}

// ---------------------------------------------------------------------------------------------------------------
// Money and time
// ---------------------------------------------------------------------------------------------------------------

/// A non-negative decimal text (`123`, `0.000123456`, `1.25e-05`, `+1.5`) times `10^scale`, rounded half away from
/// zero, in integers only. `None` for anything else: negative (except zero), non-numeric, `NaN`, infinities, more
/// than 64 characters, or a result beyond 18 digits.
pub fn decimal_scaled(text: &str, scale: i32) -> Option<i64> {
    let t = text.trim();
    if t.is_empty() || t.len() > MAX_NUMBER_TEXT {
        return None;
    }
    let b = t.as_bytes();
    let mut i = 0;
    let mut neg = false;
    if b[0] == b'+' || b[0] == b'-' {
        neg = b[0] == b'-';
        i = 1;
    }
    let mut digits = String::new();
    let mut frac_len: i32 = 0;
    let (mut seen_digit, mut seen_dot) = (false, false);
    while i < b.len() {
        match b[i] {
            c @ b'0'..=b'9' => {
                digits.push(char::from(c));
                seen_digit = true;
                if seen_dot {
                    frac_len += 1;
                }
            }
            b'.' if !seen_dot => seen_dot = true,
            b'e' | b'E' => break,
            _ => return None,
        }
        i += 1;
    }
    if !seen_digit {
        return None;
    }
    let mut exp: i32 = 0;
    if i < b.len() {
        i += 1; // the `e`
        let mut exp_neg = false;
        if i < b.len() && (b[i] == b'+' || b[i] == b'-') {
            exp_neg = b[i] == b'-';
            i += 1;
        }
        let start = i;
        if start == b.len() || b.len() - start > 4 {
            return None;
        }
        while i < b.len() {
            if !b[i].is_ascii_digit() {
                return None;
            }
            exp = exp * 10 + i32::from(b[i] - b'0');
            i += 1;
        }
        if exp_neg {
            exp = -exp;
        }
    }
    let d = digits.trim_start_matches('0');
    if d.is_empty() {
        return Some(0);
    }
    if neg {
        return None;
    }
    let n = d.len() as i32;
    let shift = exp - frac_len + scale;
    if shift >= 0 {
        if n + shift > 18 {
            return None;
        }
        let mut v: i64 = d.parse().ok()?;
        for _ in 0..shift {
            v = v.checked_mul(10)?;
        }
        Some(v)
    } else {
        let k = -shift;
        if k > n {
            return Some(0);
        }
        let (int, rest) = d.split_at((n - k) as usize);
        if int.len() > 18 {
            return None;
        }
        let mut v: i64 = if int.is_empty() { 0 } else { int.parse().ok()? };
        if rest.as_bytes().first().is_some_and(|&c| c >= b'5') {
            v = v.checked_add(1)?;
        }
        Some(v)
    }
}

/// A USD amount (decimal text) in micro-dollars, rounded half away from zero; `None` when invalid, negative or above
/// [`MAX_COST_MICROS`].
pub fn usd_text_to_micros(text: &str) -> Option<i64> {
    decimal_scaled(text, 6).filter(|&m| m <= MAX_COST_MICROS)
}

/// A cents amount (decimal text) in micro-dollars (× 10,000, rounded half away from zero); `None` when invalid,
/// negative or above [`MAX_COST_MICROS`].
pub fn cents_text_to_micros(text: &str) -> Option<i64> {
    decimal_scaled(text, 4).filter(|&m| m <= MAX_COST_MICROS)
}

/// A JSON number (only a number: strings, `null` and `NaN` are not) at `scale`, within [`MAX_COST_MICROS`].
fn json_money(v: Option<&Value>, scale: i32) -> Option<i64> {
    match v {
        Some(Value::Number(n)) => decimal_scaled(&n.to_string(), scale).filter(|&m| m <= MAX_COST_MICROS),
        _ => None,
    }
}

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn digits_at(b: &[u8], from: usize, len: usize) -> Option<i64> {
    let s = b.get(from..from + len)?;
    let mut v = 0i64;
    for &c in s {
        if !c.is_ascii_digit() {
            return None;
        }
        v = v * 10 + i64::from(c - b'0');
    }
    Some(v)
}

/// An ISO 8601 / RFC 3339 timestamp (`2026-10-22T10:00:00.123Z`, a space for `T`, an offset `+05:30` / `+0530` /
/// `+05`, or none for UTC) in Unix milliseconds (fraction truncated to ms). `None` for anything else or before 1970.
pub fn iso_to_ms(text: &str) -> Option<i64> {
    let b = text.trim().as_bytes();
    if b.len() < 19 || b.len() > 40 {
        return None;
    }
    let year = digits_at(b, 0, 4)?;
    let month = digits_at(b, 5, 2)?;
    let day = digits_at(b, 8, 2)?;
    let hour = digits_at(b, 11, 2)?;
    let min = digits_at(b, 14, 2)?;
    let sec = digits_at(b, 17, 2)?;
    if b[4] != b'-' || b[7] != b'-' || !matches!(b[10], b'T' | b't' | b' ') || b[13] != b':' || b[16] != b':' {
        return None;
    }
    let leap = (year % 4 == 0 && year % 100 != 0) || year % 400 == 0;
    let dim = match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if leap => 29,
        2 => 28,
        _ => return None,
    };
    if year < 1970 || day < 1 || day > dim || hour > 23 || min > 59 || sec > 59 {
        return None;
    }
    let mut i = 19;
    let mut ms = 0i64;
    if b.get(i) == Some(&b'.') {
        i += 1;
        let start = i;
        while i < b.len() && b[i].is_ascii_digit() {
            if i - start < 3 {
                ms = ms * 10 + i64::from(b[i] - b'0');
            }
            i += 1;
        }
        let n = i - start;
        if n == 0 || n > 9 {
            return None;
        }
        for _ in n..3 {
            ms *= 10;
        }
    }
    let offset_min = match b.get(i) {
        None => 0,
        Some(b'Z' | b'z') if i + 1 == b.len() => 0,
        Some(&s @ (b'+' | b'-')) => {
            let rest = &b[i + 1..];
            let (h, m) = match rest.len() {
                2 => (digits_at(rest, 0, 2)?, 0),
                4 => (digits_at(rest, 0, 2)?, digits_at(rest, 2, 2)?),
                5 if rest[2] == b':' => (digits_at(rest, 0, 2)?, digits_at(rest, 3, 2)?),
                _ => return None,
            };
            if h > 23 || m > 59 {
                return None;
            }
            let o = h * 60 + m;
            if s == b'-' {
                -o
            } else {
                o
            }
        }
        _ => return None,
    };
    let days = days_from_civil(year, month, day);
    let at = ((days * 24 + hour) * 60 + min - offset_min) * 60_000 + sec * 1000 + ms;
    (0..=MAX_AT_MS).contains(&at).then_some(at)
}

/// A log timestamp: an ISO string ([`iso_to_ms`]) or Unix seconds as a JSON number (exact to the millisecond).
fn json_time_ms(v: Option<&Value>) -> Option<i64> {
    match v? {
        Value::String(s) => iso_to_ms(s),
        Value::Number(n) => decimal_scaled(&n.to_string(), 3).filter(|&ms| ms <= MAX_AT_MS),
        _ => None,
    }
}

/// An id: 1–128 visible ASCII characters (no spaces or controls).
pub fn valid_id(s: &str) -> bool {
    !s.is_empty() && s.len() <= MAX_ID_BYTES && s.bytes().all(|c| (0x21..=0x7e).contains(&c))
}

fn valid_model(s: &str) -> bool {
    s.len() <= MAX_MODEL_BYTES && s.bytes().all(|c| (0x20..=0x7e).contains(&c))
}

fn json_id(v: Option<&Value>) -> Option<String> {
    match v? {
        Value::String(s) if valid_id(s) => Some(s.clone()),
        _ => None,
    }
}

/// A token count: absent / null is 0; otherwise a non-negative integral number up to [`MAX_TOKENS`].
fn json_tokens(v: Option<&Value>) -> Option<i64> {
    match v {
        None | Some(Value::Null) => Some(0),
        Some(Value::Number(n)) => {
            let t = n.as_i64().or_else(|| n.as_f64().filter(|f| f.fract() == 0.0 && f.abs() <= MAX_TOKENS as f64).map(|f| f as i64))?;
            (0..=MAX_TOKENS).contains(&t).then_some(t)
        }
        Some(_) => None,
    }
}

/// The model family used to compare models: lowercase, after the last `/` (provider prefix), before an `@`
/// (version suffix), without a trailing date (`-20251001`, `-2025-10-01`).
pub fn model_family(model: &str) -> String {
    let lower = model.trim().to_ascii_lowercase();
    let mut m = lower.rsplit('/').next().unwrap_or("");
    if let Some((head, _)) = m.split_once('@') {
        m = head;
    }
    let b = m.as_bytes();
    let is_date8 = b.len() > 9 && b[b.len() - 9] == b'-' && b[b.len() - 8..].iter().all(u8::is_ascii_digit);
    let is_date10 = b.len() > 11
        && b[b.len() - 11] == b'-'
        && b[b.len() - 3] == b'-'
        && b[b.len() - 6] == b'-'
        && b[b.len() - 10..b.len() - 6].iter().chain(&b[b.len() - 5..b.len() - 3]).chain(&b[b.len() - 2..]).all(u8::is_ascii_digit);
    if is_date8 {
        m = &m[..m.len() - 9];
    } else if is_date10 {
        m = &m[..m.len() - 11];
    }
    m.to_string()
}

// ---------------------------------------------------------------------------------------------------------------
// Reply headers
// ---------------------------------------------------------------------------------------------------------------

/// What CC records from a gateway's reply headers (`cc_request_gateways`, G26).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ReplyFacts {
    /// LiteLLM `x-litellm-call-id` / Portkey `x-portkey-trace-id`, when present once and a valid id.
    pub gateway_call_id: Option<String>,
    /// LiteLLM `x-litellm-response-cost` (else `x-litellm-response-cost-original`) in micro-dollars: provisional
    /// only (absent on streams; wrong on cache hits). Always `null` for Portkey.
    pub provisional_cost_micros: Option<i64>,
    /// Portkey `x-portkey-cache-status` `HIT` / `SEMANTIC HIT`. Always `false` for LiteLLM (its cache hits are known
    /// only from the spend log).
    pub gateway_cache_hit: bool,
    /// Portkey's cache status normalised: `hit`, `semantic_hit`, `miss`, `semantic_miss`, `refresh`, `disabled` or
    /// `unknown`; `null` when absent (and always for LiteLLM).
    pub cache_status: Option<&'static str>,
}

/// The single value of a header (case-insensitive name). Repeated with different values: ambiguous, so `None`.
fn header<'a>(headers: &'a [(String, String)], name: &str) -> Option<&'a str> {
    let mut found: Option<&str> = None;
    for (n, v) in headers {
        if n.eq_ignore_ascii_case(name) {
            match found {
                Some(prev) if prev != v.as_str() => return None,
                _ => found = Some(v.as_str()),
            }
        }
    }
    found
}

/// The facts of one gateway reply. Errors: `invalid_headers` (more than 512 headers, a name over 256 bytes or a
/// value over 16 KiB).
pub fn reply_facts(kind: Kind, headers: &[(String, String)]) -> Result<ReplyFacts, &'static str> {
    if headers.len() > MAX_HEADERS || headers.iter().any(|(n, v)| n.len() > MAX_HEADER_NAME || v.len() > MAX_HEADER_VALUE) {
        return Err("invalid_headers");
    }
    let id = |name: &str| header(headers, name).map(str::trim).filter(|s| valid_id(s)).map(str::to_string);
    Ok(match kind {
        Kind::Litellm => {
            let cost = match header(headers, "x-litellm-response-cost") {
                Some(v) => usd_text_to_micros(v),
                None if headers.iter().any(|(n, _)| n.eq_ignore_ascii_case("x-litellm-response-cost")) => None,
                None => header(headers, "x-litellm-response-cost-original").and_then(usd_text_to_micros),
            };
            ReplyFacts { gateway_call_id: id("x-litellm-call-id"), provisional_cost_micros: cost, gateway_cache_hit: false, cache_status: None }
        }
        Kind::Portkey => {
            let status = header(headers, "x-portkey-cache-status").map(|v| {
                let up = v.trim().to_ascii_uppercase();
                match up.split_whitespace().collect::<Vec<_>>().join(" ").as_str() {
                    "HIT" => "hit",
                    "SEMANTIC HIT" => "semantic_hit",
                    "MISS" => "miss",
                    "SEMANTIC MISS" => "semantic_miss",
                    "REFRESH" => "refresh",
                    "DISABLED" => "disabled",
                    _ => "unknown",
                }
            });
            ReplyFacts {
                gateway_call_id: id("x-portkey-trace-id"),
                provisional_cost_micros: None,
                gateway_cache_hit: matches!(status, Some("hit" | "semantic_hit")),
                cache_status: status,
            }
        }
    })
}

// ---------------------------------------------------------------------------------------------------------------
// Log pages
// ---------------------------------------------------------------------------------------------------------------

/// Why a gateway row's cost is not usable (the row is kept; reconciliation classes it `unpriced`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RowError {
    /// The cost is missing, not a number, negative, `NaN` / infinite, or above [`MAX_COST_MICROS`].
    InvalidCost,
    /// The cost is in a currency other than USD (G22).
    Currency,
}

/// One gateway log row, allow-listed fields only (G22). Also [`reconcile`]'s gateway-side input.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct GwRow {
    /// The gateway's row id (LiteLLM `request_id` — the provider response id, `_cache_hit<ts>` appended on a hit —,
    /// Portkey `id`); unique per gateway.
    pub gw_id: String,
    /// The id CC records from the reply (LiteLLM: the row's `litellm_call_id`, else `metadata.litellm_call_id`;
    /// Portkey: the trace id).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub call_id: Option<String>,
    /// `cc_request_id` from the row's metadata (LiteLLM `metadata.spend_logs_metadata`, Portkey `metadata`).
    /// Trusted for matching only where CC recorded `merged_metadata: true` for that request.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cc_request_id: Option<String>,
    /// The model the gateway reports (empty when missing or invalid).
    pub model: String,
    /// Input-side tokens, cache reads and writes included.
    pub input_tokens: i64,
    /// Cache-read tokens, when the gateway reports them (else 0).
    pub cache_read_tokens: i64,
    /// Cache-write tokens, when the gateway reports them (else 0).
    pub cache_write_tokens: i64,
    /// Output tokens.
    pub output_tokens: i64,
    /// The gateway's cost in micro-dollars; absent when [`GwRow::error`] is set.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cost_micros: Option<i64>,
    /// The gateway served the reply from its cache.
    pub cache_hit: bool,
    /// When the request started (LiteLLM `startTime`, Portkey `created_at`), Unix milliseconds.
    pub at_ms: i64,
    /// Why `cost_micros` is absent.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<RowError>,
    /// Whether the call was made with one of CC's own gateway keys (only when the host passed CC's keys to
    /// [`parse_logs_keyed`] and the log names the key: LiteLLM's hashed `api_key`; Portkey's export has no key field).
    /// `Some(false)` lets [`reconcile`] class an unmatched row as traffic that never went through CC (`outside_cc`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cc_key: Option<bool>,
}

/// One parsed log page.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Page {
    /// The kept rows, in page order.
    pub rows: Vec<GwRow>,
    /// Rows left out, by reason: `invalid_row` (not an object / unreadable), `invalid_id`, `invalid_time`,
    /// `invalid_tokens`, `duplicate_id` (a `gw_id` seen earlier on the page). Only non-zero reasons appear.
    pub rejected: BTreeMap<&'static str, u64>,
    /// LiteLLM: the page number the gateway reports (`null` when missing or invalid; always for Portkey).
    pub page: Option<u64>,
    /// LiteLLM: the page count the gateway reports (`null` when missing or invalid; always for Portkey).
    pub total_pages: Option<u64>,
    /// LiteLLM: the gateway's `total_is_capped` (absent when missing or not a boolean; always for Portkey). LiteLLM
    /// caps its row count at 10,000, so when true `total_pages` is a floor and later pages still hold rows: the host
    /// keeps paging until an empty page.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total_is_capped: Option<bool>,
}

/// LiteLLM spend-log row: only these fields are read; every other field (messages, response, user,
/// team, tags, …) is skipped by the parser without being kept.
#[derive(Deserialize)]
struct LitellmRow {
    #[serde(default)]
    request_id: Option<Value>,
    /// LiteLLM's call id (the `x-litellm-call-id` reply header); `request_id` is the provider's response id, with
    /// `_cache_hit<ts>` appended on a cache hit, so it never equals the call id CC records.
    #[serde(default)]
    litellm_call_id: Option<Value>,
    #[serde(default)]
    spend: Option<Value>,
    #[serde(default)]
    prompt_tokens: Option<Value>,
    #[serde(default)]
    completion_tokens: Option<Value>,
    #[serde(default)]
    model: Option<Value>,
    #[serde(default, rename = "startTime")]
    start_time: Option<Value>,
    #[serde(default)]
    cache_hit: Option<Value>,
    #[serde(default)]
    metadata: Option<Value>,
    /// The hashed key the call was made with (SHA-256 hex): compared with CC's key hashes, never kept.
    #[serde(default)]
    api_key: Option<Value>,
}

/// Of LiteLLM's row metadata (an object, or a JSON string holding one) only these keys are read (`user_api_key_alias`, key hashes etc. are skipped).
#[derive(Deserialize, Default)]
struct LitellmMeta {
    #[serde(default)]
    spend_logs_metadata: Option<Value>,
    #[serde(default)]
    usage_object: Option<Value>,
    #[serde(default)]
    litellm_call_id: Option<Value>,
}

#[derive(Deserialize)]
struct LitellmPage<'a> {
    #[serde(borrow)]
    data: Vec<&'a RawValue>,
    #[serde(default)]
    page: Option<Value>,
    #[serde(default)]
    total_pages: Option<Value>,
    #[serde(default)]
    total_is_capped: Option<Value>,
}

/// Portkey export row: only these fields are read.
#[derive(Deserialize)]
struct PortkeyRow {
    #[serde(default)]
    id: Option<Value>,
    #[serde(default)]
    trace_id: Option<Value>,
    #[serde(default)]
    metadata: Option<Value>,
    #[serde(default)]
    cost: Option<Value>,
    #[serde(default)]
    cost_currency: Option<Value>,
    #[serde(default)]
    ai_model: Option<Value>,
    #[serde(default)]
    req_units: Option<Value>,
    #[serde(default)]
    res_units: Option<Value>,
    #[serde(default)]
    created_at: Option<Value>,
    #[serde(default)]
    cache_status: Option<Value>,
}

/// Python's `json.dumps` writes `NaN` / `Infinity` / `-Infinity`, which JSON does not allow: outside strings they
/// become the strings `"NaN"` etc., so the row reads as a non-number cost (`invalid_cost`) instead of failing the page.
fn quote_non_finite(text: &str) -> Cow<'_, str> {
    if !text.contains("NaN") && !text.contains("Infinity") {
        return Cow::Borrowed(text);
    }
    let b = text.as_bytes();
    let mut out = String::with_capacity(text.len() + 16);
    let (mut in_str, mut esc) = (false, false);
    let (mut i, mut last) = (0, 0);
    while i < b.len() {
        let c = b[i];
        if in_str {
            if esc {
                esc = false;
            } else if c == b'\\' {
                esc = true;
            } else if c == b'"' {
                in_str = false;
            }
            i += 1;
            continue;
        }
        if c == b'"' {
            in_str = true;
            i += 1;
            continue;
        }
        let rest = &b[i..];
        let rep = if rest.starts_with(b"NaN") {
            Some((3, "\"NaN\""))
        } else if rest.starts_with(b"-Infinity") {
            Some((9, "\"-Infinity\""))
        } else if rest.starts_with(b"Infinity") {
            Some((8, "\"Infinity\""))
        } else {
            None
        };
        match rep {
            Some((n, r)) => {
                out.push_str(&text[last..i]);
                out.push_str(r);
                i += n;
                last = i;
            }
            None => i += 1,
        }
    }
    out.push_str(&text[last..]);
    Cow::Owned(out)
}

/// A metadata value as an object: an object, or a string holding a JSON object (at most 16 KiB).
fn as_object(v: Option<&Value>) -> Option<Cow<'_, serde_json::Map<String, Value>>> {
    match v? {
        Value::Object(o) => Some(Cow::Borrowed(o)),
        Value::String(s) if s.len() <= MAX_HEADER_VALUE => match serde_json::from_str::<Value>(s) {
            Ok(Value::Object(o)) => Some(Cow::Owned(o)),
            _ => None,
        },
        _ => None,
    }
}

fn cc_request_id_of(meta: Option<&Value>) -> Option<String> {
    as_object(meta).and_then(|o| json_id(o.get("cc_request_id")))
}

fn model_of(v: Option<&Value>) -> String {
    match v {
        Some(Value::String(s)) if valid_model(s) => s.clone(),
        _ => String::new(),
    }
}

fn page_number(v: Option<&Value>) -> Option<u64> {
    v.and_then(Value::as_u64).filter(|&n| n <= 1_000_000_000)
}

/// A JSON text that is an object (serde's derived structs would also read a positional array).
fn is_object_text(text: &str) -> bool {
    text.trim_start().starts_with('{')
}

enum RowOut {
    Row(Box<GwRow>),
    Rejected(&'static str),
}

fn litellm_row(raw: &str, keys: Option<&BTreeSet<String>>) -> RowOut {
    if !is_object_text(raw) {
        return RowOut::Rejected("invalid_row");
    }
    let Ok(r) = serde_json::from_str::<LitellmRow>(raw) else {
        return RowOut::Rejected("invalid_row");
    };
    let Some(gw_id) = json_id(r.request_id.as_ref()) else {
        return RowOut::Rejected("invalid_id");
    };
    let Some(at_ms) = json_time_ms(r.start_time.as_ref()) else {
        return RowOut::Rejected("invalid_time");
    };
    let (Some(input), Some(output)) = (json_tokens(r.prompt_tokens.as_ref()), json_tokens(r.completion_tokens.as_ref())) else {
        return RowOut::Rejected("invalid_tokens");
    };
    let meta: LitellmMeta = match r.metadata {
        None | Some(Value::Null) => LitellmMeta::default(),
        Some(o @ Value::Object(_)) => match serde_json::from_value(o) {
            Ok(m) => m,
            Err(_) => return RowOut::Rejected("invalid_row"),
        },
        // A JSON string holding an object; anything else (another JSON value, not JSON, too long) rejects the row.
        Some(Value::String(t)) if t.len() <= MAX_METADATA_TEXT && is_object_text(&t) => {
            match serde_json::from_str(&quote_non_finite(&t)) {
                Ok(m) => m,
                Err(_) => return RowOut::Rejected("invalid_row"),
            }
        }
        Some(_) => return RowOut::Rejected("invalid_row"),
    };
    let usage = meta.usage_object.as_ref().filter(|u| u.is_object());
    let detail = |k: &str| usage.and_then(|u| json_tokens(u.get(k))).unwrap_or(0);
    let mut cache_read = detail("cache_read_input_tokens");
    if cache_read == 0 {
        cache_read = usage
            .and_then(|u| u.get("prompt_tokens_details"))
            .filter(|d| d.is_object())
            .and_then(|d| json_tokens(d.get("cached_tokens")))
            .unwrap_or(0);
    }
    let cache_write = detail("cache_creation_input_tokens");
    let cost = json_money(r.spend.as_ref(), 6);
    let cache_hit = match &r.cache_hit {
        Some(Value::Bool(b)) => *b,
        Some(Value::String(s)) => s.eq_ignore_ascii_case("true"),
        _ => false,
    };
    let cc_key = match (keys, &r.api_key) {
        (Some(k), Some(Value::String(h))) if !h.is_empty() => Some(k.contains(&h.trim().to_ascii_lowercase())),
        _ => None,
    };
    RowOut::Row(Box::new(GwRow {
        cc_key,
        call_id: json_id(r.litellm_call_id.as_ref()).or_else(|| json_id(meta.litellm_call_id.as_ref())),
        gw_id,
        cc_request_id: cc_request_id_of(meta.spend_logs_metadata.as_ref()),
        model: model_of(r.model.as_ref()),
        input_tokens: input,
        cache_read_tokens: cache_read.min(input),
        cache_write_tokens: cache_write.min(input),
        output_tokens: output,
        error: cost.is_none().then_some(RowError::InvalidCost),
        cost_micros: cost,
        cache_hit,
        at_ms,
    }))
}

fn portkey_row(line: &str) -> RowOut {
    if !is_object_text(line) {
        return RowOut::Rejected("invalid_row");
    }
    let Ok(r) = serde_json::from_str::<PortkeyRow>(line) else {
        return RowOut::Rejected("invalid_row");
    };
    let Some(gw_id) = json_id(r.id.as_ref()) else {
        return RowOut::Rejected("invalid_id");
    };
    let Some(at_ms) = json_time_ms(r.created_at.as_ref()) else {
        return RowOut::Rejected("invalid_time");
    };
    let (Some(input), Some(output)) = (json_tokens(r.req_units.as_ref()), json_tokens(r.res_units.as_ref())) else {
        return RowOut::Rejected("invalid_tokens");
    };
    let usd = match &r.cost_currency {
        None | Some(Value::Null) => true,
        Some(Value::String(c)) => c.trim().eq_ignore_ascii_case("usd"),
        Some(_) => false,
    };
    let (cost, error) = if !usd {
        (None, Some(RowError::Currency))
    } else {
        match json_money(r.cost.as_ref(), 4) {
            Some(c) => (Some(c), None),
            None => (None, Some(RowError::InvalidCost)),
        }
    };
    let cache_hit = match &r.cache_status {
        Some(Value::String(s)) => {
            let up = s.trim().to_ascii_uppercase();
            up == "HIT" || up.split_whitespace().collect::<Vec<_>>() == ["SEMANTIC", "HIT"]
        }
        _ => false,
    };
    RowOut::Row(Box::new(GwRow {
        gw_id,
        call_id: json_id(r.trace_id.as_ref()),
        cc_request_id: cc_request_id_of(r.metadata.as_ref()),
        model: model_of(r.ai_model.as_ref()),
        input_tokens: input,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        output_tokens: output,
        cost_micros: cost,
        cache_hit,
        at_ms,
        error,
        cc_key: None,
    }))
}

/// Parses one log page: LiteLLM `/spend/logs/v2` JSON (`{"data": [rows], "page", "total_pages", …}`) or Portkey
/// export JSONL (one row object per line). Only allow-listed fields are kept (see [`GwRow`]); a row that cannot be
/// kept is counted in [`Page::rejected`]. Errors: `page_too_large` (over [`MAX_PAGE_BYTES`]), `invalid_page`
/// (LiteLLM text that is not a JSON object with a `data` array), `too_many_rows` (over [`MAX_ROWS`]).
pub fn parse_logs(kind: Kind, page: &str) -> Result<Page, &'static str> {
    parse_logs_keyed(kind, page, None)
}

/// [`parse_logs`], also marking each row with [`GwRow::cc_key`] against `keys`: the SHA-256 hex digests of CC's
/// own gateway keys (made by [`key_hashes`]; never output).
pub fn parse_logs_keyed(kind: Kind, page: &str, keys: Option<&BTreeSet<String>>) -> Result<Page, &'static str> {
    if page.len() > MAX_PAGE_BYTES {
        return Err("page_too_large");
    }
    let text = quote_non_finite(page);
    let mut out = Page { rows: Vec::new(), rejected: BTreeMap::new(), page: None, total_pages: None, total_is_capped: None };
    let mut seen: BTreeSet<String> = BTreeSet::new();
    let mut take = |row: RowOut, out: &mut Page| match row {
        RowOut::Row(r) => {
            if seen.insert(r.gw_id.clone()) {
                out.rows.push(*r);
            } else {
                *out.rejected.entry("duplicate_id").or_insert(0) += 1;
            }
        }
        RowOut::Rejected(why) => *out.rejected.entry(why).or_insert(0) += 1,
    };
    match kind {
        Kind::Litellm => {
            if !is_object_text(&text) {
                return Err("invalid_page");
            }
            let p: LitellmPage = serde_json::from_str(&text).map_err(|_| "invalid_page")?;
            if p.data.len() > MAX_ROWS {
                return Err("too_many_rows");
            }
            out.page = page_number(p.page.as_ref());
            out.total_pages = page_number(p.total_pages.as_ref());
            out.total_is_capped = p.total_is_capped.as_ref().and_then(Value::as_bool);
            for raw in p.data {
                take(litellm_row(raw.get(), keys), &mut out);
            }
        }
        Kind::Portkey => {
            let mut n = 0usize;
            for line in text.lines() {
                let line = line.trim();
                if line.is_empty() {
                    continue;
                }
                n += 1;
                if n > MAX_ROWS {
                    return Err("too_many_rows");
                }
                take(portkey_row(line), &mut out);
            }
        }
    }
    Ok(out)
}

// ---------------------------------------------------------------------------------------------------------------
// Reconciliation
// ---------------------------------------------------------------------------------------------------------------

/// One CC request of the window (`cc_llm_usage` joined with `cc_request_gateways`).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CcRow {
    /// CC's request id.
    pub request_id: String,
    /// The model the reply reported (priced with [`Prices`]).
    pub model: String,
    /// Uncached input tokens.
    pub input_tokens: i64,
    /// Cache-read tokens.
    pub cache_read_tokens: i64,
    /// All cache-write tokens.
    pub cache_write_tokens: i64,
    /// The 1-hour part of the cache writes.
    #[serde(default)]
    pub cache_write_1h_tokens: i64,
    /// Output tokens.
    pub output_tokens: i64,
    /// When the request arrived at CC (not when its usage was recorded: a stream's usage comes at its end), Unix
    /// milliseconds — the time a gateway logs as the call's start.
    pub at_ms: i64,
    /// The gateway call id CC recorded from the reply ([`ReplyFacts::gateway_call_id`]).
    #[serde(default)]
    pub gateway_call_id: Option<String>,
    /// Whether CC merged `cc_request_id` into the gateway's metadata header for this request (the G26
    /// `correlation` column). Required: a gateway row's `cc_request_id` is trusted only for requests where this is
    /// `true`, because otherwise the client's own metadata (possibly naming another request) was forwarded.
    pub merged_metadata: bool,
    /// The reply was a gateway cache hit by its header ([`ReplyFacts::gateway_cache_hit`]).
    #[serde(default)]
    pub gateway_cache_hit: bool,
    /// The outer request this one relayed (G15); relay rows are excluded from reconciliation.
    #[serde(default)]
    pub relay_of: Option<String>,
}

impl CcRow {
    fn usage(&self) -> UsageRow {
        UsageRow {
            input: self.input_tokens,
            cache_read: self.cache_read_tokens,
            cache_write: self.cache_write_tokens,
            cache_write_1h: self.cache_write_1h_tokens,
            output: self.output_tokens, ..Default::default()
        }
    }
}

/// Options of one reconciliation.
#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Params {
    /// The log pull failed with this code (`[a-z0-9_]`, ≤ 64): the verdict is `unknown` and the code is reported.
    #[serde(default)]
    pub pull_error: Option<String>,
    /// Also list every matched pair ([`Report::pairs`]); the host stores them (G18 re-examination). Off by default,
    /// so the report is unchanged for callers that do not ask.
    #[serde(default)]
    pub pairs: bool,
    /// The rows are an inbound direction's (the gateway calls CC): an unmatched gateway row that is a cache hit was
    /// answered by the gateway and never reached CC, so it is left out of the gateway-side share and counted in
    /// [`Report::inbound_cache_hits`].
    #[serde(default)]
    pub inbound: bool,
}

/// Why a matched pair differs, in G21 order (the first that applies).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Class {
    /// The gateway served the reply from its cache (by its log or CC's header record); excluded from the totals.
    GatewayCacheHit,
    /// CC cannot price the model, or the gateway row has no usable USD cost; excluded from the totals.
    Unpriced,
    /// The model families differ.
    ModelMismatch,
    /// The token tuple (input-side total, output) differs.
    TokenMismatch,
    /// Same model and tokens, different price.
    PriceMismatch,
}

const CLASSES: [Class; 5] = [Class::GatewayCacheHit, Class::Unpriced, Class::ModelMismatch, Class::TokenMismatch, Class::PriceMismatch];

/// The window verdict (G21).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Verdict {
    /// ≥ 99% of rows matched on each side and the matched totals within 1% of the gateway total.
    Ok,
    /// Otherwise.
    Drift,
    /// The log pull failed.
    Unknown,
}

/// How a pair was matched (G19).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum By {
    RequestId,
    CallId,
    Fingerprint,
}

/// Totals over the matched pairs that count (gateway cache hits and unpriced pairs excluded).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Totals {
    /// CC's priced cost, micro-dollars.
    pub cc_micros: i64,
    /// The gateway's cost, micro-dollars.
    pub gw_micros: i64,
    /// `cc_micros − gw_micros`.
    pub diff_micros: i64,
    /// `diff_micros` as a percentage of `gw_micros`, rounded half away from zero to 4 decimals (display only; the
    /// verdict is integer). `0` when both are 0; `null` when only the gateway total is 0.
    pub diff_pct: Option<f64>,
}

/// Matched pairs by method.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct MatchedBy {
    /// By the gateway row's `cc_request_id` (trusted requests only).
    pub cc_request_id: u64,
    /// By the call / trace id CC recorded, unique on both sides.
    pub call_id: u64,
    /// By fingerprint: model family, token tuple, ±30 s, unique on both sides.
    pub fingerprint: u64,
}

/// One matched pair (only with [`Params::pairs`]).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Pair {
    /// CC's request id.
    pub cc_request_id: String,
    /// The gateway row id.
    pub gw_id: String,
    /// How the pair was matched: `cc_request_id`, `call_id` or `fingerprint`.
    pub by: &'static str,
    /// The pair's discrepancy class, if any (`null`: within tolerance).
    pub class: Option<Class>,
}

/// One per-request discrepancy.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Discrepancy {
    /// CC's request id.
    pub cc_request_id: String,
    /// The gateway row id.
    pub gw_id: String,
    /// Why they differ.
    pub class: Class,
    /// CC's priced cost (`null` when CC cannot price the model).
    pub cc_micros: Option<i64>,
    /// The gateway's cost (`null` when the row has no usable USD cost).
    pub gw_micros: Option<i64>,
}

/// The result of one reconciliation.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Report {
    /// Totals over counted matched pairs.
    pub totals: Totals,
    /// Matched pairs (every class).
    pub matched: u64,
    /// Matched pairs by method.
    pub matched_by: MatchedBy,
    /// CC rows (relays excluded) without a gateway row.
    pub unmatched_cc: u64,
    /// Gateway rows without a CC row.
    pub unmatched_gw: u64,
    /// CC relay rows left out (G15).
    pub relays_excluded: u64,
    /// Discrepancies per class (every class listed, 0 included).
    pub classes: BTreeMap<Class, u64>,
    /// The largest [`MAX_DISCREPANCIES`] discrepancies, largest difference first (ties by ids).
    pub discrepancies: Vec<Discrepancy>,
    /// Models of CC rows (relays excluded) that the price table cannot price, sorted, distinct.
    pub unpriced_models: Vec<String>,
    /// Request ids of the unmatched CC rows, sorted (re-examined later by the host).
    pub unmatched_cc_ids: Vec<String>,
    /// Ids of the unmatched gateway rows, sorted (rows outside CC left out).
    pub unmatched_gw_ids: Vec<String>,
    /// Unmatched gateway rows made with a key that is not CC's and naming no request CC merged its id into:
    /// traffic that never went through CC. Left out of `unmatched_gw`, the gateway-side share and the totals.
    #[serde(skip_serializing_if = "is_zero")]
    pub outside_cc: u64,
    /// Their ids, sorted.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub outside_cc_ids: Vec<String>,
    /// Inbound only ([`Params::inbound`]): unmatched gateway cache hits (answered by the gateway, never sent to CC).
    /// Left out of `unmatched_gw`, the gateway-side share and the totals.
    #[serde(skip_serializing_if = "is_zero")]
    pub inbound_cache_hits: u64,
    /// The window verdict.
    pub verdict: Verdict,
    /// The pull error code when the verdict is `unknown`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    /// Every matched pair, sorted by CC request id (only with [`Params::pairs`]).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pairs: Option<Vec<Pair>>,
}

fn is_zero(n: &u64) -> bool {
    *n == 0
}

fn valid_tokens(t: i64) -> bool {
    (0..=MAX_TOKENS).contains(&t)
}

fn check_cc(r: &CcRow) -> bool {
    valid_id(&r.request_id)
        && valid_model(&r.model)
        && [r.input_tokens, r.cache_read_tokens, r.cache_write_tokens, r.cache_write_1h_tokens, r.output_tokens].into_iter().all(valid_tokens)
        && (0..=MAX_AT_MS).contains(&r.at_ms)
        && r.gateway_call_id.as_deref().is_none_or(valid_id)
        && r.relay_of.as_deref().is_none_or(valid_id)
}

fn check_gw(r: &GwRow) -> bool {
    valid_id(&r.gw_id)
        && r.call_id.as_deref().is_none_or(valid_id)
        && r.cc_request_id.as_deref().is_none_or(valid_id)
        && valid_model(&r.model)
        && [r.input_tokens, r.cache_read_tokens, r.cache_write_tokens, r.output_tokens].into_iter().all(valid_tokens)
        && r.cost_micros.is_none_or(|c| (0..=MAX_COST_MICROS).contains(&c))
        && (r.cost_micros.is_some() != r.error.is_some())
        && (0..=MAX_AT_MS).contains(&r.at_ms)
}

/// Usage priced into micro-dollars (rounded half away from zero, never negative, capped at [`MAX_COST_MICROS`]).
fn cc_micros(prices: &Prices, r: &CcRow) -> Option<i64> {
    prices.lookup(&r.model)?;
    let usd = prices.cost(&r.model, &r.usage());
    if !usd.is_finite() || usd <= 0.0 {
        return Some(0);
    }
    Some((usd * 1e6).round().min(MAX_COST_MICROS as f64) as i64)
}

/// Indices into a time-sorted bucket within ±[`FINGERPRINT_WINDOW_MS`] of `at`.
fn window(bucket: &[(i64, usize)], at: i64) -> &[(i64, usize)] {
    let lo = bucket.partition_point(|&(t, _)| t < at - FINGERPRINT_WINDOW_MS);
    let hi = bucket.partition_point(|&(t, _)| t <= at + FINGERPRINT_WINDOW_MS);
    &bucket[lo..hi.max(lo)]
}

/// Reconciles CC's rows of a window with a gateway's rows (G19–G23).
///
/// Matching, in order, each one-to-one: (1) a gateway row's `cc_request_id`, only for CC rows with
/// `merged_metadata: true`, only when exactly one gateway row names that id, and not when CC recorded a different
/// call id; (2) the call id CC recorded, unique among the unmatched rows on both sides; (3) fingerprint — the same
/// model family and token tuple (input-side total, output) within ±30 s, unique on both sides; an ambiguous group
/// (chained within ±30 s) with equal counts on both sides is paired in time order when every pair is within ±30 s,
/// else it stays unmatched. CC relay rows are left out; with [`Params::inbound`] unmatched gateway cache hits are
/// counted apart ([`Report::inbound_cache_hits`]). A matched pair is a gateway cache hit or unpriced (both excluded from the totals and
/// listed), else counted; a counted pair whose difference exceeds both 2 micros and 1% of the gateway cost is a
/// discrepancy classed model / token / price mismatch.
///
/// Errors: `too_many_rows`, `invalid_cc_rows` / `invalid_gw_rows` (a field out of range or not an id),
/// `duplicate_request_id`, `duplicate_gateway_id`, `invalid_params`.
pub fn reconcile(cc: &[CcRow], gw: &[GwRow], prices: &Prices, params: &Params) -> Result<Report, &'static str> {
    if cc.len() > MAX_ROWS || gw.len() > MAX_ROWS {
        return Err("too_many_rows");
    }
    if let Some(e) = &params.pull_error {
        if e.is_empty() || e.len() > MAX_ERROR_CODE || !e.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_') {
            return Err("invalid_params");
        }
    }
    if !cc.iter().all(check_cc) {
        return Err("invalid_cc_rows");
    }
    if !gw.iter().all(check_gw) {
        return Err("invalid_gw_rows");
    }
    let mut ids: HashMap<&str, usize> = HashMap::with_capacity(cc.len());
    for (i, r) in cc.iter().enumerate() {
        if ids.insert(r.request_id.as_str(), i).is_some() {
            return Err("duplicate_request_id");
        }
    }
    let mut gw_ids: HashMap<&str, usize> = HashMap::with_capacity(gw.len());
    for (j, r) in gw.iter().enumerate() {
        if gw_ids.insert(r.gw_id.as_str(), j).is_some() {
            return Err("duplicate_gateway_id");
        }
    }
    drop(gw_ids);

    let active: Vec<bool> = cc.iter().map(|r| r.relay_of.is_none()).collect();
    let relays = active.iter().filter(|a| !**a).count() as u64;
    let mut cc_pair: Vec<Option<(usize, By)>> = vec![None; cc.len()];
    let mut gw_taken: Vec<bool> = vec![false; gw.len()];

    // (1) cc_request_id from the gateway's metadata, trusted only where CC merged it.
    let mut claims: HashMap<&str, u32> = HashMap::new();
    for r in gw {
        if let Some(id) = r.cc_request_id.as_deref() {
            *claims.entry(id).or_insert(0) += 1;
        }
    }
    for (j, r) in gw.iter().enumerate() {
        let Some(id) = r.cc_request_id.as_deref() else { continue };
        if claims.get(id) != Some(&1) {
            continue;
        }
        let Some(&i) = ids.get(id) else { continue };
        let c = &cc[i];
        if !active[i] || !c.merged_metadata || cc_pair[i].is_some() {
            continue;
        }
        if let (Some(a), Some(b)) = (c.gateway_call_id.as_deref(), r.call_id.as_deref()) {
            if a != b {
                continue;
            }
        }
        cc_pair[i] = Some((j, By::RequestId));
        gw_taken[j] = true;
    }

    // (2) the call / trace id CC recorded, unique among the unmatched rows on both sides.
    let mut cc_calls: HashMap<&str, (u32, usize)> = HashMap::new();
    for (i, r) in cc.iter().enumerate() {
        if let (true, None, Some(id)) = (active[i], cc_pair[i], r.gateway_call_id.as_deref()) {
            let e = cc_calls.entry(id).or_insert((0, i));
            e.0 += 1;
        }
    }
    let mut gw_calls: HashMap<&str, (u32, usize)> = HashMap::new();
    for (j, r) in gw.iter().enumerate() {
        if let (false, Some(id)) = (gw_taken[j], r.call_id.as_deref()) {
            let e = gw_calls.entry(id).or_insert((0, j));
            e.0 += 1;
        }
    }
    for (id, (n, i)) in &cc_calls {
        if let (1, Some(&(1, j))) = (*n, gw_calls.get(id)) {
            cc_pair[*i] = Some((j, By::CallId));
            gw_taken[j] = true;
        }
    }

    // (3) fingerprint: model family + token tuple, ±30 s, unique on both sides.
    type Key = (String, i64, i64);
    let mut cc_b: HashMap<Key, Vec<(i64, usize)>> = HashMap::new();
    for (i, r) in cc.iter().enumerate() {
        if active[i] && cc_pair[i].is_none() {
            let key = (model_family(&r.model), r.usage().in_tokens(), r.output_tokens);
            cc_b.entry(key).or_default().push((r.at_ms, i));
        }
    }
    let mut gw_b: HashMap<Key, Vec<(i64, usize)>> = HashMap::new();
    for (j, r) in gw.iter().enumerate() {
        // Inbound, a gateway cache hit never reached CC: never a fingerprint candidate (it would make a group of
        // identical requests ambiguous).
        if !gw_taken[j] && !(params.inbound && r.cache_hit) {
            gw_b.entry((model_family(&r.model), r.input_tokens, r.output_tokens)).or_default().push((r.at_ms, j));
        }
    }
    for v in cc_b.values_mut().chain(gw_b.values_mut()) {
        v.sort_unstable();
    }
    let mut found = Vec::new();
    for (key, cs) in &cc_b {
        let Some(gs) = gw_b.get(key) else { continue };
        for &(at, i) in cs {
            if let [(gat, j)] = window(gs, at) {
                if let [(_, back)] = window(cs, *gat) {
                    if *back == i {
                        found.push((i, *j));
                    }
                }
            }
        }
    }
    for (i, j) in found {
        cc_pair[i] = Some((j, By::Fingerprint));
        gw_taken[j] = true;
    }
    // (3b) an ambiguous group: the rows left of one fingerprint, chained in time (each within ±30 s of the next),
    // with as many CC rows as gateway rows are paired in time order — they are cost-equivalent by construction (same
    // model family and token tuple) — provided every such pair is within ±30 s. Unequal counts stay unmatched.
    let mut keys: Vec<&Key> = cc_b.keys().filter(|k| gw_b.contains_key(*k)).collect();
    keys.sort_unstable();
    for key in keys {
        let mut events: Vec<(i64, bool, usize)> = cc_b[key]
            .iter()
            .filter(|(_, i)| cc_pair[*i].is_none())
            .map(|&(t, i)| (t, false, i))
            .chain(gw_b[key].iter().filter(|(_, j)| !gw_taken[*j]).map(|&(t, j)| (t, true, j)))
            .collect();
        events.sort_unstable();
        let mut start = 0;
        while start < events.len() {
            let mut end = start + 1;
            while end < events.len() && events[end].0 - events[end - 1].0 <= FINGERPRINT_WINDOW_MS {
                end += 1;
            }
            let group = &events[start..end];
            let cs: Vec<(i64, usize)> = group.iter().filter(|e| !e.1).map(|e| (e.0, e.2)).collect();
            let gs: Vec<(i64, usize)> = group.iter().filter(|e| e.1).map(|e| (e.0, e.2)).collect();
            if !cs.is_empty()
                && cs.len() == gs.len()
                && cs.iter().zip(&gs).all(|(c, g)| (c.0 - g.0).abs() <= FINGERPRINT_WINDOW_MS)
            {
                for (c, g) in cs.iter().zip(&gs) {
                    cc_pair[c.1] = Some((g.1, By::Fingerprint));
                    gw_taken[g.1] = true;
                }
            }
            start = end;
        }
    }

    // Classification and totals.
    let mut classes: BTreeMap<Class, u64> = CLASSES.iter().map(|c| (*c, 0)).collect();
    let mut by = MatchedBy::default();
    let (mut cc_total, mut gw_total) = (0i128, 0i128);
    let mut disc: Vec<(i64, Discrepancy)> = Vec::new();
    let mut unpriced_models: BTreeSet<String> = BTreeSet::new();
    let mut unmatched_cc_ids = Vec::new();
    let mut pairs: Vec<Pair> = Vec::new();
    for (i, c) in cc.iter().enumerate() {
        if !active[i] {
            continue;
        }
        let cm = cc_micros(prices, c);
        if cm.is_none() {
            unpriced_models.insert(c.model.clone());
        }
        let Some((j, how)) = cc_pair[i] else {
            unmatched_cc_ids.push(c.request_id.clone());
            continue;
        };
        match how {
            By::RequestId => by.cc_request_id += 1,
            By::CallId => by.call_id += 1,
            By::Fingerprint => by.fingerprint += 1,
        }
        let g = &gw[j];
        let class = if g.cache_hit || c.gateway_cache_hit {
            Some(Class::GatewayCacheHit)
        } else {
            match (cm, g.cost_micros) {
                (Some(a), Some(b)) => {
                    cc_total += i128::from(a);
                    gw_total += i128::from(b);
                    let d = (a - b).abs();
                    if d > FLOOR_MICROS && i128::from(d) * 100 > i128::from(b) {
                        Some(if model_family(&c.model) != model_family(&g.model) {
                            Class::ModelMismatch
                        } else if (c.usage().in_tokens(), c.output_tokens) != (g.input_tokens, g.output_tokens) {
                            Class::TokenMismatch
                        } else {
                            Class::PriceMismatch
                        })
                    } else {
                        None
                    }
                }
                _ => Some(Class::Unpriced),
            }
        };
        if params.pairs {
            let by = match how {
                By::RequestId => "cc_request_id",
                By::CallId => "call_id",
                By::Fingerprint => "fingerprint",
            };
            pairs.push(Pair { cc_request_id: c.request_id.clone(), gw_id: g.gw_id.clone(), by, class });
        }
        if let Some(class) = class {
            *classes.entry(class).or_insert(0) += 1;
            let size = match (cm, g.cost_micros) {
                (Some(a), Some(b)) => (a - b).abs(),
                (Some(a), None) => a,
                (None, Some(b)) => b,
                (None, None) => 0,
            };
            disc.push((size, Discrepancy { cc_request_id: c.request_id.clone(), gw_id: g.gw_id.clone(), class, cc_micros: cm, gw_micros: g.cost_micros }));
        }
    }
    disc.sort_by(|(sa, a), (sb, b)| sb.cmp(sa).then_with(|| a.cc_request_id.cmp(&b.cc_request_id)).then_with(|| a.gw_id.cmp(&b.gw_id)));
    disc.truncate(MAX_DISCREPANCIES);
    unmatched_cc_ids.sort();
    let merged_ids: HashSet<&str> = cc.iter().filter(|r| r.merged_metadata).map(|r| r.request_id.as_str()).collect();
    let (mut unmatched_gw_ids, mut outside_cc_ids) = (Vec::new(), Vec::new());
    let mut inbound_cache_hits = 0u64;
    for (r, taken) in gw.iter().zip(&gw_taken) {
        if *taken {
            continue;
        }
        let ours = r.cc_request_id.as_deref().is_some_and(|id| merged_ids.contains(id));
        if r.cc_key == Some(false) && !ours {
            outside_cc_ids.push(r.gw_id.clone());
        } else if params.inbound && r.cache_hit {
            inbound_cache_hits += 1;
        } else {
            unmatched_gw_ids.push(r.gw_id.clone());
        }
    }
    unmatched_gw_ids.sort();
    outside_cc_ids.sort();

    let matched = by.cc_request_id + by.call_id + by.fingerprint;
    let n_cc = cc.len() as u64 - relays;
    let n_gw = (gw.len() - outside_cc_ids.len()) as u64 - inbound_cache_hits;
    let diff = cc_total - gw_total;
    let share_ok = u128::from(matched) * 100 >= u128::from(n_cc) * 99 && u128::from(matched) * 100 >= u128::from(n_gw) * 99;
    let cost_ok = diff.abs() * 100 <= gw_total;
    let verdict = if params.pull_error.is_some() {
        Verdict::Unknown
    } else if share_ok && cost_ok {
        Verdict::Ok
    } else {
        Verdict::Drift
    };
    let diff_pct = if gw_total == 0 {
        (diff == 0).then_some(0.0)
    } else {
        let num = diff * 1_000_000;
        let (mut q, r) = (num / gw_total, num % gw_total);
        if r.abs() * 2 >= gw_total {
            q += num.signum();
        }
        Some(q as f64 / 10_000.0)
    };
    let clamp = |v: i128| i64::try_from(v).unwrap_or(if v < 0 { i64::MIN } else { i64::MAX });
    Ok(Report {
        totals: Totals { cc_micros: clamp(cc_total), gw_micros: clamp(gw_total), diff_micros: clamp(diff), diff_pct },
        matched,
        matched_by: by,
        unmatched_cc: unmatched_cc_ids.len() as u64,
        unmatched_gw: unmatched_gw_ids.len() as u64,
        relays_excluded: relays,
        classes,
        discrepancies: disc.into_iter().map(|(_, d)| d).collect(),
        unpriced_models: unpriced_models.into_iter().collect(),
        unmatched_cc_ids,
        unmatched_gw_ids,
        outside_cc: outside_cc_ids.len() as u64,
        outside_cc_ids,
        inbound_cache_hits,
        verdict,
        error: params.pull_error.clone(),
        pairs: params.pairs.then(|| {
            pairs.sort_by(|a, b| a.cc_request_id.cmp(&b.cc_request_id));
            pairs
        }),
    })
}

// ---------------------------------------------------------------------------------------------------------------
// JSON entry points (bindings call these and add nothing but type conversion)
// ---------------------------------------------------------------------------------------------------------------

/// [`reply_facts`] over JSON: `kind` (`litellm` | `portkey`), `headers_json` an array of `[name, value]` pairs →
/// [`ReplyFacts`] as JSON. Errors (fixed codes): `unknown_kind`, `invalid_headers`.
pub fn reply_facts_json(kind: &str, headers_json: &str) -> Result<String, String> {
    let kind = Kind::from_name(kind).ok_or("unknown_kind")?;
    if headers_json.len() > MAX_HEADERS * (MAX_HEADER_NAME + MAX_HEADER_VALUE + 16) {
        return Err("invalid_headers".into());
    }
    let headers: Vec<(String, String)> = serde_json::from_str(headers_json).map_err(|_| "invalid_headers")?;
    let facts = reply_facts(kind, &headers)?;
    serde_json::to_string(&facts).map_err(|_| "internal".into())
}

/// [`parse_logs`] over JSON: the page text as the gateway sent it → [`Page`] as JSON. Errors: `unknown_kind`,
/// `page_too_large`, `invalid_page`, `too_many_rows`.
pub fn parse_logs_json(kind: &str, page: &str) -> Result<String, String> {
    let kind = Kind::from_name(kind).ok_or("unknown_kind")?;
    let p = parse_logs(kind, page)?;
    serde_json::to_string(&p).map_err(|_| "internal".into())
}

/// The most keys [`parse_logs_keyed_json`] takes.
pub const MAX_CC_KEYS: usize = 1000;
/// The longest key [`parse_logs_keyed_json`] takes, in bytes.
pub const MAX_CC_KEY_BYTES: usize = 4096;

/// SHA-256 hex digests (LiteLLM's `hash_token`) of CC's gateway keys; `None` when there is none to compare with.
pub fn key_hashes(keys: &[String]) -> Option<BTreeSet<String>> {
    let out: BTreeSet<String> = keys
        .iter()
        .filter(|k| !k.is_empty())
        .map(|k| Sha256::digest(k.as_bytes()).iter().map(|b| format!("{b:02x}")).collect())
        .collect();
    (!out.is_empty()).then_some(out)
}

/// [`parse_logs_keyed`] over JSON: `keys_json` an array of CC's own gateway key values (hashed here, never output;
/// `[]` marks nothing). Errors as [`parse_logs_json`], plus `invalid_keys`.
pub fn parse_logs_keyed_json(kind: &str, page: &str, keys_json: &str) -> Result<String, String> {
    let kind = Kind::from_name(kind).ok_or("unknown_kind")?;
    if keys_json.len() > MAX_CC_KEYS * (MAX_CC_KEY_BYTES + 8) {
        return Err("invalid_keys".into());
    }
    let keys: Vec<String> = serde_json::from_str(keys_json).map_err(|_| "invalid_keys")?;
    if keys.len() > MAX_CC_KEYS || keys.iter().any(|k| k.len() > MAX_CC_KEY_BYTES) {
        return Err("invalid_keys".into());
    }
    let hashes = key_hashes(&keys);
    let p = parse_logs_keyed(kind, page, hashes.as_ref())?;
    serde_json::to_string(&p).map_err(|_| "internal".into())
}

/// [`reconcile`] over JSON: `cc_rows_json` an array of [`CcRow`], `gw_rows_json` an array of [`GwRow`] (as
/// [`parse_logs`] returns them), `prices_json` a [`Prices`] table, `params_json` [`Params`] (`{}` or empty text for
/// none) → [`Report`] as JSON. Unknown fields are refused. Errors: `invalid_cc_rows`, `invalid_gw_rows`,
/// `invalid_prices`, `invalid_params`, `too_many_rows`, `duplicate_request_id`, `duplicate_gateway_id`.
pub fn reconcile_json(cc_rows_json: &str, gw_rows_json: &str, prices_json: &str, params_json: &str) -> Result<String, String> {
    if cc_rows_json.len() > MAX_ROWS_BYTES || gw_rows_json.len() > MAX_ROWS_BYTES {
        return Err("too_many_rows".into());
    }
    let cc: Vec<CcRow> = serde_json::from_str(cc_rows_json).map_err(|_| "invalid_cc_rows")?;
    let gw: Vec<GwRow> = serde_json::from_str(gw_rows_json).map_err(|_| "invalid_gw_rows")?;
    let prices = Prices::from_json(prices_json).map_err(|_| "invalid_prices")?;
    let params: Params = if params_json.trim().is_empty() {
        Params::default()
    } else {
        serde_json::from_str(params_json).map_err(|_| "invalid_params")?
    };
    let report = reconcile(&cc, &gw, &prices, &params)?;
    serde_json::to_string(&report).map_err(|_| "internal".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decimal_scaled_is_exact_and_rounds_half_away_from_zero() {
        assert_eq!(usd_text_to_micros("0.000123456"), Some(123));
        assert_eq!(usd_text_to_micros("0.0000125"), Some(13));
        assert_eq!(usd_text_to_micros("0.0000124999"), Some(12));
        assert_eq!(usd_text_to_micros("1.25e-05"), Some(13));
        assert_eq!(usd_text_to_micros("1E2"), Some(100_000_000));
        assert_eq!(usd_text_to_micros("0"), Some(0));
        assert_eq!(usd_text_to_micros("-0.0"), Some(0));
        assert_eq!(usd_text_to_micros("0.0000004"), Some(0));
        assert_eq!(usd_text_to_micros("0.0000005"), Some(1));
        assert_eq!(usd_text_to_micros("1e-400"), Some(0));
        assert_eq!(cents_text_to_micros("1.5"), Some(15_000));
        assert_eq!(cents_text_to_micros("0.00005"), Some(1));
        for bad in ["-1", "-0.000001", "NaN", "Infinity", "-Infinity", "", "1.2.3", "1e", "abc", "0x10", "1e99999", ". ", "."] {
            assert_eq!(usd_text_to_micros(bad), None, "{bad}");
        }
        assert_eq!(usd_text_to_micros("1000000"), Some(MAX_COST_MICROS));
        assert_eq!(usd_text_to_micros("1000000.000001"), None);
        assert_eq!(decimal_scaled("99999999999999999999", 6), None);
    }

    #[test]
    fn iso_times_parse_to_milliseconds() {
        assert_eq!(iso_to_ms("1970-01-01T00:00:00Z"), Some(0));
        assert_eq!(iso_to_ms("2026-10-12T04:30:00Z"), Some(1_791_779_400_000));
        assert_eq!(iso_to_ms("2026-10-12 04:30:00.123456"), Some(1_791_779_400_123));
        assert_eq!(iso_to_ms("2026-10-12T10:00:00+05:30"), Some(1_791_779_400_000));
        assert_eq!(iso_to_ms("2026-10-12T10:00:00.5+0530"), Some(1_791_779_400_500));
        for bad in ["2026-02-30T00:00:00Z", "2026-10-12", "1969-12-31T23:59:59Z", "2026-10-12T24:00:00Z", "2026-10-12T04:30:00Zjunk", "2026-10-12T04:30:00.Z"] {
            assert_eq!(iso_to_ms(bad), None, "{bad}");
        }
    }

    #[test]
    fn model_families_ignore_provider_version_and_date() {
        assert_eq!(model_family("anthropic/claude-haiku-4-5-20251001"), "claude-haiku-4-5");
        assert_eq!(model_family("claude-3-5-sonnet@20240620"), "claude-3-5-sonnet");
        assert_eq!(model_family("gpt-4o-2024-08-06"), "gpt-4o");
        assert_eq!(model_family("GPT-4o"), "gpt-4o");
        assert_eq!(model_family(""), "");
    }

    #[test]
    fn non_finite_literals_are_quoted_outside_strings_only() {
        assert_eq!(quote_non_finite(r#"{"a":NaN,"b":"NaN x","c":-Infinity,"d":"\"Infinity"}"#),
                   r#"{"a":"NaN","b":"NaN x","c":"-Infinity","d":"\"Infinity"}"#);
    }
    #[test]
    fn pairs_are_listed_only_when_asked() {
        let prices = r#"{"models": [["claude-haiku-4-5", {"input": 1.0, "output": 5.0, "cached_input": 0.1, "cache_write": 1.25}]], "default": {"input": 1.0, "output": 5.0, "cached_input": 0.1, "cache_write": 1.25}}"#;
        let cc = r#"[{"request_id": "r1", "model": "claude-haiku-4-5", "input_tokens": 1000, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 100, "at_ms": 1000, "merged_metadata": true},
                     {"request_id": "r2", "model": "claude-haiku-4-5", "input_tokens": 2000, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 100, "at_ms": 1000, "merged_metadata": false},
                     {"request_id": "r3", "model": "claude-haiku-4-5", "input_tokens": 3000, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 100, "at_ms": 1000, "merged_metadata": false}]"#;
        let gw = r#"[{"gw_id": "g1", "cc_request_id": "r1", "model": "claude-haiku-4-5", "input_tokens": 1000, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 100, "cost_micros": 1500, "cache_hit": false, "at_ms": 1000},
                     {"gw_id": "g2", "model": "claude-haiku-4-5", "input_tokens": 2000, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 100, "cost_micros": 9000, "cache_hit": false, "at_ms": 2000}]"#;
        let plain: Value = serde_json::from_str(&reconcile_json(cc, gw, prices, "{}").unwrap()).unwrap();
        assert!(plain.get("pairs").is_none());
        let with: Value = serde_json::from_str(&reconcile_json(cc, gw, prices, r#"{"pairs": true}"#).unwrap()).unwrap();
        assert_eq!(with["pairs"], serde_json::json!([
            {"cc_request_id": "r1", "gw_id": "g1", "by": "cc_request_id", "class": null},
            {"cc_request_id": "r2", "gw_id": "g2", "by": "fingerprint", "class": "price_mismatch"}]));
        let mut rest = with.clone();
        rest.as_object_mut().unwrap().remove("pairs");
        assert_eq!(rest, plain);
    }
}
