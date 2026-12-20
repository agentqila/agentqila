//! Field catalog and export guard: allowlist, levels, kinds, bounded values, pseudonyms.
use cc_telemetry::catalog::{Catalog, Facts, CLASSES, KINDS, LEVELS, SIGNALS};
use cc_telemetry::guard::{bounded_tool, conforms, model_name, ExportGuard};
use serde_json::{json, Map, Value};

const KEY: [u8; 32] = [7u8; 32];
const RID: &str = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e";

fn facts() -> Facts {
    Facts { components: vec!["provider_policy".into(), "forward".into(), "runaway_guard".into(), "secret_guard".into()],
            actions: vec!["passed".into(), "applied".into(), "warned".into(), "blocked".into(), "error".into(), "skipped".into()] }
}

fn guard(level: &str, key: Option<&[u8]>) -> ExportGuard {
    ExportGuard::new(Catalog::new(&facts()), level, key.map(|k| k.to_vec()))
}

fn m(v: Value) -> Map<String, Value> {
    v.as_object().cloned().unwrap()
}

#[test]
fn catalog_is_well_formed() {
    let cat = Catalog::new(&facts());
    let mut seen = std::collections::HashSet::new();
    for f in &cat.fields {
        assert!(seen.insert((f.signal, f.name)), "duplicate {f:?}");
        assert!(SIGNALS.contains(&f.signal) && KINDS.contains(&f.kind) && CLASSES.contains(&f.export_class) && LEVELS.contains(&f.level), "{f:?}");
        assert_eq!(f.kind == "enum" || f.kind == "enum_list", !f.values.is_empty(), "{f:?}");
        assert!(!f.description.is_empty());
        if f.export_class != "local_only" && f.export_class != "restricted" {
            assert_eq!(f.kind == "pseudonym", f.export_class == "pseudonymized", "{f:?}");
        }
    }
    for metric in &cat.metrics {
        for a in &metric.attrs {
            let f = cat.field("metric_attr", a).unwrap_or_else(|| panic!("{} {a}", metric.name));
            assert_ne!(f.export_class, "local_only");
        }
    }
    assert_eq!(cat.field("event", "cc.component").unwrap().values, facts().components);
    assert_eq!(cat.field("metric_attr", "cc.guard.action").unwrap().values.len(), cc_rules::rule::ACTION_NAMES.len());
    assert_eq!(cat.field("log_attr", "cc.guard.trigger").unwrap().values,
               ["before_request", "after_response", "tool_call", "tool_result", "tick"]);
}

#[test]
fn uncatalogued_and_local_only_fields_are_dropped_and_counted() {
    let g = guard("debug", Some(&KEY));
    let out = g.filter("span", &m(json!({"gen_ai.request.model": "claude-opus-5-5", "user.mail": "alice@example.com",
                                         "cc.agent.id": "alice-agent", "enduser.id": "u1"})));
    assert_eq!(Value::Object(out), json!({"gen_ai.request.model": "claude-opus-5-5"}));
    let d = g.take_dropped();
    assert_eq!(d, vec![("span".into(), "cc.agent.id".into(), "local_only".into(), 1),
                       ("span".into(), "enduser.id".into(), "local_only".into(), 1),
                       ("span".into(), "uncatalogued".into(), "uncatalogued".into(), 1)]);
    assert!(!format!("{d:?}").contains("alice") && g.take_dropped().is_empty() && g.dropped_total() == 3);
}

#[test]
fn fields_above_the_level_are_left_out_not_counted() {
    let step = m(json!({"cc.component": "forward", "cc.action": "passed"}));
    let g = guard("info", Some(&KEY));
    assert!(g.filter("event", &step).is_empty() && g.take_dropped().is_empty());
    assert_eq!(guard("debug", Some(&KEY)).filter("event", &step), step);
    assert!(guard("error", Some(&KEY)).filter("span", &m(json!({"cc.client": "claude_code"}))).is_empty());
    assert_eq!(guard("loud", Some(&KEY)).level(), "info");
}

