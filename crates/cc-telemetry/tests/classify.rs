//! Tool decision classifier, tracker and allow-rule safety policy.
use cc_telemetry::classify::{classify, client_version, command_class, compile_patterns, default_patterns, Classification};
use cc_telemetry::catalog::{command_classes, BUILTIN_TOOLS};
use cc_telemetry::safety::{allow_entry, NEVER_SUGGEST_CLASSES, SUGGESTIBLE_CLASSES, SUGGESTIBLE_TOOLS};
use cc_telemetry::tracker::DecisionTracker;
use serde_json::{json, Value};

const REJECT: &str = "The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a \
                      file edit, the new_string was NOT written to the file). STOP what you are doing and wait for the \
                      user to tell you how to proceed.";
const INTERRUPT: &str = "[Request interrupted by user for tool use]";

fn use_(id: &str, name: &str, cmd: &str) -> Value {
    json!({"type": "tool_use", "id": id, "name": name, "input": if name == "Bash" { json!({"command": cmd}) } else { json!({"q": 1}) }})
}

fn result(id: &str, content: Value, is_error: Option<bool>) -> Value {
    let mut b = json!({"type": "tool_result", "tool_use_id": id, "content": content});
    if let Some(e) = is_error {
        b["is_error"] = json!(e);
    }
    b
}

fn body(uses: Vec<Value>, results: Vec<Value>, history: Vec<Value>) -> Value {
    let mut msgs = vec![json!({"role": "user", "content": "fix the tests"})];
    msgs.extend(history);
    msgs.push(json!({"role": "assistant", "content": uses}));
    msgs.push(json!({"role": "user", "content": results}));
    json!({"model": "claude-opus-5-5", "tools": [{"name": "Bash"}], "messages": msgs})
}

fn run(b: &Value) -> Classification {
    classify(&b, "claude_code", "", default_patterns(), false)
}

fn outs(c: &Classification) -> Vec<(String, String, String, bool)> {
    c.decisions.iter().map(|d| (d.tool.clone(), d.command_class.clone(), d.outcome.clone(), d.interrupted)).collect()
}

#[test]
fn approved_rejected_interrupted_failed() {
    let c = run(&body(vec![use_("t1", "Bash", "git status")], vec![result("t1", json!("ok"), None)], vec![]));
    assert_eq!(outs(&c), [("Bash".into(), "git status".into(), "approved".into(), false)]);
    let mut results = vec![result("t1", json!(REJECT), Some(true))];
    results.push(json!({"type": "text", "text": INTERRUPT}));
    let c = run(&body(vec![use_("t1", "Bash", "rm -rf build")], results, vec![]));
    assert_eq!(outs(&c), [("Bash".into(), "rm".into(), "rejected_user".into(), true)]);
    let c = run(&body(vec![use_("t1", "Bash", "ls")], vec![result("t1", json!([{"type": "text", "text": REJECT}]), Some(true))], vec![]));
    assert_eq!((c.decisions[0].outcome.as_str(), c.decisions[0].interrupted), ("rejected_user", false));
    let c = run(&body(vec![use_("t1", "Bash", "pytest -q")], vec![result("t1", json!(INTERRUPT), Some(true))], vec![]));
    assert_eq!(c.decisions[0].outcome, "interrupted");
    let c = run(&body(vec![use_("t1", "Bash", "cargo test")], vec![result("t1", json!("error[E0425]"), Some(true))], vec![]));
    assert_eq!((c.decisions[0].outcome.as_str(), c.unclassified_errors), ("failed", 1));
}

#[test]
fn only_the_newest_user_turn_is_read_and_a_trailing_system_message_is_skipped() {
    let history = vec![json!({"role": "assistant", "content": [use_("old", "Bash", "rm x")]}),
                       json!({"role": "user", "content": [result("old", json!(REJECT), Some(true))]})];
    let c = run(&body(vec![use_("t1", "Bash", "ls")], vec![result("t1", json!("ok"), None)], history));
    assert_eq!(c.decisions.iter().map(|d| d.tool_use_id.as_str()).collect::<Vec<_>>(), ["t1"]);
    let mut b = body(vec![use_("t1", "Bash", "ls")], vec![result("t1", json!(REJECT), Some(true))], vec![]);
    b["messages"].as_array_mut().unwrap().push(json!({"role": "system", "content": "reminder"}));
    assert_eq!(run(&b).decisions[0].outcome, "rejected_user");
}

