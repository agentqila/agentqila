//! "What my agents use": the registry built from observed traffic (catalog re-plan, phase 1; spec
//! docs/superpowers/specs/2026-11-29-catalog-and-actions-replan.md, addendum).
//!
//! The host passes two lists of raw facts and the clock; this module is the one place that decides, one rule per sentence:
//!
//! - An observed tool named `mcp__<server>__<tool>` is a call on the MCP server `<server>` ([`crate::tools::mcp_server_of`]):
//!   the calls, cost and first/last seen of its tools add up on one `mcp_server` row.
//! - An observed name with no registration of the same kind is **shadow** (seen in traffic, not registered).
//! - A registered name that was never seen, or whose last call is **more than [`UNUSED_DAYS`] days** old, is **unused**
//!   (a call exactly [`UNUSED_DAYS`] days ago still counts as used: the window is inclusive).
//! - A name first seen **at most [`NEW_DAYS`] days** ago is **new** (a flag next to the status, not a fourth status;
//!   inclusive too). A name with no first-seen time is never new.
//! - Every other registered name is **registered**.
//! - Health ([`Health`]) counts registered rows only: owned, classified, under a policy and used in the window. A
//!   fact the host cannot read (`None`) is left out of that percentage, never counted as a failure.
//! - Findings are producer-shaped (`kind`, `title`, `evidence`, `owner_scope`, `impact`) for the Action Center to adapt;
//!   this module ranks nothing.
//!
//! No I/O. Time is the host's `now_s` (epoch seconds).
use crate::tools::mcp_server_of;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;

/// A registered name unused for more than this many days is `unused` (one place for the threshold).
pub const UNUSED_DAYS: i64 = 30;
/// A name first seen within this many days is `new` (one place for the threshold).
pub const NEW_DAYS: i64 = 7;
/// Evidence items listed per finding.
pub const EVIDENCE_ITEMS: usize = 10;
/// The largest request accepted, in bytes.
pub const MAX_REQUEST_BYTES: usize = 4 * 1024 * 1024;
const DAY_S: i64 = 86_400;

/// What the registry lists.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    /// A tool the client calls.
    Tool,
    /// An MCP server (its tools roll up here).
    McpServer,
    /// An agent.
    Agent,
}

/// One name seen in traffic, over the host's window.
#[derive(Debug, Clone, Deserialize)]
pub struct Observed {
    /// The kind the host read it as (`tool` names starting `mcp__` are folded onto their server).
    pub kind: Kind,
    /// The name as the client sent it.
    pub name: String,
    /// First seen (epoch seconds); `None` when unknown.
    #[serde(default)]
    pub first_seen_s: Option<i64>,
    /// Last seen (epoch seconds); `None` when unknown.
    #[serde(default)]
    pub last_seen_s: Option<i64>,
    /// Calls in the window.
    #[serde(default)]
    pub calls: u64,
    /// Cost in the window (USD); `None` when the host could not price it.
    #[serde(default)]
    pub cost_usd: Option<f64>,
}

/// One registration (a catalog asset or an agent identity).
#[derive(Debug, Clone, Deserialize)]
pub struct Registered {
    /// The kind.
    pub kind: Kind,
    /// The registered name.
    pub name: String,
    /// The asset id, when it has one.
    #[serde(default)]
    pub asset_id: Option<String>,
    /// The accountable owner, if any (empty counts as none).
    #[serde(default)]
    pub owner: Option<String>,
    /// The approval state as stored (`approved`, `pending`, `quarantined`, `legacy_allowed`), if known.
    #[serde(default)]
    pub approval: Option<String>,
    /// The stored risk class (classification); unset or empty means unclassified.
    #[serde(default)]
    pub risk_class: Option<String>,
    /// Whether the host could read the governance fields (`approval`, `risk_class`). `false` (the default: assets
    /// before the governance migration, agent identities) leaves classified and under-policy unknown.
    #[serde(default)]
    pub governance_known: bool,
    /// Whether `owner` was readable. `None` means yes; `Some(false)` leaves the owner unknown, not missing.
    #[serde(default)]
    pub owner_known: Option<bool>,
}

/// The status chip.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Status {
    /// Registered and used inside the window.
    Registered,
    /// Seen in traffic, not registered.
    Shadow,
    /// Registered, not used inside the window.
    Unused,
}

/// One row of the registry.
#[derive(Debug, Clone, Serialize)]
pub struct Row {
    /// The kind.
    pub kind: Kind,
    /// The name (an MCP server's name for its folded tools).
    pub name: String,
    /// The asset id when registered with one.
    pub asset_id: Option<String>,
    /// The status chip.
    pub status: Status,
    /// First seen in traffic (epoch seconds).
    pub first_seen_s: Option<i64>,
    /// Last seen in traffic (epoch seconds).
    pub last_seen_s: Option<i64>,
    /// Whole days since the last call (`None` when never seen).
    pub idle_days: Option<i64>,
    /// First seen within [`NEW_DAYS`].
    pub is_new: bool,
    /// Calls in the window.
    pub calls: u64,
    /// Cost in the window; `None` when not priced.
    pub cost_usd: Option<f64>,
    /// The owner, when named.
    pub owner: Option<String>,
    /// Whether a registered row names no owner (a shadow row has no owner to name, an unreadable owner is unknown: `false`).
    pub no_owner: bool,
    /// Whether the owner could be read at all (`false` leaves the row out of the owned measure).
    pub owner_known: bool,
    /// The stored approval state.
    pub approval: Option<String>,
    /// Quarantined: the gate withholds it.
    pub withheld: bool,
    /// Classified (registered rows; `None` unknown or shadow).
    pub classified: Option<bool>,
    /// Under a governance decision (registered rows; `None` unknown or shadow).
    pub under_policy: Option<bool>,
    /// The list filters this row belongs to (`shadow`, `unused`, `new`, `no_owner`, `unclassified`, `no_policy`).
    pub tags: Vec<&'static str>,
    /// The registry had more than one registration of this name; the first (by asset id) is shown.
    pub duplicates: u32,
}

/// The fixed set of list filters (`all` plus the tags a row can carry), in display order.
pub const FILTERS: [&str; 7] = [
    "all",
    "shadow",
    "unused",
    "new",
    "no_owner",
    "unclassified",
    "no_policy",
];