#[test]
fn values_are_checked_against_their_kind() {
    let g = guard("debug", Some(&KEY));
    let out = g.filter("metric_attr", &m(json!({"cc.client": "alice-laptop", "cc.outcome": "ok",
                                                "cc.command_class": "rm -rf /", "cc.tool.outcome": "approved"})));
    assert_eq!(Value::Object(out), json!({"cc.outcome": "ok", "cc.tool.outcome": "approved"}));
    assert!(g.filter("span", &m(json!({"gen_ai.usage.input_tokens": "12", "cc.streamed": 1}))).is_empty());
    assert_eq!(Value::Object(g.filter("span", &m(json!({"gen_ai.usage.input_tokens": 12, "cc.cost.usd": 1, "cc.streamed": true})))),
               json!({"gen_ai.usage.input_tokens": 12, "cc.cost.usd": 1.0, "cc.streamed": true}));
    assert!(g.filter("log_attr", &m(json!({"error.type": "connection to postgresql://u:pw@h failed"}))).is_empty());
    assert!(g.take_dropped().iter().all(|d| d.2 == "kind"));
}

#[test]
fn model_names_tools_and_rules_are_bounded() {
    // Review Focus 5: a fine-tune or private model id never leaves; dated / bracketed variants map to the price key
    assert_eq!(model_name("claude-opus-5-5"), "claude-opus-5-5");
    assert_eq!(model_name("gpt-4.1-mini"), "gpt-4.1-mini");
    assert_eq!(model_name("claude-opus-5-5-20261001"), "claude-opus-5-5");
    assert_eq!(model_name("claude-opus-5-5[1m]"), "claude-opus-5-5");
    assert_eq!(model_name("claude-sonnet-9"), "claude-sonnet");
    for bad in ["acme-secret-finetune", "ft:gpt-4o:acme-corp:secret:abc", "Alice/Private-Model", "claude-opus-acme", "x"] {
        assert_eq!(model_name(bad), "other", "{bad}");
    }
    let g = guard("debug", Some(&KEY));
    assert_eq!(g.filter("metric_attr", &m(json!({"gen_ai.request.model": 42})))["gen_ai.request.model"], "other");
    assert_eq!(bounded_tool("Bash"), "Bash");
    assert_eq!(bounded_tool("mcp__github__get_issue"), "mcp:github");
    assert_eq!(bounded_tool("mcp__Acme Private__x"), "mcp:other");
    assert_eq!(bounded_tool("mcp__x"), "mcp:other");
    assert_eq!(bounded_tool("SomethingNew"), "other");
    assert_eq!(g.filter("metric_attr", &m(json!({"cc.tool": "mcp__github__get_issue"})))["cc.tool"], "other");
    assert_eq!(g.filter("log_attr", &m(json!({"cc.guard.rule": "alice-private-rule"})))["cc.guard.rule"], "custom");
    assert_eq!(g.filter("log_attr", &m(json!({"cc.guard.rule": "builtin.session_usd"})))["cc.guard.rule"], "builtin.session_usd");
}

#[test]
fn pseudonyms_are_the_keyed_hmac_16_hex_stable_and_keyed() {
    // HMAC-SHA256([7; 32], RID)[..16 hex], computed independently (Python hmac); the RFC 4231 vectors are unit
    // tests in src/hmac.rs (the raw HMAC is crate-private).
    let a = guard("info", Some(&KEY)).filter("log_attr", &m(json!({"cc.run.id": RID})))["cc.run.id"].clone();
    let c = guard("info", Some(&[0u8; 32])).filter("log_attr", &m(json!({"cc.run.id": RID})))["cc.run.id"].clone();
    assert_eq!(a, Value::from("371259c2d4b701e2"));
    assert!(a.as_str().unwrap().len() == 16 && a != c);
    assert_eq!(guard("info", Some(&KEY)).pseudonym(RID).as_deref(), Some("371259c2d4b701e2"));
    assert_eq!(guard("info", None).pseudonym(RID), None);
    assert_eq!(guard("info", Some(&[7u8; 16])).pseudonym(RID), None);
}

#[test]
fn without_a_key_pseudonymized_fields_are_dropped_never_sent_in_clear() {
    let g = guard("debug", None);
    let out = g.filter("span", &m(json!({"cc.run.id": RID, "cc.client": "claude_code"})));
    assert_eq!(Value::Object(out), json!({"cc.client": "claude_code"}));
    assert_eq!(g.take_dropped(), vec![("span".into(), "cc.run.id".into(), "no_key".into(), 1)]);
    assert!(!g.pseudonyms_enabled());
}

