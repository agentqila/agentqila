//! Stuck agents and tool calls as rule-based alerts.
//!
//! Three detectors over the activity of a root run's family (the root and its direct sub-agents), evaluated by the
//! dashboard's periodic check:
//!
//! - `agent`: the family's last event was a model reply (a usage row) and nothing followed for `agent_min` minutes,
//!   with no tool call open (an open tool inside its limit is legitimate work; one past it is a `tool` episode).
//! - `tool`: an open tool span older than its limit (`tool_min`, or a per-tool override).
//! - `model`: the family's last event was span activity (a tool result or a turn start), so the client's next model
//!   request is expected, and no usage row arrived for `model_min` minutes. The proxy writes the usage row after the
//!   reply, so a call still waiting and a client that never sent one look the same: worded as "no model reply".
//!
//! Everything is a pure function: settings resolution and validation ([`resolve_settings`]), and one tick of the
//! episode state machine ([`evaluate`]) that raises once per episode (dedup key = detector, subject and quiet start),
//! updates the age while it lasts, honours a cooldown after a resolve, auto-resolves on new activity or the run's end,
//! and recognises a span closed by the dashboard's reaper (its end is back-dated to before we last saw it open).

use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashMap, HashSet};

// The stall rules, thresholds and family shape live in the shared run-state reducer (ops slice O0).
pub use cc_runstate::rules_stuck::{severity, Expectations, Family, OpenTool, Settings, CRITICAL_FACTOR, HARD_MAX_MIN};
use cc_runstate::rules_stuck::detect;

/// The smallest threshold.
pub const MIN_MIN: u32 = 1;
/// At most this many entries in each override map or ignore list.
pub const MAX_ENTRIES: usize = 50;
/// At most this many raises per tick (the rest wait for the next tick).
pub const MAX_RAISES_PER_TICK: usize = 200;
/// A failed notification is tried at most this many times per episode (the first send and one retry).
pub const MAX_NOTIFY_ATTEMPTS: u32 = 2;

/// Settings as stored (install config or a workspace override): every field optional.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SettingsIn {
    /// Detection on or off.
    #[serde(default)]
    pub enabled: Option<bool>,
    /// Outbound notifications on or off (a workspace can only use them when the install has a channel).
    #[serde(default)]
    pub notify: Option<bool>,
    /// Agent quiet threshold, minutes.
    #[serde(default)]
    pub agent_min: Option<u32>,
    /// Tool call threshold, minutes.
    #[serde(default)]
    pub tool_min: Option<u32>,
    /// Model reply threshold, minutes.
    #[serde(default)]
    pub model_min: Option<u32>,
    /// Per-tool threshold (tool name -> minutes).
    #[serde(default)]
    pub tools: Option<BTreeMap<String, u32>>,
    /// Per-client agent threshold (client -> minutes).
    #[serde(default)]
    pub clients: Option<BTreeMap<String, u32>>,
    /// Per-agent-type agent threshold (sub-agent type -> minutes).
    #[serde(default)]
    pub agent_types: Option<BTreeMap<String, u32>>,
    /// Tools, clients and agent types never alerted on.
    #[serde(default)]
    pub ignore_tools: Option<Vec<String>>,
    /// Clients never alerted on.
    #[serde(default)]
    pub ignore_clients: Option<Vec<String>>,
    /// Agent types never alerted on.
    #[serde(default)]
    pub ignore_agent_types: Option<Vec<String>>,
    /// Minutes after a resolve during which the same subject and detector is not raised again.
    #[serde(default)]
    pub cooldown_min: Option<u32>,
    /// Outbound notifications per workspace and hour.
    #[serde(default)]
    pub notify_per_hour: Option<u32>,
    /// Install only: whether a workspace override may switch detection off or add ignore entries (default false).
    #[serde(default)]
    pub allow_ws_disable: Option<bool>,
}

/// A tool, client or agent-type name the settings may hold (the same rule as the tool name shown in the UI).
pub fn name_ok(s: &str) -> bool {
    !s.is_empty() && s.len() <= 64 && s.bytes().all(|b| b.is_ascii_alphanumeric() || b"_.:-".contains(&b))
}

fn clamp(v: u32) -> u32 {
    v.clamp(MIN_MIN, HARD_MAX_MIN)
}

fn check_names(errs: &mut Vec<String>, what: &str, names: &[&String]) {
    if names.len() > MAX_ENTRIES {
        errs.push(format!("{what}: at most {MAX_ENTRIES} entries"));
    }
    for n in names {
        if !name_ok(n) {
            errs.push(format!("{what}: invalid name (letters, digits, _ . : - only, at most 64)"));
            break;
        }
    }
}

