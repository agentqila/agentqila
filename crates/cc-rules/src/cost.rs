//! Prices and spend, ported from `llm_usage` (`cost_of`, `cost_parts`, `cache_write_prices`, `recache_usd`,
//! `usage_row`) and `cost_tracker.get_pricing`. Operations are done in the same order as in Python so the floats
//! are bit-identical.
use serde_json::Value;

/// Multiplier on input for 5-minute cache writes when a model has no `cache_write` price.
pub const CACHE_WRITE_5M_MULTIPLIER: f64 = 1.25;
/// Multiplier on input for 1-hour cache writes.
pub const CACHE_WRITE_1H_MULTIPLIER: f64 = 2.0;

/// $ per million tokens for one model.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ModelPrice {
    /// Uncached input.
    pub input: f64,
    /// Output.
    pub output: f64,
    /// Cache reads.
    pub cached_input: f64,
    /// 5-minute cache writes, when the table lists them.
    pub cache_write: Option<f64>,
}

impl ModelPrice {
    fn from_json(v: &Value) -> Option<ModelPrice> {
        let num = |k: &str| v.get(k).and_then(Value::as_f64);
        Some(ModelPrice {
            input: num("input")?,
            output: num("output")?,
            cached_input: num("cached_input")?,
            cache_write: num("cache_write"),
        })
    }

    /// (5-minute, 1-hour) cache write prices, as `llm_usage.cache_write_prices`.
    pub fn cache_write_prices(&self) -> (f64, f64) {
        (self.cache_write.unwrap_or(self.input * CACHE_WRITE_5M_MULTIPLIER), self.input * CACHE_WRITE_1H_MULTIPLIER)
    }
}

/// `cost_tracker.DEFAULT_PRICING`.
pub const DEFAULT_PRICE: ModelPrice = ModelPrice { input: 3.0, output: 15.0, cached_input: 0.3, cache_write: None };

/// THE price table: the one source every cost gate reads (spend, budgets, the cache guard, the stale cost model) and
/// the Node / WASM hosts bundle. Python's `cost_tracker.MODEL_PRICING` / `DEFAULT_PRICING` load it through
/// `_core.price_table()`; `python/tests/data/price_table_golden.json` pins every price.
pub const BUNDLED_PRICES: &str = include_str!("../data/prices.json");

/// The price table: exact names first, then Python's fuzzy match in table order, then the default.
#[derive(Debug, Clone)]
pub struct Prices {
    models: Vec<(String, ModelPrice)>,
    default: ModelPrice,
}

impl Default for Prices {
    fn default() -> Self {
        Prices { models: Vec::new(), default: DEFAULT_PRICE }
    }
}

impl Prices {
    /// Parses a price table. Accepted shapes: `{model: prices}`, `{"models": {model: prices}, "default": prices}`,
    /// or `{"models": [[model, prices], ...], "default": prices}`. Only the list form keeps the table order that
    /// Python's fuzzy match depends on (JSON objects are read in sorted key order).
    pub fn from_json(json: &str) -> Result<Prices, String> {
        let v: Value = serde_json::from_str(json).map_err(|e| format!("invalid JSON: {e}"))?;
        let obj = v.as_object().ok_or("prices must be an object")?;
        let mut out = Prices::default();
        let table = if obj.contains_key("models") || obj.contains_key("default") {
            if let Some(d) = obj.get("default") {
                out.default = ModelPrice::from_json(d).ok_or("bad default prices")?;
            }
            obj.get("models").cloned().unwrap_or(Value::Null)
        } else {
            v.clone()
        };
        let mut add = |name: &str, p: &Value| -> Result<(), String> {
            let mp = ModelPrice::from_json(p).ok_or_else(|| format!("bad prices for '{name}'"))?;
            out.models.push((name.to_string(), mp));
            Ok(())
        };
        match &table {
            Value::Object(m) => {
                for (k, p) in m {
                    add(k, p)?;
                }
            }
            Value::Array(items) => {
                for it in items {
                    let name = it.get(0).and_then(Value::as_str).ok_or("price entries are [model, prices]")?;
                    add(name, it.get(1).unwrap_or(&Value::Null))?;
                }
            }
            Value::Null => {}
            _ => return Err("models must be an object or a list".into()),
        }
        Ok(out)
    }

