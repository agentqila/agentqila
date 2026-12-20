//! Invoice reconciliation: parse a provider usage export and compare it with what the proxy recorded.
//!
//! **Parsing is table-driven.** A provider is a [`Spec`]: lists of column aliases per canonical field (day, model,
//! input, output, cache read, cache write, cost, and for AWS the usage-type / quantity / unit triple). A header or a
//! JSON key matches an alias after it is lower-cased with every non-alphanumeric character removed; an alias ending in
//! `*` matches a prefix. JSON is flattened (`cache_creation.ephemeral_5m_input_tokens` becomes the key
//! `cachecreationephemeral5minputtokens`), a bucket's own fields (`starting_at`, `start_time`) are inherited by its
//! `results`, and the Cost Explorer `ResultsByTime` shape is turned into the same flat records. A new export layout
//! is a new alias in a table, not new code.
//!
//! **Comparing** is per day and per model (the model name normalised by [`model_key`], so `us.anthropic.claude-...-v1:0`
//! and `claude-...-20250929` meet). Both sides are in UTC days. The recorded side is the provider-reported usage the
//! proxy stored; the invoice side is the file. Per row: the absolute and percent difference against the invoice, and a
//! status decided here: `ok` (<= `ok_pct`), `review` (<= `review_pct`), `mismatch` (above). Totals are token counts
//! (input + output + cache read + cache write, each as the provider bills them) and, when the file carries a cost,
//! dollars.
//!
//! No I/O; an error never echoes the file.

use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

/// The default threshold of `ok`, in percent.
pub const DEFAULT_OK_PCT: f64 = 1.0;
/// The default threshold of `review`, in percent.
pub const DEFAULT_REVIEW_PCT: f64 = 5.0;
/// The most records one file may hold.
pub const MAX_RECORDS: usize = 500_000;
const EPS: f64 = 1e-9;

/// A canonical field's aliases (normalised keys; a trailing `*` is a prefix match).
type Aliases = &'static [&'static str];

/// One provider's export layout.
pub struct Spec {
    /// The provider word (`anthropic`, `openai`, `bedrock`).
    pub provider: &'static str,
    /// Human label.
    pub label: &'static str,
    day: Aliases,
    model: Aliases,
    input: Aliases,
    output: Aliases,
    cache_read: Aliases,
    /// Every matching column is added (Anthropic splits cache writes by lifetime).
    cache_write: Aliases,
    /// `(alias, multiplier to US dollars)`.
    cost: &'static [(&'static str, f64)],
    usage_type: Aliases,
    quantity: Aliases,
    unit: Aliases,
    service: Aliases,
    /// OpenAI's input count includes the cached part: subtract it so no token is counted twice.
    input_includes_cache: bool,
    /// The usage-type column names the model and the token kind (AWS).
    by_usage_type: bool,
    /// What the layout is built from (shown in the schema; every layout is unverified against a live export).
    formats: &'static str,
}

const ANTHROPIC: Spec = Spec {
    provider: "anthropic",
    label: "Anthropic usage and cost report (CSV or JSON)",
    day: &["startingat", "usagedateutc", "usagedate", "date", "day", "bucketstart", "starttime"],
    model: &["model", "modelversion", "modelid"],
    input: &["uncachedinputtokens", "usageinputtokensnocache", "inputtokensnocache", "inputtokens"],
    output: &["outputtokens", "usageoutputtokens"],
    cache_read: &["cachereadinputtokens", "usageinputtokenscacheread", "inputtokenscacheread", "cachereadtokens"],
    cache_write: &["cachecreation*", "usageinputtokenscachewrite*", "inputtokenscachewrite*", "cachewrite*"],
    cost: &[("costusd", 1.0), ("amountusd", 1.0), ("cost", 1.0), ("usd", 1.0), ("amount", 0.01)],
    usage_type: &[],
    quantity: &[],
    unit: &[],
    service: &[],
    input_includes_cache: false,
    by_usage_type: false,
    formats: "Admin API usage_report/messages and cost_report JSON (data[].results[]); console usage CSV",
};

const OPENAI: Spec = Spec {
    provider: "openai",
    label: "OpenAI usage export (CSV or JSON)",
    day: &["starttimeiso", "starttime", "timestamp", "aggregationtimestamp", "date", "day"],
    model: &["model", "snapshotid", "modelname"],
    input: &["inputtokens", "ncontexttokenstotal", "prompttokens"],
    output: &["outputtokens", "ngeneratedtokenstotal", "completiontokens"],
    cache_read: &["inputcachedtokens", "cachedtokens", "ncachedtokenstotal"],
    cache_write: &[],
    cost: &[("amountvalue", 1.0), ("costusd", 1.0), ("cost", 1.0), ("amountusd", 1.0), ("amount", 1.0)],
    usage_type: &[],
    quantity: &[],
    unit: &[],
    service: &[],
    input_includes_cache: true,
    by_usage_type: false,
    formats: "organization usage/completions and costs JSON (data[].results[]); usage dashboard CSV",
};

const BEDROCK: Spec = Spec {
    provider: "bedrock",
    label: "AWS Bedrock usage (Cost Explorer or Cost and Usage Report, CSV or JSON)",
    day: &["usagestartdate", "lineitemusagestartdate", "timeperiodstart", "startdate", "usagedate", "date", "day", "start"],
    model: &["model", "modelid"],
    input: &[],
    output: &[],
    cache_read: &[],
    cache_write: &[],
    cost: &[("unblendedcost", 1.0), ("lineitemunblendedcost", 1.0), ("blendedcost", 1.0), ("amortizedcost", 1.0),
            ("cost", 1.0), ("costusd", 1.0)],
    usage_type: &["usagetype", "lineitemusagetype", "usagetypegroup", "keys"],
    quantity: &["usagequantity", "lineitemusageamount", "usageamount", "quantity"],
    unit: &["usageunit", "pricingunit", "unit"],
    service: &["service", "lineitemproductcode", "productcode", "productname"],
    input_includes_cache: false,
    by_usage_type: true,
    formats: "Cost Explorer get-cost-and-usage JSON (ResultsByTime[].Groups[]) or CSV grouped by usage type; CUR CSV",
};

