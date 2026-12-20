//! The compression thresholds in one place.
//!
//! Every number that decides whether, or how hard, a compression step acts used to be a constant in one crate or an
//! environment read in the proxy. They are one [`CompressionConfig`] now. Defaults equal what the code did before
//! (a golden test over a fixed corpus pins that), the proxy parses it once ([`parse`], [`apply`]), and the steps read
//! it ([`current`]). Python passes the environment through and shows the values; it decides nothing.
//!
//! Sources, lowest to highest: the defaults, the environment (variable names unchanged), the JSON file named by
//! `CC_COMPRESSION_CONFIG`. A value that is out of range, of the wrong type, or a file that does not parse is
//! refused with a warning and the default (or the lower source) stays: a bad setting can only fall back, never turn
//! into a wild limit.

use serde_json::{json, Value};
use std::sync::RwLock;

/// The compression configuration. Plain numbers only, so it is `Copy` and safe to show (no secrets).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct CompressionConfig {
    /// Default budget of one tool output (tokens). It is also the BM25 selection trigger: tool output above it is
    /// reduced to the task-relevant sentences, unless a workspace's own budgets name another value.
    pub budget_tool_tokens: u32,
    /// Code items.
    pub budget_code_tokens: u32,
    /// Document items.
    pub budget_document_tokens: u32,
    /// Table items.
    pub budget_table_tokens: u32,
    /// Compiler gain gate: skip a pass whose best saving is below this percent of the tokens...
    pub gain_gate_pct: f32,
    /// ...and below this many tokens.
    pub gain_gate_tokens: u32,
    /// Result cache size in MiB (0 disables it).
    pub compile_cache_mb: f64,
    /// Quality floor the compiler's passes must keep.
    pub min_quality: f32,
    /// A run of at least this many consecutive noise lines is collapsed.
    pub log_min_run: usize,
    /// Lines kept from the start of a collapsed run.
    pub log_keep_head: usize,
    /// Lines kept from the end of a collapsed run.
    pub log_keep_tail: usize,
    /// Stale truncation: blocks at or under this many bytes are never cut.
    pub stale_threshold_bytes: usize,
    /// Bytes kept from each end of a cut text.
    pub stale_keep_bytes: usize,
    /// Messages from the K-th last assistant message on are recent (never cut).
    pub stale_recent_turns: usize,
    /// The cost gate needs at least this many tokens saved.
    pub stale_min_saved_tokens: i64,
    /// Turns the cache is expected to be reused for.
    pub stale_horizon_turns: i64,
    /// Per-request cap (USD) on the worst-case extra cache cost (0 = no cap).
    pub stale_max_extra_usd: f64,
    /// Monthly cap (USD) on the estimated extra cache cost (0 = no cap).
    pub stale_month_extra_usd: f64,
}

impl Default for CompressionConfig {
    fn default() -> Self {
        Self {
            budget_tool_tokens: 6000,
            budget_code_tokens: 4000,
            budget_document_tokens: 6000,
            budget_table_tokens: 2000,
            gain_gate_pct: 1.0,
            gain_gate_tokens: 50,
            compile_cache_mb: 64.0,
            min_quality: 0.98,
            log_min_run: 5,
            log_keep_head: 2,
            log_keep_tail: 1,
            stale_threshold_bytes: 2048,
            stale_keep_bytes: 200,
            stale_recent_turns: 4,
            stale_min_saved_tokens: 500,
            stale_horizon_turns: 10,
            stale_max_extra_usd: 0.05,
            stale_month_extra_usd: 0.0,
        }
    }
}

/// One setting: its JSON key, environment variable (when it has one today), and how to read and write it.
struct Field {
    key: &'static str,
    env: Option<&'static str>,
    min: f64,
    max: f64,
    set: fn(&mut CompressionConfig, f64),
    get: fn(&CompressionConfig) -> f64,
}

macro_rules! field {
    ($key:literal, $env:expr, $min:expr, $max:expr, $f:ident, $t:ty) => {
        Field { key: $key, env: $env, min: $min, max: $max, set: |c, v| c.$f = v as $t, get: |c| c.$f as f64 }
    };
}

