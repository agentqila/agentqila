//! Pilot value report (ten-minute setup, Slice 10): can a pilot team prove value after a week of observe-only?
//!
//! The host reads grouped counts from tables that already exist (never message content, never a secret value) and passes
//! them in with the clock; this module decides every number, one rule per sentence:
//!
//! - `tokens_saved` is the sum of the runs' recorded compression tokens saved; `cost_saved` is the sum of the dollars the
//!   proxy priced for those tokens with the install's price table when each run was recorded. It is always an estimate
//!   (`estimate: true`, `basis` says how), never an invoice figure.
//! - `top_tools` are the tool names with the most calls; `mcp_servers` fold the tools named `mcp__<server>__<tool>` onto
//!   their server ([`crate::tools::mcp_server_of`]). Names and counts only.
//! - `would_deny` is the number of uses a governed namespace in `observe` mode recorded as `would_deny`: what `enforce`
//!   would have refused. A denial an agent client made itself is not counted: it is not what enforcing this product
//!   would change.
//! - `secrets_pii_caught` counts requests the detectors flagged (a secret, personal data); the matched text is never
//!   recorded, so it is never reported.
//! - A figure whose source table is missing on this install is `unavailable` with the reason. Nothing is estimated from
//!   another figure and a missing source is never shown as zero.
//!
//! No I/O. Request (JSON): `{"op": "pilot" | "render", ...}`; see [`PilotRequest`].
use crate::tools::mcp_server_of;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;

/// Requests larger than this are refused `too_large`.
pub const MAX_REQUEST_BYTES: usize = 4 * 1024 * 1024;
/// The shortest window, in hours.
pub const MIN_HOURS: i64 = 1;
/// The longest window, in days (the dashboard keeps no more).
pub const MAX_DAYS: i64 = 90;
/// Tool and server rows listed.
pub const TOP_N: usize = 10;
/// The longest tool or server name kept, in characters.
pub const NAME_CHARS: usize = 128;
/// The output formats.
pub const FORMATS: [&str; 3] = ["md", "html", "json"];
/// The windows a picker offers (any `<n>h`/`<n>d` within the bounds is accepted).
pub const SINCE_CHOICES: [&str; 5] = ["24h", "7d", "14d", "30d", "90d"];
/// The sources a host reports missing (`missing`), each one a fixed reason.
pub const SOURCES: [&str; 4] = ["runs", "tools", "use_minutes", "findings"];
/// Where the switch lives. The report only points here; it never changes a mode.
pub const ENFORCE_POINTER: &str = "the Setup page (/account/setup): move from observe to enforce";
/// The dashboard path of that control (the admin Setup area, Slice 5). A link target only.
pub const ENFORCE_PATH: &str = "/account/setup";

/// One run's recorded compression savings (a run counts when it started in the window).
#[derive(Debug, Clone, Deserialize)]
pub struct RunRow {
    /// Tokens the compression pipeline removed (`cc_runs.compression_tokens_saved`).
    pub tokens_saved: i64,
    /// Dollars those tokens were priced at when the run was recorded (`cc_runs.compression_usd_saved`).
    pub usd_saved: f64,
}

/// One grouped count of tool uses: a tool name, a verdict word and how many.
#[derive(Debug, Clone, Deserialize)]
pub struct ToolRow {
    /// The tool name (`mcp__<server>__<tool>` for an MCP tool).
    pub tool: String,
    /// The recorded verdict (`allow`, `deny`, `would_deny`, a client outcome ...). Only `would_deny` is read.
    pub verdict: String,
    /// How many.
    pub n: i64,
}