const SPECS: [&Spec; 3] = [&ANTHROPIC, &OPENAI, &BEDROCK];

fn spec_of(provider: &str) -> Option<&'static Spec> {
    SPECS.iter().copied().find(|s| s.provider == provider)
}

/// The providers, their layouts and the default thresholds (for a dropdown and the page).
pub fn schema() -> Value {
    json!({
        "providers": SPECS.iter().map(|s| json!({"id": s.provider, "label": s.label, "formats": s.formats})).collect::<Vec<_>>(),
        "statuses": ["ok", "review", "mismatch"],
        "defaults": {"ok_pct": DEFAULT_OK_PCT, "review_pct": DEFAULT_REVIEW_PCT},
        "metrics": ["tokens", "cost"],
    })
}

// ------------------------------------------------------------------------------------------------ small helpers

/// A key as aliases are written: lower case, letters and digits only.
fn norm_key(s: &str) -> String {
    s.chars().filter(|c| c.is_ascii_alphanumeric()).map(|c| c.to_ascii_lowercase()).collect()
}

fn alias_hit(key: &str, alias: &str) -> bool {
    match alias.strip_suffix('*') {
        Some(p) => key.starts_with(p),
        None => key == alias,
    }
}

type Record = BTreeMap<String, String>;

fn first(rec: &Record, aliases: Aliases) -> Option<String> {
    for a in aliases {
        if let Some((_, v)) = rec.iter().find(|(k, v)| alias_hit(k, a) && !v.trim().is_empty()) {
            return Some(v.trim().to_string());
        }
    }
    None
}

fn parse_num(s: &str) -> Option<f64> {
    let t: String = s.trim().chars().filter(|c| !matches!(c, ',' | '$' | ' ' | '\u{a0}')).collect();
    if t.is_empty() {
        return None;
    }
    t.parse::<f64>().ok().filter(|x| x.is_finite())
}

fn tokens_of(s: &str) -> Option<u64> {
    parse_num(s).map(|x| if x <= 0.0 { 0 } else { x.round().min(1e15) as u64 })
}

fn civil(days: i64) -> (i64, u32, u32) {
    // days since 1970-01-01 -> y-m-d (Howard Hinnant's algorithm)
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

fn valid_ymd(y: i64, m: u32, d: u32) -> Option<String> {
    ((1970..=2200).contains(&y) && (1..=12).contains(&m) && (1..=31).contains(&d)).then(|| format!("{y:04}-{m:02}-{d:02}"))
}

/// A UTC calendar day `YYYY-MM-DD` from an ISO date or timestamp, epoch seconds or milliseconds, `M/D/YYYY` or `YYYYMMDD`.
pub fn parse_day(raw: &str) -> Option<String> {
    let s = raw.trim();
    if s.is_empty() {
        return None;
    }
    if let Some(x) = parse_num(s).filter(|_| s.chars().all(|c| c.is_ascii_digit() || c == '.')) {
        if s.len() == 8 && !s.contains('.') {
            let (y, m, d) = (s[0..4].parse().ok()?, s[4..6].parse().ok()?, s[6..8].parse().ok()?);
            return valid_ymd(y, m, d);
        }
        let secs = if x >= 1e11 { x / 1000.0 } else { x };
        if secs >= 86_400.0 {
            let (y, m, d) = civil((secs / 86_400.0).floor() as i64);
            return valid_ymd(y, m, d);
        }
        return None;
    }
    let b = s.as_bytes();
    if s.len() >= 10 && b[4] == b'-' && b[7] == b'-' {
        return valid_ymd(s[0..4].parse().ok()?, s[5..7].parse().ok()?, s[8..10].parse().ok()?);
    }
    if s.len() >= 10 && b[4] == b'/' && b[7] == b'/' {
        return valid_ymd(s[0..4].parse().ok()?, s[5..7].parse().ok()?, s[8..10].parse().ok()?);
    }
    let head = s.split([' ', 'T']).next().unwrap_or("");
    let parts: Vec<&str> = head.split('/').collect();
    if parts.len() == 3 && parts[2].len() == 4 {
        return valid_ymd(parts[2].parse().ok()?, parts[0].parse().ok()?, parts[1].parse().ok()?);
    }
    None
}

/// The key two spellings of one model share: lower case, no `@version`, no region or vendor prefix, no `-v1:0`, no
/// date suffix, letters and digits only.
pub fn model_key(raw: &str) -> String {
    let mut s = raw.trim().to_ascii_lowercase();
    if let Some(i) = s.find('@') {
        s.truncate(i);
    }
    for p in ["us.", "eu.", "apac.", "global.", "us-gov.", "anthropic.", "meta.", "amazon.", "mistral.", "cohere.", "ai21.", "openai."] {
        while let Some(r) = s.strip_prefix(p) {
            s = r.to_string();
        }
    }
    if let Some(i) = s.rfind(':') {
        if s[i + 1..].chars().all(|c| c.is_ascii_digit()) {
            s.truncate(i);
        }
    }
    // trailing -v<digits>
    if let Some(i) = s.rfind("-v") {
        if i + 2 < s.len() && s[i + 2..].chars().all(|c| c.is_ascii_digit()) {
            s.truncate(i);
        }
    }
    // trailing -YYYYMMDD or -YYYY-MM-DD
    let t = s.clone();
    if t.len() > 9 && t[t.len() - 8..].chars().all(|c| c.is_ascii_digit()) && t.as_bytes()[t.len() - 9] == b'-' {
        s.truncate(t.len() - 9);
    } else if t.len() > 11 {
        let tail = &t[t.len() - 10..];
        if tail.as_bytes()[4] == b'-' && tail.as_bytes()[7] == b'-' && tail.chars().filter(|c| *c != '-').all(|c| c.is_ascii_digit()) {
            s.truncate(t.len() - 11);
        }
    }
    norm_key(&s)
}

// ------------------------------------------------------------------------------------------------ file reading

fn csv_records(text: &str) -> Result<Vec<Record>, String> {
    let text = text.trim_start_matches('\u{feff}');
    let head = text.lines().next().unwrap_or("");
    let delim = [',', ';', '\t'].into_iter().max_by_key(|d| head.matches(*d).count()).unwrap_or(',');
    let mut rows: Vec<Vec<String>> = Vec::new();
    let (mut row, mut cell, mut quoted) = (Vec::<String>::new(), String::new(), false);
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        if quoted {
            if c == '"' {
                if chars.peek() == Some(&'"') {
                    cell.push('"');
                    chars.next();
                } else {
                    quoted = false;
                }
            } else {
                cell.push(c);
            }
        } else if c == '"' && cell.is_empty() {
            quoted = true;
        } else if c == delim {
            row.push(std::mem::take(&mut cell));
        } else if c == '\n' || c == '\r' {
            if c == '\r' && chars.peek() == Some(&'\n') {
                chars.next();
            }
            row.push(std::mem::take(&mut cell));
            if row.iter().any(|x| !x.trim().is_empty()) {
                rows.push(std::mem::take(&mut row));
            } else {
                row.clear();
            }
            if rows.len() > MAX_RECORDS + 1 {
                return Err("too many rows".into());
            }
        } else {
            cell.push(c);
        }
    }
    row.push(cell);
    if row.iter().any(|x| !x.trim().is_empty()) {
        rows.push(row);
    }
    let mut it = rows.into_iter();
    let header: Vec<String> = it.next().ok_or("the file is empty")?.iter().map(|h| norm_key(h)).collect();
    Ok(it
        .map(|r| header.iter().cloned().zip(r).filter(|(k, _)| !k.is_empty()).collect::<Record>())
        .collect())
}