#[test]
fn tool_name_and_class_come_from_the_matching_tool_use() {
    let c = run(&body(vec![use_("t1", "mcp__github__get_issue", ""), use_("t2", "Bash", "git push origin main")],
                      vec![result("t2", json!("ok"), None), result("t1", json!("ok"), None), result("t9", json!("ok"), None)], vec![]));
    assert_eq!(outs(&c), [("Bash".into(), "git push".into(), "approved".into(), false),
                          ("mcp__github__get_issue".into(), "".into(), "approved".into(), false),
                          ("unknown".into(), "".into(), "approved".into(), false)]);
}

#[test]
fn command_class_vocabulary() {
    for (cmd, want) in [("git status -s", "git status"), ("git frobnicate", "git other"), ("git", "git other"),
                        ("FOO=1 BAR=2 pytest -q", "pytest"), ("/usr/bin/python3 x.py", "python"),
                        (r"C:\Python312\python.exe -m pytest", "python"), ("rm -rf /home/alice", "rm"), ("  ls -la", "ls"),
                        ("cd src && make", "cd"), ("weird-tool --x", "other"), ("", "other"), ("NPM install", "npm")] {
        assert_eq!(command_class(cmd), want, "{cmd}");
    }
}

#[test]
fn patterns_codex_and_versions() {
    let b = body(vec![use_("t1", "Bash", "ls")], vec![result("t1", json!(REJECT), Some(true))], vec![]);
    let codex = classify(&&b, "codex", "", default_patterns(), false);
    assert_eq!((codex.decisions[0].outcome.as_str(), codex.unclassified_errors), ("failed", 1));
    let table = compile_patterns(&[("claude_code".into(), "rejected_user".into(), r"The user doesn't want to proceed".into(), "9.0.0".into())]).unwrap();
    assert_eq!(classify(&&b, "claude_code", "2.1.291", &table, false).decisions[0].outcome, "failed");
    assert_eq!(classify(&&b, "claude_code", "9.0.1", &table, false).decisions[0].outcome, "rejected_user");
    assert!(compile_patterns(&[("x".into(), "denied_rule".into(), "(".into(), "1".into())]).is_err());
    assert_eq!(client_version("claude-cli/2.1.291 (external, cli)"), "2.1.291");
    assert_eq!(client_version("curl/8"), "");
}

#[test]
fn malformed_bodies_never_panic_and_many_results_are_all_classified() {
    // Review Focus 2
    for b in [json!(null), json!([]), json!({"messages": "x"}), json!({"messages": [1, null, "s"]}),
              json!({"messages": [{"role": "user", "content": [{"type": "tool_result"}]}]}),
              json!({"messages": [{"role": "assistant", "content": "text"},
                                  {"role": "user", "content": [{"type": "tool_result", "tool_use_id": 5, "content": [{"type": "image"}, 7]}]}]})] {
        let _ = run(&b);
    }
    let uses: Vec<Value> = (0..500).map(|i| use_(&format!("t{i}"), "Bash", "ls")).collect();
    let results: Vec<Value> = (0..500).map(|i| result(&format!("t{i}"), json!("ok"), None)).collect();
    assert_eq!(run(&body(uses, results, vec![])).decisions.len(), 500);
}

#[test]
fn unclassified_text_is_kept_only_when_asked_and_cut() {
    let b = body(vec![use_("t1", "Bash", "touch x")], vec![result("t1", json!("Denied: ".to_string() + &"z".repeat(900)), Some(true))], vec![]);
    assert!(run(&b).unclassified.is_empty());
    let c = classify(&&b, "claude_code", "", default_patterns(), true);
    assert_eq!(c.unclassified[0].0, "Bash");
    assert_eq!(c.unclassified[0].1.chars().count(), 400);
}