    /// The table's own entry for `model` and whether it was exact: the exact name, else the fuzzy family match
    /// where the longest table key wins (`gpt-4o-mini-2024` is priced as `gpt-4o-mini`, never as `gpt-4o`).
    /// `None` for an empty name or a model the table does not know; never the default price (spend reports count
    /// those as unpriced, attachment estimates as unavailable). Twin of `cost_tracker._lookup`.
    pub fn lookup(&self, model: &str) -> Option<(ModelPrice, bool)> {
        if model.trim().is_empty() {
            return None;
        }
        if let Some((_, p)) = self.models.iter().find(|(k, _)| k == model) {
            return Some((*p, true));
        }
        let lower = model.to_lowercase();
        self.models
            .iter()
            .filter(|(k, _)| !k.is_empty() && (lower.contains(k.as_str()) || k.contains(lower.as_str())))
            .max_by_key(|(k, _)| k.len())
            .map(|(_, p)| (*p, false))
    }

    /// [`Prices::lookup`] keyed by family (plan 2026-11-08 S6): with `wire` (`anthropic`, `openai`, ...) a table key of
    /// another provider ([`key_provider`]) never prices the model, even by the fuzzy match. `None`: unpriced (never
    /// the default price). `wire` None is [`Prices::lookup`].
    pub fn lookup_wire(&self, wire: Option<&str>, model: &str) -> Option<(ModelPrice, bool)> {
        let Some(w) = wire else { return self.lookup(model) };
        if model.trim().is_empty() {
            return None;
        }
        self.bounded(|k| key_provider(k).is_none_or(|p| p == w), model)
    }

    /// The family-blind lookup with the boundary rule of [`Prices::lookup_wire`] (the legacy `price_known`).
    pub fn lookup_bounded(&self, model: &str) -> Option<(ModelPrice, bool)> {
        if model.trim().is_empty() {
            return None;
        }
        self.bounded(|_| true, model)
    }

    /// Exact name, else the longest key found in the model at a name boundary (start, `/`, `.`, `:` before it) whose
    /// tail is a known non-variant suffix (`price_tail_ok`): a date, `-latest`, `-preview`, a provider version
    /// (`-v1:0`, `@...`, `:0`). Keys under 3 characters only as the model's own prefix before a date (`o3-2025-04-16`).
    /// Variants (`-audio-preview`, `-mini-tts`, `-deep-research`) and dotted versions (`claude-sonnet-4.5`) are unpriced.
    fn bounded(&self, ok: impl Fn(&str) -> bool, model: &str) -> Option<(ModelPrice, bool)> {
        if let Some((_, p)) = self.models.iter().find(|(k, _)| k == model && ok(k)) {
            return Some((*p, true));
        }
        let lower = model.to_lowercase();
        let fits = |k: &str| {
            let k = k.to_lowercase();
            !k.is_empty() && lower.match_indices(k.as_str()).any(|(i, _)| {
                let before_ok = lower[..i].chars().next_back().is_none_or(|c| matches!(c, '/' | '.' | ':'));
                let tail = &lower[i + k.len()..];
                before_ok && price_tail_ok(tail) && (k.len() >= 3 || (i == 0 && date_prefix_len(tail).is_some()))
            })
        };
        self.models
            .iter()
            .filter(|(k, _)| ok(k) && fits(k))
            .max_by_key(|(k, _)| k.len())
            .map(|(_, p)| (*p, false))
    }

    /// `cost_tracker.get_pricing`: [`Prices::lookup`], else the default price (the guard's conservative
    /// estimate for a model it cannot price).
    pub fn get(&self, model: &str) -> ModelPrice {
        self.lookup(model).map(|(p, _)| p).unwrap_or(self.default)
    }

    /// `llm_usage.cost_parts`: (input, cache_read, cache_write, output) in USD.
    pub fn cost_parts(&self, model: &str, row: &UsageRow) -> [f64; 4] {
        let p = self.get(model);
        let (w5, w1p) = p.cache_write_prices();
        let w1 = row.cache_write_1h.max(0).min(row.cache_write);
        [
            row.input as f64 * p.input / 1e6,
            row.cache_read as f64 * p.cached_input / 1e6,
            ((row.cache_write - w1) as f64 * w5 + w1 as f64 * w1p) / 1e6,
            row.output as f64 * p.output / 1e6,
        ]
    }

    /// `llm_usage.cost_of(...)["cost"]`: the parts summed in order.
    pub fn cost(&self, model: &str, row: &UsageRow) -> f64 {
        let mut total = 0.0;
        for x in self.cost_parts(model, row) {
            total += x;
        }
        total
    }

    /// `llm_usage.recache_usd`.
    pub fn recache_usd(&self, model: &str, tokens: i64, uses_1h: bool) -> f64 {
        let p = self.get(model);
        let (w5, w1) = p.cache_write_prices();
        tokens.max(0) as f64 * ((if uses_1h { w1 } else { w5 }) - p.cached_input) / 1e6
    }
}