fn scalar(v: &Value) -> Option<String> {
    match v {
        Value::String(s) => Some(s.clone()),
        Value::Number(n) => Some(n.to_string()),
        _ => None,
    }
}

fn flatten(prefix: &str, v: &Value, out: &mut Record) {
    match v {
        Value::Object(m) => {
            for (k, x) in m {
                flatten(&format!("{prefix}{}", norm_key(k)), x, out);
            }
        }
        Value::Array(a) if !prefix.is_empty() => {
            // an array of plain strings (Cost Explorer `Keys`) is joined; anything else is not a usage column
            let parts: Vec<String> = a.iter().filter_map(|x| x.as_str().map(String::from)).collect();
            if !parts.is_empty() && parts.len() == a.len() {
                out.insert(prefix.to_string(), parts.join("|"));
            }
        }
        other => {
            if let Some(s) = scalar(other) {
                out.insert(prefix.to_string(), s);
            }
        }
    }
}

const LIST_KEYS: [&str; 6] = ["data", "results", "result", "items", "rows", "buckets"];

fn collect(v: &Value, inherited: &Record, out: &mut Vec<Record>, depth: usize) -> Result<(), String> {
    if depth > 6 {
        return Ok(());
    }
    if out.len() > MAX_RECORDS {
        return Err("too many rows".into());
    }
    match v {
        Value::Array(a) => {
            for x in a {
                collect(x, inherited, out, depth + 1)?;
            }
        }
        Value::Object(m) => {
            if let Some(Value::Array(times)) = m.get("ResultsByTime") {
                return cost_explorer(times, out);
            }
            let list_key = LIST_KEYS.iter().find(|k| matches!(m.get(**k), Some(Value::Array(_))));
            match list_key {
                Some(k) => {
                    let mut inh = inherited.clone();
                    for (key, x) in m {
                        if key != k {
                            if let Some(s) = scalar(x) {
                                inh.insert(norm_key(key), s);
                            }
                        }
                    }
                    collect(&m[*k], &inh, out, depth + 1)?;
                }
                None => {
                    let mut rec = inherited.clone();
                    flatten("", v, &mut rec);
                    out.push(rec);
                }
            }
        }
        _ => {}
    }
    Ok(())
}

fn cost_explorer(times: &[Value], out: &mut Vec<Record>) -> Result<(), String> {
    for t in times {
        let start = t.pointer("/TimePeriod/Start").and_then(Value::as_str).unwrap_or("");
        for g in t.get("Groups").and_then(Value::as_array).into_iter().flatten() {
            let mut rec = Record::new();
            rec.insert("day".into(), start.to_string());
            let keys: Vec<&str> = g.get("Keys").and_then(Value::as_array).into_iter().flatten().filter_map(Value::as_str).collect();
            rec.insert("usagetype".into(), keys.join("|"));
            if let Some(m) = g.get("Metrics").and_then(Value::as_object) {
                for (name, x) in m {
                    let amount = x.get("Amount").and_then(Value::as_str).map(String::from).or_else(|| x.get("Amount").and_then(scalar));
                    let Some(a) = amount else { continue };
                    if name == "UsageQuantity" {
                        rec.insert("usagequantity".into(), a);
                        if let Some(u) = x.get("Unit").and_then(Value::as_str) {
                            rec.insert("usageunit".into(), u.to_string());
                        }
                    } else if name.to_ascii_lowercase().contains("cost") {
                        rec.insert(norm_key(name), a);
                    }
                }
            }
            out.push(rec);
            if out.len() > MAX_RECORDS {
                return Err("too many rows".into());
            }
        }
    }
    Ok(())
}

// ------------------------------------------------------------------------------------------------ canonical lines

/// One day and model of usage, as one side of a comparison (and as a stored invoice line).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Line {
    /// UTC day `YYYY-MM-DD`.
    pub day: String,
    /// Display name of the model (first spelling seen).
    pub model: String,
    /// Input tokens billed at the base input rate.
    pub input: u64,
    /// Output tokens.
    pub output: u64,
    /// Tokens read from the cache.
    pub cache_read: u64,
    /// Tokens written to the cache.
    pub cache_write: u64,
    /// Dollars, when the side has a cost.
    pub cost_usd: Option<f64>,
    /// The line carries token counts.
    pub has_tokens: bool,
}

