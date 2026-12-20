//! Command head conformance: the shared fixture (`python/tests/fixtures/command_heads.json`) plus the
//! safe-by-construction check that every emitted token comes from the allow-list file.
use cc_safety::command_head::{command_heads, is_shell_tool};
use serde_json::Value;
use std::collections::HashSet;
use std::path::PathBuf;

fn fixture() -> Vec<Value> {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/command_heads.json");
    serde_json::from_str(&std::fs::read_to_string(p).expect("fixture")).expect("fixture is JSON")
}

fn vocabulary() -> HashSet<String> {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("data/command_heads.json");
    let v: Value = serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap();
    let mut out = HashSet::new();
    for e in v["executables"].as_array().unwrap() {
        out.insert(e.as_str().unwrap().to_string());
    }
    for (_, subs) in v["subcommands"].as_object().unwrap() {
        for s in subs.as_array().unwrap() {
            out.insert(s.as_str().unwrap().to_string());
        }
    }
    out
}

#[test]
fn every_case_matches_the_fixture() {
    let cases = fixture();
    assert!(cases.len() >= 30);
    for c in &cases {
        let got = command_heads(c["tool"].as_str().unwrap(), c["input_json"].as_str().unwrap());
        let want: Vec<String> = c["heads"].as_array().unwrap().iter().map(|h| h.as_str().unwrap().to_string()).collect();
        assert_eq!(got, want, "case {}", c["name"]);
    }
}

#[test]
fn output_only_ever_contains_allow_list_tokens() {
    let vocab = vocabulary();
    for c in &fixture() {
        for head in command_heads(c["tool"].as_str().unwrap(), c["input_json"].as_str().unwrap()) {
            assert!(head.split(' ').count() <= 2, "case {}", c["name"]);
            for tok in head.split(' ') {
                assert!(vocab.contains(tok), "case {}: {tok} not in allow-list", c["name"]);
            }
        }
    }
}

#[test]
fn credentials_never_survive() {
    for (cmd, banned) in [
        ("API_KEY=abc123 cargo test", ["abc123", "API_KEY"]),
        ("cargo test --token=sk-live-12345", ["sk-", "token"]),
        (r#"curl -H "Authorization: x" && cargo test"#, ["authorization", "curl"]),
        ("sh -c \"x\" && cmd /c x", ["sh", "cmd"]),
        ("cargo\u{0}test \u{1}\u{1b}[31m && git\u{7} status", ["\u{0}", "\u{1b}"]),
    ] {
        let input = serde_json::json!({ "command": cmd }).to_string();
        let joined = command_heads("Bash", &input).join(" ");
        for b in banned {
            assert!(!joined.to_lowercase().contains(&b.to_lowercase()), "{cmd}");
        }
    }
}

#[test]
fn shell_tool_names() {
    for t in ["Bash", "shell", "exec_command", "local_shell"] {
        assert!(is_shell_tool(t));
    }
    for t in ["Read", "bash", "", "Edit"] {
        assert!(!is_shell_tool(t));
    }
}