/// Length of a date suffix at the start of `tail` (`-2025-04-16`, `-20250416`, `@20250416`), if any.
fn date_prefix_len(tail: &str) -> Option<usize> {
    let b = tail.as_bytes();
    let digits = |s: &[u8]| s.iter().all(|c| c.is_ascii_digit());
    if b.len() >= 11 && b[0] == b'-' && digits(&b[1..5]) && b[5] == b'-' && digits(&b[6..8]) && b[8] == b'-' && digits(&b[9..11]) {
        return Some(11);
    }
    if b.len() >= 9 && (b[0] == b'-' || b[0] == b'@') && digits(&b[1..9]) && b.get(9).is_none_or(|c| !c.is_ascii_digit()) {
        return Some(9);
    }
    None
}

/// A provider version suffix: `-v1`, `-v1:0`, `:0`, or `@` and anything after it.
fn version_suffix(t: &str) -> bool {
    if t.starts_with('@') {
        return t.len() > 1;
    }
    let num = |s: &str| !s.is_empty() && s.bytes().all(|c| c.is_ascii_digit());
    if let Some(r) = t.strip_prefix(':') {
        return num(r);
    }
    t.strip_prefix("-v").is_some_and(|r| match r.split_once(':') {
        Some((a, b)) => num(a) && num(b),
        None => num(r),
    })
}

/// Whether what follows a matched price key in a model name keeps it the same model (plan 2026-11-08 review).
fn price_tail_ok(tail: &str) -> bool {
    if tail.is_empty() || tail == "-latest" || tail == "-preview" || version_suffix(tail) {
        return true;
    }
    match date_prefix_len(tail) {
        Some(n) => tail.len() == n || version_suffix(&tail[n..]),
        None => false,
    }
}

/// The provider a price-table key belongs to by its name (`claude*` anthropic; `gpt*`, `o1*`, `o3*`, `o4*` openai;
/// `gemini*` gemini), `None` for a provider-neutral row (`local`, `ollama`).
pub fn key_provider(key: &str) -> Option<&'static str> {
    let k = key.to_ascii_lowercase();
    if k.starts_with("claude") {
        Some("anthropic")
    } else if ["gpt", "o1", "o3", "o4"].iter().any(|p| k.starts_with(p)) {
        Some("openai")
    } else if k.starts_with("gemini") {
        Some("gemini")
    } else {
        None
    }
}

/// Python `int(v or 0)` as `usage_row` and `_wrote_5m` use it; `None` where Python raises TypeError/ValueError.
pub fn py_int(v: Option<&Value>) -> Option<i64> {
    match v {
        None | Some(Value::Null) => Some(0),
        Some(Value::Bool(b)) => Some(i64::from(*b)),
        Some(Value::Number(n)) => n.as_i64().or_else(|| n.as_f64().filter(|f| f.is_finite()).map(|f| f.trunc() as i64)),
        Some(Value::String(s)) => {
            if s.is_empty() {
                Some(0)
            } else {
                s.trim().replace('_', "").parse().ok()
            }
        }
        Some(Value::Array(a)) if a.is_empty() => Some(0),
        Some(Value::Object(o)) if o.is_empty() => Some(0),
        Some(_) => None,
    }
}

/// `llm_usage.usage_row`: an Anthropic `usage` object normalized.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct UsageRow {
    /// Uncached input tokens.
    pub input: i64,
    /// Cache-read tokens.
    pub cache_read: i64,
    /// All cache-write tokens.
    pub cache_write: i64,
    /// The 1-hour part of the cache writes.
    pub cache_write_1h: i64,
    /// Output tokens.
    pub output: i64,
    /// Thinking tokens of the output (0 until split, see [`crate::output_split`]).
    pub thinking_tokens: u64,
    /// Answering (text) tokens of the output.
    pub text_tokens: u64,
    /// Acting (tool call) tokens of the output.
    pub tool_tokens: u64,
    /// How the split was obtained: `reported`, `estimated`, `none`, or empty when not split.
    pub output_split_basis: &'static str,
}

impl UsageRow {
    /// Normalizes a usage object of any family, detecting its shape: OpenAI chat (`prompt_tokens`, no
    /// `input_tokens`), OpenAI Responses (`input_tokens_details` or `output_tokens_details` is an object and there is
    /// no Anthropic cache field, RA32), else Anthropic.
    pub fn from_usage(usage: &Value) -> UsageRow {
        if is_openai_usage(usage) {
            return Self::chat(usage);
        }
        if is_cohere_usage(usage) {
            return Self::cohere(usage);
        }
        if is_responses_usage(usage) && !cc_shape::ra_off() {
            return Self::responses(usage);
        }
        Self::anthropic(usage)
    }

