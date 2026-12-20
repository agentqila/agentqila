use cc_handoff::{analysis::{build_report, Prices}, render::render_text, transcript::load_session};
use std::path::PathBuf;
use std::process::Command;

fn fixture(p: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures").join(p)
}

#[test]
fn text_report_on_fixture() {
    let s = load_session(&fixture("session/s1.jsonl")).unwrap();
    let r = build_report(&s, &Prices::anthropic_opus());
    let t = render_text(&s, &r, false);
    assert!(t.contains("general-purpose: worker"), "{t}");
    assert!(t.contains("brief.md"), "{t}");
    assert!(t.contains("main -> general-purpose: worker"), "{t}");
    assert!(t.contains("Stale reads: none"), "{t}");
    assert!(t.contains("bad lines: 1"), "{t}");
}

#[test]
fn stale_report_lists_finding() {
    let s = load_session(&fixture("stale/s2.jsonl")).unwrap();
    let r = build_report(&s, &Prices::anthropic_opus());
    let t = render_text(&s, &r, false);
    assert!(!t.contains("Stale reads: none"), "{t}");
    assert!(t.contains("likely"), "{t}");
}

#[test]
fn binary_writes_json() {
    let out = std::env::temp_dir().join(format!("cc-handoff-replay-{}.json", std::process::id()));
    let st = Command::new(env!("CARGO_BIN_EXE_cc-handoff"))
        .args(["replay", fixture("session/s1.jsonl").to_str().unwrap(), "--json", out.to_str().unwrap()])
        .status().unwrap();
    assert_eq!(st.code(), Some(0));
    let v: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(&out).unwrap()).unwrap();
    assert_eq!(v["report"]["handoffs"].as_array().unwrap().len(), 2);
    assert!(v["session"]["agents"].is_array());
}

#[test]
fn binary_exit_codes() {
    let bin = env!("CARGO_BIN_EXE_cc-handoff");
    assert_eq!(Command::new(bin).status().unwrap().code(), Some(2));
    assert_eq!(Command::new(bin).args(["replay", "nope.jsonl"]).status().unwrap().code(), Some(1));
}

#[test]
fn cwd_comes_from_first_nonempty_cwd_and_paths_are_relative() {
    let dir = std::env::temp_dir().join(format!("cc-handoff-nocwd-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let p = dir.join("m.jsonl");
    std::fs::write(&p, concat!(
        r#"{"type":"queue-operation","timestamp":"2026-01-01T00:00:00.000Z"}"#, "\n",
        r#"{"type":"assistant","timestamp":"2026-01-01T00:00:01.000Z","cwd":"/c/repo","message":{"role":"assistant","content":[{"type":"tool_use","id":"t1","name":"Write","input":{"file_path":"c:/repo/docs/a.md","content":"x"}}]}}"#, "\n",
    )).unwrap();
    let s = load_session(&p).unwrap();
    assert_eq!(s.agents[0].cwd, "/c/repo");
    assert_eq!(s.agents[0].first_time, "2026-01-01T00:00:00.000Z");
    let r = build_report(&s, &Prices::anthropic_opus());
    assert_eq!(r.events, 1);
    let mut r2 = r.clone();
    r2.handoffs.push(cc_handoff::analysis::Handoff {
        writer: "main".into(), reader: "main".into(), file: "c:/repo/docs/a.md".into(),
        kind: cc_handoff::Kind::Document, write_time: "t".into(), read_time: "t".into(), tokens: 1, fresh: None,
    });
    let t = render_text(&s, &r2, false);
    assert!(t.contains("  docs/a.md  "), "{t}");
    assert!(!t.contains("c:/repo/docs"), "{t}");
}

#[test]
fn text_report_has_agents_section() {
    let s = load_session(&fixture("session/s1.jsonl")).unwrap();
    let r = build_report(&s, &Prices::anthropic_opus());
    let t = render_text(&s, &r, false);
    assert!(t.contains("\nAgents\n"), "{t}");
    assert!(t.contains("total cost: $0.0329"), "{t}");
    assert_eq!(r.agents.len(), 3);
}