fn fields() -> Vec<Field> {
    vec![
        field!("budget_tool_tokens", None, 200.0, 200_000.0, budget_tool_tokens, u32),
        field!("budget_code_tokens", None, 200.0, 200_000.0, budget_code_tokens, u32),
        field!("budget_document_tokens", None, 200.0, 200_000.0, budget_document_tokens, u32),
        field!("budget_table_tokens", None, 200.0, 200_000.0, budget_table_tokens, u32),
        field!("gain_gate_pct", Some("CC_GAIN_GATE_PCT"), 0.0, 100.0, gain_gate_pct, f32),
        field!("gain_gate_tokens", Some("CC_GAIN_GATE_TOKENS"), 0.0, 1_000_000.0, gain_gate_tokens, u32),
        field!("compile_cache_mb", Some("CC_COMPILE_CACHE_MB"), 0.0, 65_536.0, compile_cache_mb, f64),
        field!("min_quality", None, 0.0, 1.0, min_quality, f32),
        field!("log_min_run", None, 2.0, 1000.0, log_min_run, usize),
        field!("log_keep_head", None, 0.0, 100.0, log_keep_head, usize),
        field!("log_keep_tail", None, 0.0, 100.0, log_keep_tail, usize),
        field!("stale_threshold_bytes", Some("CC_STALE_TRUNCATE_THRESHOLD"), 0.0, 100_000_000.0, stale_threshold_bytes, usize),
        field!("stale_keep_bytes", Some("CC_STALE_TRUNCATE_KEEP"), 0.0, 10_000_000.0, stale_keep_bytes, usize),
        field!("stale_recent_turns", Some("CC_STALE_TRUNCATE_RECENT_TURNS"), 0.0, 10_000.0, stale_recent_turns, usize),
        field!("stale_min_saved_tokens", None, 0.0, 100_000_000.0, stale_min_saved_tokens, i64),
        field!("stale_horizon_turns", Some("CC_STALE_TRUNCATE_HORIZON"), 1.0, 100_000.0, stale_horizon_turns, i64),
        field!("stale_max_extra_usd", Some("CC_STALE_TRUNCATE_MAX_EXTRA_USD"), 0.0, 10_000.0, stale_max_extra_usd, f64),
        field!("stale_month_extra_usd", Some("CC_STALE_TRUNCATE_MONTH_EXTRA_USD"), 0.0, 10_000_000.0, stale_month_extra_usd, f64),
    ]
}

/// Whole-number settings: a fraction is refused, not rounded.
fn is_whole(key: &str) -> bool {
    !matches!(key, "gain_gate_pct" | "compile_cache_mb" | "min_quality" | "stale_max_extra_usd" | "stale_month_extra_usd")
}

fn accept(f: &Field, v: f64) -> Result<f64, String> {
    if !v.is_finite() || v < f.min || v > f.max {
        return Err(format!("{} {} is outside {}..={}", f.key, v, f.min, f.max));
    }
    if is_whole(f.key) && v.fract() != 0.0 {
        return Err(format!("{} {} must be a whole number", f.key, v));
    }
    Ok(v)
}