    /// Normalizes a usage object of a known family (RA32). `OpenaiResponses` is mapped explicitly; the other families
    /// keep the shape detection of [`UsageRow::from_usage`], so no chat or Anthropic figure moves.
    pub fn from_usage_family(family: cc_shape::Family, usage: &Value) -> UsageRow {
        match family {
            // RM10 (`ra-off` builds under CC_RA_OFF=1): the pre-track reading, cached tokens priced as uncached input
            cc_shape::Family::OpenaiResponses if cc_shape::ra_off() => Self::anthropic(usage),
            cc_shape::Family::OpenaiResponses => Self::responses(usage),
            cc_shape::Family::CohereChat => Self::cohere(usage),
            cc_shape::Family::BedrockConverse => Self::bedrock(usage),
            cc_shape::Family::Gemini => Self::gemini(usage),
            cc_shape::Family::Anthropic | cc_shape::Family::OpenaiChat => Self::from_usage(usage),
        }
    }

    /// Gemini `usageMetadata`: `promptTokenCount` includes `cachedContentTokenCount`; the tool-use prompt
    /// (`toolUsePromptTokenCount`) is billed as input; `thoughtsTokenCount` is billed as output and is not in
    /// `candidatesTokenCount`; no cache writes. The last stream chunk's cumulative figures are what is read.
    fn gemini(usage: &Value) -> UsageRow {
        let n = |k: &str| py_int(usage.get(k)).unwrap_or(0).max(0);
        let prompt = n("promptTokenCount") + n("toolUsePromptTokenCount");
        let cache_read = n("cachedContentTokenCount").min(prompt);
        UsageRow {
            input: prompt - cache_read,
            cache_read,
            cache_write: 0,
            cache_write_1h: 0,
            output: n("candidatesTokenCount") + n("thoughtsTokenCount"), ..Default::default()
        }
    }

    fn chat(usage: &Value) -> UsageRow {
        let n = |d: &Value, k: &str| py_int(d.get(k)).unwrap_or(0).max(0);
        // OpenAI chat completions: prompt_tokens includes the cached part; there are no cache writes.
        let cached = usage.get("prompt_tokens_details").filter(|d| d.is_object()).map_or(0, |d| n(d, "cached_tokens"));
        let prompt = n(usage, "prompt_tokens");
        let cache_read = cached.min(prompt);
        UsageRow { input: prompt - cache_read, cache_read, cache_write: 0, cache_write_1h: 0, output: n(usage, "completion_tokens"), ..Default::default() }
    }

    /// OpenAI Responses: `input_tokens` includes `input_tokens_details.cached_tokens`; `output_tokens` already includes
    /// the reasoning tokens (never added again); no cache writes.
    fn responses(usage: &Value) -> UsageRow {
        let n = |d: &Value, k: &str| py_int(d.get(k)).unwrap_or(0).max(0);
        let cached = usage.get("input_tokens_details").filter(|d| d.is_object()).map_or(0, |d| n(d, "cached_tokens"));
        let input = n(usage, "input_tokens");
        let cache_read = cached.min(input);
        UsageRow { input: input - cache_read, cache_read, cache_write: 0, cache_write_1h: 0, output: n(usage, "output_tokens"), ..Default::default() }
    }

    /// Cohere v2 chat: `billed_units` is what is charged (read first), `tokens` the model's own count (the fallback);
    /// `cached_tokens` is not priced separately (Cohere publishes no cache price), so the figure is never moved
    /// between input and cache read; no cache writes.
    fn cohere(usage: &Value) -> UsageRow {
        let pick = |group: &str, k: &str| -> Option<i64> {
            let v = usage.get(group).filter(|g| g.is_object())?.get(k).filter(|v| !v.is_null())?;
            py_int(Some(v)).map(|n| n.max(0))
        };
        let read = |k: &str| pick("billed_units", k).or_else(|| pick("tokens", k)).unwrap_or(0);
        UsageRow { input: read("input_tokens"), cache_read: 0, cache_write: 0, cache_write_1h: 0, output: read("output_tokens"), ..Default::default() }
    }

    /// Bedrock Converse `usage`: `inputTokens` (read as excluding the cache, like Anthropic's), `outputTokens`,
    /// `cacheReadInputTokens`, `cacheWriteInputTokens`; `cacheDetails` (`[{ttl, inputTokens}]`) gives the 1-hour part.
    fn bedrock(usage: &Value) -> UsageRow {
        let n = |d: &Value, k: &str| py_int(d.get(k)).unwrap_or(0).max(0);
        let write = n(usage, "cacheWriteInputTokens");
        let write_1h: i64 = usage
            .get("cacheDetails")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter(|d| d.get("ttl").and_then(Value::as_str) == Some("1h"))
            .map(|d| n(d, "inputTokens"))
            .sum();
        UsageRow {
            input: n(usage, "inputTokens"),
            cache_read: n(usage, "cacheReadInputTokens"),
            cache_write: write,
            cache_write_1h: write_1h.min(write),
            output: n(usage, "outputTokens"), ..Default::default()
        }
    }