impl Line {
    fn total(&self) -> u64 {
        self.input + self.output + self.cache_read + self.cache_write
    }
    fn to_json(&self) -> Value {
        json!({"day": self.day, "model": self.model, "input_tokens": self.input, "output_tokens": self.output,
               "cache_read_tokens": self.cache_read, "cache_write_tokens": self.cache_write, "cost_usd": self.cost_usd,
               "has_tokens": self.has_tokens})
    }
    fn from_json(v: &Value) -> Option<Line> {
        let day = parse_day(v.get("day")?.as_str()?)?;
        let n = |k: &str| v.get(k).and_then(Value::as_f64).filter(|x| x.is_finite() && *x >= 0.0).map(|x| x.round() as u64).unwrap_or(0);
        Some(Line {
            day,
            model: v.get("model")?.as_str()?.to_string(),
            input: n("input_tokens"),
            output: n("output_tokens"),
            cache_read: n("cache_read_tokens"),
            cache_write: n("cache_write_tokens"),
            cost_usd: v.get("cost_usd").and_then(Value::as_f64).filter(|x| x.is_finite()),
            has_tokens: v.get("has_tokens").and_then(Value::as_bool).unwrap_or(true),
        })
    }
}

/// Merge lines with the same day and model key.
fn aggregate(lines: impl IntoIterator<Item = Line>) -> BTreeMap<(String, String), Line> {
    let mut out: BTreeMap<(String, String), Line> = BTreeMap::new();
    for l in lines {
        let e = out.entry((l.day.clone(), model_key(&l.model))).or_insert_with(|| Line { day: l.day.clone(), model: l.model.clone(), ..Line::default() });
        e.input += l.input;
        e.output += l.output;
        e.cache_read += l.cache_read;
        e.cache_write += l.cache_write;
        e.has_tokens |= l.has_tokens;
        if let Some(c) = l.cost_usd {
            *e.cost_usd.get_or_insert(0.0) += c;
        }
    }
    out
}

fn unit_multiplier(unit: &str) -> f64 {
    let u = unit.to_ascii_lowercase();
    if u.contains("million") || u.contains("1m") {
        1e6
    } else if u.contains("thousand") || u.contains("1k") || u.contains("1000") {
        1e3
    } else {
        1.0
    }
}