/// The install-level settings: defaults overlaid with the config, every threshold clamped into
/// [MIN_MIN, HARD_MAX_MIN] and every invalid name dropped (config is never refused; a bad value falls back).
pub fn install_settings(cfg: &SettingsIn) -> Settings {
    let d = Settings::default();
    let map = |m: &Option<BTreeMap<String, u32>>| -> BTreeMap<String, u32> {
        m.iter().flatten().filter(|(k, _)| name_ok(k)).take(MAX_ENTRIES).map(|(k, v)| (k.clone(), clamp(*v))).collect()
    };
    let list = |l: &Option<Vec<String>>| -> Vec<String> {
        l.iter().flatten().filter(|n| name_ok(n)).take(MAX_ENTRIES).cloned().collect()
    };
    Settings {
        enabled: cfg.enabled.unwrap_or(d.enabled),
        notify: cfg.notify.unwrap_or(d.notify),
        agent_min: clamp(cfg.agent_min.unwrap_or(d.agent_min)),
        tool_min: clamp(cfg.tool_min.unwrap_or(d.tool_min)),
        model_min: clamp(cfg.model_min.unwrap_or(d.model_min)),
        tools: map(&cfg.tools),
        clients: map(&cfg.clients),
        agent_types: map(&cfg.agent_types),
        ignore_tools: list(&cfg.ignore_tools),
        ignore_clients: list(&cfg.ignore_clients),
        ignore_agent_types: list(&cfg.ignore_agent_types),
        cooldown_min: cfg.cooldown_min.unwrap_or(d.cooldown_min).min(24 * 60),
        notify_per_hour: cfg.notify_per_hour.unwrap_or(d.notify_per_hour).min(1000),
        allow_ws_disable: cfg.allow_ws_disable.unwrap_or(false),
    }
}

/// A workspace override on top of the install settings. Thresholds may only tighten (be lower than or equal to the
/// install value, and at least MIN_MIN); a per-key override may only tighten the install's value for that key (or the
/// base threshold when the install has none). `notify` can switch notifications off, or on only when the install has
/// them on. The cooldown and the hourly cap may only be stricter (longer cooldown, lower cap). Enable and the ignore
/// lists are the workspace admin's choice (audited by the caller). Errors name every refused field.
pub fn resolve_settings(install: &Settings, ov: &SettingsIn) -> Result<Settings, Vec<String>> {
    let mut errs = Vec::new();
    let mut s = install.clone();
    let tighten = |errs: &mut Vec<String>, what: &str, v: Option<u32>, cap: u32| -> u32 {
        match v {
            None => cap,
            Some(v) if v < MIN_MIN => {
                errs.push(format!("{what}: at least {MIN_MIN} minute"));
                cap
            }
            Some(v) if v > cap => {
                errs.push(format!("{what}: a workspace can only tighten (at most {cap} minutes here)"));
                cap
            }
            Some(v) => v,
        }
    };
    s.agent_min = tighten(&mut errs, "agent_min", ov.agent_min, install.agent_min);
    s.tool_min = tighten(&mut errs, "tool_min", ov.tool_min, install.tool_min);
    s.model_min = tighten(&mut errs, "model_min", ov.model_min, install.model_min);
    for (field, mine, base, inst) in [
        ("tools", &ov.tools, install.tool_min, &install.tools),
        ("clients", &ov.clients, install.agent_min, &install.clients),
        ("agent_types", &ov.agent_types, install.agent_min, &install.agent_types),
    ] {
        if let Some(m) = mine {
            check_names(&mut errs, field, &m.keys().collect::<Vec<_>>());
            let target = match field {
                "tools" => &mut s.tools,
                "clients" => &mut s.clients,
                _ => &mut s.agent_types,
            };
            for (k, v) in m {
                let cap = inst.get(k).copied().unwrap_or(base);
                let v2 = tighten(&mut errs, &format!("{field}.{k}"), Some(*v), cap);
                target.insert(k.clone(), v2);
            }
        }
    }
    for (field, mine) in [
        ("ignore_tools", &ov.ignore_tools),
        ("ignore_clients", &ov.ignore_clients),
        ("ignore_agent_types", &ov.ignore_agent_types),
    ] {
        if let Some(l) = mine {
            if !l.is_empty() && !install.allow_ws_disable {
                errs.push(format!("install_forbids: {field} (CC_STUCK_ALLOW_WS_DISABLE is off)"));
                continue;
            }
            check_names(&mut errs, field, &l.iter().collect::<Vec<_>>());
            let target = match field {
                "ignore_tools" => &mut s.ignore_tools,
                "ignore_clients" => &mut s.ignore_clients,
                _ => &mut s.ignore_agent_types,
            };
            for n in l {
                if !target.contains(n) {
                    target.push(n.clone());
                }
            }
        }
    }
    if let Some(e) = ov.enabled {
        if !e && !install.allow_ws_disable {
            errs.push("install_forbids: enabled (CC_STUCK_ALLOW_WS_DISABLE is off)".into());
        } else {
            s.enabled = e && install.enabled;
        }
    }
    if ov.allow_ws_disable.is_some() {
        errs.push("allow_ws_disable: an install setting, not a workspace one".into());
    }
    if let Some(n) = ov.notify {
        if n && !install.notify {
            errs.push("notify: the install has no notification channel for stuck alerts".into());
        }
        s.notify = n && install.notify;
    }
    if let Some(c) = ov.cooldown_min {
        if c < install.cooldown_min || c > 24 * 60 {
            errs.push(format!("cooldown_min: between {} and 1440 minutes", install.cooldown_min));
        } else {
            s.cooldown_min = c;
        }
    }
    if let Some(c) = ov.notify_per_hour {
        if c > install.notify_per_hour {
            errs.push(format!("notify_per_hour: at most {}", install.notify_per_hour));
        } else {
            s.notify_per_hour = c;
        }
    }
    if errs.is_empty() {
        Ok(s)
    } else {
        Err(errs)
    }
}