    fn anthropic(usage: &Value) -> UsageRow {
        let n = |d: &Value, k: &str| py_int(d.get(k)).unwrap_or(0).max(0);
        let mut write = n(usage, "cache_creation_input_tokens");
        let mut write_1h = 0;
        if let Some(split) = usage.get("cache_creation").filter(|s| s.is_object()) {
            let (w5, w1) = (n(split, "ephemeral_5m_input_tokens"), n(split, "ephemeral_1h_input_tokens"));
            write = write.max(w5 + w1);
            write_1h = w1.min(write);
        }
        UsageRow {
            input: n(usage, "input_tokens"),
            cache_read: n(usage, "cache_read_input_tokens"),
            cache_write: write,
            cache_write_1h: write_1h,
            output: n(usage, "output_tokens"), ..Default::default()
        }
    }

    /// Input-side tokens (uncached + cache read + cache write).
    pub fn in_tokens(&self) -> i64 {
        self.input + self.cache_read + self.cache_write
    }
}

/// The `cc_llm_usage` row of `usage_json` for `model`, as JSON text: the one place the Python and Node bindings map a
/// provider usage object (RA32). `family` is `anthropic`, `openai_chat`, `openai_responses`, or empty to detect the
/// shape. Errors are fixed strings (`bad_family`, `bad_usage`), never the input.
pub fn usage_row_json(family: &str, model: &str, usage_json: &str) -> Result<String, &'static str> {
    let usage: Value = serde_json::from_str(usage_json).map_err(|_| "bad_usage")?;
    if !usage.is_object() {
        return Err("bad_usage");
    }
    let row = if family.is_empty() {
        UsageRow::from_usage(&usage)
    } else {
        UsageRow::from_usage_family(cc_shape::Family::parse(family).ok_or("bad_family")?, &usage)
    };
    Ok(serde_json::json!({"model": model, "input_tokens": row.input, "cache_read_tokens": row.cache_read,
                          "cache_write_tokens": row.cache_write, "cache_write_1h_tokens": row.cache_write_1h,
                          "output_tokens": row.output})
    .to_string())
}

impl UsageRow {
    /// Normalizes a usage object by a provider profile's field mapping (`cc_policy::providers`). The Anthropic family
    /// keeps its own reader (cache-write split by TTL); every other family reads the mapped figures, taking the cache
    /// read out of the input when the profile says the input includes it. For the `openai` profile this equals the
    /// chat reading (guarded by a test), so only providers that did not exist before are read through the mapping.
    pub fn from_profile(profile: &cc_policy::providers::Profile, usage: &Value) -> UsageRow {
        if profile.family == "anthropic" {
            return Self::anthropic(usage);
        }
        let m = &profile.usage;
        let read = |paths: &[String]| cc_policy::providers::Profile::read_path(usage, paths).unwrap_or(0).max(0);
        let (mut input, output) = (read(&m.input), read(&m.output));
        let (mut cache_read, cache_write) = (read(&m.cache_read), read(&m.cache_write));
        if m.input_includes_cache {
            cache_read = cache_read.min(input);
            input -= cache_read;
        }
        UsageRow { input, cache_read, cache_write, cache_write_1h: 0, output, ..Default::default() }
    }
}

/// The `cc_llm_usage` row of `usage_json` for `model` read through the provider profile `profile_id` of the table in
/// force, as JSON text (same shape as [`usage_row_json`]). Errors are fixed strings (`bad_profile`, `bad_usage`).
pub fn usage_row_profile_json(profile_id: &str, model: &str, usage_json: &str) -> Result<String, &'static str> {
    let usage: Value = serde_json::from_str(usage_json).map_err(|_| "bad_usage")?;
    if !usage.is_object() {
        return Err("bad_usage");
    }
    let reg = cc_policy::providers::active();
    let profile = reg.get(profile_id).ok_or("bad_profile")?;
    let row = UsageRow::from_profile(profile, &usage);
    Ok(serde_json::json!({"model": model, "input_tokens": row.input, "cache_read_tokens": row.cache_read,
                          "cache_write_tokens": row.cache_write, "cache_write_1h_tokens": row.cache_write_1h,
                          "output_tokens": row.output, "profile": profile.id})
    .to_string())
}