/// Builds the configuration from the environment (`env`: name to value) and the optional JSON override `file`
/// (the file's text; `None`: no file). Returns the configuration and one warning per refused setting.
pub fn parse(env: &dyn Fn(&str) -> Option<String>, file: Option<&str>) -> (CompressionConfig, Vec<String>) {
    let mut cfg = CompressionConfig::default();
    let mut warnings = Vec::new();
    let all = fields();
    for f in &all {
        let Some(name) = f.env else { continue };
        let Some(raw) = env(name).map(|s| s.trim().to_string()).filter(|s| !s.is_empty()) else { continue };
        match raw.parse::<f64>().map_err(|_| format!("{name} is not a number")).and_then(|v| accept(f, v)) {
            Ok(v) => (f.set)(&mut cfg, v),
            Err(e) => warnings.push(format!("{name} ignored, the default stays: {e}")),
        }
    }
    if let Some(text) = file {
        match serde_json::from_str::<Value>(text) {
            Ok(Value::Object(o)) => {
                for (k, v) in &o {
                    let Some(f) = all.iter().find(|f| f.key == k) else {
                        warnings.push(format!("compression config: unknown key {k:?} ignored"));
                        continue;
                    };
                    match v.as_f64().ok_or_else(|| format!("{k} is not a number")).and_then(|n| accept(f, n)) {
                        Ok(n) => (f.set)(&mut cfg, n),
                        Err(e) => warnings.push(format!("compression config: {e}; the lower source stays")),
                    }
                }
            }
            _ => warnings.push("compression config: the file is not a JSON object; ignored".to_string()),
        }
    }
    // Relations between settings. A refusal keeps the whole group at its previous (default) value.
    if cfg.stale_keep_bytes > cfg.stale_threshold_bytes && cfg.stale_threshold_bytes > 0 {
        warnings.push("stale_keep_bytes exceeds stale_threshold_bytes: both reset to the defaults".to_string());
        let d = CompressionConfig::default();
        cfg.stale_keep_bytes = d.stale_keep_bytes;
        cfg.stale_threshold_bytes = d.stale_threshold_bytes;
    }
    if cfg.log_keep_head + cfg.log_keep_tail >= cfg.log_min_run {
        warnings.push("log_keep_head + log_keep_tail must be below log_min_run: the log settings reset".to_string());
        let d = CompressionConfig::default();
        cfg.log_min_run = d.log_min_run;
        cfg.log_keep_head = d.log_keep_head;
        cfg.log_keep_tail = d.log_keep_tail;
    }
    (cfg, warnings)
}

impl CompressionConfig {
    /// Read-only view for `/__cc_status`: every value and whether it differs from the default.
    pub fn to_value(&self) -> Value {
        let d = CompressionConfig::default();
        let mut values = serde_json::Map::new();
        let mut changed = Vec::new();
        for f in fields() {
            let v = (f.get)(self);
            if (f.get)(&d) != v {
                changed.push(f.key);
            }
            values.insert(f.key.to_string(), json!(v));
        }
        json!({"values": values, "non_default": changed})
    }

    /// Whether any setting that changes what a step OUTPUTS differs from the default (the checkpoint's compat
    /// fingerprint then changes; with all defaults it is the one it always was).
    pub fn output_digest(&self) -> Option<[u8; 32]> {
        let d = CompressionConfig::default();
        let same = self.budget_tool_tokens == d.budget_tool_tokens
            && self.budget_code_tokens == d.budget_code_tokens
            && self.budget_document_tokens == d.budget_document_tokens
            && self.budget_table_tokens == d.budget_table_tokens
            && self.log_min_run == d.log_min_run
            && self.log_keep_head == d.log_keep_head
            && self.log_keep_tail == d.log_keep_tail;
        if same {
            return None;
        }
        let text = format!(
            "{}:{}:{}:{}:{}:{}:{}",
            self.budget_tool_tokens,
            self.budget_code_tokens,
            self.budget_document_tokens,
            self.budget_table_tokens,
            self.log_min_run,
            self.log_keep_head,
            self.log_keep_tail
        );
        Some(*blake3::hash(text.as_bytes()).as_bytes())
    }
}

static CURRENT: RwLock<Option<CompressionConfig>> = RwLock::new(None);

/// The configuration the steps read (the defaults until [`apply`] runs).
pub fn current() -> CompressionConfig {
    CURRENT.read().ok().and_then(|g| *g).unwrap_or_default()
}