/// `(kind, model)` of an AWS usage type such as `USE1-Claude3Sonnet-input-tokens` or `USW2-anthropic.claude-3-haiku-v1:0-OutputTokenCount`.
fn usage_type(raw: &str) -> Option<(&'static str, String)> {
    let low = raw.to_ascii_lowercase().replace(['_', ' '], "-");
    // a Cost Explorer group joins several keys with `|`: the part that names a token kind wins
    let part = low.split('|').find(|p| p.contains("token")).unwrap_or(&low).to_string();
    let orig_part = raw.split('|').find(|p| p.to_ascii_lowercase().contains("token")).unwrap_or(raw);
    let kinds: [(&str, &str); 6] = [
        ("cache-read", "cache_read"), ("cacheread", "cache_read"), ("cache-write", "cache_write"), ("cachewrite", "cache_write"),
        ("input-token", "input"), ("inputtoken", "input"),
    ];
    let mut best: Option<(usize, &'static str)> = None;
    for (m, k) in kinds.iter().chain([("output-token", "output"), ("outputtoken", "output")].iter()) {
        if let Some(i) = part.find(m) {
            if best.map_or(true, |(b, _)| i < b) {
                best = Some((i, k));
            }
        }
    }
    let (at, kind) = best?;
    let mut model = orig_part[..at.min(orig_part.len())].trim_end_matches(['-', '_', ' ']).to_string();
    // a region prefix `USE1-`, `APS1-`, `EUW1-`
    if let Some(i) = model.find('-') {
        let p = &model[..i];
        if (3..=5).contains(&p.len()) && p.chars().last().is_some_and(|c| c.is_ascii_digit()) && p.chars().take(p.len() - 1).all(|c| c.is_ascii_uppercase()) {
            model = model[i + 1..].to_string();
        }
    }
    (!model.is_empty()).then_some((kind, model))
}

/// Read a file into canonical lines (one per day and model).
pub fn parse_lines(spec: &Spec, text: &str) -> Result<(Vec<Line>, usize, usize), String> {
    let t = text.trim_start_matches('\u{feff}').trim_start();
    if t.is_empty() {
        return Err("the file is empty".into());
    }
    let records: Vec<Record> = if t.starts_with('{') || t.starts_with('[') {
        let v: Value = serde_json::from_str(t).map_err(|_| "the file is not valid JSON".to_string())?;
        let mut out = Vec::new();
        collect(&v, &Record::new(), &mut out, 0)?;
        out
    } else {
        csv_records(t)?
    };
    let total = records.len();
    let mut skipped = 0usize;
    let mut lines: Vec<Line> = Vec::new();
    for rec in &records {
        let Some(day) = first(rec, spec.day).and_then(|d| parse_day(&d)) else {
            skipped += 1;
            continue;
        };
        if let Some(svc) = first(rec, spec.service) {
            if !svc.to_ascii_lowercase().contains(spec.provider) {
                skipped += 1;
                continue;
            }
        }
        let cost = spec.cost.iter().find_map(|(a, mul)| {
            rec.iter().find(|(k, _)| alias_hit(k, a)).and_then(|(_, v)| parse_num(v)).map(|x| x * mul)
        });
        let mut l = Line { day, cost_usd: cost, ..Line::default() };
        if spec.by_usage_type {
            let ut = first(rec, spec.usage_type).and_then(|u| usage_type(&u));
            let q = first(rec, spec.quantity).and_then(|q| parse_num(&q)).map(|q| q * first(rec, spec.unit).map_or(1.0, |u| unit_multiplier(&u)));
            let explicit_model = first(rec, spec.model);
            match (ut, q) {
                (Some((kind, model)), Some(q)) => {
                    l.model = explicit_model.unwrap_or(model);
                    let n = q.max(0.0).round() as u64;
                    match kind {
                        "input" => l.input = n,
                        "output" => l.output = n,
                        "cache_read" => l.cache_read = n,
                        _ => l.cache_write = n,
                    }
                    l.has_tokens = true;
                }
                _ => {
                    skipped += 1;
                    continue;
                }
            }
        } else {
            let Some(model) = first(rec, spec.model) else {
                skipped += 1;
                continue;
            };
            l.model = model;
            let num = |al: Aliases| first(rec, al).and_then(|v| tokens_of(&v));
            let (i, o, cr) = (num(spec.input), num(spec.output), num(spec.cache_read));
            let mut cw: Option<u64> = None;
            for a in spec.cache_write {
                for (_, v) in rec.iter().filter(|(k, _)| alias_hit(k, a)) {
                    if let Some(n) = tokens_of(v) {
                        cw = Some(cw.unwrap_or(0) + n);
                    }
                }
                if cw.is_some() {
                    break;
                }
            }
            l.has_tokens = i.is_some() || o.is_some() || cr.is_some() || cw.is_some();
            let cr_n = cr.unwrap_or(0);
            l.input = i.unwrap_or(0);
            if spec.input_includes_cache {
                l.input = l.input.saturating_sub(cr_n);
            }
            l.output = o.unwrap_or(0);
            l.cache_read = cr_n;
            l.cache_write = cw.unwrap_or(0);
            if !l.has_tokens && cost.is_none() {
                skipped += 1;
                continue;
            }
        }
        lines.push(l);
    }
    Ok((lines, total, skipped))
}

/// `{"provider", "text"}` -> `{provider, lines, rows_read, rows_skipped, period_start, period_end, has_tokens, has_cost}`.
pub fn parse_op(v: &Value) -> Result<Value, String> {
    let provider = v.get("provider").and_then(Value::as_str).unwrap_or("");
    let spec = spec_of(provider).ok_or("unknown provider")?;
    let text = v.get("text").and_then(Value::as_str).ok_or("the file text is missing")?;
    let (lines, read, skipped) = parse_lines(spec, text)?;
    let agg = aggregate(lines);
    if agg.is_empty() {
        return Err("no usage rows were recognised in this file; check the provider choice and the export type".into());
    }
    let lines: Vec<Line> = agg.into_values().collect();
    let start = lines.iter().map(|l| l.day.as_str()).min().unwrap_or("").to_string();
    let end = lines.iter().map(|l| l.day.as_str()).max().unwrap_or("").to_string();
    Ok(json!({
        "provider": provider,
        "lines": lines.iter().map(Line::to_json).collect::<Vec<_>>(),
        "rows_read": read, "rows_skipped": skipped,
        "period_start": start, "period_end": end,
        "has_tokens": lines.iter().any(|l| l.has_tokens),
        "has_cost": lines.iter().any(|l| l.cost_usd.is_some()),
    }))
}

/// Normalise the response pages of a provider's usage (and cost) API into canonical day x model lines. Unlike
/// [`parse_op`] this is for a pull: pages may be empty (a quiet day), and the pages of several endpoints (tokens from
/// one, dollars from another) merge on the same day and model key. `texts` are JSON response bodies.
/// Answer `{provider, lines, rows_read, rows_skipped, period_start, period_end, has_tokens, has_cost}`.
pub fn normalise_pages(provider: &str, texts: &[&str]) -> Result<Value, String> {
    let spec = spec_of(provider).ok_or("unknown provider")?;
    let (mut all, mut read, mut skipped) = (Vec::new(), 0usize, 0usize);
    for t in texts.iter().filter(|t| !t.trim().is_empty()) {
        if !t.trim_start().starts_with(['{', '[']) {
            return Err("a response page is not JSON".into());
        }
        let (lines, r, s) = parse_lines(spec, t)?;
        all.extend(lines);
        read += r;
        skipped += s;
    }
    let lines: Vec<Line> = aggregate(all).into_values().collect();
    let start = lines.iter().map(|l| l.day.as_str()).min().unwrap_or("").to_string();
    let end = lines.iter().map(|l| l.day.as_str()).max().unwrap_or("").to_string();
    Ok(json!({
        "provider": provider,
        "lines": lines.iter().map(Line::to_json).collect::<Vec<_>>(),
        "rows_read": read, "rows_skipped": skipped,
        "period_start": start, "period_end": end,
        "has_tokens": lines.iter().any(|l| l.has_tokens),
        "has_cost": lines.iter().any(|l| l.cost_usd.is_some()),
    }))
}

// ------------------------------------------------------------------------------------------------ comparison

/// The two thresholds, in percent.
#[derive(Debug, Clone, Copy)]
pub struct Thresholds {
    /// At or below: `ok`.
    pub ok_pct: f64,
    /// At or below: `review`; above: `mismatch`.
    pub review_pct: f64,
}

impl Thresholds {
    /// A usable pair: finite, non-negative, `review >= ok`; anything else falls back to the defaults.
    pub fn new(ok: Option<f64>, review: Option<f64>) -> Thresholds {
        let ok_pct = ok.filter(|x| x.is_finite() && *x >= 0.0).unwrap_or(DEFAULT_OK_PCT);
        let review_pct = review.filter(|x| x.is_finite() && *x >= 0.0).unwrap_or(DEFAULT_REVIEW_PCT).max(ok_pct);
        Thresholds { ok_pct, review_pct }
    }
    /// The status of a percent difference.
    pub fn status(&self, pct: f64) -> &'static str {
        if pct <= self.ok_pct + EPS {
            "ok"
        } else if pct <= self.review_pct + EPS {
            "review"
        } else {
            "mismatch"
        }
    }
}

fn rank(s: &str) -> u8 {
    match s {
        "mismatch" => 2,
        "review" => 1,
        _ => 0,
    }
}

fn worst<'a>(a: &'a str, b: &'a str) -> &'a str {
    if rank(b) > rank(a) { b } else { a }
}

fn r3(x: f64) -> f64 {
    (x * 1000.0).round() / 1000.0
}

/// `(difference ours - theirs, percent of theirs, status)`; the invoice is the reference. Nothing on the invoice but
/// something recorded is 100 percent.
fn cmp(ours: f64, theirs: f64, th: &Thresholds) -> (f64, f64, &'static str) {
    let diff = ours - theirs;
    let pct = if theirs.abs() > EPS { diff.abs() / theirs.abs() * 100.0 } else if diff.abs() <= EPS { 0.0 } else { 100.0 };
    (diff, pct, th.status(pct))
}

#[derive(Default, Clone)]
struct Sum {
    ours_tokens: f64,
    theirs_tokens: f64,
    ours_cost: f64,
    theirs_cost: f64,
}