#[test]
fn conforms_matches_exported_values() {
    let g = guard("debug", Some(&KEY));
    let out = g.filter("log_attr", &m(json!({"cc.run.id": "abc", "cc.tool": "Bash", "cc.tool.gap_ms": 1200})));
    for (k, v) in &out {
        assert!(conforms(&g.catalog, g.catalog.field("log_attr", k).unwrap(), v), "{k}");
    }
    assert!(!conforms(&g.catalog, g.catalog.field("log_attr", "cc.run.id").unwrap(), &json!("abc")));
    assert!(!conforms(&g.catalog, g.catalog.field("log_attr", "cc.tool.name").unwrap(), &json!("Bash")));
}

#[test]
fn catalog_text_has_no_runs_of_spaces() {
    // a missing `\` continuation in a string literal leaves the next line's indentation mid-sentence
    use cc_telemetry::catalog::{log_events, LEVEL_TABLE, NEVER_LEAVES, NOTIFY_CHANNEL, SCOPE};
    let cat = Catalog::new(&facts());
    let mut texts: Vec<String> = Vec::new();
    texts.extend(cat.fields.iter().map(|f| f.description.to_string()));
    texts.extend(cat.metrics.iter().map(|m| m.description.to_string()));
    texts.extend(log_events().iter().map(|e| e.description.to_string()));
    texts.extend(NEVER_LEAVES.iter().chain(NOTIFY_CHANNEL.iter()).map(|s| s.to_string()));
    texts.extend(LEVEL_TABLE.iter().flat_map(|(_, a, b)| [a.to_string(), b.to_string()]));
    texts.push(SCOPE.to_string());
    for t in &texts {
        assert!(!t.contains("  ") && !t.contains('\n'), "runs of spaces: {t:?}");
    }
}

#[test]
fn keys_that_are_not_32_bytes_behave_exactly_like_no_key() {
    // Important 1: an empty or short key is effectively unkeyed, so small ids would be recoverable
    let attrs = m(json!({"cc.run.id": RID, "cc.request.id": 42, "cc.client": "claude_code"}));
    let none = guard("debug", None);
    let want = none.filter("span", &attrs);
    let want_dropped = none.take_dropped();
    assert_eq!(Value::Object(want.clone()), json!({"cc.client": "claude_code"}));
    for len in [0usize, 1, 16, 31, 33, 64] {
        let g = ExportGuard::new(Catalog::new(&facts()), "debug", Some(vec![7u8; len]));
        assert!(!g.pseudonyms_enabled(), "len {len}");
        assert_eq!(g.filter("span", &attrs), want, "len {len}");
        assert_eq!(g.take_dropped(), want_dropped, "len {len}");
    }
    assert!(guard("debug", Some(&KEY)).pseudonyms_enabled());
}

#[test]
fn unlisted_mythos_models_are_other() {
    // no bare claude-mythos alias in the price table, so the family is not in MODEL_FAMILIES
    assert_eq!(model_name("claude-mythos-9"), "other");
    assert_eq!(model_name("claude-mythos-5"), "claude-mythos-5");
    assert!(!cc_telemetry::guard::MODEL_FAMILIES.contains(&"claude-mythos"));
}

#[test]
fn adversarial_values_are_rejected_and_counted() {
    let g = guard("debug", Some(&KEY));
    let big = "a".repeat(10 * 1024);
    let cases: [(&str, &str, Value); 9] = [
        ("span", "cc.client", json!("claude_code\n")),             // enum, trailing newline
        ("resource", "service.name", json!("context-compiler\n")), // slug, trailing newline
        ("span", "gen_ai.usage.input_tokens", json!("\u{ff11}\u{ff12}")), // fullwidth digits for an int
        ("log_attr", "cc.turn.seq", json!("\u{ff13}")),
        ("log_attr", "cc.client.version", json!("\u{ff11}.2.3")),  // fullwidth digit in a version
        ("span", "cc.outcome", json!("o\u{200d}k")),               // zero-width joiner inside an enum value
        ("log_attr", "cc.guard.mode", json!("enforce\u{200d}")),
        ("resource", "deployment.environment", json!(big.clone())), // 10 kB slug
        ("log_attr", "error.type", json!(big.to_uppercase())),     // 10 kB identifier
    ];
    for (signal, name, v) in &cases {
        let mut attrs = Map::new();
        attrs.insert(name.to_string(), v.clone());
        assert!(g.filter(signal, &attrs).is_empty(), "{signal} {name} accepted");
        assert_eq!(g.take_dropped(), vec![(signal.to_string(), name.to_string(), "kind".to_string(), 1)], "{signal} {name}");
    }
    assert_eq!(g.dropped_total(), cases.len() as u64);
}