impl Prices {
    /// Appends operator prices (`cc_policy::providers::Registry::price_rows`, USD per million tokens) after the table's
    /// own rows: a model the table already prices keeps its price, a model only a profile prices becomes priced.
    /// Cache read defaults to the input price and cache write to the 5-minute multiplier, as for any row.
    pub fn extend_with_profile_prices(&mut self, rows: &[(String, cc_policy::providers::Price)]) {
        for (name, p) in rows {
            if self.models.iter().any(|(k, _)| k == name) {
                continue;
            }
            let mp = ModelPrice { input: p.input, output: p.output, cached_input: p.cache_read.unwrap_or(p.input), cache_write: p.cache_write };
            self.models.push((name.clone(), mp));
        }
    }
}

/// An OpenAI chat-completions usage object (prompt_tokens, no Anthropic input_tokens). Responses usage is not
/// matched here (see [`is_responses_usage`]).
pub fn is_openai_usage(usage: &Value) -> bool {
    usage.get("prompt_tokens").is_some() && usage.get("input_tokens").is_none()
}

/// A Cohere v2 usage object by shape: `billed_units` or `tokens` is an object and there is no top-level token count.
pub fn is_cohere_usage(usage: &Value) -> bool {
    let obj = |k: &str| usage.get(k).is_some_and(Value::is_object);
    (obj("billed_units") || obj("tokens")) && usage.get("input_tokens").is_none() && usage.get("prompt_tokens").is_none()
}

/// An OpenAI Responses usage object by shape (RA32): `input_tokens_details` or `output_tokens_details` is an object and
/// there is no Anthropic cache field.
pub fn is_responses_usage(usage: &Value) -> bool {
    let obj = |k: &str| usage.get(k).is_some_and(Value::is_object);
    (obj("input_tokens_details") || obj("output_tokens_details"))
        && usage.get("cache_read_input_tokens").is_none()
        && usage.get("cache_creation_input_tokens").is_none()
}

/// `guard._wrote_5m`: the response recorded 5-minute cache writes.
pub fn wrote_5m(usage: &Value) -> bool {
    match usage.get("cache_creation") {
        Some(split @ Value::Object(_)) => py_int(split.get("ephemeral_5m_input_tokens")).is_some_and(|n| n > 0),
        _ => false,
    }
}

#[cfg(test)]
mod lookup_tests {
    use super::*;

    fn table() -> Prices {
        Prices::from_json(
            r#"{"models": [["gpt-4o", {"input": 2.5, "output": 10.0, "cached_input": 1.25}],
                           ["gpt-4o-mini", {"input": 0.15, "output": 0.6, "cached_input": 0.075}]]}"#,
        )
        .unwrap()
    }

    #[test]
    fn an_empty_id_is_never_priced() {
        assert!(table().lookup("").is_none());
        assert!(table().lookup("  ").is_none());
    }

    #[test]
    fn the_longest_matching_key_wins() {
        let t = table();
        let (p, exact) = t.lookup("gpt-4o-mini-2024-07-18").unwrap();
        assert!(!exact);
        assert_eq!(p.input, 0.15);
        let (p, exact) = t.lookup("gpt-4o-2024-08-06").unwrap();
        assert!(!exact);
        assert_eq!(p.input, 2.5);
        assert!(t.lookup("gpt-4o-mini").unwrap().1);
    }

    #[test]
    fn empty_and_unknown_models_have_no_price() {
        let p = Prices::from_json(BUNDLED_PRICES).unwrap();
        assert_eq!(p.lookup(""), None);
        assert_eq!(p.lookup("  "), None);
        assert_eq!(p.lookup("no-such-model"), None);
        assert_eq!(p.get(""), DEFAULT_PRICE);
        assert_eq!(p.lookup("claude-opus-5-5").map(|(m, _)| m.input), Some(4.0));
        assert_eq!(p.lookup("claude-haiku-4-5-20251001").map(|(m, _)| m.input), Some(1.0));
    }
}

#[cfg(test)]
mod usage_tests {
    use super::*;
    use cc_shape::Family;
    use serde_json::json;

    fn parts(r: &UsageRow) -> (i64, i64, i64, i64, i64) {
        (r.input, r.cache_read, r.cache_write, r.cache_write_1h, r.output)
    }