#[test]
fn tracker_gap_previous_request_dedupe_and_bounds() {
    let t = DecisionTracker::new(2, 2);
    assert_eq!(t.lookup("c1", 100.0), (None, None));
    t.response_done("c1", "r1", 100.0);
    assert_eq!(t.lookup("c1", 104.25), (Some(4250), Some("r1".into())));
    assert_eq!(t.lookup("c1", 99.0), (None, None));
    assert!(!t.seen("c1", "a") && t.seen("c1", "a"));
    t.seen("c1", "b");
    t.seen("c1", "c");
    assert!(!t.seen("c1", "a")); // evicted: max_ids = 2
    t.response_done("c2", "r2", 1.0);
    t.response_done("c3", "r3", 1.0);
    assert_eq!(t.lookup("c1", 200.0), (None, None)); // LRU bound: max_conversations = 2
}

#[test]
fn never_suggest_list_is_enforced() {
    for cls in ["rm", "mv", "curl", "docker", "kubectl", "git push", "git reset", "git clean", "git checkout", "gh",
                "other", "git other", "python", "node", "npx", "bash", "powershell", ""] {
        assert_eq!(allow_entry("Bash", cls), None, "{cls}");
    }
    for tool in ["Write", "Edit", "MultiEdit", "NotebookEdit", "Read", "Grep", "mcp__github__create_issue", "mcp__x", "SomethingUnknown"] {
        assert_eq!(allow_entry(tool, ""), None, "{tool}");
    }
    assert_eq!(allow_entry("Bash", "git status").as_deref(), Some("Bash(git status:*)"));
    assert_eq!(allow_entry("mcp__github__get_issue", "").as_deref(), Some("mcp__github__get_issue"));
    assert_eq!(allow_entry("WebFetch", ""), None); // review ruling: network fetch is never suggested
    assert_eq!(allow_entry("WebSearch", "").as_deref(), Some("WebSearch"));
}

#[test]
fn only_allowlisted_tools_are_suggested() {
    // Review fix C1: shell, patch, process and network built-ins are never suggested.
    for tool in ["shell", "local_shell", "apply_patch", "KillShell", "Skill", "SlashCommand", "BashOutput", "Task", "Agent",
                 "WebFetch", "Edit", "Write", "MultiEdit", "NotebookEdit", "TodoWrite", "ExitPlanMode", "update_plan",
                 "Read", "Glob", "Grep", "LS", "NotebookRead", "webSearch", "WEBSEARCH", "Bash ", "unknown", ""] {
        assert_eq!(allow_entry(tool, ""), None, "{tool}");
    }
    for tool in BUILTIN_TOOLS {
        if tool != "Bash" {
            assert_eq!(allow_entry(tool, "").is_some(), SUGGESTIBLE_TOOLS.contains(&tool), "{tool}");
        }
    }
    for tool in SUGGESTIBLE_TOOLS {
        assert_eq!(allow_entry(tool, "").as_deref(), Some(tool), "{tool}");
    }
}

#[test]
fn only_allowlisted_bash_classes_from_the_vocabulary_are_suggested() {
    // Review fix C2: an allowlist of read-only and test classes, and only classes `command_class` can produce.
    for cls in ["wget", "ssh", "scp", "psql", "terraform", "npm", "pnpm", "yarn", "pip", "cargo", "go", "make", "mvn",
                "gradle", "dotnet", "java", "find", "sed", "awk", "chmod", "tar", "cp", "mkdir", "touch", "echo", "cd",
                "sh", "uv", "maturin", "rustc", "rustup", "tsc", "ruff", "black", "git push", "git pull", "git fetch",
                "git checkout", "git switch", "git merge", "git rebase", "git reset", "git restore", "git stash",
                "git clean", "git tag", "git remote", "git clone", "git init", "git worktree", "git cherry-pick",
                "git add", "git commit", "git branch", "rg", "git diff", "git log", "git show", "pytest", "sudo", "RM", "rm -rf /", "Git Status", "git status -s", "ls -la",
                " ls", "ls ", "unknown", "Bash(ls:*)", "git", ""] {
        assert_eq!(allow_entry("Bash", cls), None, "{cls}");
    }
    let classes = command_classes();
    for cls in SUGGESTIBLE_CLASSES {
        assert!(classes.iter().any(|c| c == cls), "{cls} is not a command class");
        assert!(!NEVER_SUGGEST_CLASSES.contains(&cls), "{cls} is on both lists");
        assert_eq!(allow_entry("Bash", cls), Some(format!("Bash({cls}:*)")), "{cls}");
    }
    for cls in &classes {
        assert_eq!(allow_entry("Bash", cls).is_some(), SUGGESTIBLE_CLASSES.contains(&cls.as_str()), "{cls}");
    }
}