/// Makes `cfg` the process configuration: sets the gain gate and resizes (and empties) the result cache. Parse once
/// at start, before the checkpoint opens (the gate and the output-affecting values are part of its compat).
pub fn apply(cfg: CompressionConfig) {
    if let Ok(mut g) = CURRENT.write() {
        *g = Some(cfg);
    }
    let mut gate = crate::process::gain_gate();
    gate.min_gain_pct = cfg.gain_gate_pct;
    gate.min_gain_tokens = cfg.gain_gate_tokens;
    crate::process::set_gain_gate(gate);
    let bytes = (cfg.compile_cache_mb * 1024.0 * 1024.0) as usize;
    crate::process::configure_process_cache(if cfg.compile_cache_mb > 0.0 { crate::process::DEFAULT_PROCESS_CACHE_ENTRIES } else { 0 }, bytes);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn env_of<'a>(pairs: &'a [(&'a str, &'a str)]) -> impl Fn(&str) -> Option<String> + 'a {
        move |k| pairs.iter().find(|(n, _)| *n == k).map(|(_, v)| v.to_string())
    }

    #[test]
    fn nothing_set_is_the_default_without_warnings() {
        let (cfg, w) = parse(&env_of(&[]), None);
        assert_eq!(cfg, CompressionConfig::default());
        assert!(w.is_empty());
        assert!(cfg.output_digest().is_none());
    }

    #[test]
    fn the_defaults_are_what_the_code_did() {
        let d = CompressionConfig::default();
        assert_eq!((d.budget_tool_tokens, d.gain_gate_pct, d.gain_gate_tokens), (6000, 1.0, 50));
        assert_eq!((d.compile_cache_mb, d.min_quality), (64.0, 0.98));
        assert_eq!((d.stale_threshold_bytes, d.stale_keep_bytes, d.stale_recent_turns), (2048, 200, 4));
        assert_eq!((d.stale_min_saved_tokens, d.stale_horizon_turns, d.stale_max_extra_usd), (500, 10, 0.05));
        let g = cc_middleend::GainGate::default();
        assert_eq!((g.min_gain_pct, g.min_gain_tokens), (d.gain_gate_pct, d.gain_gate_tokens));
        let s = cc_frontend::log_extract::CollapseConfig::default();
        assert_eq!((s.min_run, s.keep_head, s.keep_tail), (d.log_min_run, d.log_keep_head, d.log_keep_tail));
    }

    #[test]
    fn env_then_file_override_in_that_order() {
        let (cfg, w) = parse(
            &env_of(&[("CC_GAIN_GATE_PCT", "2.5"), ("CC_STALE_TRUNCATE_KEEP", "100")]),
            Some(r#"{"gain_gate_pct": 3, "budget_tool_tokens": 9000}"#),
        );
        assert!(w.is_empty(), "{w:?}");
        assert_eq!(cfg.gain_gate_pct, 3.0);
        assert_eq!(cfg.stale_keep_bytes, 100);
        assert_eq!(cfg.budget_tool_tokens, 9000);
        assert!(cfg.output_digest().is_some());
    }

    #[test]
    fn a_refused_value_falls_back_with_a_warning() {
        let (cfg, w) = parse(
            &env_of(&[("CC_GAIN_GATE_PCT", "400"), ("CC_COMPILE_CACHE_MB", "lots"), ("CC_STALE_TRUNCATE_HORIZON", "0")]),
            Some(r#"{"min_quality": 2, "budget_tool_tokens": 12.5, "nope": 1, "log_min_run": "x"}"#),
        );
        assert_eq!(cfg, CompressionConfig::default());
        assert_eq!(w.len(), 7, "{w:?}");
        assert!(w.iter().all(|m| !m.contains("lots") || m.contains("CC_COMPILE_CACHE_MB")));
        let (cfg, w) = parse(&env_of(&[]), Some("not json"));
        assert_eq!(cfg, CompressionConfig::default());
        assert_eq!(w.len(), 1);
    }

    #[test]
    fn related_settings_are_refused_together() {
        let (cfg, w) = parse(&env_of(&[("CC_STALE_TRUNCATE_KEEP", "5000")]), None);
        assert_eq!(cfg, CompressionConfig::default());
        assert_eq!(w.len(), 1);
        let (cfg, w) = parse(&env_of(&[]), Some(r#"{"log_min_run": 3, "log_keep_head": 2, "log_keep_tail": 2}"#));
        assert_eq!(cfg, CompressionConfig::default());
        assert_eq!(w.len(), 1);
    }

    #[test]
    fn the_status_view_lists_every_value_and_what_differs() {
        let (cfg, _) = parse(&env_of(&[("CC_GAIN_GATE_TOKENS", "80")]), None);
        let v = cfg.to_value();
        assert_eq!(v["values"]["gain_gate_tokens"], 80.0);
        assert_eq!(v["values"]["budget_tool_tokens"], 6000.0);
        assert_eq!(v["non_default"], json!(["gain_gate_tokens"]));
    }
}