#[test]
fn distinct_mcp_servers_are_capped_per_guard() {
    // Review Focus 5: mcp:<server> is bounded by charset and length only, so a guard admits at most
    // MAX_MCP_SERVERS distinct servers; later ones leave as mcp:other on every signal.
    use cc_telemetry::guard::MAX_MCP_SERVERS;
    let g = guard("debug", Some(&KEY));
    let tool = |s: &str, sig: &str| g.filter(sig, &m(json!({"cc.tool": s})))["cc.tool"].clone();
    for i in 0..MAX_MCP_SERVERS {
        assert_eq!(tool(&format!("mcp:srv{i}"), "metric_attr"), Value::from(format!("mcp:srv{i}")));
    }
    assert_eq!(tool("mcp:late", "metric_attr"), "mcp:other");
    assert_eq!(tool("mcp:late", "log_attr"), "mcp:other");
    assert_eq!(tool("mcp:srv0", "log_attr"), "mcp:srv0"); // admitted servers stay
    assert_eq!(tool("mcp:other", "metric_attr"), "mcp:other");
    assert_eq!(tool("Bash", "metric_attr"), "Bash");
    // a fresh guard starts again; conforms() still accepts any well-formed server
    assert_eq!(guard("debug", Some(&KEY)).filter("metric_attr", &m(json!({"cc.tool": "mcp:late"})))["cc.tool"], "mcp:late");
}

#[test]
fn restricted_class_exists_and_covers_exactly_the_person_fields() {
    assert_eq!(CLASSES, ["public", "pseudonymized", "restricted", "local_only"]);
    let cat = Catalog::new(&facts());
    let mut names: Vec<&str> = cat.fields.iter().filter(|f| f.export_class == "restricted").map(|f| f.name).collect();
    names.sort();
    assert_eq!(names, ["enduser.id", "host.name", "user.email"]);
}

#[test]
fn restricted_fields_stay_dropped_without_rules() {
    let g = guard("debug", Some(&KEY));
    let span = g.filter("span", &m(json!({"enduser.id": "u1", "user.email": "alice@example.com"})));
    let res = g.filter("resource", &m(json!({"host.name": "alice-laptop"})));
    assert!(span.is_empty() && res.is_empty());
    let d = g.take_dropped();
    assert_eq!(d, vec![("resource".into(), "host.name".into(), "local_only".into(), 1),
                       ("span".into(), "enduser.id".into(), "local_only".into(), 1),
                       ("span".into(), "user.email".into(), "local_only".into(), 1)]);
}

// ---- Task 6: per-scope rules ----
use cc_telemetry::guard::Scope;
use cc_telemetry::rules::{preset, Action, Epoch, Params, Profile, Recipient, Rule};

fn scope(ws: &str) -> Scope<'_> {
    Scope { workspace: ws, client: Some("claude_code"), user: None, at_ms: 1_794_000_000_000 }
}

fn rule(action: Action, params: Params) -> Rule {
    Rule { action, params }
}

fn with_fields(rules: &[(&str, Rule)]) -> Profile {
    let mut p = Profile::empty();
    for (k, r) in rules {
        p.fields.insert(k.to_string(), r.clone());
    }
    p
}

fn sample_value(i: u64) -> Value {
    let pool = [json!("claude_code"), json!("ok"), json!(RID), json!(42), json!(-1), json!(1.5), json!(true),
                json!("Bash"), json!("mcp__github__x"), json!("claude-opus-5-5"), json!("alice@example.com"), json!(""),
                json!("rm -rf /"), json!(null), json!("1.2.3"), json!("forward"), json!([1]), json!({"a": 1}),
                json!("builtin.session_usd"), json!("x\n"), json!(f64::MAX), json!(u64::MAX), json!("mcp:srv")];
    pool[(i % pool.len() as u64) as usize].clone()
}

