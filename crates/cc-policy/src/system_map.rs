//! The System map: how this install's pieces connect, computed from real state (owner request 2026-11-22).
//!
//! Layers left to right: Sources -> Enforce -> Record -> Review -> Integrate -> Extend. Every node carries a status
//! (`on`, `off`, `idle`, `degraded`, `error`, `unknown`), the plain-words reason when it is not on, the page that
//! configures it and, where a count is known, the count. Every edge says what flows (`metadata` or
//! `metadata_and_content`) and under which privacy mode. Gaps are listed honestly and never invented: a fact the
//! caller could not read is `unknown`, not `on`.
//!
//! Python is a thin gatherer: it reads the live facts (proxy reachability, 24 hour path counts, applications,
//! connectors, model roles) and passes them in `facts`; the feature on/off state is decided here from the Feature Map
//! ([`crate::features::feature_state`]). Pure and clock-free.
use crate::capabilities;
use crate::features::{self, FeatureState, StateInput};
use serde_json::{json, Map, Value};

/// The layers, in flow order: (id, title, one-line question it answers).
pub const LAYERS: &[(&str, &str, &str)] = &[
    ("sources", "Sources", "Who sends requests"),
    ("enforce", "Enforce", "What runs before a request leaves"),
    ("record", "Record", "What is kept about it"),
    ("review", "Review", "How it is judged and watched"),
    ("integrate", "Integrate", "Where it is sent on"),
    ("extend", "Extend", "What else can be switched on"),
];

fn n(v: &Value, k: &str) -> Option<u64> { v.get(k).and_then(Value::as_u64) }
fn s<'a>(v: &'a Value, k: &str) -> Option<&'a str> { v.get(k).and_then(Value::as_str) }

/// Plain words for a Feature Map `reason` code.
pub fn why_words(reason: &str) -> String {
    match reason {
        "" => String::new(),
        "not_in_edition" => "Not part of this edition.".into(),
        "shared_only" => "Needs a shared (hosted) install.".into(),
        "disabled_by_install" => "Switched off for the whole install by an administrator.".into(),
        "disabled_by_scope" => "Switched off for this organization or workspace by an administrator.".into(),
        "excluded_by_policy" => "Excluded by the capability policy in force.".into(),
        "killed" => "Stopped by its kill switch.".into(),
        "flag_off" => "Turned off in settings.".into(),
        r if r.starts_with("needs:") => format!("Needs {} to be on first.", &r[6..].replace('_', " ")),
        r if r.starts_with("role_lacks:") => format!("Your role lacks the {} permission.", &r[11..]),
        r => r.replace('_', " "),
    }
}

struct Ctx<'a> {
    input: &'a StateInput,
    levels: &'a capabilities::Levels,
}

impl Ctx<'_> {
    fn st(&self, id: &str) -> FeatureState { features::feature_state(id, self.input, self.levels).expect("feature row exists") }
}

fn node(id: &str, layer: &str, label: &str, status: &str, detail: &str, reason: &str, link: &str) -> Map<String, Value> {
    let mut m = Map::new();
    for (k, v) in [("id", id), ("layer", layer), ("label", label), ("status", status), ("detail", detail), ("reason", reason), ("link", link)] {
        m.insert(k.into(), json!(v));
    }
    m
}

fn with(mut m: Map<String, Value>, k: &str, v: Value) -> Map<String, Value> {
    m.insert(k.into(), v);
    m
}

/// A node whose state is one feature row's: on, or off with the row's reason in words.
fn feature_node(c: &Ctx, id: &str, layer: &str, label: &str, feature: &str, detail: &str, link: &str) -> Map<String, Value> {
    let f = c.st(feature);
    let (status, reason) = if f.enabled { ("on", String::new()) } else { ("off", why_words(&f.reason)) };
    with(node(id, layer, label, status, detail, &reason, link), "feature", json!(feature))
}

