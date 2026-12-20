use super::*;

fn guard() -> std::sync::MutexGuard<'static, ()> {
    let g = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    reset();
    providers::reset();
    g
}

#[test]
fn zero_config_changes_nothing() {
    let _g = guard();
    assert!(!is_configured());
    for e in all_entries() {
        assert!(decide(&e.id).enabled, "{}", e.id);
        assert_eq!(decide(&e.id).level, "default");
    }
    assert!(check_provider_target("https://api.deepseek.com/v1").is_none());
    assert!(check_framework("crewai").is_none());
    assert!(check_gateway("a2a").is_none());
    assert!(excluded_passes().is_empty());
}

#[test]
fn the_registry_is_generated_from_the_code() {
    let _g = guard();
    let ids: BTreeSet<String> = all_entries().into_iter().map(|e| e.id).collect();
    // one per provider profile in the table, so a new profile shows up by itself
    for (p, _) in providers::active().rows() {
        assert!(ids.contains(&format!("provider:{}", p.id)), "{}", p.id);
    }
    assert!(providers::active().len() >= 15);
    for f in ["langchain", "openai-agents", "claude-agent", "ai-sdk", "strands", "crewai", "autogen", "adk", "semantic-kernel"] {
        assert!(ids.contains(&format!("framework:{f}")), "{f}");
    }
    for id in ["protocol:mcp", "protocol:a2a", "gateway:mcp", "gateway:a2a", "gateway:portkey", "gateway:litellm", "provider:local", "ui:topology", "pass:semantic"] {
        assert!(ids.contains(id), "{id}");
    }
    for k in KINDS.iter().filter(|k| **k != "plugin") {
        assert!(ids.iter().any(|i| i.starts_with(&format!("{k}:"))), "{k}");
    }
    for e in all_entries() {
        assert!(parse_pattern(&e.id).is_ok(), "{}", e.id);
    }
    // a new provider row appears with no change here
    let a = providers::load(r#"{"schema":"cc.providers/1","profiles":[{"id":"acme","family":"openai_chat","hosts":["llm.acme.corp"],"auth":{"kind":"bearer"},"usage":{"input":["prompt_tokens"],"output":["completion_tokens"]}}]}"#);
    assert!(a.ok);
    assert!(all_entries().iter().any(|e| e.id == "provider:acme"));
}

#[test]
fn the_dashboard_pages_match_the_apps_routes() {
    let app = std::fs::read_to_string(concat!(env!("CARGO_MANIFEST_DIR"), "/../../dashboard/src/App.jsx")).expect("App.jsx").replace("\r\n", "\n");
    let start = app.find("const PAGE_ROUTES = [").expect("PAGE_ROUTES");
    let end = start + app[start..].find("\n]\n").expect("end");
    let mut rest = &app[start..end];
    let mut segs: BTreeSet<String> = BTreeSet::new();
    while let Some(i) = rest.find("['") {
        let tail = &rest[i + 2..];
        let close = tail.find('\'').unwrap();
        let seg = tail[..close].split('/').next().unwrap().to_string();
        if !seg.starts_with(':') && !seg.is_empty() {
            segs.insert(seg);
        }
        rest = &tail[close..];
    }
    // routes that only redirect, or are classic duplicates or detail pages, are not separate pages
    // `cost` and `settings` are consolidation hub roots: their tabs carry the old page ids (budget, compression, ...;
    // capabilities.HUB_TABS in python), so the root segment is not a page id of its own; `offline-eval` is the same (its tabs keep ui:evaluation, ui:datasets, ui:ab-tests, ui:ab-compare)
    let aliases = ["context-analytics", "agent-run", "handoffs", "trace", "classic", "span", "cost", "settings", "offline-eval", "context-catalog-preview"];
    let routes: BTreeSet<String> = segs.into_iter().filter(|s| !aliases.contains(&s.as_str())).collect();
    let known: BTreeSet<String> = ui_pages().into_iter().map(str::to_string).collect();
    assert_eq!(routes, known, "ui ids and PAGE_ROUTES differ");
}

#[test]
fn every_pass_of_the_schedule_is_registered() {
    for n in ["whitespace_norm", "structured_compact", "exact_dedup", "cross_source_dedup", "log_collapse", "code_dedup",
              "repetition_collapse", "near_dedup", "relevance_scorer", "locality_reorder", "slot_frame", "prose_compact",
              "textrank", "semantic", "structural_summary", "url_shortener"] {
        assert!(pass_names().contains(&n), "{n}");
    }
}

#[test]
fn explain_names_the_deciding_level_for_every_id() {
    let _g = guard();
    let a = set_levels(r#"{"install":{"exclude":["provider:deepseek"],"preset":"full"},"org":{"exclude":["ui:rogue","framework:crewai"]},"workspace":{"only":["gateway:mcp"]}}"#);
    assert!(a.ok, "{a:?}");
    let all = all_entries();
    for e in &all {
        let v: Value = serde_json::from_str(&explain_json(&e.id)).unwrap();
        let level = v["level"].as_str().unwrap();
        assert!(["default", "install", "org", "workspace"].contains(&level), "{} -> {level}", e.id);
        assert!(v["why"].as_str().unwrap().contains(&e.id));
        assert_eq!(v["known"], true);
    }
    let v: Value = serde_json::from_str(&explain_json("provider:deepseek")).unwrap();
    assert_eq!((v["enabled"].clone(), v["level"].as_str(), v["rule"].as_str()), (json!(false), Some("install"), Some("exclude")));
    let v: Value = serde_json::from_str(&explain_json("gateway:a2a")).unwrap();
    assert_eq!((v["enabled"].clone(), v["level"].as_str(), v["rule"].as_str()), (json!(false), Some("workspace"), Some("only")));
    let v: Value = serde_json::from_str(&explain_json("gateway:mcp")).unwrap();
    assert_eq!((v["enabled"].clone(), v["level"].as_str(), v["rule"].as_str()), (json!(true), Some("workspace"), Some("only")));
    let v: Value = serde_json::from_str(&explain_json("provider:nobody")).unwrap();
    assert_eq!(v["known"], false);
    assert!(v["level"].is_string());
}

#[test]
fn a_refused_offer_keeps_the_previous_good_set() {
    let _g = guard();
    assert!(load("install", "exclude: [provider:xai]").ok);
    assert!(!decide("provider:xai").enabled);
    let bad = load("install", "exclude: [provider:groq, control:scan]");
    assert!(!bad.ok);
    assert_eq!(bad.issues[0].code, "control_not_configurable");
    assert!(!decide("provider:xai").enabled, "the good set stays in force");
    assert!(decide("provider:groq").enabled, "nothing of the bad offer applied");
    let text = bad.to_json();
    assert!(!text.contains("scan") && !text.contains("groq"), "{text}");
    let re = load("org", "include: [provider:xai]");
    assert!(!re.ok && re.issues[0].code == "readd_refused");
    assert!(!decide("provider:xai").enabled);
    assert_eq!(last_audit().unwrap(), re);
}

#[test]
fn an_exclude_is_honoured_at_every_level_and_not_re_addable() {
    let _g = guard();
    for (level, other) in [("install", "org"), ("org", "workspace"), ("install", "workspace")] {
        reset();
        assert!(load(level, "exclude: [provider:mistral]").ok);
        let d = decide("provider:mistral");
        assert!(!d.enabled && d.level == level && d.rule == "exclude");
        assert!(!load(other, "include: [provider:mistral]").ok);
        assert!(!load(other, "only: [provider:mistral]").ok);
        assert!(load(other, "include: [provider:*]").ok);
        assert!(!decide("provider:mistral").enabled);
        assert_eq!(decide("provider:mistral").level, level);
    }
}

#[test]
fn an_only_list_refuses_unnamed_providers() {
    let _g = guard();
    assert!(load("install", "only: [provider:anthropic, provider:openai]").ok);
    assert!(check_provider_target("https://api.anthropic.com").is_none());
    assert!(check_provider_target("https://api.openai.com/v1").is_none());
    for t in ["https://api.deepseek.com", "https://api.groq.com/openai/v1", "http://127.0.0.1:9999", "http://localhost:11434"] {
        let r = check_provider_target(t).unwrap_or_else(|| panic!("{t} must be refused"));
        assert_eq!(r.code, "provider_excluded");
        assert_eq!(r.level, "install");
        assert_eq!(r.rule, "only");
    }
    // a host the table does not list: the profile registry's own refusal, not ours
    assert!(check_provider_target("https://evil.example.net").is_none());
    assert!(providers::check_target("https://evil.example.net").is_some());
}

#[test]
fn a_provider_added_by_data_is_a_capability_and_can_be_excluded() {
    let _g = guard();
    assert!(providers::load(r#"{"schema":"cc.providers/1","profiles":[{"id":"fake","family":"openai_chat","hosts":["127.0.0.1:4555"],"auth":{"kind":"bearer"},"usage":{"input":["prompt_tokens"],"output":["completion_tokens"]}}]}"#).ok);
    assert_eq!(provider_id_of("http://127.0.0.1:4555/v1").as_deref(), Some("provider:fake"));
    assert_eq!(provider_id_of("http://127.0.0.1:9/v1").as_deref(), Some("provider:local"));
    assert!(load("install", "exclude: [provider:fake]").ok);
    assert!(check_provider_target("http://127.0.0.1:4555/v1").is_some());
    assert!(check_provider_target("http://127.0.0.1:9/v1").is_none());
}

#[test]
fn gateways_protocols_frameworks_and_passes_refuse() {
    let _g = guard();
    assert!(load("install", "exclude: [gateway:a2a, protocol:mcp, framework:crewai, pass:semantic, pass:textrank, ui:topology, connector:databricks]").ok);
    assert_eq!(check_gateway("a2a").unwrap().code, "capability_excluded");
    // excluding a protocol closes the gateway of the same name
    assert_eq!(check_gateway("mcp").unwrap().capability, "protocol:mcp");
    assert!(check_gateway("litellm").is_none());
    assert_eq!(check_framework("crewai").unwrap().capability, "framework:crewai");
    assert_eq!(check_framework("langchain-js"), None);
    assert!(load("workspace", "exclude: [framework:langchain]").ok);
    assert_eq!(check_framework("langchain-js").unwrap().level, "workspace");
    assert_eq!(check_framework("claude-agent-ts"), None);
    let mut p = excluded_passes();
    p.sort();
    assert_eq!(p, vec!["semantic".to_string(), "textrank".to_string()]);
    assert!(check_ui("topology").is_some());
    assert!(check_ui("runs").is_none());
    assert!(check_ui("not-a-page").is_none());
    assert!(check_connector("databricks").is_some());
}

#[test]
fn files_and_the_provider_file_key_feed_the_install_level() {
    let _g = guard();
    let dir = std::env::temp_dir().join(format!("cc-caps-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let f = dir.join("caps.yaml");
    std::fs::write(&f, "capabilities:\n  exclude: [provider:xai]\n").unwrap();
    assert!(load_file("install", f.to_str().unwrap()).ok);
    assert!(!decide("provider:xai").enabled);
    // the key inside a providers file is accepted by the provider loader (it is not an unknown field)
    let pf = r#"{"schema":"cc.providers/1","profiles":[],"capabilities":{"exclude":["provider:groq"]}}"#;
    assert!(providers::load(pf).ok);
    assert!(load("install", pf).ok);
    assert!(!decide("provider:groq").enabled && decide("provider:xai").enabled);
    assert_eq!(load_file("install", dir.join("missing.yaml").to_str().unwrap()).issues[0].code, "file_unreadable");
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn a_plugin_is_a_capability_and_cannot_carry_a_control_or_a_verdict() {
    let _g = guard();
    let ok = register_plugin(r#"{"name":"acme","version":"1.0","capabilities":[{"id":"connector:acme","title":"Acme"},"ui:acme-board","pass:acme_squeeze"]}"#);
    assert!(ok.ok, "{ok:?}");
    let ids: BTreeSet<String> = all_entries().into_iter().map(|e| e.id).collect();
    for i in ["plugin:acme", "connector:acme", "ui:acme-board", "pass:acme_squeeze"] {
        assert!(ids.contains(i), "{i}");
    }
    assert!(decide("connector:acme").enabled);
    assert!(load("install", "exclude: [plugin:acme]").ok);
    let d = decide("connector:acme");
    assert!(!d.enabled && d.rule == "plugin" && d.level == "install" && d.pattern.as_deref() == Some("plugin:acme"));
    assert!(check("plugin:acme").is_some());
    for (m, code) in [
        (r#"{"name":"x1","capabilities":["control:scan"]}"#, "control_not_configurable"),
        (r#"{"name":"x1","capabilities":["pass:scan"]}"#, "control_not_configurable"),
        (r#"{"name":"scan","capabilities":[]}"#, "control_not_configurable"),
        (r#"{"name":"x1","verdict":"allow"}"#, "control_not_configurable"),
        (r#"{"name":"x1","rules":[]}"#, "unknown_field"),
        (r#"{"name":"x1","capabilities":[{"id":"ui:x1","guard":false}]}"#, "control_not_configurable"),
        (r#"{"name":"x1","capabilities":["provider:x1"]}"#, "kind_not_allowed"),
        (r#"{"name":"x1","capabilities":["plugin:other"]}"#, "kind_not_allowed"),
        (r#"{"name":"x1","capabilities":["gateway:mcp"]}"#, "id_collision"),
        (r#"{"name":"x1","capabilities":["connector:acme"]}"#, "id_collision"),
        (r#"{"name":"x1","capabilities":["ui:*"]}"#, "invalid_pattern"),
        (r#"{"name":"Bad Name"}"#, "invalid_pattern"),
        ("not json", "unparseable"),
    ] {
        let a = register_plugin(m);
        assert!(!a.ok && a.issues.iter().any(|i| i.code == code), "{m}: {a:?}");
    }
    assert!(!all_entries().iter().any(|e| e.id.contains("x1")));
}

const NEW_IDS: &[&str] = &[
    "feature:compression-shadow", "feature:stale-truncate", "feature:cache-guard", "feature:quality-monitor",
    "feature:anomaly-detector", "feature:run-eta", "feature:data-sources", "feature:path-label",
    "ui:incidents", "ui:connect", "ui:sources", "ui:debug-setup", "ui:tool-decisions", "ui:attachments", "ui:approvals", "ui:compression-reach",
];

#[test]
fn the_optional_features_are_registered_once_and_on_by_default() {
    let _g = guard();
    let all = all_entries();
    for id in NEW_IDS {
        assert_eq!(all.iter().filter(|e| e.id == *id).count(), 1, "{id}");
        assert!(decide(id).enabled && decide(id).level == "default", "{id}");
    }
    assert!(!all.iter().any(|e| e.id == "gateway:capmesh"));
    // the standard preset keeps them; none is a safety control
    assert!(load("install", "preset: standard").ok);
    for id in NEW_IDS {
        assert!(decide(id).enabled, "{id}");
    }
    for id in NEW_IDS {
        assert!(!is_control_name(id.split_once(':').unwrap().1), "{id}");
    }
}

#[test]
fn excluding_a_feature_is_checked_by_name_and_a_lower_level_cannot_re_add_it() {
    let _g = guard();
    assert!(check_feature("cache-guard").is_none() && check_ui("connect").is_none());
    assert!(load("org", "exclude: [feature:cache-guard, ui:connect, ui:compression-reach]").ok);
    let r = check_feature("cache-guard").unwrap();
    assert_eq!((r.code, r.capability.as_str(), r.level), ("capability_excluded", "feature:cache-guard", "org"));
    assert!(check_ui("connect").is_some() && check_ui("compression-reach").is_some());
    assert!(check_feature("stale-truncate").is_none() && check_feature("not-a-feature").is_none());
    // a workspace cannot undo an org exclude, by an exact include or by an only list
    let a = set_levels(r#"{"org":{"exclude":["feature:cache-guard"]},"workspace":{"include":["feature:cache-guard"]}}"#);
    assert!(!a.ok, "{a:?}");
    assert!(check_feature("cache-guard").is_some());
    let a = set_levels(r#"{"org":{"exclude":["feature:cache-guard"]},"workspace":{"only":["feature:cache-guard"]}}"#);
    assert!(!a.ok, "{a:?}");
}