fn tags_of(
    status: Status,
    is_new: bool,
    no_owner: bool,
    classified: Option<bool>,
    under_policy: Option<bool>,
) -> Vec<&'static str> {
    let mut t = Vec::new();
    match status {
        Status::Shadow => t.push("shadow"),
        Status::Unused => t.push("unused"),
        Status::Registered => {}
    }
    if is_new {
        t.push("new");
    }
    if no_owner {
        t.push("no_owner");
    }
    if classified == Some(false) {
        t.push("unclassified");
    }
    if under_policy == Some(false) {
        t.push("no_policy");
    }
    t
}

/// How many rows each filter shows (`all` is every row).
pub fn filter_counts(rows: &[Row]) -> BTreeMap<&'static str, u64> {
    FILTERS
        .iter()
        .map(|f| {
            (
                *f,
                rows.iter()
                    .filter(|r| *f == "all" || r.tags.contains(f))
                    .count() as u64,
            )
        })
        .collect()
}

/// One health measure: `num` of `den`, as a percentage when `den > 0`.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Measure {
    /// Rows that pass.
    pub num: u64,
    /// Rows measured.
    pub den: u64,
    /// `num / den` in percent, one decimal; `None` when nothing was measured.
    pub pct: Option<f64>,
    /// The list filter that shows the rows that do not pass.
    pub filter: &'static str,
}

/// The catalog-health strip.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Health {
    /// Registered rows that name an owner.
    pub owned: Measure,
    /// Registered rows with a classification.
    pub classified: Measure,
    /// Registered rows under a governance decision.
    pub under_policy: Measure,
    /// Registered rows used inside the window.
    pub used_30d: Measure,
    /// Names seen in traffic and not registered.
    pub shadow_count: u64,
    /// Rows registered (the denominator of the four measures, before unknowns are dropped).
    pub registered: u64,
}

/// A producer-shaped finding for the Action Center (no ranking here).
#[derive(Debug, Clone, Serialize)]
pub struct Finding {
    /// `shadow_tool`, `shadow_mcp_server`, `shadow_agent`, `unowned_asset` or `declared_but_unused`.
    pub kind: &'static str,
    /// One plain sentence.
    pub title: String,
    /// The facts behind it: the count, the filter that lists them and the first [`EVIDENCE_ITEMS`] names.
    pub evidence: Value,
    /// The lowest level whose owner can fix it: `organization` (register or withhold) or `namespace` (own or retire).
    pub owner_scope: &'static str,
    /// What it touches: names, calls and cost in the window.
    pub impact: Value,
}

#[derive(Debug, Deserialize)]
struct Request {
    #[serde(default)]
    now_s: i64,
    #[serde(default)]
    op: Option<String>,
    #[serde(default)]
    policy: Option<PolicyFacts>,
    /// `catalog_health` only: whether the caller may see traffic (`false` when scoped out; default `true`).
    #[serde(default = "yes")]
    traffic_shown: bool,
    /// Drop the shadow rows after assessing: a level below the organization covers registrations only (a name seen in
    /// traffic that nobody registered belongs to no catalog). The shadow tile is then "not recorded".
    #[serde(default)]
    attributed_only: bool,
    #[serde(default)]
    observed: Vec<Observed>,
    #[serde(default)]
    registered: Vec<Registered>,
}

fn fold(o: Observed) -> Observed {
    if o.kind == Kind::Tool {
        if let Some(server) = mcp_server_of(&o.name) {
            return Observed {
                kind: Kind::McpServer,
                name: server.to_string(),
                ..o
            };
        }
    }
    o
}

fn merge_observed(list: Vec<Observed>) -> BTreeMap<(Kind, String), Observed> {
    let mut by: BTreeMap<(Kind, String), Observed> = BTreeMap::new();
    for o in list.into_iter().map(fold) {
        match by.get_mut(&(o.kind, o.name.clone())) {
            None => {
                by.insert((o.kind, o.name.clone()), o);
            }
            Some(m) => {
                m.calls += o.calls;
                m.first_seen_s = min_opt(m.first_seen_s, o.first_seen_s);
                m.last_seen_s = max_opt(m.last_seen_s, o.last_seen_s);
                m.cost_usd = match (m.cost_usd, o.cost_usd) {
                    (None, None) => None,
                    (a, b) => Some(a.unwrap_or(0.0) + b.unwrap_or(0.0)),
                };
            }
        }
    }
    by
}

fn min_opt(a: Option<i64>, b: Option<i64>) -> Option<i64> {
    match (a, b) {
        (Some(x), Some(y)) => Some(x.min(y)),
        (x, None) | (None, x) => x,
    }
}

fn max_opt(a: Option<i64>, b: Option<i64>) -> Option<i64> {
    match (a, b) {
        (Some(x), Some(y)) => Some(x.max(y)),
        (x, None) | (None, x) => x,
    }
}

/// The status of one name (see the module rules). `last_seen_s` is `None` for a name never seen.
pub fn status_of(registered: bool, last_seen_s: Option<i64>, now_s: i64) -> Status {
    if !registered {
        return Status::Shadow;
    }
    match last_seen_s {
        Some(t) if now_s - t <= UNUSED_DAYS * DAY_S => Status::Registered,
        _ => Status::Unused,
    }
}

/// Whether a first-seen time is within [`NEW_DAYS`] of `now_s` (inclusive).
pub fn is_new(first_seen_s: Option<i64>, now_s: i64) -> bool {
    matches!(first_seen_s, Some(t) if now_s - t <= NEW_DAYS * DAY_S)
}