#[test]
fn no_profile_matches_legacy_filter_byte_for_byte() {
    let cat = Catalog::new(&facts());
    let mut seed: u64 = 0x9e37_79b9_7f4a_7c15;
    let mut next = || {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        seed
    };
    for level in ["error", "warn", "info", "debug"] {
        for key in [Some(&KEY[..]), None] {
            let a = guard(level, key);
            let b = guard(level, key);
            let c = guard(level, key);
            c.set_profile("other-ws", preset("strict", &c.catalog).unwrap()).unwrap();
            for _ in 0..400 {
                let sig = ["span", "resource", "event", "metric_attr", "log_attr"][(next() % 5) as usize];
                let mut attrs = Map::new();
                for _ in 0..(next() % 8) {
                    let f = &cat.fields[(next() % cat.fields.len() as u64) as usize];
                    attrs.insert(f.name.to_string(), sample_value(next()));
                }
                if next() % 4 == 0 {
                    attrs.insert("not.a.field".into(), json!("x"));
                }
                let want = serde_json::to_string(&a.filter(sig, &attrs)).unwrap();
                assert_eq!(serde_json::to_string(&b.filter_for(sig, &attrs, &scope("ws"))).unwrap(), want);
                // a profile for another workspace does not leak into this one
                assert_eq!(serde_json::to_string(&c.filter_for(sig, &attrs, &scope("ws"))).unwrap(), want);
            }
            let d = a.take_dropped();
            assert_eq!(b.take_dropped(), d);
            assert_eq!(c.take_dropped(), d);
        }
    }
}

#[test]
fn pseudonymized_preset_hides_all_ids() {
    let g = guard("debug", Some(&KEY));
    g.set_profile("ws", preset("pseudonymised", &g.catalog).unwrap()).unwrap();
    let clear = [RID, "conv-123456", "req-98765", "u-alice", "alice@example.com", "alice-laptop"];
    let attrs = m(json!({"cc.run.id": RID, "gen_ai.conversation.id": "conv-123456", "cc.request.id": "req-98765",
                         "enduser.id": "u-alice", "user.email": "alice@example.com", "host.name": "alice-laptop"}));
    for sig in ["span", "resource", "event", "metric_attr", "log_attr"] {
        let out = g.filter_for(sig, &attrs, &scope("ws"));
        let text = serde_json::to_string(&out).unwrap();
        for c in clear {
            assert!(!text.contains(c), "{sig}: {c} in {text}");
        }
        for v in out.values() {
            assert!(v.as_str().is_some_and(|s| s.len() == 16 && s.bytes().all(|b| b.is_ascii_hexdigit())), "{sig} {v}");
        }
    }
    // the derived key differs from the legacy one
    let legacy = guard("debug", Some(&KEY)).filter("span", &m(json!({"cc.run.id": RID})));
    let derived = g.filter_for("span", &m(json!({"cc.run.id": RID})), &scope("ws"));
    assert_ne!(legacy["cc.run.id"], derived["cc.run.id"]);
    assert!(g.filter_for("span", &m(json!({"enduser.id": "u-alice"})), &scope("ws")).contains_key("enduser.id"));
}

#[test]
fn unknown_workspace_uses_floor() {
    let g = guard("info", Some(&KEY));
    g.set_profile("ws", with_fields(&[("span:cc.run.id", rule(Action::Redact, Params::default()))])).unwrap();
    let attrs = m(json!({"cc.run.id": RID, "enduser.id": "u1", "cc.client": "claude_code"}));
    let want = guard("info", Some(&KEY)).filter("span", &attrs);
    assert_eq!(g.filter_for("span", &attrs, &scope("nope")), want);
    assert!(want.get("enduser.id").is_none());
    // unknown client / principal in a known workspace: workspace rules still apply, nothing extra is enabled
    let s = Scope { workspace: "ws", client: Some("not-a-client"), user: Some("bob"), at_ms: 0 };
    let out = g.filter_for("span", &attrs, &s);
    assert!(!out.contains_key("cc.run.id") && !out.contains_key("enduser.id"));
}

#[test]
fn rule_error_drops_field_and_counts_rule() {
    let g = guard("debug", Some(&KEY));
    let keep2 = Params { keep_first: Some(2), ..Params::default() };
    g.set_profile("ws", with_fields(&[("span:cc.client", rule(Action::Mask, keep2))])).unwrap();
    let out = g.filter_for("span", &m(json!({"cc.client": "claude_code", "cc.outcome": "ok"})), &scope("ws"));
    assert_eq!(Value::Object(out), json!({"cc.outcome": "ok"}));
    assert_eq!(g.take_dropped(), vec![("span".into(), "cc.client".into(), "rule".into(), 1)]);
}

