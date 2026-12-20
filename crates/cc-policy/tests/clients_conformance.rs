//! Client profile conformance: the shared fixture (`python/tests/fixtures/client_profiles.json`, section `load`)
//! runs here on the Rust table directly, plus the built-in values and the global load/active/reset behaviour.
use cc_policy::clients::{self, narrow, Ceiling, ClientProfile, Level, MatchedBy, McpMode, Reach, RequestInfo, Scoring, Table, ToolMode};
use serde_json::Value;
use std::path::PathBuf;
use std::sync::Mutex;

fn fixture() -> Value {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/client_profiles.json");
    serde_json::from_str(&std::fs::read_to_string(p).expect("fixture")).expect("fixture is JSON")
}

fn text_of(c: &Value) -> String {
    match &c["text"] {
        Value::String(s) => s.clone(),
        v => v.to_string(),
    }
}

fn ids(v: &Value) -> Vec<String> {
    v.as_array().unwrap().iter().map(|x| x.as_str().unwrap().to_string()).collect()
}

#[test]
fn operator_files_match_the_fixture() {
    let f = fixture();
    let cases = f["load"].as_array().unwrap();
    assert!(cases.len() >= 40);
    for c in cases {
        let name = c["name"].as_str().unwrap();
        let base = Table::builtin();
        match base.with_operator(&text_of(c)) {
            Ok((t, a)) => {
                assert!(c["ok"].as_bool().unwrap(), "{name}: accepted but should be refused");
                assert!(a.ok && a.issues.is_empty(), "{name}");
                assert_eq!(a.added, ids(&c["added"]), "{name}");
                assert_eq!(a.overridden, ids(&c["overridden"]), "{name}");
                assert_eq!(a.default_overridden, c["default_overridden"].as_bool().unwrap(), "{name}");
                assert_eq!(t.has_operator_default(), a.default_overridden, "{name}");
                assert_eq!(a.digest, t.digest(), "{name}");
                if let Some(w) = c.get("then_check") {
                    let p = t.get(w["client"].as_str().unwrap()).expect("client");
                    if let Some(m) = w.get("tools_mode") { assert_eq!(format!("{:?}", p.tools.mode), m.as_str().unwrap(), "{name}"); }
                    if let Some(m) = w.get("additional_tools") { assert_eq!(format!("{:?}", p.tools.additional_tools), m.as_str().unwrap(), "{name}"); }
                    if let Some(u) = w.get("user_agent") { assert_eq!(p.matcher.user_agent, ids(u), "{name}"); }
                }
                if let Some(w) = c.get("then_level") {
                    let p = t.get(w["client"].as_str().unwrap()).expect("client");
                    assert_eq!(format!("{:?}", p.level), w["level"].as_str().unwrap(), "{name}");
                    assert!(!p.matcher.routes.is_empty(), "{name}: override lost the built-in match");
                }
            }
            Err(a) => {
                assert!(!c["ok"].as_bool().unwrap(), "{name}: refused {:?}", a.issues);
                assert!(!a.ok, "{name}");
                assert_eq!(a.digest, base.digest(), "{name}: a refused load reports the previous digest");
                let got: Vec<&str> = a.issues.iter().map(|i| i.code).collect();
                for want in c["codes"].as_array().unwrap() {
                    assert!(got.contains(&want.as_str().unwrap()), "{name}: {got:?}");
                }
            }
        }
    }
}