#[test]
fn mcp_suggestions_need_a_read_verb_at_a_word_boundary() {
    for tool in ["mcp__github__get_issue", "mcp__github__list_issues", "mcp__docs__read", "mcp__docs__search-pages",
                 "mcp__k8s__describePod", "mcp__git__show_diff", "mcp__github__getIssue", "mcp__github__get"] {
        assert_eq!(allow_entry(tool, "").as_deref(), Some(tool), "{tool}");
    }
    for tool in ["mcp__x__getAndDelete", "mcp__x__read_write", "mcp__x__fetch_and_run", "mcp__x__listen",
                 "mcp__x__searchAndDestroy", "mcp__x__find_and_replace", "mcp__x__query_db", "mcp__x__fetch_page",
                 "mcp__x__get_or_create", "mcp__x__list_then_delete", "mcp__x__getter", "mcp__x__readme_update",
                 "mcp__x__get_and_delete", "mcp__x__showAndTell", "mcp__x__", "mcp____get_issue", "mcp__get_issue",
                 "mcp__x__y__get_issue", "mcp__x__create_issue", "mcp__x__get_issue_and_delete_repo",
                 "mcp__x__get_issue_then_close", "mcp__git__show_commit", "mcp__x__get_issue:delete",
                 "mcp__x__getIDAndOverwrite", "mcp__x__get_user_overwrite", "mcp__x__list_files_unlink",
                 "mcp__x__get_token_revoke", "mcp__x__read_mark_seen", "mcp__x__get_lock_acquire",
                 "mcp__x__list_items_archive", "mcp__x__search_save", "mcp__x__get.issue.delete",
                 "mcp__x__get issue delete", "mcp__x__getURLAndSync", "mcp__x__list_2_install",
                 "mcp__x__get.issue"] { // only [A-Za-z0-9_-] parts are ever suggested
        assert_eq!(allow_entry(tool, ""), None, "{tool}");
    }
    // Acronyms and digits still split cleanly for the positive cases.
    for tool in ["mcp__x__getURL", "mcp__x__listPRs", "mcp__x__getV2Issue"] {
        assert_eq!(allow_entry(tool, "").as_deref(), Some(tool), "{tool}");
    }
}

#[test]
fn read_like_classes_with_a_write_or_exec_flag_are_never_suggested() {
    // Review fix round 2: rg --pre runs a program, git diff/log/show --output writes a file, pytest --basetemp
    // clears a directory. A suggested rule covers every argument, so each is out, and documented as never-suggest.
    for cls in ["rg", "git diff", "git log", "git show", "pytest"] {
        assert_eq!(allow_entry("Bash", cls), None, "{cls}");
        assert!(NEVER_SUGGEST_CLASSES.contains(&cls), "{cls}");
    }
    assert_eq!(SUGGESTIBLE_CLASSES, ["ls", "cat", "head", "tail", "wc", "grep", "git status", "git blame", "git rev-parse"]);
}