fn plural(count: u64, one: &str, many: &str) -> String { format!("{count} {}", if count == 1 { one } else { many }) }

/// Builds the map from the input JSON (the Feature Map state input plus `facts`). Always `{"ok": true, ...}`.
pub fn build(v: &Value) -> Value {
    let input = features::input_from(v);
    let levels = match v.get("levels") {
        Some(l) if !l.is_null() => capabilities::levels_from_json(l).unwrap_or_else(|_| capabilities::active_levels()),
        _ => capabilities::active_levels(),
    };
    let c = Ctx { input: &input, levels: &levels };
    let facts = v.get("facts").cloned().unwrap_or(Value::Null);
    let shared = input.shared;
    let mut gaps: Vec<Value> = Vec::new();
    let mut gap = |id: &str, severity: &str, text: String, link: &str| gaps.push(json!({"id": id, "severity": severity, "text": text, "link": link}));
    let mut nodes: Vec<Map<String, Value>> = Vec::new();

    // ---- facts (null means "could not be read": shown as unknown, never as fine) ----
    let privacy_mode = s(&facts, "privacy_mode").unwrap_or("standard").to_string();
    let proxy = facts.get("proxy").filter(|p| p.is_object());
    let proxy_up = proxy.and_then(|p| p.get("reachable")).and_then(Value::as_bool);
    let paths = facts.get("paths").and_then(Value::as_array);
    let path_runs = |name: &str| -> Option<u64> { paths.map(|a| a.iter().filter(|p| s(p, "path") == Some(name)).map(|p| n(p, "runs").unwrap_or(0)).sum()) };
    let runs_24h = n(&facts, "runs_24h").or_else(|| paths.map(|a| a.iter().map(|p| n(p, "runs").unwrap_or(0)).sum()));
    let apps = facts.get("applications").filter(|a| a.is_object());
    let app_total = apps.and_then(|a| n(a, "total"));
    let bypass = n(&facts, "bypass_seen").unwrap_or(0);

    // ---- Sources ----
    let mut app = match app_total {
        Some(t) if t > 0 => {
            let a = apps.expect("apps");
            let det = format!("{} ({} proxy, {} embedded, {} hybrid)", plural(t, "application", "applications"), n(a, "proxy").unwrap_or(0), n(a, "embedded").unwrap_or(0), n(a, "hybrid").unwrap_or(0));
            with(node("apps", "sources", "Applications and agents", "on", &det, "", "/connect/applications"), "count", json!(t))
        }
        Some(_) => {
            gap("no_applications", "info", "No application is connected yet, so nothing is being governed here.".into(), "/connect");
            with(node("apps", "sources", "Applications and agents", "idle", "None connected yet", "Connect an application or agent to start.", "/connect/applications"), "count", json!(0))
        }
        None => node("apps", "sources", "Applications and agents", "unknown", "Could not be read", "The application list was not available to this view.", "/connect/applications"),
    };
    if let Some(r) = runs_24h { app = with(app, "runs_24h", json!(r)); }
    nodes.push(app);
    let clients = facts.get("clients").and_then(Value::as_array);
    nodes.push(match clients {
        Some(cl) if !cl.is_empty() => {
            let items: Vec<Value> = cl.iter().map(|x| json!({"label": s(x, "name").unwrap_or("unknown"), "value": plural(n(x, "runs").unwrap_or(0), "run", "runs")})).collect();
            with(node("clients", "sources", "Coding clients", "on", &format!("{} seen in 24 hours", plural(cl.len() as u64, "client", "clients")), "", "/connect"), "items", json!(items))
        }
        Some(_) => node("clients", "sources", "Coding clients", "idle", "No client seen in 24 hours", "No Claude Code, Codex or similar client sent a run in the last 24 hours.", "/connect"),
        None => node("clients", "sources", "Coding clients", "unknown", "Could not be read", "Client counts were not available to this view.", "/connect"),
    });
    let (mcp, a2a) = (c.st("mcp_gateway"), c.st("a2a_gateway"));
    nodes.push({
        let on = mcp.enabled || a2a.enabled;
        let det = format!("MCP gateway {}; agent-to-agent gateway {}", if mcp.enabled { "on" } else { "off" }, if a2a.enabled { "on" } else { "off" });
        let reason = if on { String::new() } else { why_words(if mcp.reason.is_empty() { &a2a.reason } else { &mcp.reason }) };
        node("gateways", "sources", "Upstream gateways", if on { "on" } else { "off" }, &det, &reason, "/account/gateways")
    });

    // ---- Enforce ----
    nodes.push(match proxy_up {
        Some(true) => with(node("proxy", "enforce", "Proxy", "on", "Reachable", "", "/connect"), "runs_24h", json!(path_runs("proxy"))),
        Some(false) => {
            gap("proxy_unreachable", "warn", "The proxy is unreachable: proxy-mode applications cannot be governed until it is running.".into(), "/connect");
            node("proxy", "enforce", "Proxy", "error", "Not reachable", "The proxy did not answer its status check.", "/connect")
        }
        None => node("proxy", "enforce", "Proxy", "unknown", "Not checked", "Proxy reachability was not read for this view.", "/connect"),
    });
    let embedded_runs = path_runs("embedded").unwrap_or(0) + path_runs("hybrid").unwrap_or(0);
    nodes.push(if bypass > 0 {
        gap("embedded_bypass", "warn", format!("{} seen outside the governed path: an embedded app is not fully governed.", plural(bypass, "provider request was", "provider requests were")), "/connect/applications");
        with(node("embedded", "enforce", "Embedded runtime", "degraded", "Bypass seen", &format!("{} outside the governed path.", plural(bypass, "request", "requests")), "/connect/applications"), "count", json!(bypass))
    } else if embedded_runs > 0 {
        with(node("embedded", "enforce", "Embedded runtime", "on", &format!("{} in 24 hours", plural(embedded_runs, "run", "runs")), "", "/connect/applications"), "runs_24h", json!(embedded_runs))
    } else {
        node("embedded", "enforce", "Embedded runtime", "idle", "No embedded run in 24 hours", "No application is using the embedded runtime right now.", "/connect/applications")
    });
    nodes.push(with(node("guards", "enforce", "Guards", "on", "Secret, personal-data and guardrail checks (always on)", "", "/guard"), "feature", json!("safety_overview")));
    nodes.push(match s(&facts, "compression_level") {
        Some(l) => node("compression", "enforce", "Compression", "on", &format!("Level {l}"), "", "/cost"),
        None => node("compression", "enforce", "Compression", "on", "Compression pipeline (always part of the core)", "", "/cost"),
    });
    nodes.push(match facts.get("budgets").and_then(|b| n(b, "count")) {
        Some(k) if k > 0 => with(node("budgets", "enforce", "Budgets", "on", &plural(k, "budget set", "budgets set"), "", "/account/cost"), "count", json!(k)),
        Some(_) => node("budgets", "enforce", "Budgets", "idle", "No budget set", "No spend limit is set, so nothing stops a runaway bill.", "/account/cost"),
        None => node("budgets", "enforce", "Budgets", "unknown", "Could not be read", "Budget settings were not available to this view.", "/account/cost"),
    });
    nodes.push(match facts.get("models").and_then(Value::as_array) {
        Some(m) if !m.is_empty() => {
            let items: Vec<Value> = m.iter().map(|x| json!({"label": s(x, "role").unwrap_or("role"), "value": s(x, "model").filter(|v| !v.is_empty()).unwrap_or("not set")})).collect();
            with(node("models", "enforce", "Model roles", "on", "Upstream, judge, compressor and classifier in force", "", "/settings"), "items", json!(items))
        }
        Some(_) => node("models", "enforce", "Model roles", "idle", "No role bound", "No model role has a binding in force.", "/settings"),
        None => node("models", "enforce", "Model roles", "unknown", "Could not be read", "Model bindings were not available to this view.", "/settings"),
    });

    // ---- Record ----
    let mut runs = node("runs", "record", "Runs, traces and cost", "on", "Every governed request is recorded as metadata", "", "/runs");
    if let Some(r) = runs_24h { runs = with(runs, "count", json!(r)); runs.insert("detail".into(), json!(format!("{} in 24 hours", plural(r, "run", "runs")))); }
    if let Some(cost) = facts.get("cost_24h_usd").and_then(Value::as_f64) { runs = with(runs, "cost_24h_usd", json!(cost)); }
    nodes.push(runs);
    let unrecorded = path_runs("unrecorded").unwrap_or(0);
    nodes.push(if unrecorded > 0 {
        gap("unlabelled_runs", "info", format!("{} have no path label, so their trust label is unknown.", plural(unrecorded, "run", "runs")), "/runs");
        node("trust", "record", "Trust labels", "degraded", &format!("{} unlabelled", plural(unrecorded, "run", "runs")), "Older runs were recorded before the path label existed.", "/runs")
    } else {
        node("trust", "record", "Trust labels", "on", "Each run carries the path and origin it came in by", "", "/runs")
    });
    nodes.push(feature_node(&c, "audit", "record", "Audit", "audit_viewer", "Decisions and configuration changes (always recorded)", "/settings/audit"));
    let content = c.st("content_capture");
    nodes.push(if content.enabled {
        with(node("content", "record", "Content capture", "on", &format!("Prompts and responses are stored under the {privacy_mode} privacy mode"), "", "/account/privacy"), "feature", json!("content_capture"))
    } else {
        with(node("content", "record", "Content capture", "off", "Metadata only: no prompt or response text is stored", &why_words(&content.reason), "/account/privacy"), "feature", json!("content_capture"))
    });

    // ---- Review ----
    let (q, j, ej) = (c.st("quality_monitor"), c.st("judges_rules"), c.st("evaluation_judging"));
    let on_count = [&q, &j, &ej].iter().filter(|f| f.enabled).count() as u64;
    let eval_node = if on_count > 0 {
        node("evaluation", "review", "Evaluation and judges", "on", &format!("Quality monitor {}, judges {}, judging {}", onoff(q.enabled), onoff(j.enabled), onoff(ej.enabled)), "", "/quality")
    } else {
        node("evaluation", "review", "Evaluation and judges", "off", "No evaluation is running", &why_words(&q.reason), "/quality")
    };
    nodes.push(eval_node);
    let inc = c.st("incident_detector");
    nodes.push(if inc.enabled {
        let mut m = node("incidents", "review", "Incidents", "on", "Detector is watching", "", "/incidents");
        if let Some(k) = n(&facts, "incidents_open") { m = with(m, "count", json!(k)); m.insert("detail".into(), json!(format!("{} open", k))); }
        m
    } else {
        node("incidents", "review", "Incidents", "off", "Detector is off", &why_words(&inc.reason), "/incidents")
    });
    nodes.push({
        let lw = c.st("local_workspaces");
        let (detail, status, reason) = if shared {
            (match n(&facts, "workspaces") { Some(k) => format!("{} in this organization", plural(k, "workspace", "workspaces")), None => "Shared install".to_string() }, "on", String::new())
        } else if lw.enabled {
            ("Workspaces are on in local mode".to_string(), "on", String::new())
        } else {
            ("One implicit workspace".to_string(), "idle", "A single-user local install has no workspaces to govern between.".to_string())
        };
        node("governance", "review", "Governance", status, &detail, &reason, "/account")
    });
    if let Some(p) = paths {
        let total: u64 = p.iter().map(|x| n(x, "runs").unwrap_or(0)).sum();
        let governed: u64 = p.iter().filter(|x| s(x, "path") != Some("unrecorded")).map(|x| n(x, "runs").unwrap_or(0)).sum();
        nodes.push(if total == 0 {
            node("coverage", "review", "Enforcement coverage", "idle", "No run in 24 hours", "Nothing to measure yet.", "/")
        } else {
            let items: Vec<Value> = p.iter().map(|x| json!({"label": s(x, "path").unwrap_or("path"), "value": plural(n(x, "runs").unwrap_or(0), "run", "runs")})).collect();
            let st = if governed == total && bypass == 0 { "on" } else { "degraded" };
            with(with(node("coverage", "review", "Enforcement coverage", st, &format!("{governed} of {total} runs came in on a labelled path"), if st == "on" { "" } else { "Some runs are unlabelled or bypassed the governed path." }, "/"), "items", json!(items)), "count", json!(total))
        });
    }

    // ---- Integrate ----
    let conns = facts.get("connectors").filter(|x| x.is_object());
    let items = conns.and_then(|x| x.get("items")).and_then(Value::as_array);
    let fam = |names: &[&str]| -> Vec<&Value> { items.map(|a| a.iter().filter(|i| s(i, "family").map_or(false, |f| names.contains(&f))).collect()).unwrap_or_default() };
    let summarize = |id: &str, label: &str, rows: Vec<&Value>, none: &str| -> Map<String, Value> {
        let failing = rows.iter().filter(|r| matches!(s(r, "state"), Some("failing"))).count();
        let degraded = rows.iter().filter(|r| matches!(s(r, "state"), Some("degraded"))).count();
        let active = rows.iter().filter(|r| s(r, "state") != Some("disabled")).count();
        let list: Vec<Value> = rows.iter().map(|r| json!({"label": s(r, "name").unwrap_or("connector"), "value": s(r, "state").unwrap_or("unknown")})).collect();
        let base = if rows.is_empty() {
            node(id, "integrate", label, "idle", none, "Nothing configured.", "/account/integrations")
        } else if failing > 0 {
            node(id, "integrate", label, "error", &format!("{} failing of {}", failing, rows.len()), "The last delivery failed; data may not be arriving.", "/account/integrations")
        } else if degraded > 0 {
            node(id, "integrate", label, "degraded", &format!("{} degraded of {}", degraded, rows.len()), "Some deliveries were dropped or are waiting.", "/account/integrations")
        } else if active == 0 {
            node(id, "integrate", label, "off", &format!("{} configured, all disabled", rows.len()), "Every connector here is switched off.", "/account/integrations")
        } else {
            node(id, "integrate", label, "on", &format!("{} active", plural(active as u64, "connector", "connectors")), "", "/account/integrations")
        };
        with(with(base, "items", json!(list)), "count", json!(rows.len()))
    };
    match conns {
        None => {
            nodes.push(node("sinks", "integrate", "Telemetry, alerts and SIEM", "unknown", "Could not be read", "Connectors were not available to this view (the feature may be off or there is no database).", "/account/integrations"));
            nodes.push(node("identity", "integrate", "Identity", "unknown", "Could not be read", "Connectors were not available to this view.", "/account/integrations"));
        }
        Some(_) => {
            let all = items.map_or(0, |a| a.len());
            let sinks = fam(&["telemetry", "alerts", "audit_siem"]);
            if all == 0 { gap("no_connectors", "info", "No connectors are configured: nothing is sent to your telemetry, alert or SIEM tools.".into(), "/account/integrations"); }
            let failing = items.map_or(0, |a| a.iter().filter(|i| s(i, "state") == Some("failing")).count());
            if failing > 0 { gap("connector_failing", "warn", format!("{} failing: data may not be reaching it.", plural(failing as u64, "connector is", "connectors are")), "/account/integrations"); }
            nodes.push(summarize("sinks", "Telemetry, alerts and SIEM", sinks, "No sink configured"));
            nodes.push(summarize("identity", "Identity", fam(&["identity"]), "No identity connector"));
        }
    }
    let te = c.st("telemetry_export");
    nodes.push(feature_node(&c, "export", "integrate", "Telemetry export", "telemetry_export", if te.enabled { "OpenTelemetry export is available" } else { "Not exporting" }, "/account/telemetry"));

    // ---- Extend ----
    let (mut on_k, mut avail_k, mut total_k) = (0u64, 0u64, 0u64);
    for r in features::rows() {
        let f = c.st(r.id);
        total_k += 1;
        if f.available { avail_k += 1; }
        if f.enabled { on_k += 1; }
    }
    nodes.push(with(node("features", "extend", "Feature map", "on", &format!("{on_k} of {avail_k} available features on ({total_k} in the map)"), "", "/account/features"), "count", json!(on_k)));
    if let Some(e) = facts.get("extensions").filter(|e| e.is_object()) {
        let k = n(e, "count").unwrap_or(0);
        nodes.push(if k > 0 { with(node("extensions", "extend", "Extensions", "on", &plural(k, "extension installed", "extensions installed"), "", "/account/integrations"), "count", json!(k)) }
                   else { node("extensions", "extend", "Extensions", "idle", "None installed", "No extension is installed.", "/account/integrations") });
    }

    // ---- Edges: what flows, under which privacy mode ----
    let judging = features::setting_value(&input, "CC_EVAL_JUDGING_CEILING");
    let rec_flow = if content.enabled { "metadata_and_content" } else { "metadata" };
    let edge = |from: &str, to: &str, flows: &str, label: &str| json!({"from": from, "to": to, "flows": flows, "label": label, "privacy_mode": privacy_mode});
    let edges = vec![
        edge("sources", "enforce", "metadata_and_content", "Live requests pass through; content is checked, not kept by this step"),
        edge("enforce", "record", rec_flow, if content.enabled { "Metadata is recorded, and prompt and response text is stored" } else { "Only metadata is recorded: counts, cost, decisions and labels" }),
        edge("record", "review", if ej.enabled && judging == "content" && content.enabled { "metadata_and_content" } else { "metadata" }, &format!("Judging runs on {} (ceiling {judging})", if ej.enabled && judging == "content" && content.enabled { "metadata and stored content" } else { "metadata" })),
        edge("review", "integrate", "metadata", "Alerts and exports carry metadata only"),
        edge("integrate", "extend", "metadata", "Configuration only: no run data crosses here"),
    ];

    let mut by_status: Map<String, Value> = Map::new();
    for m in &nodes {
        let k = m.get("status").and_then(Value::as_str).unwrap_or("unknown").to_string();
        let cur = by_status.get(&k).and_then(Value::as_u64).unwrap_or(0);
        by_status.insert(k, json!(cur + 1));
    }
    for g in gaps.iter_mut() {
        let page = page_of(g["link"].as_str().unwrap_or(""));
        g["page"] = json!(page);
    }
    for m in nodes.iter_mut() {
        let page = page_of(m.get("link").and_then(Value::as_str).unwrap_or(""));
        m.insert("page".into(), json!(page));
    }
    let layers: Vec<Value> = LAYERS.iter().map(|(id, title, q)| {
        let ns: Vec<Value> = nodes.iter().filter(|m| m.get("layer").and_then(Value::as_str) == Some(id)).map(|m| Value::Object(m.clone())).collect();
        json!({"id": id, "title": title, "question": q, "nodes": ns})
    }).collect();
    json!({"ok": true, "shared": shared, "privacy_mode": privacy_mode, "layers": layers, "edges": edges, "gaps": gaps,
           "summary": {"nodes": nodes.len(), "by_status": by_status, "features_on": on_k, "features_available": avail_k, "features_total": total_k}})
}