#[test]
fn a_refused_file_never_echoes_its_content() {
    let base = Table::builtin();
    let a = base.with_operator(r#"{"clients":{"codex":{"api_key":"sk-supersecretvalue1234567890"}}}"#).unwrap_err();
    let json = a.to_json();
    assert!(!json.contains("supersecret") && !json.contains("sk-"), "{json}");
    assert!(json.contains("secret_in_profile"));
}

#[test]
fn builtin_table_values() {
    let t = Table::builtin();
    let cc = t.get("claude_code").unwrap();
    assert_eq!(cc.matcher.routes, vec!["/v1/messages"]);
    assert_eq!(cc.matcher.user_agent, vec!["claude-cli"]);
    assert_eq!(cc.level, Level::O2); // what the proxy configures today for Claude Code (proxy/cc_proxy.py)
    assert_eq!(cc.upstream.as_deref(), Some("anthropic"));
    assert_eq!(cc.auth.as_deref(), Some("passthrough"));  // what the proxy has always done for Claude Code
    assert_eq!(cc.tools.mode, ToolMode::Gate);
    assert!(cc.content_storage && cc.debug_logs);
    assert_eq!(cc.prompt_scoring, Scoring::Workspace);
    let cx = t.get("codex").unwrap();
    assert_eq!(cx.matcher.routes, vec!["/v1/responses"]);
    assert_eq!(cx.matcher.user_agent, vec!["codex"]);
    assert_eq!(cx.level, Level::O1); // the tool-output cut without folds (O0 before revision 9)
    assert_eq!(cx.upstream.as_deref(), Some("openai"));
    assert_eq!(cx.auth.as_deref(), Some("passthrough"));
    assert_eq!((cx.tools.mode, cx.tools.additional_tools), (ToolMode::Gate, ToolMode::Gate));
    assert!(cx.content_storage && cx.debug_logs);
    assert_eq!(cx.prompt_scoring, Scoring::Workspace);
    let es = t.get(clients::EMBEDDED_SDK).unwrap();
    assert!(es.matcher.routes.is_empty() && es.matcher.user_agent.is_empty()); // chosen by name only
    assert_eq!(es.level, Level::O1);
    assert_eq!((es.upstream.as_deref(), es.auth.as_deref()), (None, None));
    assert_eq!((es.tools.mode, es.tools.additional_tools), (ToolMode::Gate, ToolMode::Gate));
    assert!(es.tools.allow.is_empty());
    assert_eq!(es.mcp.mode, McpMode::Deny);
    assert_eq!((es.agents.reach, es.agents.peers.reach, es.agents.max_depth), (Reach::None, Reach::None, 0));
    assert!(es.content_storage && es.debug_logs);
    assert_eq!(es.prompt_scoring, Scoring::Workspace);
    assert_eq!(es.unknown_items_effective(), "refuse");
    assert_eq!(clients::builtin_label(clients::EMBEDDED_SDK), Some("Embedded SDK"));
    assert_eq!(clients::field_options()["builtin_labels"]["embedded_sdk"], "Embedded SDK");
    let ids: Vec<&str> = t.profiles().iter().map(|p| p.id.as_str()).collect();
    assert_eq!(ids, ["claude_code", "codex", "embedded_sdk"]);
    let d = t.default_profile();
    assert_eq!(d.level, Level::O1);
    assert!(!d.content_storage && !d.debug_logs);
    assert_eq!(d.prompt_scoring, Scoring::Off);
    assert_eq!(d.tools.mode, ToolMode::DenyAll);
    assert_eq!(d.mcp.mode, McpMode::Deny);
    assert_eq!(d.agents.reach, Reach::None);
    assert_eq!(d.agents.peers.reach, Reach::None);
    assert_eq!(d.agents.max_depth, 0);
    assert_eq!(d.upstream, None);
    assert!(!t.has_operator_default());
    assert!(t.digest().starts_with("sha256:") && t.digest().len() == 7 + 64);
}

#[test]
fn digest_ignores_file_order_and_tracks_content() {
    let base = Table::builtin();
    let a = r#"{"clients":{"x1":{"level":"O1"},"x2":{"level":"O2"}}}"#;
    let b = r#"{"clients":{"x2":{"level":"O2"},"x1":{"level":"O1"}}}"#;
    let (ta, _) = base.with_operator(a).unwrap();
    let (tb, _) = base.with_operator(b).unwrap();
    assert_eq!(ta.digest(), tb.digest());
    assert_ne!(ta.digest(), base.digest());
}

#[test]
fn operator_default_replaces_the_builtin_default() {
    let (t, a) = Table::builtin().with_operator(r#"{"default_client":{"level":"O1","upstream":"anthropic"}}"#).unwrap();
    assert!(a.default_overridden && t.has_operator_default());
    assert_eq!(t.default_profile().level, Level::O1);
    assert_eq!(t.default_profile().upstream.as_deref(), Some("anthropic"));
    assert_eq!(t.default_profile().tools.mode, ToolMode::DenyAll); // omitted fields stay safe
}

static GLOBAL: Mutex<()> = Mutex::new(());

#[test]
fn global_load_keeps_the_previous_table_when_refused() {
    let _g = GLOBAL.lock().unwrap_or_else(|e| e.into_inner());
    clients::reset();
    let builtin = clients::active().digest();
    let a = clients::load(r#"{"clients":{"zed":{"level":"O1"}}}"#);
    assert!(a.ok, "{:?}", a.issues);
    let loaded = clients::active().digest();
    assert_ne!(loaded, builtin);
    assert!(clients::active().get("zed").is_some());
    let bad = clients::load(r#"{"clients":{"zed":{"level":"O9"}}}"#);
    assert!(!bad.ok);
    assert_eq!(clients::active().digest(), loaded, "refused load changed the active table");
    assert_eq!(bad.digest, loaded);
    assert!(clients::active().get("zed").is_some());
    clients::reset();
    assert_eq!(clients::active().digest(), builtin);
    assert!(clients::active().get("zed").is_none());
}

// ---- resolve and narrow ----

fn table_of(c: &Value) -> Table {
    match c.get("table") {
        Some(t) => Table::builtin().with_operator(&t.to_string()).unwrap_or_else(|a| panic!("{}: table refused {:?}", c["name"], a.issues)).0,
        None => Table::builtin(),
    }
}

fn reach_of(s: &str) -> Reach {
    match s {
        "none" => Reach::None,
        "listed" => Reach::Listed,
        "all" => Reach::All,
        o => panic!("bad reach {o}"),
    }
}

fn ceiling_of(v: &Value) -> Ceiling {
    Ceiling {
        allow_content_storage: v["allow_content_storage"].as_bool().unwrap(),
        allow_prompt_scoring: v["allow_prompt_scoring"].as_bool().unwrap(),
        allow_mcp: v["allow_mcp"].as_bool().unwrap(),
        max_reach: reach_of(v["max_reach"].as_str().unwrap()),
        max_depth: v["max_depth"].as_u64().unwrap() as u8,
    }
}

#[test]
fn resolve_matches_the_fixture() {
    let f = fixture();
    let cases = f["resolve"].as_array().unwrap();
    assert!(cases.len() >= 20);
    for c in cases {
        let name = c["name"].as_str().unwrap();
        let t = table_of(c);
        let req = RequestInfo { route: c["route"].as_str().unwrap(), user_agent: c["ua"].as_str().unwrap(), explicit_client: c.get("explicit").and_then(|x| x.as_str()) };
        let r = t.resolve(&req);
        assert_eq!(r.client, c["client"].as_str().unwrap(), "{name}");
        assert_eq!(format!("{:?}", r.matched_by), c["matched_by"].as_str().unwrap(), "{name}");
        if r.matched_by == MatchedBy::Default {
            assert_eq!(&r.profile, t.default_profile(), "{name}");
        } else {
            assert_eq!(&r.profile, t.get(&r.client).unwrap(), "{name}");
        }
        if let Some(l) = c.get("profile_level") { assert_eq!(format!("{:?}", r.profile.level), l.as_str().unwrap(), "{name}"); }
    }
}

#[test]
fn narrow_matches_the_fixture() {
    let f = fixture();
    let cases = f["narrow"].as_array().unwrap();
    assert!(cases.len() >= 10);
    for c in cases {
        let name = c["name"].as_str().unwrap();
        let t = table_of(c);
        let id = c["profile"].as_str().unwrap();
        let p = if id == "default" { t.default_profile() } else { t.get(id).expect("profile") };
        let n = narrow(p, &ceiling_of(&c["ceiling"]));
        let e = &c["expect"];
        const KNOWN: &[&str] = &["content_storage", "prompt_scoring", "mcp_mode", "mcp_servers", "agents_reach", "peers_reach", "max_depth"];
        assert!(!e.as_object().unwrap().is_empty(), "{name}: empty expect");
        for k in e.as_object().unwrap().keys() { assert!(KNOWN.contains(&k.as_str()), "{name}: unknown expect key {k}"); }
        if let Some(x) = e.get("content_storage") { assert_eq!(n.content_storage, x.as_bool().unwrap(), "{name}"); }
        if let Some(x) = e.get("prompt_scoring") { assert_eq!(format!("{:?}", n.prompt_scoring), x.as_str().unwrap(), "{name}"); }
        if let Some(x) = e.get("mcp_mode") { assert_eq!(format!("{:?}", n.mcp.mode), x.as_str().unwrap(), "{name}"); }
        if let Some(x) = e.get("mcp_servers") { assert_eq!(n.mcp.servers, ids(x), "{name}"); }
        if let Some(x) = e.get("agents_reach") { assert_eq!(format!("{:?}", n.agents.reach), x.as_str().unwrap(), "{name}"); }
        if let Some(x) = e.get("peers_reach") { assert_eq!(format!("{:?}", n.agents.peers.reach), x.as_str().unwrap(), "{name}"); }
        if let Some(x) = e.get("max_depth") { assert_eq!(n.agents.max_depth as u64, x.as_u64().unwrap(), "{name}"); }
    }
}

#[test]
fn real_agent_strings_resolve_and_are_not_secret_shaped() {
    let t = Table::builtin();
    let cc = t.resolve(&RequestInfo { route: "/v1/messages", user_agent: "claude-cli/2.1.0 (external, cli)", explicit_client: None });
    assert_eq!((cc.client.as_str(), cc.matched_by), ("claude_code", MatchedBy::UserAgent));
    let cx = t.resolve(&RequestInfo { route: "/v1/responses", user_agent: "codex_cli_rs/0.46.0", explicit_client: None });
    assert_eq!((cx.client.as_str(), cx.matched_by), ("codex", MatchedBy::UserAgent));
    // a 31 character alphanumeric token is below the secret-shaped threshold, 32 is refused
    let ok = format!(r#"{{"clients":{{"long":{{"match":{{"routes":["/v1/x"],"user_agent":["{}"]}}}}}}}}"#, "a".repeat(31));
    assert!(Table::builtin().with_operator(&ok).is_ok());
    let bad = format!(r#"{{"clients":{{"long":{{"match":{{"routes":["/v1/x"],"user_agent":["{}"]}}}}}}}}"#, "a".repeat(32));
    assert!(Table::builtin().with_operator(&bad).is_err());
}

fn rank_scoring(s: Scoring) -> u8 { match s { Scoring::Off => 0, Scoring::Workspace => 1, Scoring::On => 2 } }

#[test]
fn narrowing_never_raises_any_field() {
    let t = Table::builtin();
    let (wide, _) = t.with_operator(r#"{"clients":{"wide":{"content_storage":true,"debug_logs":true,"prompt_scoring":"on","mcp":{"mode":"allow_listed","servers":["fs"]},"agents":{"reach":"all","may_call":["a"],"peers":{"reach":"all"},"max_depth":3}}}}"#).unwrap();
    let mut profiles: Vec<ClientProfile> = wide.profiles().to_vec();
    profiles.push(wide.default_profile().clone());
    let mut n = 0;
    for p in &profiles {
        for bits in 0u8..8 {
            for reach in [Reach::None, Reach::Listed, Reach::All] {
                for depth in 0u8..=3 {
                    let c = Ceiling { allow_content_storage: bits & 1 != 0, allow_prompt_scoring: bits & 2 != 0, allow_mcp: bits & 4 != 0, max_reach: reach, max_depth: depth };
                    let q = narrow(p, &c);
                    n += 1;
                    assert!(!q.content_storage || p.content_storage);
                    assert!(!q.content_storage || c.allow_content_storage);
                    assert!(rank_scoring(q.prompt_scoring) <= rank_scoring(p.prompt_scoring));
                    if !c.allow_prompt_scoring { assert_eq!(q.prompt_scoring, Scoring::Off); }
                    assert!(q.mcp.mode == McpMode::Deny || (p.mcp.mode == McpMode::AllowListed && c.allow_mcp));
                    assert!(q.mcp.servers.iter().all(|s| p.mcp.servers.contains(s)));
                    assert!(q.agents.reach <= p.agents.reach && q.agents.reach <= reach);
                    assert!(q.agents.peers.reach <= p.agents.peers.reach && q.agents.peers.reach <= reach);
                    assert!(q.agents.max_depth <= p.agents.max_depth && q.agents.max_depth <= depth);
                    assert!(!q.debug_logs || p.debug_logs);
                    // everything else is carried unchanged
                    assert_eq!((&q.id, q.level, q.upstream.as_ref(), q.auth.as_ref(), &q.tools, &q.matcher), (&p.id, p.level, p.upstream.as_ref(), p.auth.as_ref(), &p.tools, &p.matcher));
                    // idempotent
                    assert_eq!(narrow(&q, &c), q);
                }
            }
        }
    }
    assert_eq!(n, profiles.len() * 8 * 3 * 4);
}

// ---- protection (client-profile level) ----

fn load_one(text: &str) -> Result<Table, Vec<String>> {
    Table::builtin().with_operator(text).map(|(t, _)| t).map_err(|a| a.issues.iter().map(|i| i.code.to_string()).collect())
}

#[test]
fn protection_is_parsed_and_only_set_fields_show() {
    let t = load_one(r#"{"clients":{"codex":{"protection":{"content_storage":"off","privacy_mode":"sealed"}}}}"#).expect("accepted");
    let p = t.get("codex").unwrap();
    assert_eq!(p.protection.content_storage.as_deref(), Some("off"));
    assert_eq!(p.protection.privacy_mode.as_deref(), Some("sealed"));
    assert_eq!(p.protection.debug_logs, None);
    let lv = p.protection_levels();
    assert_eq!((lv.privacy_mode.as_deref(), lv.content_storage.as_deref(), lv.debug_logs.as_deref()), (Some("sealed"), Some("off"), None));
    // the other built-in is untouched and sets no level (its booleans allow)
    let c = t.get("claude_code").unwrap().protection_levels();
    assert_eq!((c.privacy_mode, c.content_storage, c.debug_logs), (None, None, None));
}

#[test]
fn builtin_digest_is_unchanged_by_the_new_field() {
    // an empty protection object serialises to nothing: a file that only names it changes no digest
    let a = Table::builtin().digest();
    let t = load_one(r#"{"clients":{"codex":{"protection":{}}}}"#).expect("accepted");
    assert_eq!(t.digest(), a);
    let t = load_one(r#"{"clients":{"codex":{"protection":{"content_storage":null}}}}"#).expect("accepted");
    assert_eq!(t.digest(), a);
    let t = load_one(r#"{"clients":{"codex":{"protection":{"debug_logs":"off"}}}}"#).expect("accepted");
    assert_ne!(t.digest(), a);
}

#[test]
fn a_boolean_off_and_a_protection_off_both_tighten() {
    let t = load_one(r#"{"clients":{"codex":{"content_storage":false,"debug_logs":true,"protection":{"debug_logs":"off"}}}}"#).unwrap();
    let lv = t.get("codex").unwrap().protection_levels();
    assert_eq!((lv.content_storage.as_deref(), lv.debug_logs.as_deref()), (Some("off"), Some("off")));
    // the unknown-client default stores nothing: that is a level too
    let d = t.default_profile().protection_levels();
    assert_eq!((d.content_storage.as_deref(), d.debug_logs.as_deref()), (Some("off"), Some("off")));
}

#[test]
fn protection_null_returns_a_field_to_inherit() {
    let t = load_one(r#"{"clients":{"codex":{"protection":{"content_storage":null,"debug_logs":"off"}}}}"#).unwrap();
    let p = t.get("codex").unwrap();
    assert_eq!((p.protection.content_storage.as_deref(), p.protection.debug_logs.as_deref()), (None, Some("off")));
}

#[test]
fn protection_refuses_bad_values_unknown_and_control_fields() {
    for (body, code) in [
        (r#"{"privacy_mode":"strict"}"#, "bad_protection"),
        (r#"{"content_storage":true}"#, "bad_protection"),
        (r#"{"debug_logs":"OFF"}"#, "bad_protection"),
        (r#"{"privacy_mode":1}"#, "bad_protection"),
        (r#"{"retention_days":3}"#, "unknown_field"),
        (r#"{"scan_off":true}"#, "control_disable_attempt"),
        (r#"{"api_key":"abc"}"#, "secret_in_profile"),
        (r#"{"encryption_key":"abc"}"#, "unknown_field"),
    ] {
        let text = format!(r#"{{"clients":{{"mybot":{{"match":{{"routes":["/v1/x"]}},"protection":{body}}}}}}}"#);
        let issues = load_one(&text).expect_err(body);
        assert!(issues.iter().any(|c| c == code), "{body}: {issues:?}");
    }
    let issues = load_one(r#"{"clients":{"mybot":{"match":{"routes":["/v1/x"]},"protection":"sealed"}}}"#).expect_err("not an object");
    assert!(issues.iter().any(|c| c == "bad_type"));
    // a refused file changes nothing: the built-in digest is reported, and no value is echoed
    let a = Table::builtin().with_operator(r#"{"clients":{"codex":{"protection":{"privacy_mode":"zzz"}}}}"#).unwrap_err();
    assert_eq!(a.digest, Table::builtin().digest());
    assert!(!a.to_json().contains("zzz"));
}

#[test]
fn protection_levels_appear_in_the_table_json_without_entering_the_digest() {
    let t = load_one(r#"{"clients":{"codex":{"protection":{"content_storage":"off"}}}}"#).unwrap();
    let j = t.to_json();
    assert_eq!(j["clients"]["codex"]["protection_levels"]["content_storage"], "off");
    assert_eq!(j["clients"]["codex"]["protection"]["content_storage"], "off");
    assert_eq!(j["default_client"]["protection_levels"]["content_storage"], "off");
    assert!(j["clients"]["claude_code"].get("protection").is_none());
}

#[test]
fn narrow_carries_protection_unchanged() {
    let t = load_one(r#"{"clients":{"codex":{"protection":{"privacy_mode":"encrypted"}}}}"#).unwrap();
    let p = t.get("codex").unwrap();
    let c = Ceiling { allow_content_storage: false, allow_prompt_scoring: false, allow_mcp: false, max_reach: Reach::None, max_depth: 0 };
    let q = narrow(p, &c);
    assert_eq!(q.protection, p.protection);
    assert_eq!(q.protection_levels().content_storage.as_deref(), Some("off"));
}

// ---- workflow capture (auto workflow capture, slice 2) ----

#[test]
fn workflow_capture_is_off_by_default_and_parsed_per_profile() {
    let t = Table::builtin();
    for p in t.profiles() {
        assert_eq!(p.protection.workflow_capture, None, "built-ins never capture");
        assert_eq!(p.protection_levels().workflow_capture, None);
    }
    let t = load_one(r#"{"clients":{"codex":{"protection":{"workflow_capture":"metadata"}},"claude_code":{"protection":{"workflow_capture":"content"}}}}"#).expect("accepted");
    assert_eq!(t.get("codex").unwrap().protection_levels().workflow_capture.as_deref(), Some("metadata"));
    assert_eq!(t.get("claude_code").unwrap().protection_levels().workflow_capture.as_deref(), Some("content"));
    // an explicit off is the same as unset: no level, no digest change in the levels JSON
    let t = load_one(r#"{"clients":{"codex":{"protection":{"workflow_capture":"off"}}}}"#).expect("accepted");
    assert_eq!(t.get("codex").unwrap().protection_levels().workflow_capture, None);
}

#[test]
fn workflow_capture_refuses_bad_values_and_content_on_a_sealed_profile() {
    assert_eq!(load_one(r#"{"clients":{"codex":{"protection":{"workflow_capture":"all"}}}}"#).unwrap_err(), vec!["bad_protection"]);
    assert_eq!(load_one(r#"{"clients":{"codex":{"protection":{"workflow_capture":true}}}}"#).unwrap_err(), vec!["bad_protection"]);
    assert_eq!(
        load_one(r#"{"clients":{"codex":{"protection":{"privacy_mode":"sealed","workflow_capture":"content"}}}}"#).unwrap_err(),
        vec!["capture_content_sealed"]
    );
    assert!(load_one(r#"{"clients":{"codex":{"protection":{"privacy_mode":"sealed","workflow_capture":"metadata"}}}}"#).is_ok());
}

#[test]
fn a_ceiling_without_content_storage_lowers_content_capture_to_metadata() {
    let t = load_one(r#"{"clients":{"codex":{"protection":{"workflow_capture":"content"}}}}"#).unwrap();
    let p = t.get("codex").unwrap();
    let c = Ceiling { allow_content_storage: false, allow_prompt_scoring: true, allow_mcp: true, max_reach: Reach::All, max_depth: 4 };
    assert_eq!(narrow(p, &c).protection.workflow_capture.as_deref(), Some("metadata"));
}