/// An episode already recorded (open, or resolved recently for the cooldown and the never-twice rule).
#[derive(Debug, Clone, PartialEq, Deserialize)]
pub struct Episode {
    /// Dedup key.
    pub key: String,
    /// `agent`, `tool` or `model`.
    pub detector: String,
    /// Root run id.
    pub root_run_id: String,
    /// The tool span id (tool episodes).
    #[serde(default)]
    pub span_id: Option<String>,
    /// When the quiet started (tool: span start), Unix ms.
    pub quiet_since_ms: i64,
    /// Last time the check saw it still stuck, Unix ms.
    pub last_seen_ms: i64,
    /// Threshold it was raised under, minutes.
    pub threshold_min: u32,
    /// Resolved at, Unix ms (None = open).
    #[serde(default)]
    pub resolved_ms: Option<i64>,
    /// Workspace of the episode (for the notification retry).
    #[serde(default)]
    pub workspace_id: String,
    /// Last notification outcome (`sent`, `failed`, `timeout`, `refused_by_outbound_policy`, or None).
    #[serde(default)]
    pub notify_outcome: Option<String>,
    /// When the last notification was attempted, Unix ms.
    #[serde(default)]
    pub notified_ms: Option<i64>,
    /// Notification attempts so far.
    #[serde(default)]
    pub notify_attempts: u32,
}

/// One tick's input.
#[derive(Debug, Clone, Deserialize)]
pub struct TickIn {
    /// Now, Unix ms.
    pub now_ms: i64,
    /// Effective settings per workspace; a workspace not listed uses `default`.
    #[serde(default)]
    pub settings: HashMap<String, Settings>,
    /// Settings of a workspace with no entry.
    #[serde(default)]
    pub default: Option<Settings>,
    /// Families read this tick (candidates plus the roots of open episodes).
    pub families: Vec<Family>,
    /// Open episodes plus those resolved within the longest cooldown.
    #[serde(default)]
    pub episodes: Vec<Episode>,
    /// End time of the spans of open tool episodes that are no longer open (span id -> end, Unix ms).
    #[serde(default)]
    pub closed_spans: HashMap<String, i64>,
    /// Notifications already sent per workspace in the last hour.
    #[serde(default)]
    pub sent_last_hour: HashMap<String, u32>,
}

/// A new episode.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Raise {
    /// Dedup key: detector, subject and quiet start.
    pub key: String,
    /// `agent`, `tool` or `model`.
    pub detector: &'static str,
    /// Workspace of the root.
    pub workspace_id: String,
    /// Root run id.
    pub root_run_id: String,
    /// The run the subject belongs to (tool: the span's run; otherwise the newest sub-agent, else the root).
    pub run_id: String,
    /// Tool span id (tool episodes).
    pub span_id: Option<String>,
    /// Tool name (tool: the open tool; otherwise the newest tool of the family).
    pub tool: Option<String>,
    /// Agent type of `run_id`.
    pub agent_type: String,
    /// Client of the root.
    pub client: String,
    /// Quiet start, Unix ms.
    pub quiet_since_ms: i64,
    /// Age now, seconds.
    pub age_s: i64,
    /// Threshold, minutes.
    pub threshold_min: u32,
    /// `warn` or `critical`.
    pub severity: &'static str,
    /// Whether to send an outbound notification (workspace notify on and under its hourly cap).
    pub notify: bool,
}

/// A still-stuck episode's new age.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Update {
    /// Dedup key.
    pub key: String,
    /// Age now, seconds.
    pub age_s: i64,
    /// `warn` or `critical`.
    pub severity: &'static str,
}

/// An episode that ended.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Resolve {
    /// Dedup key.
    pub key: String,
    /// `activity` (new activity), `ended` (the run or tool span closed with activity), `reaped` (closed by the
    /// reaper while quiet), `disabled` (detection switched off for the workspace), `gone` (the run is no longer there).
    pub reason: &'static str,
    /// How long the quiet lasted, seconds (a lower bound for `reaped`: until the check last saw it open).
    pub quiet_s: i64,
}

/// One tick's output.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct TickOut {
    /// New episodes.
    pub raise: Vec<Raise>,
    /// Ages of episodes still stuck.
    pub update: Vec<Update>,
    /// Episodes that ended.
    pub resolve: Vec<Resolve>,
    /// Raises left for the next tick (MAX_RAISES_PER_TICK).
    pub deferred: usize,
    /// Open episodes whose notification failed or timed out: retry once, after the cooldown, under the hourly cap.
    pub renotify: Vec<String>,
}

/// The dedup key of an episode.
pub fn dedup_key(detector: &str, subject: &str, quiet_since_ms: i64) -> String {
    format!("stuck:{detector}:{subject}:{quiet_since_ms}")
}