fn cell(sum: &Sum, compare_tokens: bool, compare_cost: bool, th: &Thresholds) -> Map<String, Value> {
    let mut m = Map::new();
    let mut status = "ok";
    if compare_tokens {
        let (d, p, s) = cmp(sum.ours_tokens, sum.theirs_tokens, th);
        m.insert("ours_tokens".into(), json!(sum.ours_tokens as u64));
        m.insert("theirs_tokens".into(), json!(sum.theirs_tokens as u64));
        m.insert("diff_tokens".into(), json!(d as i64));
        m.insert("pct_tokens".into(), json!(r3(p)));
        m.insert("tokens_status".into(), json!(s));
        status = worst(status, s);
    }
    if compare_cost {
        let (d, p, s) = cmp(sum.ours_cost, sum.theirs_cost, th);
        m.insert("ours_cost_usd".into(), json!((sum.ours_cost * 1e6).round() / 1e6));
        m.insert("theirs_cost_usd".into(), json!((sum.theirs_cost * 1e6).round() / 1e6));
        m.insert("diff_cost_usd".into(), json!((d * 1e6).round() / 1e6));
        m.insert("pct_cost".into(), json!(r3(p)));
        m.insert("cost_status".into(), json!(s));
        status = worst(status, s);
    }
    m.insert("status".into(), json!(status));
    m
}

/// Whether a recorded model plausibly belongs to a provider's invoice. The proxy records the model name, not the
/// account it was billed on, so the invoice's provider is told by the model family. Anthropic models can be billed by
/// Anthropic directly or by Bedrock: a company using both sees the same model on both sides (a documented limit).
pub fn model_in_provider(provider: &str, model: &str) -> bool {
    let m = model.to_ascii_lowercase();
    let any = |ps: &[&str]| ps.iter().any(|p| m.contains(p));
    match provider {
        "anthropic" => any(&["claude"]),
        "openai" => any(&["gpt", "chatgpt", "codex", "davinci", "text-embedding", "whisper", "dall-e"]) || m.starts_with("o1") || m.starts_with("o3") || m.starts_with("o4") || m.starts_with("o5"),
        "bedrock" => any(&["claude", "llama", "nova", "titan", "mistral", "mixtral", "cohere", "command", "deepseek", "jamba", "anthropic.", "amazon.", "meta.", "ai21."]),
        _ => true,
    }
}