/// The registry rows, most-called first (then kind, name). An observed name with no calls and no registration is not listed.
pub fn registry_assess(
    observed: Vec<Observed>,
    registered: Vec<Registered>,
    now_s: i64,
) -> Vec<Row> {
    let seen = merge_observed(observed);
    let mut regs: BTreeMap<(Kind, String), Vec<Registered>> = BTreeMap::new();
    for r in registered {
        regs.entry((r.kind, r.name.clone())).or_default().push(r);
    }
    for v in regs.values_mut() {
        v.sort_by(|a, b| a.asset_id.cmp(&b.asset_id));
    }
    let mut keys: Vec<(Kind, String)> = seen.keys().chain(regs.keys()).cloned().collect();
    keys.sort();
    keys.dedup();
    let mut rows = Vec::new();
    for key in keys {
        let obs = seen.get(&key);
        let reg = regs.get(&key).and_then(|v| v.first());
        if reg.is_none() && obs.is_none_or(|o| o.calls == 0) {
            continue;
        }
        let calls = obs.map_or(0, |o| o.calls);
        let last = obs.and_then(|o| o.last_seen_s);
        let first = obs.and_then(|o| o.first_seen_s);
        let owner = reg
            .and_then(|r| r.owner.clone())
            .filter(|s| !s.trim().is_empty());
        let owner_known = reg.is_none_or(|r| r.owner_known.unwrap_or(true));
        let gov = reg.filter(|r| r.governance_known);
        let approval = reg.and_then(|r| r.approval.clone());
        let classified = gov.map(|r| {
            r.risk_class
                .as_deref()
                .is_some_and(|c| !c.trim().is_empty())
        });
        let under_policy =
            gov.map(|r| matches!(r.approval.as_deref(), Some("approved" | "quarantined")));
        let status = status_of(reg.is_some(), last, now_s);
        let new = is_new(first, now_s);
        let no_owner = reg.is_some() && owner_known && owner.is_none();
        rows.push(Row {
            tags: tags_of(status, new, no_owner, classified, under_policy),
            kind: key.0,
            name: key.1.clone(),
            asset_id: reg.and_then(|r| r.asset_id.clone()),
            status,
            first_seen_s: first,
            last_seen_s: last,
            idle_days: last.map(|t| ((now_s - t).max(0)) / DAY_S),
            is_new: new,
            calls,
            cost_usd: obs.and_then(|o| o.cost_usd),
            no_owner,
            owner_known,
            owner,
            withheld: approval.as_deref() == Some("quarantined"),
            approval,
            classified,
            under_policy,
            duplicates: regs
                .get(&key)
                .map_or(0, |v| v.len().saturating_sub(1) as u32),
        });
    }
    rows.sort_by(|a, b| {
        b.calls
            .cmp(&a.calls)
            .then(a.kind.cmp(&b.kind))
            .then(a.name.cmp(&b.name))
    });
    rows
}

fn yes() -> bool {
    true
}

fn measure(num: u64, den: u64, filter: &'static str) -> Measure {
    let pct = (den > 0).then(|| ((num as f64 / den as f64) * 1000.0).round() / 10.0);
    Measure {
        num,
        den,
        pct,
        filter,
    }
}

/// The health strip of `rows`.
pub fn catalog_health(rows: &[Row]) -> Health {
    let reg: Vec<&Row> = rows.iter().filter(|r| r.status != Status::Shadow).collect();
    let owner_rows: Vec<&&Row> = reg.iter().filter(|r| r.owner_known).collect();
    let owned = owner_rows.iter().filter(|r| !r.no_owner).count() as u64;
    let known = |f: fn(&Row) -> Option<bool>| {
        let seen: Vec<bool> = reg.iter().filter_map(|r| f(r)).collect();
        (
            seen.iter().filter(|b| **b).count() as u64,
            seen.len() as u64,
        )
    };
    let (c_num, c_den) = known(|r| r.classified);
    let (p_num, p_den) = known(|r| r.under_policy);
    let used = reg
        .iter()
        .filter(|r| r.status == Status::Registered)
        .count() as u64;
    Health {
        owned: measure(owned, owner_rows.len() as u64, "no_owner"),
        classified: measure(c_num, c_den, "unclassified"),
        under_policy: measure(p_num, p_den, "no_policy"),
        used_30d: measure(used, reg.len() as u64, "unused"),
        shadow_count: rows.iter().filter(|r| r.status == Status::Shadow).count() as u64,
        registered: reg.len() as u64,
    }
}

/// One tile of the catalog-health strip (Actions page and Browse "What my agents use"). A tile with no data has
/// `recorded: false` and null figures (shown as "Not recorded", never 0 or green); `link` opens the Browse list filtered to
/// the rows that fail the measure, so `failing` is the size of that list (`filter_counts`).
fn health_tiles(rows: &[Row], traffic_recorded: bool, shadow_recorded: bool) -> Vec<Value> {
    let h = catalog_health(rows);
    let link = |f: &str| format!("{BROWSE_BASE}?tab=agents-use&filter={f}");
    let m = |key: &str, label: &str, m: &Measure, recorded: bool| {
        let has = recorded && m.den > 0;
        json!({"key": key, "label": label, "recorded": has,
               "num": has.then_some(m.num), "den": has.then_some(m.den), "pct": if has { json!(m.pct) } else { Value::Null },
               "failing": has.then(|| m.den - m.num), "filter": m.filter, "link": link(m.filter)})
    };
    vec![
        m("owned", "Owned", &h.owned, true),
        m("classified", "Classified", &h.classified, true),
        m("under_policy", "Under a policy", &h.under_policy, true),
        m("used_30d", "Used in 30 days", &h.used_30d, traffic_recorded),
        json!({"key": "shadow", "label": "Shadow tools", "recorded": shadow_recorded,
               "num": shadow_recorded.then_some(h.shadow_count), "den": Value::Null, "pct": Value::Null,
               "failing": shadow_recorded.then_some(h.shadow_count), "filter": "shadow", "link": link("shadow")}),
    ]
}

fn kind_word(k: Kind) -> &'static str {
    match k {
        Kind::Tool => "tool",
        Kind::McpServer => "MCP server",
        Kind::Agent => "agent",
    }
}

fn plural(n: usize, one: &str, many: &str) -> String {
    if n == 1 {
        format!("1 {one}")
    } else {
        format!("{n} {many}")
    }
}

fn finding(
    kind: &'static str,
    title: String,
    filter: &str,
    owner_scope: &'static str,
    hit: &[&Row],
) -> Finding {
    let mut top: Vec<&&Row> = hit.iter().collect();
    top.sort_by(|a, b| b.calls.cmp(&a.calls).then(a.name.cmp(&b.name)));
    let items: Vec<Value> = top
        .iter()
        .take(EVIDENCE_ITEMS)
        .map(|r| json!({"kind": r.kind, "name": r.name, "calls": r.calls, "last_seen_s": r.last_seen_s}))
        .collect();
    let priced: Vec<f64> = hit.iter().filter_map(|r| r.cost_usd).collect();
    Finding {
        kind,
        title,
        evidence: json!({"count": hit.len(), "filter": filter, "items": items, "window_days": UNUSED_DAYS}),
        owner_scope,
        impact: json!({"names": hit.len(), "calls": hit.iter().map(|r| r.calls).sum::<u64>(),
                       "cost_usd": if priced.is_empty() { Value::Null } else { json!(priced.iter().sum::<f64>()) }}),
    }
}