    #[test]
    fn responses_cached_tokens_are_a_cache_read_and_reasoning_is_not_added() {
        // F1: before RA32 this object took the Anthropic path and read 0 cached tokens.
        let u = json!({"input_tokens": 4096, "input_tokens_details": {"cached_tokens": 3584},
                       "output_tokens": 1500, "output_tokens_details": {"reasoning_tokens": 1024}, "total_tokens": 5596});
        let want = (512, 3584, 0, 0, 1500);
        assert_eq!(parts(&UsageRow::from_usage_family(Family::OpenaiResponses, &u)), want);
        assert_eq!(parts(&UsageRow::from_usage(&u)), want, "detected by shape");
        assert!(is_responses_usage(&u));
        // $2.50/M uncached, $1.25/M cached, $10/M out: 1280 + 4480 + 15000 micro-dollars
        let usd = Prices::from_json(BUNDLED_PRICES).unwrap().cost("gpt-4o", &UsageRow::from_usage(&u));
        assert_eq!((usd * 1e6).round() as i64, 20_760);
    }

    #[test]
    fn responses_cached_share_is_clamped_and_never_negative() {
        let f = |u: Value| parts(&UsageRow::from_usage_family(Family::OpenaiResponses, &u));
        assert_eq!(f(json!({"input_tokens": 10, "input_tokens_details": {"cached_tokens": 99}})), (0, 10, 0, 0, 0));
        assert_eq!(f(json!({"input_tokens": 30, "input_tokens_details": {"cached_tokens": -4}})), (30, 0, 0, 0, 0));
        assert_eq!(f(json!({"input_tokens": 40, "input_tokens_details": null, "output_tokens": 5})), (40, 0, 0, 0, 5));
        assert_eq!(f(json!({"input_tokens": "200", "input_tokens_details": {"cached_tokens": "150"}})), (50, 150, 0, 0, 0));
        assert_eq!(f(json!({})), (0, 0, 0, 0, 0));
    }

    #[test]
    fn a_known_family_never_moves_chat_or_anthropic_rows() {
        let chat = json!({"prompt_tokens": 2006, "completion_tokens": 300, "prompt_tokens_details": {"cached_tokens": 1920}});
        let anth = json!({"input_tokens": 100, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 1000,
                          "cache_creation": {"ephemeral_5m_input_tokens": 600, "ephemeral_1h_input_tokens": 400},
                          "output_tokens": 10});
        for (u, fam) in [(&chat, Family::OpenaiChat), (&anth, Family::Anthropic)] {
            assert_eq!(parts(&UsageRow::from_usage_family(fam, u)), parts(&UsageRow::from_usage(u)));
        }
        assert_eq!(parts(&UsageRow::from_usage(&chat)), (86, 1920, 0, 0, 300));
        assert_eq!(parts(&UsageRow::from_usage(&anth)), (100, 1000, 1000, 400, 10));
    }

    #[test]
    fn shape_detection_keeps_anthropic_usage_with_cache_fields() {
        // An Anthropic object never reads as Responses, even with a details object beside its cache fields.
        let u = json!({"input_tokens": 5, "cache_read_input_tokens": 7, "input_tokens_details": {"cached_tokens": 7}});
        assert!(!is_responses_usage(&u));
        assert_eq!(parts(&UsageRow::from_usage(&u)), (5, 7, 0, 0, 0));
        let u = json!({"input_tokens": 5, "cache_creation_input_tokens": 3, "output_tokens_details": {}});
        assert!(!is_responses_usage(&u));
        assert!(!is_responses_usage(&json!({"input_tokens": 5, "output_tokens": 1})));
    }