/// The pilot report request.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PilotRequest {
    /// `pilot` or `render`.
    pub op: String,
    /// The window as the user typed it: `<n>h` or `<n>d`.
    #[serde(default)]
    pub since: String,
    /// The clock, epoch milliseconds.
    #[serde(default)]
    pub now_ms: i64,
    /// Runs that started in the window.
    #[serde(default)]
    pub runs: Vec<RunRow>,
    /// Tool uses in the window (proxy tool decisions and application use minutes, already grouped).
    #[serde(default)]
    pub tools: Vec<ToolRow>,
    /// Requests in the window with at least one secret found.
    #[serde(default)]
    pub secrets: i64,
    /// Requests in the window with personal data found.
    #[serde(default)]
    pub pii: i64,
    /// Sources this install does not have (a subset of [`SOURCES`]).
    #[serde(default)]
    pub missing: Vec<String>,
    /// `render` only: the report to render (as `pilot` answered).
    #[serde(default)]
    pub report: Option<Value>,
    /// `render` only: one of [`FORMATS`].
    #[serde(default)]
    pub format: String,
}

/// A figure, or the reason it cannot be given.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Figure<T> {
    /// False when the source is missing: `value` is then absent and `reason` says why.
    pub available: bool,
    /// The figure.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub value: Option<T>,
    /// Why it is unavailable.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

fn fig<T>(v: T) -> Figure<T> {
    Figure { available: true, value: Some(v), reason: None }
}
fn gone<T>(reason: &str) -> Figure<T> {
    Figure { available: false, value: None, reason: Some(reason.to_string()) }
}

/// The estimated money saved.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CostSaved {
    /// Always true: the dollars are the price table's estimate, not an invoice.
    pub estimate: bool,
    /// How the number is made.
    pub basis: String,
    /// The figure in US dollars.
    #[serde(flatten)]
    pub usd: Figure<f64>,
}

/// One tool in the top list.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ToolLine {
    /// The tool name.
    pub tool: String,
    /// Uses in the window.
    pub calls: i64,
    /// Of those, uses `enforce` would have refused.
    pub would_deny: i64,
}

/// One MCP server in the list.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ServerLine {
    /// The server name.
    pub server: String,
    /// Uses of its tools in the window.
    pub calls: i64,
    /// Distinct tools of it seen.
    pub tools: usize,
}

/// Secrets and personal data the detectors flagged.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Caught {
    /// False when the detectors' counts are not recorded on this install.
    pub available: bool,
    /// Requests with a secret found.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub secrets: Option<i64>,
    /// Requests with personal data found.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pii: Option<i64>,
    /// `secrets` + `pii`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub total: Option<i64>,
    /// Why it is unavailable.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

/// The window the report covers.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Period {
    /// Start, epoch milliseconds.
    pub since_ms: i64,
    /// End, epoch milliseconds.
    pub until_ms: i64,
    /// Whole hours in the window.
    pub hours: i64,
    /// The words for it.
    pub label: String,
}

/// The pilot value report.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PilotReport {
    /// Tokens the compression pipeline removed.
    pub tokens_saved: Figure<i64>,
    /// Estimated dollars those tokens cost.
    pub cost_saved: CostSaved,
    /// The most used tools.
    pub top_tools: Figure<Vec<ToolLine>>,
    /// The MCP servers used.
    pub mcp_servers: Figure<Vec<ServerLine>>,
    /// Uses `enforce` would have refused.
    pub would_deny: Figure<i64>,
    /// Secrets and personal data flagged.
    pub secrets_pii_caught: Caught,
    /// The window.
    pub period: Period,
    /// Runs counted.
    pub runs_counted: usize,
    /// Where to switch to enforce (a pointer; the report changes nothing).
    pub enforce_pointer: String,
    /// The dashboard path of the per-namespace control the pointer names.
    pub enforce_path: String,
    /// The windows the page's picker offers (a dropdown, never free text).
    #[serde(default)]
    pub since_choices: Vec<String>,
}

const COST_BASIS: &str = "tokens saved by compression, priced with the install's price table when each run was recorded: an estimate, not an invoice";
const R_RUNS: &str = "runs are not recorded on this install";
const R_TOOLS: &str = "tool use is not recorded on this install";
const R_WOULD: &str = "observe-mode records (application use minutes) do not exist on this install";
const R_FIND: &str = "detector counts are not recorded on this install";