/// The producer findings of `rows`: shadow tool, shadow MCP server, shadow agent, unowned asset, declared but unused.
/// A kind with nothing to report yields no finding.
pub fn findings(rows: &[Row]) -> Vec<Finding> {
    let mut out = Vec::new();
    for (kind, k) in [
        ("shadow_tool", Kind::Tool),
        ("shadow_mcp_server", Kind::McpServer),
        ("shadow_agent", Kind::Agent),
    ] {
        let hit: Vec<&Row> = rows
            .iter()
            .filter(|r| r.status == Status::Shadow && r.kind == k)
            .collect();
        if !hit.is_empty() {
            let title = format!(
                "{} called in the last {UNUSED_DAYS} days {} not registered",
                plural(
                    hit.len(),
                    &format!("{} was", kind_word(k)),
                    &format!("{}s were", kind_word(k))
                ),
                if hit.len() == 1 { "and is" } else { "and are" }
            );
            out.push(finding(kind, title, "shadow", "organization", &hit));
        }
    }
    let unowned: Vec<&Row> = rows.iter().filter(|r| r.no_owner).collect();
    if !unowned.is_empty() {
        let title = format!(
            "{} no owner",
            plural(
                unowned.len(),
                "registered asset has",
                "registered assets have"
            )
        );
        out.push(finding(
            "unowned_asset",
            title,
            "no_owner",
            "namespace",
            &unowned,
        ));
    }
    let idle: Vec<&Row> = rows.iter().filter(|r| r.status == Status::Unused).collect();
    if !idle.is_empty() {
        let title = format!(
            "{} not been used in {UNUSED_DAYS} days",
            plural(idle.len(), "registered asset has", "registered assets have")
        );
        out.push(finding(
            "declared_but_unused",
            title,
            "unused",
            "namespace",
            &idle,
        ));
    }
    out
}

/// Where the Browse page lists a filter ("What my agents use", filter `shadow`, `no_owner`, `unused`).
pub const BROWSE_BASE: &str = "/context-catalog";

/// The Action Center record of each finding (`cc_analytics::actions::Action`, as JSON; this crate does not depend on
/// cc-analytics). Evidence is the count and a link to the Browse list filtered to exactly those rows; the impact is a
/// risk, not dollars; the check is the count measured again after the fix (`verify.measure = "evidence_count"`, so the
/// 7-day verification pass can compare the recorded count with the current one).
pub fn finding_actions(findings: &[Finding]) -> Vec<Value> {
    findings
        .iter()
        .map(|f| {
            let filter = f.evidence["filter"].as_str().unwrap_or("all");
            let count = f.evidence["count"].as_u64().unwrap_or(0);
            let link = format!("{BROWSE_BASE}?tab=agents-use&filter={filter}");
            let (owner, up) = match f.owner_scope {
                "organization" => ("org", ""),
                _ => ("workspace", "department"),
            };
            let shadow = f.kind.starts_with("shadow_");
            let (severity, risk, metric, label) = match f.kind {
                "shadow_tool" => ("medium", "medium", "unregistered tools called in 30 days", "Register or withhold them"),
                "shadow_mcp_server" => ("medium", "medium", "unregistered MCP servers called in 30 days", "Register or withhold them"),
                "shadow_agent" => ("medium", "medium", "unregistered agents seen in 30 days", "Register them"),
                "unowned_asset" => ("low", "low", "registered assets with no owner", "Assign owners"),
                _ => ("low", "low", "registered assets not used in 30 days", "Review and retire"),
            };
            let items: Vec<Value> = f.evidence["items"]
                .as_array()
                .map(|a| {
                    a.iter()
                        .map(|i| {
                            json!({"label": format!("{} ({} calls)", i["name"].as_str().unwrap_or(""), i["calls"]),
                                   "link": link, "usd_per_week": 0.0})
                        })
                        .collect()
                })
                .unwrap_or_default();
            json!({
                "id": format!("registry:{}", f.kind),
                "kind": f.kind,
                "title": f.title,
                "why": [{"label": format!("{} in the last {} days (see the filtered list)", plural_count(count), UNUSED_DAYS),
                         "link": link, "value": count}],
                "impact": {"usd_per_week": 0.0, "risk": risk, "quality": 0.0, "confidence": 0.9, "basis": "unknown",
                           "time_lost_s": Value::Null},
                "severity": severity,
                "urgency": if shadow { 0.2 } else { 0.0 },
                "fix": {"type": "link", "target": link, "who": owner, "label": label},
                "verify": {"metric": metric, "scope": "workspace", "expected": "down", "measure": "evidence_count"},
                "instances": items,
                "assets": f.evidence["items"].as_array().map(|a| a.iter().filter_map(|i| i["name"].as_str()).collect::<Vec<_>>()).unwrap_or_default(),
                "detected_at": "workspace",
                "owner_scope": owner,
                "escalates_to": up,
            })
        })
        .collect()
}

fn plural_count(n: u64) -> String {
    if n == 1 {
        "1 name".to_string()
    } else {
        format!("{n} names")
    }
}

/// The note shown with every effective-policy list: how the lock column reads.
pub const LADDER_NOTE: &str =
    "A lock is set on the organization, a catalog or a namespace. Mandatory means nothing below may change the value; \
overridable-to names the lowest level that may. To change a locked value anyway, request an exception.";

/// The facts the host read for one asset's effective policy.
#[derive(Debug, Clone, Deserialize)]
pub struct PolicyFacts {
    /// The stored governance fields; `None` when the governance migration has not run.
    #[serde(default)]
    pub governance: Option<Governance>,
    /// The last edit of each governance field (`field` to who and when), from the audit rows.
    #[serde(default)]
    pub edits: BTreeMap<String, Edit>,
    /// The viewer's effective privilege on the asset's schema and where it comes from.
    #[serde(default)]
    pub access: Option<Access>,
    /// The locks set on the asset's schema, catalog and organization (any order).
    #[serde(default)]
    pub locks: Vec<crate::policy_model::Lock>,
    /// Open exceptions of this asset (pending or approved), so the page can say a change is already asked for.
    #[serde(default)]
    pub exceptions: Vec<Value>,
}

/// The governance fields of an asset (all optional: unset is a value).
#[derive(Debug, Clone, Deserialize)]
pub struct Governance {
    /// Approval state.
    #[serde(default)]
    pub status: Option<String>,
    /// Environment label.
    #[serde(default)]
    pub environment: Option<String>,
    /// Risk class (classification).
    #[serde(default)]
    pub risk_class: Option<String>,
    /// `listed` or `hidden`.
    #[serde(default)]
    pub visibility: Option<String>,
    /// Accountable owner.
    #[serde(default)]
    pub owner: Option<String>,
}

/// Who last changed a setting and when.
#[derive(Debug, Clone, Deserialize)]
pub struct Edit {
    /// The actor.
    pub actor: String,
    /// When (epoch seconds).
    #[serde(default)]
    pub at_s: Option<i64>,
}