    #[test]
    fn usage_row_json_is_the_binding_answer_and_errors_are_fixed() {
        let out: Value = serde_json::from_str(
            &usage_row_json("openai_responses", "gpt-4o", r#"{"input_tokens": 9, "input_tokens_details": {"cached_tokens": 4}, "output_tokens": 2}"#)
                .unwrap(),
        )
        .unwrap();
        assert_eq!(out, json!({"model": "gpt-4o", "input_tokens": 5, "cache_read_tokens": 4, "cache_write_tokens": 0,
                               "cache_write_1h_tokens": 0, "output_tokens": 2}));
        assert_eq!(usage_row_json("", "m", r#"{"prompt_tokens": 3}"#).map(|s| s.contains("\"input_tokens\":3")), Ok(true));
        assert_eq!(usage_row_json("sk-secret", "m", "{}"), Err("bad_family"));
        assert_eq!(usage_row_json("anthropic", "m", "[1]"), Err("bad_usage"));
        assert_eq!(usage_row_json("anthropic", "m", "sk-secret"), Err("bad_usage"));
    }

    #[test]
    fn the_one_table_is_well_formed_and_its_default_is_the_constant() {
        let v: Value = serde_json::from_str(BUNDLED_PRICES).unwrap();
        let names: Vec<&str> = v["models"].as_array().unwrap().iter().map(|m| m[0].as_str().unwrap()).collect();
        let mut uniq = names.clone();
        uniq.sort_unstable();
        uniq.dedup();
        assert_eq!(uniq.len(), names.len(), "a model is listed twice");
        assert_eq!(names.len(), 41);
        assert_eq!(ModelPrice::from_json(&v["default"]), Some(DEFAULT_PRICE));
        for alias in ["claude-opus", "claude-sonnet", "claude-haiku", "claude-fable"] {
            assert!(names.contains(&alias), "{alias}: a family alias row is required");
        }
        assert!(Prices::from_json(BUNDLED_PRICES).is_ok());
    }

    #[test]
    fn prices_are_keyed_by_family_and_an_unknown_model_is_unpriced() {
        let p = Prices::from_json(BUNDLED_PRICES).unwrap();
        assert_eq!(key_provider("claude-opus-5-5"), Some("anthropic"));
        assert_eq!(key_provider("gpt-4o"), Some("openai"));
        assert_eq!(key_provider("o3-mini"), Some("openai"));
        assert_eq!(key_provider("gemini-2.5-pro"), Some("gemini"));
        assert_eq!(key_provider("local"), None);
        assert!(p.lookup_wire(Some("anthropic"), "claude-opus-5-5").is_some());
        assert!(p.lookup_wire(Some("openai"), "gpt-4.1-mini").is_some());
        // never priced across families, even by the fuzzy match
        assert!(p.lookup_wire(Some("openai"), "claude-opus-5-5").is_none());
        assert!(p.lookup_wire(Some("anthropic"), "gpt-4o").is_none());
        assert!(p.lookup_wire(Some("anthropic"), "my-gpt-4o-proxy").is_none());
        // gpt-5 / codex models have no verified row: unpriced, never the default
        assert!(p.lookup_wire(Some("openai"), "gpt-5-codex").is_none());
        assert!(p.lookup_wire(Some("openai"), "codex-mini-latest").is_none());
        assert_eq!(p.lookup_wire(None, "claude-opus-5-5"), p.lookup("claude-opus-5-5"));
    }


    #[test]
    fn the_family_lookup_never_fuzzy_matches_a_short_or_partial_name() {
        let p = Prices::from_json(BUNDLED_PRICES).unwrap();
        for m in ["4", "gpt", "o", "4o", "-4o", "pt-4o", "gpt-4oo"] {
            assert!(p.lookup_wire(Some("openai"), m).is_none(), "{m}");
        }
        assert!(p.lookup_wire(Some("anthropic"), "opus").is_none());
        assert!(p.lookup_wire(Some("openai"), "gpt-4o-2024-08-06").is_some());
        assert!(p.lookup_wire(Some("openai"), "openai/gpt-4.1-mini").is_some());
        assert!(p.lookup_wire(Some("anthropic"), "claude-opus-5-5-20261001").is_some());
        assert!(p.lookup_wire(Some("anthropic"), "us.anthropic.claude-sonnet-4-5").is_some());
    }


    #[test]
    fn variants_and_dotted_names_are_never_priced_as_the_base_model() {
        let p = Prices::from_json(BUNDLED_PRICES).unwrap();
        for (w, m) in [("anthropic", "claude-sonnet-4.5"), ("anthropic", "claude-opus-4.1"), ("anthropic", "claude-haiku-4.5"),
                       ("openai", "gpt-4o-audio-preview"), ("openai", "gpt-4o-realtime-preview"),
                       ("openai", "gpt-4o-search-preview"), ("openai", "gpt-4o-transcribe"), ("openai", "gpt-4o-mini-tts"),
                       ("openai", "o4-mini-deep-research")] {
            assert!(p.lookup_wire(Some(w), m).is_none(), "{m}");
        }
        for (w, m) in [("openai", "o3-2025-04-16"), ("openai", "gpt-4o-2024-08-06"), ("openai", "gpt-4.1-mini-2025-04-14"),
                       ("openai", "gpt-4o-latest"), ("anthropic", "claude-opus-5-5-20261001"),
                       ("anthropic", "claude-sonnet-4-5@20250929"), ("anthropic", "claude-sonnet-4-5-20250929-v1:0"),
                       ("anthropic", "us.anthropic.claude-sonnet-4-5"), ("openai", "openai/gpt-4.1-mini")] {
            assert!(p.lookup_wire(Some(w), m).is_some(), "{m}");
        }
        // the family-blind bounded lookup (legacy price_known) follows the same rule
        assert!(p.lookup_bounded("4").is_none());
        assert!(p.lookup_bounded("gpt-4o-transcribe").is_none());
        assert!(p.lookup_bounded("claude-opus-5-5").is_some());
    }

}