/// Parse `<n>h` / `<n>d` into hours (1 hour to [`MAX_DAYS`] days).
pub fn parse_since(s: &str) -> Result<i64, String> {
    let s = s.trim();
    let (num, unit) = s.split_at(s.len().saturating_sub(1));
    let n: i64 = num.parse().map_err(|_| format!("since {s:?} is not <n>h or <n>d"))?;
    let hours = match unit {
        "h" => n,
        "d" => n.checked_mul(24).ok_or("since is too large")?,
        _ => return Err(format!("since {s:?} is not <n>h or <n>d")),
    };
    if !(MIN_HOURS..=MAX_DAYS * 24).contains(&hours) {
        return Err(format!("since must be between 1h and {MAX_DAYS}d"));
    }
    Ok(hours)
}

fn clip(s: &str) -> String {
    s.chars().filter(|c| !c.is_control()).take(NAME_CHARS).collect()
}

/// The report for the rows of one window.
pub fn pilot_report(req: &PilotRequest) -> Result<PilotReport, String> {
    let hours = parse_since(&req.since)?;
    if req.now_ms <= 0 {
        return Err("now_ms is required".into());
    }
    for m in &req.missing {
        if !SOURCES.contains(&m.as_str()) {
            return Err(format!("unknown source {m:?}"));
        }
    }
    let miss = |s: &str| req.missing.iter().any(|m| m == s);
    let period = Period {
        since_ms: req.now_ms - hours * 3_600_000,
        until_ms: req.now_ms,
        hours,
        label: if hours % 24 == 0 { format!("last {} day{}", hours / 24, if hours == 24 { "" } else { "s" }) } else { format!("last {hours} hours") },
    };
    let (tokens_saved, cost) = if miss("runs") {
        (gone(R_RUNS), CostSaved { estimate: true, basis: COST_BASIS.to_string(), usd: gone(R_RUNS) })
    } else {
        let t: i64 = req.runs.iter().map(|r| r.tokens_saved.max(0)).sum();
        let usd: f64 = req.runs.iter().map(|r| if r.usd_saved.is_finite() { r.usd_saved.max(0.0) } else { 0.0 }).sum();
        (fig(t), CostSaved { estimate: true, basis: COST_BASIS.to_string(), usd: fig((usd * 100.0).round() / 100.0) })
    };
    let mut by_tool: BTreeMap<String, (i64, i64)> = BTreeMap::new();
    for r in req.tools.iter().filter(|r| r.n > 0) {
        let e = by_tool.entry(clip(&r.tool)).or_default();
        e.0 += r.n;
        if r.verdict == "would_deny" {
            e.1 += r.n;
        }
    }
    let (top_tools, mcp_servers) = if miss("tools") && miss("use_minutes") {
        (gone(R_TOOLS), gone(R_TOOLS))
    } else {
        let mut lines: Vec<ToolLine> = by_tool.iter().map(|(t, (c, w))| ToolLine { tool: t.clone(), calls: *c, would_deny: *w }).collect();
        lines.sort_by(|a, b| b.calls.cmp(&a.calls).then_with(|| a.tool.cmp(&b.tool)));
        let mut servers: BTreeMap<String, (i64, usize)> = BTreeMap::new();
        for l in &lines {
            if let Some(s) = mcp_server_of(&l.tool) {
                let e = servers.entry(clip(s)).or_default();
                e.0 += l.calls;
                e.1 += 1;
            }
        }
        let mut sl: Vec<ServerLine> = servers.into_iter().map(|(server, (calls, tools))| ServerLine { server, calls, tools }).collect();
        sl.sort_by(|a, b| b.calls.cmp(&a.calls).then_with(|| a.server.cmp(&b.server)));
        lines.truncate(TOP_N);
        sl.truncate(TOP_N);
        (fig(lines), fig(sl))
    };
    let would_deny = if miss("use_minutes") { gone(R_WOULD) } else { fig(by_tool.values().map(|v| v.1).sum()) };
    let caught = if miss("findings") {
        Caught { available: false, secrets: None, pii: None, total: None, reason: Some(R_FIND.into()) }
    } else {
        let (s, p) = (req.secrets.max(0), req.pii.max(0));
        Caught { available: true, secrets: Some(s), pii: Some(p), total: Some(s + p), reason: None }
    };
    Ok(PilotReport {
        tokens_saved,
        cost_saved: cost,
        top_tools,
        mcp_servers,
        would_deny,
        secrets_pii_caught: caught,
        period,
        runs_counted: req.runs.len(),
        enforce_pointer: ENFORCE_POINTER.to_string(),
        enforce_path: ENFORCE_PATH.to_string(),
        since_choices: SINCE_CHOICES.iter().map(|s| s.to_string()).collect(),
    })
}