/// The viewer's effective privilege.
#[derive(Debug, Clone, Deserialize)]
pub struct Access {
    /// The privilege name.
    pub privilege: String,
    /// The node (id) the privilege comes from, as the effective-access answer names it.
    #[serde(default)]
    pub source: Option<String>,
    /// Whether a binding or ceiling capped it.
    #[serde(default)]
    pub capped: bool,
}

fn lock_of(key: &str, locks: &[crate::policy_model::Lock]) -> Value {
    if key == "access" {
        return json!({"state": "not_applicable", "mandatory": false, "overridable_to": null,
                      "text": "Your own access is not a setting a lock can cover."});
    }
    crate::policy_model::resolve_lock(key, locks)
}

/// The read-only effective policy of one asset: one entry per setting that exists today. No setting carries a lock
/// (no ladder is applied to assets yet), and the answer says so instead of inventing one.
pub fn effective_policy(f: &PolicyFacts) -> Value {
    let g = f.governance.as_ref();
    let fields: [(&str, &str, Option<&Option<String>>); 5] = [
        ("governance_status", "Approval", g.map(|g| &g.status)),
        ("environment", "Environment", g.map(|g| &g.environment)),
        (
            "risk_class",
            "Classification (risk class)",
            g.map(|g| &g.risk_class),
        ),
        ("visibility", "Visibility", g.map(|g| &g.visibility)),
        ("owner", "Owner", g.map(|g| &g.owner)),
    ];
    let mut rows: Vec<Value> = fields
        .iter()
        .map(|(key, label, v)| {
            let (value, set_by) = match v {
                Some(val) => (
                    (*val).clone(),
                    match f.edits.get(*key) {
                        Some(e) => json!({"kind": "asset", "actor": e.actor, "at_s": e.at_s}),
                        None => json!({"kind": "default"}),
                    },
                ),
                None => (None, json!({"kind": "unavailable"})),
            };
            let rule = crate::policy_model::rule_text(key, value.as_deref());
            json!({"key": key, "label": label, "value": value, "rule": rule, "options": crate::policy_model::key_options(key), "set_by": set_by, "lock": lock_of(key, &f.locks)})
        })
        .collect();
    rows.push(match &f.access {
        Some(a) => json!({"key": "access", "label": "Your access", "value": a.privilege,
                          "rule": crate::policy_model::rule_text("access", Some(&a.privilege)),
                          "set_by": {"kind": "grant", "node": a.source, "capped": a.capped}, "lock": lock_of("access", &f.locks)}),
        None => json!({"key": "access", "label": "Your access", "value": null,
                       "rule": crate::policy_model::rule_text("access", None),
                       "set_by": {"kind": "unavailable"}, "lock": lock_of("access", &f.locks)}),
    });
    json!({"settings": rows, "governance_available": g.is_some(), "note": LADDER_NOTE, "exceptions": f.exceptions})
}