/// The page key for a default path: `nav:<NAV_PAGES key>` or `admin:<ADMIN_PAGES key>`. The dashboard resolves the key to the
/// path of the current mode (an Admin page lives under `/account` in a shared install and `/settings` in a local one).
pub fn page_of(path: &str) -> &'static str {
    match path {
        "/" => "nav:overview", "/connect" => "nav:connect", "/connect/applications" => "nav:applications", "/guard" => "nav:guard",
        "/cost" => "nav:cost", "/runs" => "nav:runs", "/settings/audit" => "nav:audit", "/quality" => "nav:quality",
        "/incidents" => "nav:incidents", "/settings" => "nav:settings", "/account" => "nav:account",
        "/account/gateways" => "admin:gateways", "/account/cost" => "admin:cost", "/account/privacy" => "admin:privacy",
        "/account/integrations" => "admin:integrations", "/account/telemetry" => "admin:telemetry", "/account/features" => "admin:features",
        _ => "",
    }
}

fn onoff(b: bool) -> &'static str { if b { "on" } else { "off" } }

/// [`build`] from a JSON string; a bad string is `{"ok": false}`.
pub fn build_json(input_json: &str) -> String {
    match serde_json::from_str::<Value>(input_json) {
        Ok(v) => build(&v).to_string(),
        Err(_) => json!({"ok": false, "error": "bad_input"}).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn node_of<'a>(m: &'a Value, id: &str) -> &'a Value {
        m["layers"].as_array().unwrap().iter().flat_map(|l| l["nodes"].as_array().unwrap()).find(|n| n["id"] == id).unwrap_or_else(|| panic!("node {id}"))
    }
    fn gap_ids(m: &Value) -> Vec<String> { m["gaps"].as_array().unwrap().iter().map(|g| g["id"].as_str().unwrap().to_string()).collect() }
    fn edge<'a>(m: &'a Value, from: &str) -> &'a Value { m["edges"].as_array().unwrap().iter().find(|e| e["from"] == from).unwrap() }

    #[test]
    fn empty_install_is_honest_about_what_it_does_not_know() {
        let m = build(&json!({}));
        assert_eq!(m["ok"], true);
        let ids: Vec<&str> = m["layers"].as_array().unwrap().iter().map(|l| l["id"].as_str().unwrap()).collect();
        assert_eq!(ids, ["sources", "enforce", "record", "review", "integrate", "extend"]);
        assert_eq!(node_of(&m, "apps")["status"], "unknown");
        assert_eq!(node_of(&m, "proxy")["status"], "unknown");
        assert_eq!(node_of(&m, "sinks")["status"], "unknown");
        assert_eq!(node_of(&m, "guards")["status"], "on");
        assert_eq!(node_of(&m, "content")["status"], "off");
        assert_eq!(edge(&m, "enforce")["flows"], "metadata");
    }

    #[test]
    fn local_install_with_apps_counts_and_flags_a_bypass_and_unreachable_proxy() {
        let m = build(&json!({"facts": {
            "proxy": {"reachable": false},
            "applications": {"total": 3, "proxy": 1, "embedded": 1, "hybrid": 1},
            "paths": [{"path": "proxy", "runs": 10}, {"path": "embedded", "runs": 4}, {"path": "unrecorded", "runs": 2}],
            "bypass_seen": 5, "clients": [{"name": "claude_code", "runs": 9}], "cost_24h_usd": 1.5}}));
        assert_eq!(node_of(&m, "apps")["status"], "on");
        assert_eq!(node_of(&m, "apps")["count"], 3);
        assert_eq!(node_of(&m, "apps")["runs_24h"], 16);
        assert_eq!(node_of(&m, "proxy")["status"], "error");
        assert_eq!(node_of(&m, "embedded")["status"], "degraded");
        assert_eq!(node_of(&m, "trust")["status"], "degraded");
        assert_eq!(node_of(&m, "coverage")["status"], "degraded");
        assert_eq!(node_of(&m, "clients")["items"][0]["label"], "claude_code");
        let g = gap_ids(&m);
        for want in ["proxy_unreachable", "embedded_bypass", "unlabelled_runs"] { assert!(g.contains(&want.to_string()), "{want} in {g:?}"); }
        assert_eq!(node_of(&m, "runs")["cost_24h_usd"], 1.5);
    }

    #[test]
    fn no_applications_and_no_connectors_are_named_as_gaps() {
        let m = build(&json!({"facts": {"applications": {"total": 0}, "connectors": {"items": []}}}));
        assert_eq!(node_of(&m, "apps")["status"], "idle");
        assert_eq!(node_of(&m, "sinks")["status"], "idle");
        let g = gap_ids(&m);
        assert!(g.contains(&"no_applications".to_string()) && g.contains(&"no_connectors".to_string()));
    }

    #[test]
    fn shared_install_with_workspaces() {
        let m = build(&json!({"shared": true, "facts": {"workspaces": 4}}));
        assert_eq!(m["shared"], true);
        assert_eq!(node_of(&m, "governance")["status"], "on");
        assert_eq!(node_of(&m, "governance")["detail"], "4 workspaces in this organization");
        let local = build(&json!({"settings": {"CC_LOCAL_WORKSPACES": "off"}}));
        assert_eq!(node_of(&local, "governance")["status"], "idle");
    }

    #[test]
    fn a_failing_connector_is_an_error_node_and_a_warning_gap() {
        let m = build(&json!({"facts": {"connectors": {"items": [
            {"name": "otel", "kind": "otlp", "family": "telemetry", "state": "failing"},
            {"name": "slack", "kind": "slack", "family": "alerts", "state": "healthy"}]}}}));
        let s = node_of(&m, "sinks");
        assert_eq!(s["status"], "error");
        assert_eq!(s["count"], 2);
        assert!(gap_ids(&m).contains(&"connector_failing".to_string()));
        assert!(!gap_ids(&m).contains(&"no_connectors".to_string()));
        assert_eq!(node_of(&m, "identity")["status"], "idle");
    }

    #[test]
    fn a_feature_that_is_off_says_why_and_content_changes_the_edge() {
        let m = build(&json!({"scope_off": {"incident_detector": "install"}, "settings": {"CC_ANOMALY": "on"}}));
        let i = node_of(&m, "incidents");
        assert_eq!(i["status"], "off");
        assert_eq!(i["reason"], "Switched off for the whole install by an administrator.");
        let fresh = build(&json!({}));
        assert_eq!(node_of(&fresh, "incidents")["reason"], "Turned off in settings.");
        let c = build(&json!({"linked": {"content_capture": "on"}, "facts": {"privacy_mode": "encrypted"}}));
        assert_eq!(node_of(&c, "content")["status"], "on");
        assert_eq!(edge(&c, "enforce")["flows"], "metadata_and_content");
        assert_eq!(edge(&c, "enforce")["privacy_mode"], "encrypted");
        assert_eq!(edge(&c, "review")["flows"], "metadata");
    }

    #[test]
    fn every_node_link_is_a_path_and_every_non_on_node_has_a_reason() {
        let m = build(&json!({"facts": {"proxy": {"reachable": false}, "applications": {"total": 0}, "connectors": {"items": []}, "budgets": {"count": 0}, "models": [], "extensions": {"count": 0}}}));
        for l in m["layers"].as_array().unwrap() {
            for n in l["nodes"].as_array().unwrap() {
                assert!(n["link"].as_str().unwrap().starts_with('/'), "{n}");
                assert!(!n["page"].as_str().unwrap().is_empty(), "{} link {} has no page key", n["id"], n["link"]);
                if n["status"] != "on" { assert!(!n["reason"].as_str().unwrap().is_empty(), "{} has no reason", n["id"]); }
            }
        }
        assert_eq!(build_json("nope"), r#"{"error":"bad_input","ok":false}"#);
    }
}