/// `{ours: [line], theirs: [line], provider?, ok_pct?, review_pct?}` -> per day and model rows, per day, per model and total
/// summaries, status counts and the overall status. Our rows outside the invoice's period are ignored (and counted).
pub fn compare_op(v: &Value) -> Result<Value, String> {
    let lines_of = |k: &str| -> Result<Vec<Line>, String> {
        v.get(k).and_then(Value::as_array).ok_or_else(|| format!("'{k}' must be a list"))?.iter().map(|x| Line::from_json(x).ok_or_else(|| format!("a row of '{k}' is not valid"))).collect()
    };
    let th = Thresholds::new(v.get("ok_pct").and_then(Value::as_f64), v.get("review_pct").and_then(Value::as_f64));
    let theirs_lines = lines_of("theirs")?;
    let ours_lines = lines_of("ours")?;
    let compare_tokens = theirs_lines.iter().any(|l| l.has_tokens);
    let compare_cost = theirs_lines.iter().any(|l| l.cost_usd.is_some());
    if !compare_tokens && !compare_cost {
        return Err("the invoice has neither tokens nor cost".into());
    }
    let start = theirs_lines.iter().map(|l| l.day.clone()).min().unwrap_or_default();
    let end = theirs_lines.iter().map(|l| l.day.clone()).max().unwrap_or_default();
    let theirs = aggregate(theirs_lines);
    let provider = v.get("provider").and_then(Value::as_str).unwrap_or("");
    let before = ours_lines.len();
    let ours_lines: Vec<Line> = ours_lines.into_iter().filter(|l| model_in_provider(provider, &l.model)).collect();
    let other_provider = before - ours_lines.len();
    let (inside, outside): (Vec<Line>, Vec<Line>) = ours_lines.into_iter().partition(|l| l.day >= start && l.day <= end);
    let ours = aggregate(inside);

    let mut keys: Vec<&(String, String)> = theirs.keys().chain(ours.keys()).collect();
    keys.sort();
    keys.dedup();
    let mut rows: Vec<(u8, Value)> = Vec::new();
    let (mut by_day, mut by_model): (BTreeMap<String, Sum>, BTreeMap<String, (String, Sum)>) = (BTreeMap::new(), BTreeMap::new());
    let mut total = Sum::default();
    let mut counts = [0usize; 3];
    for k in keys {
        let (t, o) = (theirs.get(k), ours.get(k));
        let sum = Sum {
            ours_tokens: o.map_or(0.0, |l| l.total() as f64),
            theirs_tokens: t.map_or(0.0, |l| l.total() as f64),
            ours_cost: o.and_then(|l| l.cost_usd).unwrap_or(0.0),
            theirs_cost: t.and_then(|l| l.cost_usd).unwrap_or(0.0),
        };
        let mut m = cell(&sum, compare_tokens, compare_cost, &th);
        let display = t.or(o).map(|l| l.model.clone()).unwrap_or_default();
        m.insert("day".into(), json!(k.0));
        m.insert("model".into(), json!(display));
        m.insert("presence".into(), json!(match (t, o) { (Some(_), Some(_)) => "both", (Some(_), None) => "only_invoice", _ => "only_recorded" }));
        let status = m["status"].as_str().unwrap_or("ok").to_string();
        counts[rank(&status) as usize] += 1;
        rows.push((rank(&status), Value::Object(m)));
        let acc = by_day.entry(k.0.clone()).or_default();
        acc.ours_tokens += sum.ours_tokens;
        acc.theirs_tokens += sum.theirs_tokens;
        acc.ours_cost += sum.ours_cost;
        acc.theirs_cost += sum.theirs_cost;
        let bm = by_model.entry(k.1.clone()).or_insert_with(|| (display.clone(), Sum::default()));
        bm.1.ours_tokens += sum.ours_tokens;
        bm.1.theirs_tokens += sum.theirs_tokens;
        bm.1.ours_cost += sum.ours_cost;
        bm.1.theirs_cost += sum.theirs_cost;
        total.ours_tokens += sum.ours_tokens;
        total.theirs_tokens += sum.theirs_tokens;
        total.ours_cost += sum.ours_cost;
        total.theirs_cost += sum.theirs_cost;
    }
    rows.sort_by(|a, b| {
        b.0.cmp(&a.0)
            .then(a.1["day"].as_str().cmp(&b.1["day"].as_str()))
            .then(a.1["model"].as_str().cmp(&b.1["model"].as_str()))
    });
    let overall = match (counts[2], counts[1]) {
        (n, _) if n > 0 => "mismatch",
        (_, n) if n > 0 => "review",
        _ => "ok",
    };
    let day_rows: Vec<Value> = by_day.iter().map(|(d, s)| {
        let mut m = cell(s, compare_tokens, compare_cost, &th);
        m.insert("day".into(), json!(d));
        Value::Object(m)
    }).collect();
    let model_rows: Vec<Value> = by_model.values().map(|(name, s)| {
        let mut m = cell(s, compare_tokens, compare_cost, &th);
        m.insert("model".into(), json!(name));
        Value::Object(m)
    }).collect();
    let mut totals = cell(&total, compare_tokens, compare_cost, &th);
    totals.insert("rows".into(), json!(counts.iter().sum::<usize>()));
    Ok(json!({
        "thresholds": {"ok_pct": th.ok_pct, "review_pct": th.review_pct},
        "period": {"start": start, "end": end},
        "compared": {"tokens": compare_tokens, "cost": compare_cost},
        "ignored_recorded_rows": outside.len(),
        "other_provider_rows": other_provider,
        "rows": rows.into_iter().map(|(_, r)| r).collect::<Vec<_>>(),
        "by_day": day_rows, "by_model": model_rows, "totals": totals,
        "counts": {"ok": counts[0], "review": counts[1], "mismatch": counts[2]},
        "overall": overall,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(provider: &str, text: &str) -> Vec<Line> {
        let v = parse_op(&json!({"provider": provider, "text": text})).unwrap();
        v["lines"].as_array().unwrap().iter().map(|l| Line::from_json(l).unwrap()).collect()
    }

    #[test]
    fn anthropic_json_report_with_nested_cache_creation() {
        let f = r#"{"data":[{"starting_at":"2026-03-01T00:00:00Z","ending_at":"2026-03-02T00:00:00Z","results":[
            {"model":"claude-sonnet-4-5-20250929","uncached_input_tokens":100,"cache_read_input_tokens":50,
             "cache_creation":{"ephemeral_1h_input_tokens":10,"ephemeral_5m_input_tokens":5},"output_tokens":40}]}],"has_more":false}"#;
        let l = parse("anthropic", f);
        assert_eq!(l.len(), 1);
        assert_eq!((l[0].day.as_str(), l[0].input, l[0].output, l[0].cache_read, l[0].cache_write), ("2026-03-01", 100, 40, 50, 15));
    }

    #[test]
    fn anthropic_csv_and_rows_of_a_day_are_summed() {
        let f = "date,model,usage_input_tokens_no_cache,usage_input_tokens_cache_write_5m,usage_input_tokens_cache_write_1h,usage_input_tokens_cache_read,usage_output_tokens\n\
                 2026-03-01,claude-haiku-4-5,10,1,2,3,4\n2026-03-01,claude-haiku-4-5,20,0,0,0,6\n";
        let l = parse("anthropic", f);
        assert_eq!(l.len(), 1);
        assert_eq!((l[0].input, l[0].cache_write, l[0].cache_read, l[0].output), (30, 3, 3, 10));
    }

    #[test]
    fn anthropic_cost_report_amount_is_cents() {
        let f = r#"{"data":[{"starting_at":"2026-03-01T00:00:00Z","results":[{"amount":"1234.5","currency":"USD","model":"claude-opus-4-1"}]}]}"#;
        let v = parse_op(&json!({"provider":"anthropic","text":f})).unwrap();
        assert_eq!(v["has_tokens"], false);
        assert!((v["lines"][0]["cost_usd"].as_f64().unwrap() - 12.345).abs() < 1e-9);
    }

    #[test]
    fn openai_input_includes_cached_and_epoch_buckets() {
        let f = r#"{"object":"page","data":[{"object":"bucket","start_time":1772323200,"results":[
            {"object":"x","model":"gpt-5","input_tokens":1000,"input_cached_tokens":400,"output_tokens":50,"num_model_requests":3}]}]}"#;
        let l = parse("openai", f);
        assert_eq!(l[0].day, "2026-03-01");
        assert_eq!((l[0].input, l[0].cache_read, l[0].output), (600, 400, 50));
    }

    #[test]
    fn bedrock_cost_explorer_json_and_csv() {
        let f = r#"{"ResultsByTime":[{"TimePeriod":{"Start":"2026-03-01","End":"2026-03-02"},"Groups":[
            {"Keys":["USE1-Claude3Sonnet-input-tokens"],"Metrics":{"UsageQuantity":{"Amount":"1500","Unit":"N/A"},"UnblendedCost":{"Amount":"0.0045","Unit":"USD"}}},
            {"Keys":["USE1-Claude3Sonnet-output-tokens"],"Metrics":{"UsageQuantity":{"Amount":"500","Unit":"N/A"},"UnblendedCost":{"Amount":"0.0075","Unit":"USD"}}},
            {"Keys":["USE1-SomethingElse-Requests"],"Metrics":{"UsageQuantity":{"Amount":"9","Unit":"N/A"},"UnblendedCost":{"Amount":"1","Unit":"USD"}}}]}]}"#;
        let l = parse("bedrock", f);
        assert_eq!(l.len(), 1);
        assert_eq!((l[0].input, l[0].output), (1500, 500));
        assert!((l[0].cost_usd.unwrap() - 0.012).abs() < 1e-9);
        let csv = "Usage Date,Service,Usage Type,Usage Quantity,Unblended Cost\n2026-03-01,Amazon Bedrock,USW2-anthropic.claude-3-haiku-v1:0-input-tokens,2,0.5\n2026-03-01,Amazon EC2,BoxUsage,1,9\n";
        let l = parse("bedrock", csv);
        assert_eq!(l.len(), 1);
        assert_eq!(l[0].input, 2);
        assert_eq!(model_key(&l[0].model), "claude3haiku");
    }

    #[test]
    fn model_spellings_meet() {
        assert_eq!(model_key("us.anthropic.claude-sonnet-4-5-20250929-v1:0"), model_key("claude-sonnet-4-5-20250929"));
        assert_eq!(model_key("claude-sonnet-4-5@20250929"), model_key("Claude-Sonnet-4-5"));
        assert_ne!(model_key("claude-haiku-4-5"), model_key("claude-sonnet-4-5"));
    }

    #[test]
    fn days_parse() {
        assert_eq!(parse_day("2026-03-01T10:00:00Z").as_deref(), Some("2026-03-01"));
        assert_eq!(parse_day("3/1/2026").as_deref(), Some("2026-03-01"));
        assert_eq!(parse_day("20260301").as_deref(), Some("2026-03-01"));
        assert_eq!(parse_day("1772323200000").as_deref(), Some("2026-03-01"));
        assert_eq!(parse_day("not a day"), None);
    }

    #[test]
    fn unrecognised_file_is_an_error_that_does_not_echo_it() {
        let e = parse_op(&json!({"provider":"openai","text":"SECRET_MARK,b\n1,2\n"})).unwrap_err();
        assert!(!e.contains("SECRET_MARK"));
        assert!(parse_op(&json!({"provider":"nope","text":"x"})).is_err());
    }

    fn line(day: &str, model: &str, input: u64, cost: Option<f64>) -> Value {
        json!({"day": day, "model": model, "input_tokens": input, "output_tokens": 0, "cost_usd": cost})
    }

    #[test]
    fn thresholds_decide_the_status_at_the_boundaries() {
        let th = Thresholds::new(None, None);
        assert_eq!(th.status(1.0), "ok");
        assert_eq!(th.status(1.01), "review");
        assert_eq!(th.status(5.0), "review");
        assert_eq!(th.status(5.01), "mismatch");
        let tight = Thresholds::new(Some(0.0), Some(2.0));
        assert_eq!(tight.status(0.5), "review");
        let bad = Thresholds::new(Some(10.0), Some(3.0)); // review is never below ok
        assert_eq!((bad.ok_pct, bad.review_pct), (10.0, 10.0));
    }

    #[test]
    fn compare_per_day_and_model_with_statuses() {
        let theirs = json!([line("2026-03-01", "claude-sonnet-4-5-20250929", 1000, None), line("2026-03-01", "claude-haiku-4-5", 1000, None),
                            line("2026-03-02", "claude-sonnet-4-5-20250929", 1000, None), line("2026-03-02", "gpt-5", 100, None)]);
        let ours = json!([line("2026-03-01", "us.anthropic.claude-sonnet-4-5-20250929-v1:0", 1005, None), line("2026-03-01", "claude-haiku-4-5", 1030, None),
                          line("2026-03-02", "claude-sonnet-4-5-20250929", 500, None), line("2026-03-09", "claude-sonnet-4-5", 7, None)]);
        let out = compare_op(&json!({"theirs": theirs, "ours": ours})).unwrap();
        let rows = out["rows"].as_array().unwrap();
        let status = |day: &str, m: &str| rows.iter().find(|r| r["day"] == day && r["model"].as_str().unwrap().contains(m)).unwrap()["status"].as_str().unwrap().to_string();
        assert_eq!(status("2026-03-01", "sonnet"), "ok"); // 0.5%
        assert_eq!(status("2026-03-01", "haiku"), "review"); // 3%
        assert_eq!(status("2026-03-02", "sonnet"), "mismatch"); // -50%
        assert_eq!(status("2026-03-02", "gpt"), "mismatch"); // on the invoice only
        assert_eq!(out["overall"], "mismatch");
        assert_eq!(out["ignored_recorded_rows"], 1); // 03-09 is outside the invoice
        assert_eq!(out["counts"]["ok"], 1);
        let sonnet = rows.iter().find(|r| r["day"] == "2026-03-01" && r["model"].as_str().unwrap().contains("sonnet")).unwrap();
        assert_eq!(sonnet["diff_tokens"], 5);
        assert_eq!(rows[0]["status"], "mismatch"); // worst first
        assert_eq!(out["by_day"].as_array().unwrap().len(), 2);
        assert_eq!(out["by_model"].as_array().unwrap().len(), 3);
    }

    #[test]
    fn recorded_rows_of_other_providers_are_left_out() {
        let theirs = json!([line("2026-03-01", "claude-haiku-4-5", 100, None)]);
        let ours = json!([line("2026-03-01", "claude-haiku-4-5", 100, None), line("2026-03-01", "gpt-5", 999, None)]);
        let out = compare_op(&json!({"theirs": theirs, "ours": ours, "provider": "anthropic"})).unwrap();
        assert_eq!(out["rows"].as_array().unwrap().len(), 1);
        assert_eq!(out["other_provider_rows"], 1);
        assert_eq!(out["overall"], "ok");
        assert!(model_in_provider("openai", "o3-mini") && !model_in_provider("openai", "claude-x"));
    }

    #[test]
    fn cost_is_compared_only_when_the_invoice_has_one() {
        let theirs = json!([line("2026-03-01", "m", 100, Some(10.0))]);
        let ours = json!([line("2026-03-01", "m", 100, Some(10.5))]);
        let out = compare_op(&json!({"theirs": theirs, "ours": ours, "ok_pct": 1, "review_pct": 5})).unwrap();
        assert_eq!(out["rows"][0]["tokens_status"], "ok");
        assert_eq!(out["rows"][0]["cost_status"], "review");
        assert_eq!(out["rows"][0]["status"], "review");
        let theirs = json!([line("2026-03-01", "m", 100, None)]);
        let out = compare_op(&json!({"theirs": theirs, "ours": ours})).unwrap();
        assert!(out["rows"][0].get("cost_status").is_none());
    }
}