#[test]
fn generalize_without_a_finite_result_drops_and_counts_rule() {
    let g = guard("debug", Some(&KEY));
    let b = |x: f64| Params { number_bucket: Some(x), ..Params::default() };
    g.set_profile("ws", with_fields(&[("span:cc.cost.usd", rule(Action::Generalize, b(1e-300))),
                                     ("span:gen_ai.usage.input_tokens", rule(Action::Generalize, b(0.5))),
                                     ("span:cc.usage.cache_read_tokens", rule(Action::Generalize, b(100.0)))])).unwrap();
    let out = g.filter_for("span", &m(json!({"cc.cost.usd": 1e300, "gen_ai.usage.input_tokens": "x",
                                             "cc.usage.cache_read_tokens": 1234})), &scope("ws"));
    assert_eq!(Value::Object(out), json!({"cc.usage.cache_read_tokens": 1200}));
    assert_eq!(g.take_dropped(), vec![("span".into(), "cc.cost.usd".into(), "rule".into(), 1),
                                      ("span".into(), "gen_ai.usage.input_tokens".into(), "rule".into(), 1)]);
}

#[test]
fn sealed_value_too_long_drops_and_counts_seal() {
    let g = guard("debug", Some(&KEY));
    let enc = Params { recipient: Some("dpo".into()), ..Params::default() };
    let mut p = with_fields(&[("span:user.email", rule(Action::Encrypt, enc))]);
    p.recipients.push(Recipient { key_id: "dpo".into(), public_key: cc_telemetry::seal::public_key_of(&[3u8; 32]) });
    g.set_profile("ws", p).unwrap();
    let ok = g.filter_for("span", &m(json!({"user.email": "alice@example.com"})), &scope("ws"));
    let tok = ok["user.email"].as_str().unwrap();
    assert!(tok.starts_with("enc1:dpo:"));
    assert_eq!(cc_telemetry::seal::open(tok, &[3u8; 32]).unwrap(), "alice@example.com");
    let out = g.filter_for("span", &m(json!({"user.email": "a".repeat(600)})), &scope("ws"));
    assert!(out.is_empty());
    assert_eq!(g.take_dropped(), vec![("span".into(), "user.email".into(), "seal".into(), 1)]);
}

#[test]
fn metric_attribute_refuses_pseudonymize_at_runtime() {
    let g = guard("debug", Some(&KEY));
    let p = with_fields(&[("metric_attr:cc.outcome", rule(Action::Pseudonymize, Params::default()))]);
    let errs = g.set_profile("ws", p).unwrap_err();
    assert!(errs.iter().any(|e| e.code == "metric_attr"));
    // the refused profile is not installed: output stays the legacy output
    let attrs = m(json!({"cc.outcome": "ok"}));
    assert_eq!(g.filter_for("metric_attr", &attrs, &scope("ws")), g.filter("metric_attr", &attrs));
    // and the runtime path refuses it even if a rule set held one (defence in depth)
    assert!(!cc_telemetry::guard::rule_applies_on("metric_attr", Action::Pseudonymize));
    assert!(!cc_telemetry::guard::rule_applies_on("metric_attr", Action::Encrypt));
    assert!(cc_telemetry::guard::rule_applies_on("span", Action::Encrypt));
}

#[test]
fn extra_attributes_are_added_to_the_resource() {
    let g = guard("debug", Some(&KEY));
    let mut p = Profile::empty();
    p.extra_attributes.insert("team".into(), "payments".into());
    g.set_profile("ws", p).unwrap();
    let out = g.filter_for("resource", &m(json!({"host.name": "alice-laptop"})), &scope("ws"));
    assert_eq!(Value::Object(out), json!({"team": "payments"}));
    assert!(g.filter_for("span", &Map::new(), &scope("ws")).is_empty());
}