#[test]
fn quoted_refusal_wording_in_a_successful_result_stays_approved() {
    // Review fix I3: refusal and interrupt wording counts only on an error result, at the start of its text, and the
    // turn's interrupted flag comes from the turn's own text blocks, never from result bodies.
    let quoted = format!("{REJECT}\n{INTERRUPT}");
    for content in [json!(quoted.clone()), json!([{"type": "text", "text": quoted}]), json!(format!("grep hit: {REJECT}"))] {
        let c = run(&body(vec![use_("t1", "Read", "")], vec![result("t1", content, None)], vec![]));
        assert_eq!(outs(&c), [("Read".into(), "".into(), "approved".into(), false)]);
        assert!(!c.interrupted);
        assert_eq!(c.unclassified_errors, 0);
    }
    // An error that merely quotes the wording mid-text is a plain failure and does not interrupt the turn.
    let text = format!("log: {REJECT} {INTERRUPT}");
    let c = run(&body(vec![use_("t1", "Bash", "cat log")], vec![result("t1", json!(text), Some(true))], vec![]));
    assert_eq!((c.decisions[0].outcome.as_str(), c.decisions[0].interrupted, c.interrupted), ("failed", false, false));
    // Leading whitespace before the wording is tolerated.
    let c = run(&body(vec![use_("t1", "Bash", "ls")], vec![result("t1", json!(format!("  {REJECT}")), Some(true))], vec![]));
    assert_eq!(c.decisions[0].outcome, "rejected_user");
    // A custom table is anchored too.
    let table = compile_patterns(&[("claude_code".into(), "rejected_user".into(), "proceed".into(), "1".into())]).unwrap();
    let b = body(vec![use_("t1", "Bash", "ls")], vec![result("t1", json!(REJECT), Some(true))], vec![]);
    assert_eq!(classify(&&b, "claude_code", "", &table, false).decisions[0].outcome, "failed");
    // An alternation, a multi-line flag or an unbalanced group can never unanchor a row.
    let rows = |rx: &str| compile_patterns(&[("claude_code".into(), "rejected_user".into(), rx.into(), "1".into())]);
    let outcome = |rx: &str, text: &str| {
        let b = body(vec![use_("t1", "Bash", "ls")], vec![result("t1", json!(text), Some(true))], vec![]);
        classify(&&b, "claude_code", "", &rows(rx).unwrap(), false).decisions[0].outcome.clone()
    };
    assert_eq!(outcome("^a|b", "zzz b"), "failed");
    assert_eq!(outcome("^a|b", "b first"), "rejected_user");
    assert_eq!(outcome("^a|b", "a first"), "rejected_user");
    assert_eq!(outcome("(?m)^x", "foo\nx"), "failed");
    assert_eq!(outcome("(?m)^x", "x first"), "rejected_user");
    assert!(rows("a)|(b").is_err());
}

#[test]
fn huge_results_are_scanned_by_prefix_only() {
    let big = "x".repeat(2_000_000);
    let b = body(vec![use_("t1", "Bash", "ls")], vec![result("t1", json!(big.clone()), Some(true))], vec![]);
    let c = classify(&&b, "claude_code", "", default_patterns(), true);
    assert_eq!((c.decisions[0].outcome.as_str(), c.unclassified[0].1.chars().count()), ("failed", 400));
    let blocks: Vec<Value> = (0..3).map(|_| json!({"type": "text", "text": big.clone()})).collect();
    let b = body(vec![use_("t1", "Bash", "ls")], vec![result("t1", json!(blocks), Some(true))], vec![]);
    let c = classify(&&b, "claude_code", "", default_patterns(), true);
    assert_eq!(c.unclassified[0].1.chars().count(), 400);
}

#[test]
fn tracker_truncates_conversation_and_tool_use_ids() {
    let t = DecisionTracker::new(4, 4);
    let long_conv = "c".repeat(64);
    t.response_done(&format!("{long_conv}AAAA"), "r1", 1.0);
    assert_eq!(t.lookup(&format!("{long_conv}BBBB"), 2.0), (Some(1000), Some("r1".into())));
    assert_eq!(t.lookup(&long_conv, 2.0), (Some(1000), Some("r1".into())));
    let long_id = "\u{e9}".repeat(64);
    assert!(!t.seen("c", &format!("{long_id}x")));
    assert!(t.seen("c", &format!("{long_id}y")));
    assert!(t.seen("c", &long_id));
}

#[test]
fn mcp_allow_entries_are_plain_ascii_identifiers_or_nothing() {
    for t in ["mcp__x__get_*", "mcp__*__get_issue", "mcp__x__get_issue(*)", "mcp__x__get_\u{0456}ssue",
              "mcp__gith\u{0443}b__get_issue", "mcp__x__get issue", "mcp__my server__get_issue", "mcp__x__get_issue)"] {
        assert_eq!(allow_entry(t, ""), None, "{t}");
    }
    assert_eq!(allow_entry("mcp__my-server__get-issue", "").as_deref(), Some("mcp__my-server__get-issue"));
}