fn num(n: i64) -> String {
    let s = n.abs().to_string();
    let mut out = String::new();
    for (i, c) in s.chars().enumerate() {
        if i > 0 && (s.len() - i) % 3 == 0 {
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

fn esc(s: &str) -> String {
    s.chars()
        .map(|c| match c {
            '&' => "&amp;".to_string(),
            '<' => "&lt;".to_string(),
            '>' => "&gt;".to_string(),
            '"' => "&quot;".to_string(),
            '|' => "&#124;".to_string(),
            '\n' | '\r' => " ".to_string(),
            c => c.to_string(),
        })
        .collect()
}

/// The four headline numbers as `(label, text)`; an unavailable one says so and why.
pub fn headlines(r: &PilotReport) -> Vec<(&'static str, String)> {
    let un = |why: &Option<String>| format!("unavailable ({})", why.as_deref().unwrap_or("no data"));
    vec![
        ("Tokens saved", r.tokens_saved.value.map(num).unwrap_or_else(|| un(&r.tokens_saved.reason))),
        ("Cost saved (estimate)", r.cost_saved.usd.value.map(|v| format!("${v:.2}")).unwrap_or_else(|| un(&r.cost_saved.usd.reason))),
        ("Would be denied under enforce", r.would_deny.value.map(num).unwrap_or_else(|| un(&r.would_deny.reason))),
        ("Secrets and personal data caught", r.secrets_pii_caught.total.map(num).unwrap_or_else(|| un(&r.secrets_pii_caught.reason))),
    ]
}

/// The report as Markdown (`md`), a self-contained page (`html`) or JSON (`json`). Every name is escaped.
pub fn render(r: &PilotReport, format: &str) -> Result<String, String> {
    match format {
        "json" => serde_json::to_string_pretty(r).map_err(|e| e.to_string()),
        "md" => Ok(render_md(r)),
        "html" => Ok(render_html(r)),
        _ => Err(format!("format must be one of {}", FORMATS.join(", "))),
    }
}

fn render_md(r: &PilotReport) -> String {
    let mut o = format!("# Pilot value report\n\nPeriod: {} ({} runs counted)\n\n", esc(&r.period.label), r.runs_counted);
    for (k, v) in headlines(r) {
        o.push_str(&format!("- **{k}:** {v}\n"));
    }
    o.push_str(&format!("\nCost is an estimate: {}.\n", r.cost_saved.basis));
    o.push_str("\n## Top tools\n\n");
    match &r.top_tools.value {
        Some(t) if !t.is_empty() => {
            o.push_str("| Tool | Calls | Would be denied |\n|---|---|---|\n");
            for l in t {
                o.push_str(&format!("| {} | {} | {} |\n", esc(&l.tool), num(l.calls), num(l.would_deny)));
            }
        }
        Some(_) => o.push_str("No tool use recorded in this period.\n"),
        None => o.push_str(&format!("Unavailable ({}).\n", r.top_tools.reason.as_deref().unwrap_or(""))),
    }
    o.push_str("\n## MCP servers\n\n");
    match &r.mcp_servers.value {
        Some(s) if !s.is_empty() => {
            o.push_str("| Server | Calls | Tools |\n|---|---|---|\n");
            for l in s {
                o.push_str(&format!("| {} | {} | {} |\n", esc(&l.server), num(l.calls), l.tools));
            }
        }
        Some(_) => o.push_str("No MCP server use recorded in this period.\n"),
        None => o.push_str(&format!("Unavailable ({}).\n", r.mcp_servers.reason.as_deref().unwrap_or(""))),
    }
    o.push_str(&format!("\n## Next step\n\nThe report changes nothing. To switch to enforce: {}.\n", r.enforce_pointer));
    o
}

fn render_html(r: &PilotReport) -> String {
    let mut o = String::from("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Pilot value report</title></head><body>");
    o.push_str(&format!("<h1>Pilot value report</h1><p>Period: {} ({} runs counted)</p><ul>", esc(&r.period.label), r.runs_counted));
    for (k, v) in headlines(r) {
        o.push_str(&format!("<li><strong>{}:</strong> {}</li>", esc(k), esc(&v)));
    }
    o.push_str(&format!("</ul><p>Cost is an estimate: {}.</p>", esc(&r.cost_saved.basis)));
    o.push_str("<h2>Top tools</h2>");
    match &r.top_tools.value {
        Some(t) => {
            o.push_str("<table><tr><th>Tool</th><th>Calls</th><th>Would be denied</th></tr>");
            for l in t {
                o.push_str(&format!("<tr><td>{}</td><td>{}</td><td>{}</td></tr>", esc(&l.tool), num(l.calls), num(l.would_deny)));
            }
            o.push_str("</table>");
        }
        None => o.push_str(&format!("<p>Unavailable ({}).</p>", esc(r.top_tools.reason.as_deref().unwrap_or("")))),
    }
    o.push_str("<h2>MCP servers</h2>");
    match &r.mcp_servers.value {
        Some(s) => {
            o.push_str("<table><tr><th>Server</th><th>Calls</th><th>Tools</th></tr>");
            for l in s {
                o.push_str(&format!("<tr><td>{}</td><td>{}</td><td>{}</td></tr>", esc(&l.server), num(l.calls), l.tools));
            }
            o.push_str("</table>");
        }
        None => o.push_str(&format!("<p>Unavailable ({}).</p>", esc(r.mcp_servers.reason.as_deref().unwrap_or("")))),
    }
    o.push_str(&format!("<h2>Next step</h2><p>The report changes nothing. To switch to enforce: {}.</p></body></html>", esc(&r.enforce_pointer)));
    o
}

/// The JSON entry point: `pilot` answers `{"ok": true, "report"}`; `render` answers `{"ok": true, "format", "body"}`.
pub fn handle(request: &str) -> String {
    if request.len() > MAX_REQUEST_BYTES {
        return json!({"ok": false, "error": "too_large"}).to_string();
    }
    let req: PilotRequest = match serde_json::from_str(request) {
        Ok(r) => r,
        Err(_) => return json!({"ok": false, "error": "invalid_request"}).to_string(),
    };
    let fail = |e: String| json!({"ok": false, "error": "invalid_request", "detail": e}).to_string();
    match req.op.as_str() {
        "pilot" => match pilot_report(&req) {
            Ok(r) => json!({"ok": true, "report": r}).to_string(),
            Err(e) => fail(e),
        },
        "render" => {
            let Some(v) = req.report.clone() else { return fail("report is required".into()) };
            let r: PilotReport = match serde_json::from_value(v) {
                Ok(r) => r,
                Err(_) => return fail("report is not a pilot report".into()),
            };
            match render(&r, &req.format) {
                Ok(body) => json!({"ok": true, "format": req.format, "body": body}).to_string(),
                Err(e) => fail(e),
            }
        }
        _ => json!({"ok": false, "error": "unknown_op"}).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: i64 = 1_800_000_000_000;

    fn req(extra: Value) -> PilotRequest {
        let mut v = json!({"op": "pilot", "since": "7d", "now_ms": NOW});
        for (k, x) in extra.as_object().unwrap() {
            v[k] = x.clone();
        }
        serde_json::from_value(v).unwrap()
    }

    fn fixture() -> PilotRequest {
        req(json!({
            "runs": [{"tokens_saved": 1200, "usd_saved": 0.0361}, {"tokens_saved": 800, "usd_saved": 0.0244}, {"tokens_saved": -5, "usd_saved": -1.0}],
            "tools": [
                {"tool": "Bash", "verdict": "approved", "n": 40},
                {"tool": "mcp__github__create_issue", "verdict": "allow", "n": 7},
                {"tool": "mcp__github__list_prs", "verdict": "allow", "n": 3},
                {"tool": "mcp__github__list_prs", "verdict": "would_deny", "n": 2},
                {"tool": "mcp__db__query", "verdict": "would_deny", "n": 5},
                {"tool": "Read", "verdict": "approved", "n": 0}
            ],
            "secrets": 4, "pii": 9
        }))
    }

    #[test]
    fn headline_numbers_come_from_the_rows() {
        let r = pilot_report(&fixture()).unwrap();
        assert_eq!(r.tokens_saved.value, Some(2000));
        assert_eq!(r.cost_saved.usd.value, Some(0.06));
        assert!(r.cost_saved.estimate);
        assert!(r.cost_saved.basis.contains("price table"));
        assert_eq!(r.would_deny.value, Some(7));
        assert_eq!(r.secrets_pii_caught.total, Some(13));
        assert_eq!(r.runs_counted, 3);
        assert_eq!(r.period.hours, 168);
        assert_eq!(r.period.label, "last 7 days");
        assert_eq!(r.period.since_ms, NOW - 168 * 3_600_000);
    }

    #[test]
    fn tools_and_mcp_servers_are_folded_and_ordered() {
        let r = pilot_report(&fixture()).unwrap();
        let t = r.top_tools.value.unwrap();
        assert_eq!(t[0], ToolLine { tool: "Bash".into(), calls: 40, would_deny: 0 });
        assert_eq!(t[1].tool, "mcp__github__create_issue");
        assert_eq!((t[2].tool.as_str(), t[2].calls, t[2].would_deny), ("mcp__db__query", 5, 5), "ties order by name");
        assert_eq!((t[3].tool.as_str(), t[3].calls, t[3].would_deny), ("mcp__github__list_prs", 5, 2));
        assert!(!t.iter().any(|l| l.tool == "Read"), "zero-call rows are not listed");
        let s = r.mcp_servers.value.unwrap();
        assert_eq!(s, vec![ServerLine { server: "github".into(), calls: 12, tools: 2 }, ServerLine { server: "db".into(), calls: 5, tools: 1 }]);
    }

    #[test]
    fn a_missing_source_is_unavailable_never_zero() {
        let r = pilot_report(&req(json!({"missing": ["runs", "use_minutes", "findings", "tools"]}))).unwrap();
        for f in [&r.tokens_saved, &r.would_deny] {
            assert!(!f.available && f.value.is_none() && f.reason.is_some());
        }
        assert!(!r.cost_saved.usd.available && r.cost_saved.estimate);
        assert!(!r.secrets_pii_caught.available && r.secrets_pii_caught.total.is_none());
        assert!(!r.top_tools.available && !r.mcp_servers.available);
        let md = render(&r, "md").unwrap();
        assert!(md.contains("unavailable (runs are not recorded"), "{md}");
    }

    #[test]
    fn an_empty_but_present_source_is_a_real_zero() {
        let r = pilot_report(&req(json!({}))).unwrap();
        assert_eq!(r.tokens_saved.value, Some(0));
        assert_eq!(r.would_deny.value, Some(0));
        assert_eq!(r.top_tools.value, Some(vec![]));
    }

    #[test]
    fn since_is_parsed_and_bounded() {
        assert_eq!(parse_since("7d"), Ok(168));
        assert_eq!(parse_since("36h"), Ok(36));
        for bad in ["", "d", "0d", "91d", "7w", "-1d", "x7d", "7"] {
            assert!(parse_since(bad).is_err(), "{bad}");
        }
        assert!(pilot_report(&req(json!({"missing": ["nope"]}))).is_err());
    }

    #[test]
    fn json_shape_is_stable() {
        let out: Value = serde_json::from_str(&handle(&serde_json::to_string(&json!({
            "op": "pilot", "since": "7d", "now_ms": NOW, "runs": [{"tokens_saved": 10, "usd_saved": 0.5}], "missing": ["findings"]
        })).unwrap())).unwrap();
        assert_eq!(out["ok"], true);
        let r = &out["report"];
        for k in ["tokens_saved", "cost_saved", "top_tools", "mcp_servers", "would_deny", "secrets_pii_caught", "period", "runs_counted", "enforce_pointer", "enforce_path", "since_choices"] {
            assert!(r.get(k).is_some(), "missing {k}");
        }
        assert_eq!(r["tokens_saved"], json!({"available": true, "value": 10}));
        assert_eq!(r["cost_saved"]["estimate"], true);
        assert_eq!(r["cost_saved"]["value"], 0.5);
        assert_eq!(r["secrets_pii_caught"]["available"], false);
        assert!(r["secrets_pii_caught"]["reason"].is_string());
        assert_eq!(r["period"]["label"], "last 7 days");
        assert_eq!(r["since_choices"], json!(["24h", "7d", "14d", "30d", "90d"]));
        assert!(SINCE_CHOICES.iter().all(|c| parse_since(c).is_ok()));
    }

    #[test]
    fn markdown_has_the_four_headline_numbers_and_the_pointer() {
        let r = pilot_report(&fixture()).unwrap();
        let md = render(&r, "md").unwrap();
        assert!(md.contains("**Tokens saved:** 2,000"), "{md}");
        assert!(md.contains("**Cost saved (estimate):** $0.06"), "{md}");
        assert!(md.contains("**Would be denied under enforce:** 7"), "{md}");
        assert!(md.contains("**Secrets and personal data caught:** 13"), "{md}");
        assert!(md.contains("| mcp__github__list_prs | 5 | 2 |"), "{md}");
        assert!(md.contains("the Setup page (/account/setup)") && md.contains("changes nothing"));
    }

    #[test]
    fn html_escapes_names_and_round_trips_through_render() {
        let r = pilot_report(&req(json!({"tools": [{"tool": "<script>alert(1)</script>|x\ny", "verdict": "allow", "n": 1}]}))).unwrap();
        let direct = render(&r, "html").unwrap();
        assert!(!direct.contains("<script>"), "{direct}");
        let wire = json!({"op": "render", "format": "html", "report": r});
        let out: Value = serde_json::from_str(&handle(&wire.to_string())).unwrap();
        assert_eq!(out["ok"], true);
        assert_eq!(out["body"].as_str().unwrap(), direct);
        let bad: Value = serde_json::from_str(&handle(&json!({"op": "render", "format": "pdf", "report": r}).to_string())).unwrap();
        assert_eq!(bad["ok"], false);
    }

    #[test]
    fn bad_requests_are_refused() {
        for body in ["{}", "[]", r#"{"op":"pilot","since":"7d","now_ms":1,"extra":1}"#, r#"{"op":"pilot","since":"7d"}"#, r#"{"op":"nope"}"#] {
            let v: Value = serde_json::from_str(&handle(body)).unwrap();
            assert_eq!(v["ok"], false, "{body}");
        }
    }
}