#[test]
fn profile_swap_is_atomic() {
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    let g = Arc::new(guard("debug", Some(&KEY)));
    let ps = |a: Action| with_fields(&[("span:cc.run.id", rule(a, Params::default())),
                                        ("span:gen_ai.conversation.id", rule(a, Params::default()))]);
    g.set_profile("ws", ps(Action::Pseudonymize)).unwrap();
    let stop = Arc::new(AtomicBool::new(false));
    let workers: Vec<_> = (0..4)
        .map(|_| {
            let (g, stop) = (g.clone(), stop.clone());
            std::thread::spawn(move || {
                let attrs = m(json!({"cc.run.id": RID, "gen_ai.conversation.id": "c1"}));
                let mut n = 0;
                while !stop.load(Ordering::Relaxed) || n < 100 {
                    let out = g.filter_for("span", &attrs, &scope("ws"));
                    assert!(out.is_empty() || out.len() == 2, "mixed: {out:?}");
                    n += 1;
                }
            })
        })
        .collect();
    for i in 0..500 {
        g.set_profile("ws", ps(if i % 2 == 0 { Action::Redact } else { Action::Pseudonymize })).unwrap();
    }
    stop.store(true, Ordering::Relaxed);
    for w in workers {
        w.join().unwrap();
    }
}

#[test]
fn epoch_rollover_changes_pseudonym_only() {
    let g = guard("debug", Some(&KEY));
    let daily = Params { epoch: Some(Epoch::Daily), ..Params::default() };
    g.set_profile("ws", with_fields(&[("span:cc.run.id", rule(Action::Pseudonymize, daily))])).unwrap();
    let attrs = m(json!({"cc.run.id": RID, "cc.client": "claude_code", "cc.outcome": "ok"}));
    let at = |ms: u64| g.filter_for("span", &attrs, &Scope { workspace: "ws", client: None, user: None, at_ms: ms });
    let day = 86_400_000u64;
    let (a, a2, b) = (at(20_000 * day + 1), at(20_000 * day + day - 1), at(20_001 * day));
    assert_eq!(a, a2);
    assert_ne!(a["cc.run.id"], b["cc.run.id"]);
    let strip = |mut x: Map<String, Value>| {
        x.remove("cc.run.id");
        x
    };
    assert_eq!(strip(a), strip(b));
    assert!(g.take_dropped().is_empty());
}

#[test]
fn set_profile_with_floor_blocks_works_council_and_disabled() {
    use cc_telemetry::rules::Floor;
    let attrs = m(json!({"cc.client": "claude_code", "cc.outcome": "ok"}));
    for (wc, off) in [(true, false), (false, true)] {
        let g = guard("debug", Some(&KEY));
        let floor = Floor { level: "debug".into(), works_council: wc, disabled: off };
        g.set_profile_with_floor("ws", with_fields(&[("span:cc.outcome", rule(Action::Pass, Params::default()))]), &floor).unwrap();
        assert!(g.filter_for("span", &attrs, &scope("ws")).is_empty(), "wc={wc} off={off}");
    }
    let g = guard("debug", Some(&KEY));
    let floor = Floor { level: "debug".into(), works_council: false, disabled: false };
    g.set_profile_with_floor("ws", Profile::empty(), &floor).unwrap();
    assert_eq!(g.filter_for("span", &attrs, &scope("ws")), g.filter("span", &attrs));
}

#[test]
fn clear_profile_returns_a_workspace_to_the_plain_filter_and_strict_redacts_every_identifier() {
    use cc_telemetry::guard::Scope;
    let g = ExportGuard::new(Catalog::new(&Facts::default()), "debug", Some(vec![7u8; 32]));
    let plain = |g: &ExportGuard| {
        let mut m = serde_json::Map::new();
        m.insert("cc.run.id".into(), "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e".into());
        g.filter_for("span", &m, &Scope { workspace: "ws", client: None, user: None, at_ms: 1_794_000_000_000 })
    };
    let base = plain(&g);
    assert!(base.contains_key("cc.run.id"));
    g.set_profile("ws", cc_telemetry::rules::preset("strict", &g.catalog).unwrap()).unwrap();
    assert!(plain(&g).is_empty(), "strict: run id redacted");
    for f in ["cc.request.id", "gen_ai.conversation.id", "enduser.id", "user.email"] {
        let mut m = serde_json::Map::new();
        m.insert(f.into(), "x-1".into());
        assert!(g.filter_for("span", &m, &Scope { workspace: "ws", client: None, user: None, at_ms: 1 }).is_empty(), "{f}");
    }
    g.clear_profile("ws");
    assert_eq!(plain(&g), base);
    g.clear_profile("never-set");
}
