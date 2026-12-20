//! The first-level response ladder by agent criticality: for each tier (low, medium, high, critical) and each step
//! (warn, pause, stop with checkpoint) a mode (`off`, `ask_owner`, `automatic`) and a delay in minutes after the
//! anomaly was raised. Pure and deterministic; the Python layer only stores, audits and calls these functions.
//!
//! Levels, loosest to strictest: the built-in defaults, the organization, the workspace. A level stores a sparse
//! override (only the cells it sets). The effective cell is the strictest-level value that is set; a workspace may only
//! tighten what the organization (or the default) gives. Whatever the levels say, the resulting table must stay sane:
//! a stricter tier is never more permissive than a looser one, and within one tier a heavier step never fires before a
//! lighter one.

use serde_json::{json, Map, Value};

/// Tiers, loosest to strictest, with the label and the wireframe's description of who is in it.
pub const TIERS: [(&str, &str, &str); 4] = [
    ("low", "Low", "sandbox, read-only"),
    ("medium", "Medium", "edits code or data"),
    ("high", "High", "writes to shared systems"),
    ("critical", "Critical", "money, card or secret data"),
];
/// Steps, lightest to heaviest, with the label and what the step does.
pub const STEPS: [(&str, &str, &str); 3] = [
    ("warn", "Warn", "The owner is told."),
    ("pause", "Pause (debug hold)", "The next request waits in debug mode; nothing is lost."),
    ("stop", "Stop with checkpoint", "A checkpoint is saved first, then every further request is refused, so the run can be resumed."),
];
/// Modes, loosest to strictest (the rank is the index).
pub const MODES: [(&str, &str); 3] = [("off", "Off"), ("ask_owner", "Ask the owner"), ("automatic", "Automatic")];
/// Most minutes a step may wait (24 hours).
pub const MAX_AFTER_MIN: i64 = 1440;
/// Levels an override may be stored at.
pub const LEVELS: [&str; 2] = ["org", "workspace"];

/// Defaults: (mode, after_min) per tier and step. Low is the most permissive, Critical the strictest.
const DEFAULTS: [[(&str, i64); 3]; 4] = [
    [("automatic", 30), ("off", 0), ("off", 0)],
    [("automatic", 10), ("ask_owner", 120), ("off", 0)],
    [("automatic", 0), ("ask_owner", 30), ("ask_owner", 240)],
    [("automatic", 0), ("automatic", 0), ("automatic", 30)],
];

/// One refused field: `field` is `tier.step[.part]` (or empty), `code` a fixed word.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Refusal {
    /// Which field.
    pub field: String,
    /// Why (fixed vocabulary).
    pub code: &'static str,
}

fn rank(mode: &str) -> Option<usize> { MODES.iter().position(|m| m.0 == mode) }

/// Modes a step accepts: warn is a notice, so it cannot "ask".
fn step_modes(step: &str) -> Vec<&'static str> {
    MODES.iter().map(|m| m.0).filter(|m| step != "warn" || *m != "ask_owner").collect()
}

/// A cell: mode and delay.
type Cell = (String, i64);
/// A full table: tier -> step -> cell, in TIERS x STEPS order.
type Table = Vec<Vec<Cell>>;

fn defaults() -> Table {
    DEFAULTS.iter().map(|t| t.iter().map(|(m, a)| (m.to_string(), *a)).collect()).collect()
}

/// The schema the UI renders from: tiers, steps, modes (with the modes each step accepts), bounds, defaults.
pub fn schema() -> Value {
    let tiers: Vec<Value> = TIERS.iter().map(|(id, label, who)| json!({"id": id, "label": label, "who": who})).collect();
    let steps: Vec<Value> = STEPS.iter().map(|(id, label, text)| json!({"id": id, "label": label, "text": text, "modes": step_modes(id)})).collect();
    let modes: Vec<Value> = MODES.iter().map(|(id, label)| json!({"id": id, "label": label})).collect();
    let mut defs = Map::new();
    for (ti, t) in TIERS.iter().enumerate() {
        let mut row = Map::new();
        for (si, s) in STEPS.iter().enumerate() {
            let (m, a) = DEFAULTS[ti][si];
            row.insert(s.0.to_string(), json!({"mode": m, "after_min": a}));
        }
        defs.insert(t.0.to_string(), Value::Object(row));
    }
    json!({"tiers": tiers, "steps": steps, "modes": modes, "levels": LEVELS,
           "after_min": {"min": 0, "max": MAX_AFTER_MIN, "unit": "minutes"}, "defaults": defs,
           "rules": ["A stricter tier is never more permissive than a looser one.",
                     "Within a tier, a heavier step never fires before a lighter one.",
                     "A workspace can only tighten what the organization sets."]})
}