/// One tick of the state machine. See the module doc for the detectors.
pub fn evaluate(t: &TickIn) -> TickOut {
    let mut out = TickOut::default();
    let def = t.default.clone().unwrap_or_default();
    let settings_of = |ws: &str| t.settings.get(ws).unwrap_or(&def);
    let fam: HashMap<&str, &Family> = t.families.iter().map(|f| (f.root_run_id.as_str(), f)).collect();
    let known: HashSet<&str> = t.episodes.iter().map(|e| e.key.as_str()).collect();
    let mut open_subjects: HashSet<(String, String)> = HashSet::new();

    // 1. Lifecycle of the open episodes.
    for e in t.episodes.iter().filter(|e| e.resolved_ms.is_none()) {
        let Some(f) = fam.get(e.root_run_id.as_str()) else {
            out.resolve.push(Resolve { key: e.key.clone(), reason: "gone", quiet_s: (e.last_seen_ms - e.quiet_since_ms) / 1000 });
            continue;
        };
        let s = settings_of(&f.workspace_id);
        if !s.enabled {
            out.resolve.push(Resolve { key: e.key.clone(), reason: "disabled", quiet_s: (t.now_ms - e.quiet_since_ms) / 1000 });
            continue;
        }
        let last = f.last_activity_ms();
        if e.detector == "tool" {
            let sid = e.span_id.clone().unwrap_or_default();
            if f.open_tools.iter().any(|o| o.span_id == sid) {
                let age = t.now_ms - e.quiet_since_ms;
                out.update.push(Update { key: e.key.clone(), age_s: age / 1000, severity: severity(age / 1000, e.threshold_min) });
                open_subjects.insert(("tool".into(), sid));
            } else {
                let end = t.closed_spans.get(&sid).copied();
                let (reason, until) = match end {
                    // the reaper back-dates the end to the span's last telemetry or start: before we last saw it open
                    Some(end) if end < e.last_seen_ms => ("reaped", e.last_seen_ms),
                    Some(end) => ("ended", end),
                    None => ("gone", e.last_seen_ms),
                };
                out.resolve.push(Resolve { key: e.key.clone(), reason, quiet_s: (until - e.quiet_since_ms).max(0) / 1000 });
            }
            continue;
        }
        if last > e.quiet_since_ms {
            let reason = if f.open_spans == 0 { "ended" } else { "activity" };
            out.resolve.push(Resolve { key: e.key.clone(), reason, quiet_s: (last - e.quiet_since_ms) / 1000 });
        } else if f.open_spans == 0 {
            out.resolve.push(Resolve { key: e.key.clone(), reason: "reaped", quiet_s: (e.last_seen_ms - e.quiet_since_ms).max(0) / 1000 });
        } else {
            let age = t.now_ms - e.quiet_since_ms;
            out.update.push(Update { key: e.key.clone(), age_s: age / 1000, severity: severity(age / 1000, e.threshold_min) });
            open_subjects.insert((e.detector.clone(), e.root_run_id.clone()));
        }
    }

    // 2. Cooldown: (detector, subject) resolved within the workspace's cooldown.
    let cooling = |det: &str, subject: &str, ws: &str| -> bool {
        let cd = settings_of(ws).cooldown_min as i64 * 60_000;
        t.episodes.iter().any(|e| {
            e.detector == det
                && (if det == "tool" { e.span_id.as_deref() == Some(subject) } else { e.root_run_id == subject })
                && e.resolved_ms.is_some_and(|r| t.now_ms - r < cd)
        })
    };

    // 3. New episodes.
    let mut raises: Vec<Raise> = Vec::new();
    for f in &t.families {
        let s = settings_of(&f.workspace_id);
        for st in detect(f, t.now_ms, s) {
            let key = dedup_key(st.detector, &st.subject, st.since_ms);
            if known.contains(key.as_str())
                || open_subjects.contains(&(st.detector.to_string(), st.subject.clone()))
                || cooling(st.detector, &st.subject, &f.workspace_id)
            {
                continue;
            }
            let age = (t.now_ms - st.since_ms) / 1000;
            raises.push(Raise {
                key, detector: st.detector, workspace_id: f.workspace_id.clone(), root_run_id: f.root_run_id.clone(),
                run_id: st.run_id, span_id: st.span_id, tool: st.tool, agent_type: st.agent_type, client: f.client.clone(),
                quiet_since_ms: st.since_ms, age_s: age, threshold_min: st.limit_min, severity: severity(age, st.limit_min),
                notify: false,
            });
        }
    }

    // 4. Rate limit of the outbound notifications per workspace, oldest episode first.
    raises.sort_by(|a, b| a.quiet_since_ms.cmp(&b.quiet_since_ms).then_with(|| a.key.cmp(&b.key)));
    if raises.len() > MAX_RAISES_PER_TICK {
        out.deferred = raises.len() - MAX_RAISES_PER_TICK;
        raises.truncate(MAX_RAISES_PER_TICK);
    }
    let mut sent: HashMap<String, u32> = t.sent_last_hour.clone();
    for r in raises.iter_mut() {
        let s = settings_of(&r.workspace_id);
        let n = sent.entry(r.workspace_id.clone()).or_insert(0);
        if s.notify && *n < s.notify_per_hour {
            r.notify = true;
            *n += 1;
        }
    }
    // 5. One retry of a failed notification per episode, after the cooldown, under the same cap.
    let still: HashSet<&str> = out.update.iter().map(|u| u.key.as_str()).collect();
    for e in t.episodes.iter().filter(|e| e.resolved_ms.is_none() && still.contains(e.key.as_str())) {
        let failed = matches!(e.notify_outcome.as_deref(), Some("failed") | Some("timeout"));
        let s = settings_of(&e.workspace_id);
        let cd = s.cooldown_min as i64 * 60_000;
        if failed && e.notify_attempts < MAX_NOTIFY_ATTEMPTS && e.notified_ms.is_some_and(|n| t.now_ms - n >= cd) {
            let n = sent.entry(e.workspace_id.clone()).or_insert(0);
            if s.notify && *n < s.notify_per_hour {
                *n += 1;
                out.renotify.push(e.key.clone());
            }
        }
    }
    out.raise = raises;
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    const MIN: i64 = 60_000;
    const NOW: i64 = 1_000_000 * MIN;

    /// The pre-review defaults the older tests were written against.
    fn base() -> Settings {
        Settings { agent_min: 10, tool_min: 5, cooldown_min: 10, notify_per_hour: 10, ..Settings::default() }
    }

    fn fam(root: &str) -> Family {
        Family {
            root_run_id: root.into(), workspace_id: "ws_default".into(), client: "claude-code".into(),
            agent_type: String::new(), started_ms: NOW - 60 * MIN, last_usage_ms: None, last_span_ms: None,
            open_spans: 1, open_tools: vec![], last_tool: Some("Bash".into()), last_subagent: None,
        }
    }
    fn tick(families: Vec<Family>, episodes: Vec<Episode>) -> TickIn {
        TickIn { now_ms: NOW, settings: HashMap::new(), default: Some(base()), families, episodes,
                 closed_spans: HashMap::new(), sent_last_hour: HashMap::new() }
    }
    fn ep(key: &str, det: &str, root: &str, since: i64, seen: i64) -> Episode {
        Episode { key: key.into(), detector: det.into(), root_run_id: root.into(), span_id: None, quiet_since_ms: since,
                  last_seen_ms: seen, threshold_min: 10, resolved_ms: None, workspace_id: "ws_default".into(),
                  notify_outcome: None, notified_ms: None, notify_attempts: 0 }
    }

    #[test]
    fn install_settings_clamp_to_the_reaper_cap() {
        let s = install_settings(&SettingsIn { agent_min: Some(90), tool_min: Some(0), ..Default::default() });
        assert_eq!((s.agent_min, s.tool_min, s.model_min), (25, 1, 10));
        assert!(s.enabled && !s.notify);
    }

    #[test]
    fn a_workspace_can_only_tighten() {
        let inst = install_settings(&SettingsIn { tools: Some([("cargo".to_string(), 20)].into()), ..Default::default() });
        assert_eq!((inst.agent_min, inst.tool_min, inst.model_min, inst.cooldown_min, inst.notify_per_hour), (15, 10, 10, 30, 5));
        let ok = resolve_settings(&inst, &SettingsIn { agent_min: Some(7), tools: Some([("cargo".to_string(), 15)].into()), ..Default::default() }).unwrap();
        assert_eq!((ok.agent_min, ok.tool_limit("cargo")), (7, 15));
        let e = resolve_settings(&inst, &SettingsIn { agent_min: Some(16), tools: Some([("cargo".to_string(), 21), ("npm".to_string(), 11)].into()), ..Default::default() }).unwrap_err();
        assert_eq!(e.len(), 3, "{e:?}");
        assert!(resolve_settings(&inst, &SettingsIn { model_min: Some(0), ..Default::default() }).is_err());
        assert!(resolve_settings(&inst, &SettingsIn { notify: Some(true), ..Default::default() }).is_err());
        assert!(resolve_settings(&inst, &SettingsIn { ignore_tools: Some(vec!["bad name!".into()]), ..Default::default() }).is_err());
        assert!(resolve_settings(&inst, &SettingsIn { notify_per_hour: Some(6), ..Default::default() }).is_err());
        assert!(resolve_settings(&inst, &SettingsIn { agent_min: Some(26), ..Default::default() }).is_err());
    }

    #[test]
    fn agent_limit_is_the_tightest_override() {
        let mut s = base();
        s.clients.insert("codex".into(), 6);
        s.agent_types.insert("Explore".into(), 4);
        assert_eq!(s.agent_limit("codex", ""), 6);
        assert_eq!(s.agent_limit("codex", "Explore"), 4);
        assert_eq!(s.agent_limit("x", ""), 10);
    }

    #[test]
    fn severity_turns_critical_at_three_times_capped() {
        assert_eq!(severity(5 * 60, 5), "warn");
        assert_eq!(severity(15 * 60, 5), "critical");
        assert_eq!(severity(24 * 60, 10), "warn");
        assert_eq!(severity(25 * 60, 10), "critical");
    }

    #[test]
    fn agent_quiet_after_a_model_reply_raises_once() {
        let mut f = fam("r1");
        f.last_usage_ms = Some(NOW - 12 * MIN);
        f.last_span_ms = Some(NOW - 13 * MIN);
        let o = evaluate(&tick(vec![f.clone()], vec![]));
        assert_eq!(o.raise.len(), 1);
        let r = &o.raise[0];
        assert_eq!((r.detector, r.age_s, r.severity, r.notify), ("agent", 12 * 60, "warn", false));
        assert_eq!(r.key, dedup_key("agent", "r1", NOW - 12 * MIN));
        // the same episode recorded: an update, never a second raise
        let o2 = evaluate(&tick(vec![f], vec![ep(&r.key, "agent", "r1", NOW - 12 * MIN, NOW - MIN)]));
        assert!(o2.raise.is_empty());
        assert_eq!(o2.update.len(), 1);
    }

    #[test]
    fn below_the_threshold_or_with_no_open_span_nothing_is_raised() {
        let mut f = fam("r1");
        f.last_usage_ms = Some(NOW - 9 * MIN);
        assert!(evaluate(&tick(vec![f.clone()], vec![])).raise.is_empty());
        f.last_usage_ms = Some(NOW - 20 * MIN);
        f.open_spans = 0;
        assert!(evaluate(&tick(vec![f], vec![])).raise.is_empty());
    }

    #[test]
    fn a_tool_in_flight_within_its_limit_is_legitimate() {
        let mut f = fam("r1");
        f.last_usage_ms = Some(NOW - 20 * MIN);
        f.open_tools = vec![OpenTool { span_id: "s1".into(), run_id: "r1".into(), name: "cargo".into(), agent_type: String::new(), start_ms: NOW - 20 * MIN }];
        let mut t = tick(vec![f.clone()], vec![]);
        let mut s = base();
        s.tools.insert("cargo".into(), 25);
        t.default = Some(s);
        assert!(evaluate(&t).raise.is_empty(), "long build tool inside its override, and no agent alert either");
        let o = evaluate(&tick(vec![f], vec![]));
        assert_eq!(o.raise.len(), 1);
        assert_eq!((o.raise[0].detector, o.raise[0].tool.as_deref(), o.raise[0].severity), ("tool", Some("cargo"), "critical"));
    }

    #[test]
    fn ignored_tools_and_clients_are_not_raised() {
        let mut f = fam("r1");
        f.open_tools = vec![OpenTool { span_id: "s1".into(), run_id: "r1".into(), name: "sleep".into(), agent_type: String::new(), start_ms: NOW - 20 * MIN }];
        let mut t = tick(vec![f.clone()], vec![]);
        let mut s = base();
        s.ignore_tools.push("sleep".into());
        t.default = Some(s.clone());
        assert!(evaluate(&t).raise.is_empty());
        s.ignore_tools.clear();
        s.ignore_clients.push("claude-code".into());
        t.default = Some(s);
        assert!(evaluate(&t).raise.is_empty());
    }

    #[test]
    fn model_wait_after_a_tool_result() {
        let mut f = fam("r1");
        f.last_usage_ms = Some(NOW - 15 * MIN);
        f.last_span_ms = Some(NOW - 11 * MIN);
        f.last_subagent = Some(("c1".into(), "Explore".into()));
        let o = evaluate(&tick(vec![f], vec![]));
        assert_eq!(o.raise.len(), 1);
        assert_eq!((o.raise[0].detector, o.raise[0].run_id.as_str(), o.raise[0].agent_type.as_str()), ("model", "c1", "Explore"));
    }

    #[test]
    fn activity_resolves_and_a_closed_run_is_ended_or_reaped() {
        let since = NOW - 12 * MIN;
        let k = dedup_key("agent", "r1", since);
        let mut f = fam("r1");
        f.last_usage_ms = Some(NOW - MIN);
        let o = evaluate(&tick(vec![f.clone()], vec![ep(&k, "agent", "r1", since, NOW - 2 * MIN)]));
        assert_eq!((o.resolve[0].reason, o.resolve[0].quiet_s), ("activity", 11 * 60));
        assert!(o.raise.is_empty(), "the new quiet is under the threshold");
        f.open_spans = 0;
        assert_eq!(evaluate(&tick(vec![f.clone()], vec![ep(&k, "agent", "r1", since, NOW - 2 * MIN)])).resolve[0].reason, "ended");
        f.last_usage_ms = Some(since);
        let o = evaluate(&tick(vec![f], vec![ep(&k, "agent", "r1", since, NOW - 2 * MIN)]));
        assert_eq!((o.resolve[0].reason, o.resolve[0].quiet_s), ("reaped", 10 * 60));
    }

    #[test]
    fn tool_span_closed_by_the_reaper_is_reaped() {
        let k = dedup_key("tool", "s1", NOW - 31 * MIN);
        let mut e = ep(&k, "tool", "r1", NOW - 31 * MIN, NOW - MIN);
        e.span_id = Some("s1".into());
        let mut t = tick(vec![fam("r1")], vec![e.clone()]);
        t.closed_spans.insert("s1".into(), NOW - 31 * MIN);
        assert_eq!(evaluate(&t).resolve[0].reason, "reaped");
        t.closed_spans.insert("s1".into(), NOW - 10_000);
        assert_eq!(evaluate(&t).resolve[0].reason, "ended");
    }

    #[test]
    fn cooldown_and_never_twice() {
        let since = NOW - 12 * MIN;
        let mut f = fam("r1");
        f.last_usage_ms = Some(since);
        let k = dedup_key("agent", "r1", since);
        let mut done = ep(&k, "agent", "r1", since, NOW - MIN);
        done.resolved_ms = Some(NOW - 30 * MIN);
        assert!(evaluate(&tick(vec![f.clone()], vec![done.clone()])).raise.is_empty(), "same episode never twice");
        let mut other = ep("stuck:agent:r1:1", "agent", "r1", since - 60 * MIN, NOW - 9 * MIN);
        other.resolved_ms = Some(NOW - 5 * MIN);
        assert!(evaluate(&tick(vec![f.clone()], vec![other.clone()])).raise.is_empty(), "inside the cooldown");
        other.resolved_ms = Some(NOW - 11 * MIN);
        assert_eq!(evaluate(&tick(vec![f], vec![other])).raise.len(), 1);
    }

    #[test]
    fn notifications_are_rate_limited_per_workspace() {
        let mut fams = vec![];
        for i in 0..4 {
            let mut f = fam(&format!("r{i}"));
            f.last_usage_ms = Some(NOW - (12 + i) * MIN);
            fams.push(f);
        }
        let mut t = tick(fams, vec![]);
        let mut s = base();
        s.notify = true;
        s.notify_per_hour = 3;
        t.default = Some(s);
        t.sent_last_hour.insert("ws_default".into(), 1);
        let o = evaluate(&t);
        assert_eq!(o.raise.iter().filter(|r| r.notify).count(), 2);
        assert!(o.raise[0].notify, "oldest first");
    }

    #[test]
    fn disabled_resolves_open_and_raises_nothing() {
        let mut f = fam("r1");
        f.last_usage_ms = Some(NOW - 20 * MIN);
        let mut t = tick(vec![f], vec![ep("k", "agent", "r1", NOW - 20 * MIN, NOW - MIN)]);
        t.default = Some(Settings { enabled: false, ..base() });
        let o = evaluate(&t);
        assert!(o.raise.is_empty());
        assert_eq!(o.resolve[0].reason, "disabled");
    }

    #[test]
    fn a_missing_family_is_gone() {
        let o = evaluate(&tick(vec![], vec![ep("k", "agent", "r9", NOW - 20 * MIN, NOW - MIN)]));
        assert_eq!(o.resolve[0].reason, "gone");
    }

    #[test]
    fn a_workspace_cannot_hide_alerts_unless_the_install_allows() {
        let inst = install_settings(&SettingsIn::default());
        let e = resolve_settings(&inst, &SettingsIn { enabled: Some(false), ignore_clients: Some(vec!["codex".into()]), ..Default::default() }).unwrap_err();
        assert_eq!(e.iter().filter(|m| m.starts_with("install_forbids")).count(), 2, "{e:?}");
        assert!(resolve_settings(&inst, &SettingsIn { allow_ws_disable: Some(true), ..Default::default() }).is_err());
        let open = install_settings(&SettingsIn { allow_ws_disable: Some(true), ..Default::default() });
        let ok = resolve_settings(&open, &SettingsIn { enabled: Some(false), ignore_clients: Some(vec!["codex".into()]), ..Default::default() }).unwrap();
        assert!(!ok.enabled && ok.ignore_clients == vec!["codex".to_string()]);
        let off = install_settings(&SettingsIn { enabled: Some(false), allow_ws_disable: Some(true), ..Default::default() });
        assert!(!resolve_settings(&off, &SettingsIn { enabled: Some(true), ..Default::default() }).unwrap().enabled, "the install switch wins");
    }

    #[test]
    fn concurrent_episodes_for_one_subject_are_one() {
        let mut f = fam("r1");
        f.last_usage_ms = Some(NOW - 12 * MIN);
        let a = ep(&dedup_key("agent", "r1", NOW - 12 * MIN), "agent", "r1", NOW - 12 * MIN, NOW - MIN);
        let b = ep("stuck:agent:r1:older", "agent", "r1", NOW - 40 * MIN, NOW - MIN);
        let o = evaluate(&tick(vec![f], vec![a, b.clone()]));
        assert!(o.raise.is_empty(), "no third row");
        assert_eq!(o.resolve.len(), 1, "the older row of the same subject is superseded");
        assert_eq!(o.resolve[0].key, b.key);
    }

    #[test]
    fn exactly_at_the_limit_raises() {
        let mut f = fam("r1");
        f.last_usage_ms = Some(NOW - 10 * MIN);
        assert_eq!(evaluate(&tick(vec![f.clone()], vec![])).raise.len(), 1);
        f.last_usage_ms = Some(NOW - 10 * MIN + 1);
        assert!(evaluate(&tick(vec![f], vec![])).raise.is_empty());
        assert_eq!(severity(15 * 60, 5), "critical");
        assert_eq!(severity(15 * 60 - 1, 5), "warn");
    }

    #[test]
    fn equal_thresholds_and_tightest_applies() {
        let mut s = base();
        s.agent_min = 8;
        s.clients.insert("codex".into(), 8);
        s.agent_types.insert("Explore".into(), 8);
        assert_eq!(s.agent_limit("codex", "Explore"), 8);
        s.clients.insert("codex".into(), 6);
        s.agent_types.insert("Explore".into(), 3);
        assert_eq!(s.agent_limit("codex", "Explore"), 3);
        assert_eq!(s.agent_limit("codex", ""), 6);
        s.tools.insert("cargo".into(), 2);
        assert_eq!((s.tool_limit("cargo"), s.tool_limit("ls")), (2, 5));
        let inst = install_settings(&SettingsIn { tools: Some([("cargo".to_string(), 20)].into()), clients: Some([("codex".to_string(), 12)].into()), ..Default::default() });
        assert!(resolve_settings(&inst, &SettingsIn { tools: Some([("cargo".to_string(), 20)].into()), clients: Some([("codex".to_string(), 12)].into()), ..Default::default() }).is_ok(), "equal is allowed");
        assert!(resolve_settings(&inst, &SettingsIn { clients: Some([("codex".to_string(), 13)].into()), ..Default::default() }).is_err());
    }

    #[test]
    fn reap_with_end_equal_to_last_seen_is_ended() {
        let since = NOW - 31 * MIN;
        let mut e = ep(&dedup_key("tool", "s1", since), "tool", "r1", since, NOW - MIN);
        e.span_id = Some("s1".into());
        let mut t = tick(vec![fam("r1")], vec![e]);
        t.closed_spans.insert("s1".into(), NOW - MIN);
        assert_eq!(evaluate(&t).resolve[0].reason, "ended", "an end at or after the last sighting is a real end");
        t.closed_spans.insert("s1".into(), NOW - MIN - 1);
        assert_eq!(evaluate(&t).resolve[0].reason, "reaped");
    }

    /// Replaying ticks (raise, record, tick again) converges: never a second raise of an episode, the state is stable.
    #[test]
    fn evaluate_is_idempotent_over_repeated_ticks() {
        let mut seed: u64 = 0x9e37_79b9_7f4a_7c15;
        let mut rnd = |m: i64| {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            (seed % m as u64) as i64
        };
        for _case in 0..200 {
            let mut fams = vec![];
            for i in 0..5 {
                let mut f = fam(&format!("r{i}"));
                f.last_usage_ms = Some(NOW - rnd(30) * MIN);
                if rnd(2) == 0 {
                    f.last_span_ms = Some(NOW - rnd(30) * MIN);
                }
                if rnd(3) == 0 {
                    let start = NOW - rnd(30) * MIN;
                    f.open_tools.push(OpenTool { span_id: format!("s{i}"), run_id: f.root_run_id.clone(), name: "Bash".into(), agent_type: String::new(), start_ms: start });
                }
                fams.push(f);
            }
            let first = evaluate(&tick(fams.clone(), vec![]));
            let eps: Vec<Episode> = first.raise.iter().map(|r| Episode {
                key: r.key.clone(), detector: r.detector.into(), root_run_id: r.root_run_id.clone(), span_id: r.span_id.clone(),
                quiet_since_ms: r.quiet_since_ms, last_seen_ms: NOW, threshold_min: r.threshold_min, resolved_ms: None,
                workspace_id: r.workspace_id.clone(), notify_outcome: None, notified_ms: None, notify_attempts: 0 }).collect();
            for _ in 0..3 {
                let again = evaluate(&tick(fams.clone(), eps.clone()));
                assert!(again.raise.is_empty() && again.resolve.is_empty());
                assert_eq!(again.update.len(), eps.len());
            }
        }
    }

    #[test]
    fn a_failed_notification_is_retried_once_after_the_cooldown() {
        let since = NOW - 20 * MIN;
        let mut f = fam("r1");
        f.last_usage_ms = Some(since);
        let mut e = ep(&dedup_key("agent", "r1", since), "agent", "r1", since, NOW - MIN);
        e.notify_outcome = Some("failed".into());
        e.notified_ms = Some(NOW - 11 * MIN);
        e.notify_attempts = 1;
        let mut t = tick(vec![f], vec![e]);
        let mut s = base();
        s.notify = true;
        t.default = Some(s);
        assert_eq!(evaluate(&t).renotify.len(), 1);
        t.episodes[0].notified_ms = Some(NOW - 5 * MIN);
        assert!(evaluate(&t).renotify.is_empty(), "inside the cooldown");
        t.episodes[0].notified_ms = Some(NOW - 11 * MIN);
        t.episodes[0].notify_attempts = 2;
        assert!(evaluate(&t).renotify.is_empty(), "at most one retry");
        t.episodes[0].notify_attempts = 1;
        t.episodes[0].notify_outcome = Some("refused_by_outbound_policy".into());
        assert!(evaluate(&t).renotify.is_empty(), "a refused target is never retried");
    }
}