/// JSON in, JSON out: `{"now_s", "observed": [...], "registered": [...]}` to
/// `{"ok": true, "rows", "health", "findings", "constants"}`; `{"ok": false, "error"}` for a bad or oversized request.
pub fn handle(request: &str) -> String {
    if request.len() > MAX_REQUEST_BYTES {
        return json!({"ok": false, "error": "too_large"}).to_string();
    }
    let req: Request = match serde_json::from_str(request) {
        Ok(r) => r,
        Err(_) => return json!({"ok": false, "error": "invalid_request"}).to_string(),
    };
    if req.op.as_deref() == Some("effective_policy") {
        return match req.policy {
            Some(p) => {
                let mut v = effective_policy(&p);
                v["ok"] = json!(true);
                v.to_string()
            }
            None => json!({"ok": false, "error": "invalid_request"}).to_string(),
        };
    }
    let traffic_recorded = req.traffic_shown && !req.observed.is_empty();
    let mut rows = registry_assess(req.observed, req.registered, req.now_s);
    if req.attributed_only {
        rows.retain(|r| r.status != Status::Shadow);
    }
    if req.op.as_deref() == Some("catalog_health") {
        return json!({"ok": true, "tiles": health_tiles(&rows, traffic_recorded, traffic_recorded && !req.attributed_only), "registered": catalog_health(&rows).registered,
                      "filter_counts": filter_counts(&rows), "traffic": if traffic_recorded { "recorded" } else { "not_recorded" },
                      "window_days": UNUSED_DAYS})
        .to_string();
    }
    let health = catalog_health(&rows);
    let found = findings(&rows);
    json!({"ok": true, "filter_counts": filter_counts(&rows), "rows": rows, "health": health, "findings": found, "actions": finding_actions(&found),
           "constants": {"unused_days": UNUSED_DAYS, "new_days": NEW_DAYS}})
    .to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: i64 = 10_000_000;

    fn obs(
        kind: Kind,
        name: &str,
        first: Option<i64>,
        last: Option<i64>,
        calls: u64,
        cost: Option<f64>,
    ) -> Observed {
        Observed {
            kind,
            name: name.into(),
            first_seen_s: first,
            last_seen_s: last,
            calls,
            cost_usd: cost,
        }
    }

    fn reg(kind: Kind, name: &str, owner: Option<&str>) -> Registered {
        Registered {
            kind,
            name: name.into(),
            asset_id: Some(format!("ast_{name}")),
            owner: owner.map(String::from),
            approval: Some("approved".into()),
            risk_class: Some("low".into()),
            governance_known: true,
            owner_known: None,
        }
    }

    fn one(o: Vec<Observed>, r: Vec<Registered>) -> Row {
        let mut rows = registry_assess(o, r, NOW);
        assert_eq!(rows.len(), 1);
        rows.remove(0)
    }

    #[test]
    fn unregistered_and_seen_is_shadow() {
        let row = one(
            vec![obs(
                Kind::Tool,
                "Bash",
                Some(NOW - 100),
                Some(NOW - 10),
                5,
                None,
            )],
            vec![],
        );
        assert_eq!(row.status, Status::Shadow);
        assert!(
            !row.no_owner,
            "a shadow row has no registration to lack an owner on"
        );
        assert_eq!(row.calls, 5);
    }

    #[test]
    fn registered_and_recent_is_registered() {
        let row = one(
            vec![obs(
                Kind::Tool,
                "Read",
                Some(NOW - 100),
                Some(NOW - 10),
                5,
                Some(0.5),
            )],
            vec![reg(Kind::Tool, "Read", Some("ana"))],
        );
        assert_eq!(row.status, Status::Registered);
        assert_eq!(row.owner.as_deref(), Some("ana"));
        assert_eq!(row.cost_usd, Some(0.5));
    }

    #[test]
    fn exactly_thirty_days_is_still_used_and_one_second_more_is_unused() {
        let edge = NOW - UNUSED_DAYS * DAY_S;
        let at = one(
            vec![obs(Kind::Tool, "t", Some(edge), Some(edge), 1, None)],
            vec![reg(Kind::Tool, "t", Some("a"))],
        );
        assert_eq!(at.status, Status::Registered);
        let past = one(
            vec![obs(
                Kind::Tool,
                "t",
                Some(edge - 1),
                Some(edge - 1),
                1,
                None,
            )],
            vec![reg(Kind::Tool, "t", Some("a"))],
        );
        assert_eq!(past.status, Status::Unused);
        assert_eq!(past.idle_days, Some(30));
    }

    #[test]
    fn registered_but_never_used_is_unused_with_zero_calls() {
        let row = one(vec![], vec![reg(Kind::Agent, "planner", Some("ana"))]);
        assert_eq!(row.status, Status::Unused);
        assert_eq!(row.calls, 0);
        assert_eq!(row.idle_days, None);
        assert!(!row.is_new);
    }

    #[test]
    fn exactly_seven_days_is_new_and_one_second_more_is_not() {
        let edge = NOW - NEW_DAYS * DAY_S;
        assert!(is_new(Some(edge), NOW));
        assert!(!is_new(Some(edge - 1), NOW));
        assert!(!is_new(None, NOW));
        let row = one(
            vec![obs(Kind::Tool, "t", Some(edge), Some(NOW), 2, None)],
            vec![],
        );
        assert!(row.is_new);
    }

    #[test]
    fn no_owner_is_flagged_for_blank_and_missing_owners_only_on_registered_rows() {
        let blank = one(vec![], vec![reg(Kind::Tool, "a", Some("  "))]);
        assert!(blank.no_owner);
        assert_eq!(blank.owner, None);
        let missing = one(vec![], vec![reg(Kind::Tool, "a", None)]);
        assert!(missing.no_owner);
    }

    #[test]
    fn mcp_tools_fold_onto_their_server() {
        let rows = registry_assess(
            vec![
                obs(
                    Kind::Tool,
                    "mcp__github__create_issue",
                    Some(NOW - 500),
                    Some(NOW - 50),
                    3,
                    Some(0.25),
                ),
                obs(
                    Kind::Tool,
                    "mcp__github__list_prs",
                    Some(NOW - 900),
                    Some(NOW - 10),
                    4,
                    Some(0.5),
                ),
                obs(Kind::Tool, "Bash", Some(NOW - 10), Some(NOW - 10), 1, None),
            ],
            vec![reg(Kind::McpServer, "github", Some("ana"))],
            NOW,
        );
        assert_eq!(rows.len(), 2);
        let gh = rows.iter().find(|r| r.name == "github").unwrap();
        assert_eq!(
            (gh.kind, gh.status, gh.calls),
            (Kind::McpServer, Status::Registered, 7)
        );
        assert_eq!(gh.first_seen_s, Some(NOW - 900));
        assert_eq!(gh.last_seen_s, Some(NOW - 10));
        assert!((gh.cost_usd.unwrap() - 0.75).abs() < 1e-9);
    }

    #[test]
    fn a_tool_registration_does_not_cover_an_mcp_server_of_the_same_name() {
        let rows = registry_assess(
            vec![obs(
                Kind::Tool,
                "mcp__github__x",
                Some(NOW),
                Some(NOW),
                1,
                None,
            )],
            vec![reg(Kind::Tool, "github", Some("a"))],
            NOW,
        );
        assert_eq!(
            rows.iter()
                .find(|r| r.kind == Kind::McpServer)
                .unwrap()
                .status,
            Status::Shadow
        );
    }

    #[test]
    fn unpriced_stays_none_and_one_priced_part_prices_the_sum() {
        let rows = registry_assess(
            vec![
                obs(Kind::Tool, "mcp__s__a", None, None, 1, None),
                obs(Kind::Tool, "mcp__s__b", None, None, 1, Some(1.0)),
            ],
            vec![],
            NOW,
        );
        assert_eq!(rows[0].cost_usd, Some(1.0));
        let none = one(vec![obs(Kind::Tool, "x", None, None, 1, None)], vec![]);
        assert_eq!(none.cost_usd, None);
    }

    #[test]
    fn duplicates_are_counted_and_the_first_asset_id_wins() {
        let mut a = reg(Kind::Tool, "dup", Some("a"));
        a.asset_id = Some("ast_b".into());
        let mut b = reg(Kind::Tool, "dup", None);
        b.asset_id = Some("ast_a".into());
        let row = one(vec![], vec![a, b]);
        assert_eq!(row.duplicates, 1);
        assert_eq!(row.asset_id.as_deref(), Some("ast_a"));
    }

    #[test]
    fn unregistered_with_zero_calls_is_not_listed() {
        assert!(registry_assess(
            vec![obs(Kind::Tool, "ghost", None, None, 0, None)],
            vec![],
            NOW
        )
        .is_empty());
    }

    #[test]
    fn quarantined_is_flagged_withheld() {
        let mut r = reg(Kind::Tool, "q", Some("a"));
        r.approval = Some("quarantined".into());
        assert!(one(vec![], vec![r]).withheld);
    }

    #[test]
    fn health_counts_registered_rows_and_leaves_unknowns_out() {
        let mut unknown = reg(Kind::Tool, "c", Some("z"));
        unknown.governance_known = false;
        let mut bare = reg(Kind::Tool, "b", None);
        bare.risk_class = None;
        bare.approval = Some("pending".into());
        let rows = registry_assess(
            vec![
                obs(Kind::Tool, "a", Some(NOW), Some(NOW), 1, None),
                obs(Kind::Tool, "shadow1", Some(NOW), Some(NOW), 1, None),
            ],
            vec![reg(Kind::Tool, "a", Some("ana")), bare, unknown],
            NOW,
        );
        let h = catalog_health(&rows);
        assert_eq!(h.registered, 3);
        assert_eq!((h.owned.num, h.owned.den, h.owned.pct), (2, 3, Some(66.7)));
        assert_eq!((h.classified.num, h.classified.den), (1, 2));
        assert_eq!((h.under_policy.num, h.under_policy.den), (1, 2));
        assert_eq!((h.used_30d.num, h.used_30d.den), (1, 3));
        assert_eq!(h.shadow_count, 1);
        assert_eq!(h.owned.filter, "no_owner");
        assert_eq!(h.used_30d.filter, "unused");
    }

    #[test]
    fn an_unreadable_owner_is_unknown_not_missing_and_legacy_allowed_is_not_under_a_policy() {
        let mut r = reg(Kind::Tool, "u", None);
        r.owner_known = Some(false);
        r.approval = Some("legacy_allowed".into());
        let row = one(vec![], vec![r]);
        assert!(!row.no_owner && !row.owner_known);
        assert_eq!(row.under_policy, Some(false));
        let h = catalog_health(&[row]);
        assert_eq!((h.owned.den, h.owned.pct), (0, None));
        assert_eq!(h.registered, 1);
    }

    #[test]
    fn tags_and_filter_counts_follow_the_row_facts() {
        let mut bare = reg(Kind::Tool, "bare", None);
        bare.risk_class = None;
        bare.approval = Some("pending".into());
        let rows = registry_assess(
            vec![obs(Kind::Tool, "sh", Some(NOW), Some(NOW), 1, None)],
            vec![bare, reg(Kind::Tool, "ok", Some("a"))],
            NOW,
        );
        let tags = |n: &str| rows.iter().find(|r| r.name == n).unwrap().tags.clone();
        assert_eq!(tags("sh"), ["shadow", "new"]);
        assert_eq!(
            tags("bare"),
            ["unused", "no_owner", "unclassified", "no_policy"]
        );
        assert_eq!(tags("ok"), ["unused"]);
        let c = filter_counts(&rows);
        assert_eq!(
            (c["all"], c["shadow"], c["unused"], c["new"], c["no_owner"]),
            (3, 1, 2, 1, 1)
        );
        assert_eq!(FILTERS.len(), c.len());
    }

    #[test]
    fn health_strip_reconciles_with_filters_and_findings_and_marks_missing_data() {
        let mut bare = reg(Kind::Tool, "bare", None);
        bare.risk_class = None;
        bare.approval = Some("pending".into());
        let observed = vec![
            obs(Kind::Tool, "sh", Some(NOW), Some(NOW), 1, None),
            obs(Kind::Tool, "ok", Some(NOW), Some(NOW), 2, None),
        ];
        let rows = registry_assess(observed, vec![bare, reg(Kind::Tool, "ok", Some("a"))], NOW);
        let counts = filter_counts(&rows);
        let tiles = health_tiles(&rows, true, true);
        let t = |k: &str| tiles.iter().find(|t| t["key"] == k).unwrap().clone();
        // each tile's failing count is the size of the Browse list its link opens
        assert_eq!(t("owned")["failing"].as_u64().unwrap(), counts["no_owner"]);
        assert_eq!(t("classified")["failing"].as_u64().unwrap(), counts["unclassified"]);
        assert_eq!(t("under_policy")["failing"].as_u64().unwrap(), counts["no_policy"]);
        assert_eq!(t("shadow")["num"].as_u64().unwrap(), counts["shadow"]);
        assert_eq!(t("owned")["link"], "/context-catalog?tab=agents-use&filter=no_owner");
        assert_eq!(t("owned")["pct"].as_f64(), Some(50.0));
        // the finding for the same rows carries the same count
        let f = findings(&rows);
        let shadow_finding = f.iter().find(|f| f.kind == "shadow_tool").unwrap();
        assert_eq!(shadow_finding.evidence["count"].as_u64().unwrap(), counts["shadow"]);
        // no traffic recorded: used and shadow have no data, not zero
        let blind = health_tiles(&rows, false, false);
        for k in ["used_30d", "shadow"] {
            let b = blind.iter().find(|t| t["key"] == k).unwrap();
            assert_eq!(b["recorded"], false);
            assert!(b["num"].is_null() && b["pct"].is_null());
        }
    }

    #[test]
    fn catalog_health_op_with_nothing_records_nothing() {
        let out: Value = serde_json::from_str(&handle(r#"{"op":"catalog_health","now_s":1000}"#)).unwrap();
        assert_eq!(out["ok"], true);
        assert_eq!(out["traffic"], "not_recorded");
        for t in out["tiles"].as_array().unwrap() {
            assert_eq!(t["recorded"], false, "{t}");
        }
        let scoped: Value = serde_json::from_str(&handle(
            r#"{"op":"catalog_health","now_s":1000,"traffic_shown":false,"registered":[{"kind":"tool","name":"a","owner":"x","governance_known":false}]}"#)).unwrap();
        assert_eq!(scoped["tiles"][0]["recorded"], true);
        assert_eq!(scoped["tiles"][4]["recorded"], false);
    }

    #[test]
    fn health_of_nothing_has_no_percentages() {
        let h = catalog_health(&[]);
        assert_eq!(h.owned.pct, None);
        assert_eq!(h.shadow_count, 0);
    }

    #[test]
    fn findings_are_one_per_kind_with_evidence_and_nothing_when_clean() {
        let rows = registry_assess(
            vec![
                obs(Kind::Tool, "Bash", Some(NOW), Some(NOW), 9, Some(2.0)),
                obs(Kind::Tool, "mcp__evil__go", Some(NOW), Some(NOW), 2, None),
                obs(Kind::Agent, "rogue", Some(NOW), Some(NOW), 1, None),
            ],
            vec![reg(Kind::Tool, "old", None)],
            NOW,
        );
        let f = findings(&rows);
        let kinds: Vec<&str> = f.iter().map(|x| x.kind).collect();
        assert_eq!(
            kinds,
            [
                "shadow_tool",
                "shadow_mcp_server",
                "shadow_agent",
                "unowned_asset",
                "declared_but_unused"
            ]
        );
        assert_eq!(
            f[0].title,
            "1 tool was called in the last 30 days and is not registered"
        );
        assert_eq!(f[0].owner_scope, "organization");
        assert_eq!(f[0].evidence["count"], 1);
        assert_eq!(f[0].evidence["items"][0]["name"], "Bash");
        assert_eq!(f[0].impact["cost_usd"], 2.0);
        assert_eq!(f[3].owner_scope, "namespace");
        assert!(findings(&[]).is_empty());
    }

    #[test]
    fn findings_become_action_records_with_counts_links_scope_and_a_check() {
        let rows = registry_assess(
            vec![
                obs(Kind::Tool, "Bash", Some(NOW), Some(NOW), 9, None),
                obs(Kind::Tool, "mcp__evil__go", Some(NOW), Some(NOW), 2, None),
            ],
            vec![reg(Kind::Tool, "old", None)],
            NOW,
        );
        let acts = finding_actions(&findings(&rows));
        let ids: Vec<&str> = acts.iter().map(|a| a["id"].as_str().unwrap()).collect();
        assert_eq!(
            ids,
            [
                "registry:shadow_tool",
                "registry:shadow_mcp_server",
                "registry:unowned_asset",
                "registry:declared_but_unused"
            ]
        );
        let shadow = &acts[0];
        assert_eq!(shadow["why"][0]["value"], 1);
        assert_eq!(shadow["why"][0]["link"], "/context-catalog?tab=agents-use&filter=shadow");
        assert_eq!(shadow["impact"]["risk"], "medium");
        assert_eq!(shadow["owner_scope"], "org");
        assert_eq!(shadow["escalates_to"], "");
        assert_eq!(shadow["verify"]["measure"], "evidence_count");
        assert_eq!(shadow["verify"]["expected"], "down");
        assert!(shadow["verify"]["metric"].as_str().unwrap().contains("30 days"));
        assert_eq!(acts[2]["owner_scope"], "workspace");
        assert_eq!(acts[2]["escalates_to"], "department");
        assert!(acts[3]["fix"]["target"].as_str().unwrap().ends_with("filter=unused"));
        assert!(finding_actions(&[]).is_empty());
        // handle() carries the same records
        let out: Value = serde_json::from_str(&handle(&json!({"now_s": NOW, "observed": [], "registered": []}).to_string())).unwrap();
        assert_eq!(out["actions"].as_array().unwrap().len(), 0);
    }

    #[test]
    fn evidence_lists_at_most_ten_names_most_called_first() {
        let observed: Vec<Observed> = (0..15)
            .map(|i| {
                obs(
                    Kind::Tool,
                    &format!("t{i:02}"),
                    Some(NOW),
                    Some(NOW),
                    i as u64 + 1,
                    None,
                )
            })
            .collect();
        let f = findings(&registry_assess(observed, vec![], NOW));
        assert_eq!(f[0].evidence["count"], 15);
        assert_eq!(
            f[0].evidence["items"].as_array().unwrap().len(),
            EVIDENCE_ITEMS
        );
        assert_eq!(f[0].evidence["items"][0]["name"], "t14");
        assert!(f[0].title.starts_with("15 tools were called"));
    }

    #[test]
    fn effective_policy_lists_settings_with_a_rule_and_no_lock_when_none_is_set() {
        let f: PolicyFacts = serde_json::from_str(
            r#"{"governance": {"status": "approved", "owner": "ana"}, "edits": {"owner": {"actor": "root", "at_s": 5}},
                "access": {"privilege": "manage", "source": "org_default"}}"#,
        )
        .unwrap();
        let v = effective_policy(&f);
        let s = v["settings"].as_array().unwrap();
        assert_eq!(s.len(), 6);
        let owner = s.iter().find(|r| r["key"] == "owner").unwrap();
        assert_eq!(owner["value"], "ana");
        assert_eq!(owner["set_by"]["actor"], "root");
        assert_eq!(owner["rule"], "ana is accountable for it.");
        let status = s.iter().find(|r| r["key"] == "governance_status").unwrap();
        assert_eq!(status["set_by"]["kind"], "default");
        assert!(status["rule"].as_str().unwrap().starts_with("Approved"));
        assert_eq!(status["options"], json!(["approved", "quarantined"]));
        assert!(owner["options"].is_null());
        assert!(s.iter().filter(|r| r["key"] != "access").all(|r| r["lock"]["state"] == "none"));
        let access = s.iter().find(|r| r["key"] == "access").unwrap();
        assert_eq!(access["set_by"]["node"], "org_default");
        assert_eq!(access["lock"]["state"], "not_applicable");
        assert!(v["note"].as_str().unwrap().contains("exception"));
    }

    #[test]
    fn effective_policy_applies_the_locks_on_the_path() {
        let f: PolicyFacts = serde_json::from_str(
            r#"{"governance": {"status": "approved", "owner": "ana"},
                "locks": [{"key": "owner", "node_id": "cat_a", "mandatory": false, "overridable_to": "namespace", "node_name": "Alpha"},
                          {"key": "risk_class", "node_id": "org_default", "mandatory": true}]}"#,
        )
        .unwrap();
        let v = effective_policy(&f);
        let s = v["settings"].as_array().unwrap();
        let owner = s.iter().find(|r| r["key"] == "owner").unwrap();
        assert_eq!(owner["lock"]["overridable_to"], "namespace");
        assert!(owner["lock"]["text"].as_str().unwrap().contains("Alpha"));
        let risk = s.iter().find(|r| r["key"] == "risk_class").unwrap();
        assert_eq!(risk["lock"]["mandatory"], true);
        assert_eq!(s.iter().find(|r| r["key"] == "environment").unwrap()["lock"]["state"], "none");
    }

    #[test]
    fn attributed_only_drops_shadow_rows_and_unrecords_the_shadow_tile() {
        let req = r#"{"op": "catalog_health", "now_s": 10000000, "attributed_only": true,
            "observed": [{"kind": "tool", "name": "ghost", "calls": 2, "last_seen_s": 9999990}], "registered": []}"#;
        let out: Value = serde_json::from_str(&handle(req)).unwrap();
        let shadow = out["tiles"].as_array().unwrap().iter().find(|t| t["key"] == "shadow").unwrap();
        assert_eq!(shadow["recorded"], false);
        assert_eq!(out["filter_counts"]["shadow"], 0);
    }

    #[test]
    fn effective_policy_without_the_governance_migration_says_unavailable() {
        let f: PolicyFacts = serde_json::from_str("{}").unwrap();
        let v = effective_policy(&f);
        assert_eq!(v["governance_available"], false);
        let s = v["settings"].as_array().unwrap();
        assert!(s.iter().all(|r| r["set_by"]["kind"] == "unavailable"));
    }

    #[test]
    fn handle_round_trips_and_refuses_bad_input() {
        let out: Value = serde_json::from_str(&handle(
            r#"{"now_s": 10000000, "observed": [{"kind": "tool", "name": "Bash", "calls": 2, "last_seen_s": 9999990}], "registered": []}"#,
        ))
        .unwrap();
        assert_eq!(out["ok"], true);
        assert_eq!(out["rows"][0]["status"], "shadow");
        assert_eq!(out["constants"]["unused_days"], 30);
        assert_eq!(out["constants"]["new_days"], 7);
        let bad: Value = serde_json::from_str(&handle("{")).unwrap();
        assert_eq!(bad["error"], "invalid_request");
        let big = " ".repeat(MAX_REQUEST_BYTES + 1);
        assert_eq!(
            serde_json::from_str::<Value>(&handle(&big)).unwrap()["error"],
            "too_large"
        );
    }
}