fn idx_tier(id: &str) -> Option<usize> { TIERS.iter().position(|t| t.0 == id) }
fn idx_step(id: &str) -> Option<usize> { STEPS.iter().position(|s| s.0 == id) }

fn bad(field: impl Into<String>, code: &'static str) -> Refusal { Refusal { field: field.into(), code } }

/// Parse a sparse override into `(tier, step, cell)` entries; refuses unknown tiers, steps and fields, modes a step
/// does not accept, and out-of-range delays. A `null` cell means "inherit" and is dropped. An `off` cell has delay 0.
fn parse(cfg: &Value) -> Result<Vec<(usize, usize, Cell)>, Vec<Refusal>> {
    let mut errs = Vec::new();
    let mut out = Vec::new();
    let obj = match cfg {
        Value::Null => return Ok(out),
        Value::Object(o) => o,
        _ => return Err(vec![bad("", "not_an_object")]),
    };
    for k in obj.keys() { if k != "tiers" { errs.push(bad(k.clone(), "unknown_field")); } }
    let tiers = match obj.get("tiers") {
        None | Some(Value::Null) => { return if errs.is_empty() { Ok(out) } else { Err(errs) }; }
        Some(Value::Object(t)) => t,
        Some(_) => { errs.push(bad("tiers", "not_an_object")); return Err(errs); }
    };
    for (tid, tv) in tiers {
        let Some(ti) = idx_tier(tid) else { errs.push(bad(tid.clone(), "unknown_tier")); continue };
        let steps = match tv { Value::Null => continue, Value::Object(s) => s, _ => { errs.push(bad(tid.clone(), "not_an_object")); continue } };
        for (sid, sv) in steps {
            let f = format!("{tid}.{sid}");
            let Some(si) = idx_step(sid) else { errs.push(bad(f, "unknown_step")); continue };
            let cell = match sv { Value::Null => continue, Value::Object(c) => c, _ => { errs.push(bad(f, "not_an_object")); continue } };
            let mut ok = true;
            for k in cell.keys() { if k != "mode" && k != "after_min" { errs.push(bad(format!("{f}.{k}"), "unknown_field")); ok = false; } }
            let mode = match cell.get("mode") {
                Some(Value::String(m)) if rank(m).is_some() && step_modes(sid).contains(&m.as_str()) => m.clone(),
                Some(Value::String(_)) => { errs.push(bad(format!("{f}.mode"), "mode_not_allowed")); ok = false; String::new() }
                _ => { errs.push(bad(format!("{f}.mode"), "mode_required")); ok = false; String::new() }
            };
            let after = match cell.get("after_min") {
                Some(Value::Number(n)) if n.is_i64() || n.is_u64() => {
                    let v = n.as_i64().unwrap_or(i64::MAX);
                    if !(0..=MAX_AFTER_MIN).contains(&v) { errs.push(bad(format!("{f}.after_min"), "out_of_range")); ok = false; }
                    v
                }
                Some(Value::Number(_)) => { errs.push(bad(format!("{f}.after_min"), "not_whole_number")); ok = false; 0 }
                _ => { errs.push(bad(format!("{f}.after_min"), "after_min_required")); ok = false; 0 }
            };
            if ok { out.push((ti, si, (mode.clone(), if mode == "off" { 0 } else { after }))); }
        }
    }
    if errs.is_empty() { Ok(out) } else { Err(errs) }
}

/// Apply entries over `base`.
fn overlay(base: &Table, entries: &[(usize, usize, Cell)]) -> Table {
    let mut t = base.clone();
    for (ti, si, c) in entries { t[*ti][*si] = c.clone(); }
    t
}

/// `a` is at least as strict as `b` for one cell: a higher mode, or the same active mode no later.
fn at_least_as_strict(a: &Cell, b: &Cell) -> bool {
    let (ra, rb) = (rank(&a.0).unwrap_or(0), rank(&b.0).unwrap_or(0));
    ra > rb || (ra == rb && (ra == 0 || a.1 <= b.1))
}

/// The consistency rules over a whole table.
fn check_table(t: &Table) -> Vec<Refusal> {
    let mut errs = Vec::new();
    for ti in 1..TIERS.len() {
        for si in 0..STEPS.len() {
            if !at_least_as_strict(&t[ti][si], &t[ti - 1][si]) {
                errs.push(bad(format!("{}.{}", TIERS[ti].0, STEPS[si].0), "looser_than_lower_tier"));
            }
        }
    }
    for (ti, row) in t.iter().enumerate() {
        let mut prev: Option<(usize, i64)> = None;
        for (si, c) in row.iter().enumerate() {
            if c.0 == "off" { continue; }
            if let Some((_, pa)) = prev { if c.1 < pa { errs.push(bad(format!("{}.{}.after_min", TIERS[ti].0, STEPS[si].0), "before_lighter_step")); } }
            prev = Some((si, c.1));
        }
    }
    errs
}

/// The effective table over default < org < workspace overrides (both already validated; a bad entry is ignored).
fn effective_table(org: &Value, ws: &Value) -> (Table, Vec<Vec<&'static str>>) {
    let mut t = defaults();
    let mut src = vec![vec!["default"; STEPS.len()]; TIERS.len()];
    for (name, cfg) in [("org", org), ("workspace", ws)] {
        if let Ok(entries) = parse(cfg) {
            for (ti, si, c) in entries { t[ti][si] = c; src[ti][si] = name; }
        }
    }
    (t, src)
}

fn table_json(t: &Table, src: Option<&Vec<Vec<&'static str>>>) -> Value {
    let mut tiers = Map::new();
    for (ti, tier) in TIERS.iter().enumerate() {
        let mut row = Map::new();
        for (si, step) in STEPS.iter().enumerate() {
            let mut c = json!({"mode": t[ti][si].0, "after_min": t[ti][si].1});
            if let Some(s) = src { c["source"] = json!(s[ti][si]); }
            row.insert(step.0.to_string(), c);
        }
        tiers.insert(tier.0.to_string(), Value::Object(row));
    }
    Value::Object(tiers)
}

/// The effective table with the source of every cell: `{tiers: {tier: {step: {mode, after_min, source}}}}`.
pub fn resolve(org: &Value, ws: &Value) -> Value { let (t, s) = effective_table(org, ws); json!({"tiers": table_json(&t, Some(&s))}) }

/// Validate an override at `level` (`org` or `workspace`) against the level above it. Returns the canonical sparse
/// override (`{tiers: {...}}`, only the cells set) or every refusal. `org` is the stored org override (used for the
/// workspace level's floor and for the combined consistency check).
pub fn validate(level: &str, cfg: &Value, org: &Value) -> Result<Value, Vec<Refusal>> {
    if !LEVELS.contains(&level) { return Err(vec![bad("", "unknown_level")]); }
    let entries = parse(cfg)?;
    // the table this override would give
    let (floor_table, _) = effective_table(&if level == "org" { Value::Null } else { org.clone() }, &Value::Null);
    let candidate = overlay(&floor_table, &entries);
    let mut errs = check_table(&candidate);
    if level == "workspace" {
        for (ti, si, c) in &entries {
            if !at_least_as_strict(c, &floor_table[*ti][*si]) {
                errs.push(bad(format!("{}.{}", TIERS[*ti].0, STEPS[*si].0), "looser_than_organization"));
            }
        }
    }
    if !errs.is_empty() { return Err(errs); }
    let mut tiers = Map::new();
    for (ti, si, c) in &entries {
        let row = tiers.entry(TIERS[*ti].0.to_string()).or_insert_with(|| Value::Object(Map::new()));
        row.as_object_mut().unwrap().insert(STEPS[*si].0.to_string(), json!({"mode": c.0, "after_min": c.1}));
    }
    Ok(json!({"tiers": Value::Object(tiers)}))
}

/// Whether an org change would leave a stored workspace override looser than the new organization floor
/// (`workspace` cells below it): the refusals, empty when fine.
pub fn conflicts_with_workspace(org: &Value, ws: &Value) -> Vec<Refusal> {
    let Ok(entries) = parse(ws) else { return vec![] };
    let (floor_table, _) = effective_table(org, &Value::Null);
    entries.iter().filter(|(ti, si, c)| !at_least_as_strict(c, &floor_table[*ti][*si]))
        .map(|(ti, si, _)| bad(format!("{}.{}", TIERS[*ti].0, STEPS[*si].0), "looser_than_organization")).collect()
}

/// JSON entry: `op` is `schema`, `resolve` (`{org, workspace}`), `validate` (`{level, config, org}`) or
/// `check_org` (`{org, workspaces: {id: override}}`). Always `Ok(json)`; refusals travel inside as `{ok:false, errors}`.
pub fn ladder_json(op: &str, args: &str) -> Result<String, &'static str> {
    let a: Value = if args.trim().is_empty() { Value::Null } else { serde_json::from_str(args).map_err(|_| "bad_args")? };
    let get = |k: &str| a.get(k).cloned().unwrap_or(Value::Null);
    let errs_json = |e: Vec<Refusal>| json!({"ok": false, "errors": e.iter().map(|r| json!({"field": r.field, "code": r.code})).collect::<Vec<_>>()});
    let out = match op {
        "schema" => schema(),
        "resolve" => resolve(&get("org"), &get("workspace")),
        "validate" => {
            let level = a.get("level").and_then(Value::as_str).ok_or("bad_args")?;
            match validate(level, &get("config"), &get("org")) { Ok(v) => json!({"ok": true, "config": v}), Err(e) => errs_json(e) }
        }
        "check_org" => {
            let org = get("org");
            let mut all = Vec::new();
            if let Some(Value::Object(m)) = a.get("workspaces") {
                for (id, w) in m {
                    for r in conflicts_with_workspace(&org, w) { all.push(Refusal { field: format!("{id}:{}", r.field), code: r.code }); }
                }
            }
            if all.is_empty() { json!({"ok": true}) } else { errs_json(all) }
        }
        _ => return Err("bad_op"),
    };
    Ok(out.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn defaults_are_sane_and_nothing_is_blank() {
        assert!(check_table(&defaults()).is_empty());
        let r = resolve(&Value::Null, &Value::Null);
        for (t, _, _) in TIERS { for (s, _, _) in STEPS {
            let c = &r["tiers"][t][s];
            assert!(c["mode"].is_string() && c["after_min"].is_i64() && c["source"] == "default", "{t}.{s}");
        } }
        // low is the most permissive, critical the strictest
        assert_eq!(r["tiers"]["low"]["stop"]["mode"], "off");
        assert_eq!(r["tiers"]["critical"]["stop"]["mode"], "automatic");
    }

    #[test]
    fn org_override_resolves_with_source_and_workspace_wins() {
        let org = json!({"tiers": {"high": {"pause": {"mode": "automatic", "after_min": 15}}}});
        let ws = json!({"tiers": {"high": {"pause": {"mode": "automatic", "after_min": 5}}}});
        let r = resolve(&org, &Value::Null);
        assert_eq!(r["tiers"]["high"]["pause"], json!({"mode": "automatic", "after_min": 15, "source": "org"}));
        let r = resolve(&org, &ws);
        assert_eq!(r["tiers"]["high"]["pause"]["source"], "workspace");
        assert_eq!(r["tiers"]["high"]["pause"]["after_min"], 5);
        assert_eq!(r["tiers"]["high"]["warn"]["source"], "default");
    }

    #[test]
    fn validation_refuses_unknown_bad_and_out_of_range() {
        let v = |c: Value| validate("org", &c, &Value::Null);
        assert!(v(json!({"x": 1})).is_err());
        assert_eq!(v(json!({"tiers": {"huge": {}}})).unwrap_err()[0].code, "unknown_tier");
        assert_eq!(v(json!({"tiers": {"low": {"flee": {}}}})).unwrap_err()[0].code, "unknown_step");
        assert_eq!(v(json!({"tiers": {"low": {"warn": {"mode": "ask_owner", "after_min": 1}}}})).unwrap_err()[0].code, "mode_not_allowed");
        assert_eq!(v(json!({"tiers": {"low": {"pause": {"mode": "automatic", "after_min": 1441}}}})).unwrap_err()[0].code, "out_of_range");
        assert_eq!(v(json!({"tiers": {"low": {"pause": {"mode": "automatic", "after_min": -1}}}})).unwrap_err()[0].code, "out_of_range");
        assert_eq!(v(json!({"tiers": {"low": {"pause": {"mode": "automatic", "after_min": 1.5}}}})).unwrap_err()[0].code, "not_whole_number");
        assert_eq!(v(json!({"tiers": {"low": {"pause": {"mode": "automatic"}}}})).unwrap_err()[0].code, "after_min_required");
        assert!(v(json!({"tiers": {"low": {"pause": null}}})).is_ok());
    }

    #[test]
    fn stricter_tier_never_more_permissive() {
        // low stop automatic would put the looser tier above medium (off)
        let e = validate("org", &json!({"tiers": {"low": {"stop": {"mode": "automatic", "after_min": 5}}}}), &Value::Null).unwrap_err();
        assert!(e.iter().any(|r| r.field == "medium.stop" && r.code == "looser_than_lower_tier"));
        // critical warn off while high warns
        let e = validate("org", &json!({"tiers": {"critical": {"warn": {"mode": "off", "after_min": 0}}}}), &Value::Null).unwrap_err();
        assert!(e.iter().any(|r| r.field == "critical.warn"));
    }

    #[test]
    fn heavier_step_not_before_lighter() {
        let e = validate("org", &json!({"tiers": {"high": {"pause": {"mode": "ask_owner", "after_min": 0}, "warn": {"mode": "automatic", "after_min": 0}, "stop": {"mode": "ask_owner", "after_min": 10}}}}), &Value::Null);
        assert!(e.is_ok(), "{e:?}"); // warn 0, pause 0, stop 10 is ordered
        let e = validate("org", &json!({"tiers": {"critical": {"stop": {"mode": "automatic", "after_min": 0}, "pause": {"mode": "automatic", "after_min": 30}}}}), &Value::Null).unwrap_err();
        assert!(e.iter().any(|r| r.code == "before_lighter_step"));
    }

    #[test]
    fn workspace_can_only_tighten_the_organization() {
        let org = json!({"tiers": {"high": {"pause": {"mode": "automatic", "after_min": 15}}}});
        // later than the org: looser
        let e = validate("workspace", &json!({"tiers": {"high": {"pause": {"mode": "automatic", "after_min": 20}}}}), &org).unwrap_err();
        assert_eq!(e[0].code, "looser_than_organization");
        // a lower mode: looser
        assert!(validate("workspace", &json!({"tiers": {"high": {"pause": {"mode": "ask_owner", "after_min": 0}}}}), &org).is_err());
        // earlier: fine
        let ok = validate("workspace", &json!({"tiers": {"high": {"pause": {"mode": "automatic", "after_min": 5}}}}), &org).unwrap();
        assert_eq!(ok["tiers"]["high"]["pause"]["after_min"], 5);
        // against the defaults when the org sets nothing
        assert!(validate("workspace", &json!({"tiers": {"medium": {"pause": {"mode": "off", "after_min": 0}}}}), &Value::Null).is_err());
    }

    #[test]
    fn off_cells_store_zero_delay_and_org_change_checks_workspaces() {
        let ok = validate("org", &json!({"tiers": {"low": {"pause": {"mode": "off", "after_min": 99}}}}), &Value::Null).unwrap();
        assert_eq!(ok["tiers"]["low"]["pause"]["after_min"], 0);
        let ws = json!({"tiers": {"high": {"pause": {"mode": "ask_owner", "after_min": 20}}}});
        let org = json!({"tiers": {"high": {"pause": {"mode": "automatic", "after_min": 15}}}});
        assert_eq!(conflicts_with_workspace(&org, &ws).len(), 1);
        assert!(conflicts_with_workspace(&Value::Null, &ws).is_empty());
    }

    #[test]
    fn json_entry_points() {
        assert!(ladder_json("schema", "").unwrap().contains("\"critical\""));
        assert_eq!(ladder_json("nope", "").unwrap_err(), "bad_op");
        assert_eq!(ladder_json("resolve", "{").unwrap_err(), "bad_args");
        let v: Value = serde_json::from_str(&ladder_json("validate", r#"{"level":"org","config":{"tiers":{"low":{"warn":{"mode":"off","after_min":0}}}}}"#).unwrap()).unwrap();
        assert_eq!(v["ok"], true);
    }
}
