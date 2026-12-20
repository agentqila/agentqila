//! Fixture tests for the diff and code folds (C3 R3 CT24). Fixtures live in `tests/fold/*.json`.

use cc_middleend::fold::{fold_code, fold_diff, strip_diff_index};
use serde_json::Value;

fn fixture(name: &str) -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fold").join(format!("{name}.json"));
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

fn strs(v: &Value, key: &str) -> Vec<String> {
    v[key].as_array().map(|a| a.iter().map(|s| s.as_str().unwrap().to_string()).collect()).unwrap_or_default()
}

fn run(name: &str) -> (String, String) {
    let f = fixture(name);
    let input = f["input"].as_str().unwrap().to_string();
    let out = match f["fn"].as_str().unwrap() {
        "diff" => fold_diff(&strip_diff_index(&input).unwrap_or(input.clone())).map(|d| d.text),
        _ => fold_code(&input, f["task"].as_str(), f["budget"].as_u64().unwrap() as u32).map(|c| c.text),
    }
    .unwrap_or_else(|| panic!("{name}: nothing folded"));
    for k in strs(&f, "keep") {
        assert!(out.contains(&k), "{name}: missing {k:?} in\n{out}");
    }
    for k in strs(&f, "absent") {
        assert!(!out.contains(&k), "{name}: still has {k:?} in\n{out}");
    }
    if let Some(m) = f["marker"].as_str() {
        assert!(out.contains(m), "{name}: marker {m:?} in\n{out}");
    }
    if let Some(n) = f["note"].as_str() {
        assert!(out.contains(n), "{name}: note {n:?} in\n{out}");
    }
    if let Some(n) = f["note_prefix"].as_str() {
        assert!(out.contains(n), "{name}: note {n:?} in\n{out}");
    }
    assert!(out.len() < input.len());
    (input, out)
}

#[test]
fn fold_diff_context_and_generated_files() {
    let (input, out) = run("diff_context_and_generated");
    assert!(out.contains("-old = 1") && out.contains("+new = 2"));
    // every changed line outside generated files survives
    for l in input.lines().filter(|l| (l.starts_with('+') || l.starts_with('-')) && !l.starts_with("+++") && !l.starts_with("---")) {
        if !l.contains("version") {
            assert!(out.lines().any(|o| o == l), "changed line dropped: {l}");
        }
    }
}

#[test]
fn fold_diff_index_lines_are_the_lossless_step() {
    let f = fixture("diff_context_and_generated");
    let input = f["input"].as_str().unwrap();
    let stripped = strip_diff_index(input).unwrap();
    assert!(!stripped.contains("index 1a2b3c4..5d6e7f8") && !stripped.contains("index 9999999"));
    assert_eq!(stripped.lines().count() + 2, input.lines().count());
    assert!(strip_diff_index(&stripped).is_none());
    // a content line that reads like an index line is a context/removed line and keeps its prefix
    assert!(strip_diff_index("@@ -1 +1 @@\n-index abcd..ef01\n+x\n").is_none());
}

#[test]
fn fold_code_keeps_signatures_imports_and_task_bodies() {
    run("code_rust_task");
}

#[test]
fn fold_code_keeps_line_numbers() {
    let (_, out) = run("code_numbered_read");
    // the first kept line after the folded range continues the original numbering
    assert!(out.contains("    23\t}"), "{out}");
}

#[test]
fn fold_code_python_blocks() {
    run("code_python");
}

#[test]
fn fold_is_deterministic_and_leaves_small_items_alone() {
    let f = fixture("code_rust_task");
    let input = f["input"].as_str().unwrap();
    let a = fold_code(input, None, 1).unwrap();
    let b = fold_code(input, None, 1).unwrap();
    assert_eq!(a, b);
    assert!(fold_code("fn a() {\n  1\n}\n", None, 1).is_none());
    assert!(fold_diff("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n").is_none());
}

#[test]
fn fold_code_stops_when_the_item_fits() {
    let f = fixture("code_rust_task");
    let input = f["input"].as_str().unwrap();
    // a budget the item already fits leaves nothing to fold
    assert!(fold_code(input, None, 100_000).is_none());
}

/// Every `@@ -a,b +c,d @@` header of `diff` must count exactly the lines of the hunk body that follows it, and its start lines
/// must be the real line numbers of the first old and new line of the body.
fn assert_valid_hunks(diff: &str) {
    let lines: Vec<&str> = diff.lines().collect();
    let mut i = 0;
    while i < lines.len() {
        let Some(h) = lines[i].strip_prefix("@@ -") else {
            i += 1;
            continue;
        };
        let (old, rest) = h.split_once(" +").unwrap();
        let (new, _) = rest.split_once(" @@").unwrap();
        let pair = |s: &str| {
            let (a, b) = s.split_once(',').unwrap_or((s, "1"));
            (a.parse::<usize>().unwrap(), b.parse::<usize>().unwrap())
        };
        let ((_, oc), (_, nc)) = (pair(old), pair(new));
        let (mut o, mut n) = (0, 0);
        i += 1;
        while i < lines.len() && (o < oc || n < nc) {
            match lines[i].as_bytes().first() {
                Some(b'-') => o += 1,
                Some(b'+') => n += 1,
                Some(b'\\') => {}
                _ => {
                    o += 1;
                    n += 1;
                }
            }
            i += 1;
        }
        assert_eq!((o, n), (oc, nc), "hunk counts do not match the body in\n{diff}");
        assert!(
            i >= lines.len() || lines[i].starts_with("@@") || lines[i].starts_with("diff ") || lines[i].starts_with('[') || lines[i].starts_with("\\"),
            "body longer than its header counts: {:?}",
            lines[i]
        );
    }
}

#[test]
fn folded_diff_hunk_headers_match_their_bodies() {
    let f = fixture("diff_context_and_generated");
    let input = strip_diff_index(f["input"].as_str().unwrap()).unwrap();
    let out = fold_diff(&input).unwrap().text;
    assert_valid_hunks(&out);
    // leading context was dropped: the start lines moved to the first kept line (a context line 9 is line 10)
    assert!(out.contains("@@ -10,3 +10,3 @@"), "{out}");

    // Two changes far apart in one hunk become two hunks, each with its own start lines and counts, and a
    // function context after the closing @@ is kept.
    let mut d = String::from("diff --git a/x.rs b/x.rs\n--- a/x.rs\n+++ b/x.rs\n@@ -5,31 +5,32 @@ fn main()\n");
    for i in 0..10 {
        d.push_str(&format!(" top context line number {i} of the module\n"));
    }
    d.push_str("-gone\n+here\n+extra\n");
    for i in 0..15 {
        d.push_str(&format!(" middle context line number {i} of the module\n"));
    }
    d.push_str("-last old\n+last new\n");
    for i in 0..4 {
        d.push_str(&format!(" end {i}\n"));
    }
    let out = fold_diff(&d).unwrap().text;
    assert_valid_hunks(&out);
    assert_eq!(out.matches("\n@@ ").count(), 2, "{out}");
    assert!(out.contains("@@ -14,3 +14,4 @@ fn main()"), "{out}");
    assert!(out.contains("@@ -30,3 +31,3 @@ fn main()"), "{out}");
    for kept in ["-gone", "+here", "+extra", "-last old", "+last new"] {
        assert!(out.lines().any(|l| l == kept), "{kept}");
    }

    // A change at the end of a long hunk: the start lines follow the dropped context.
    let mut p = String::from("diff --git a/y b/y\n--- a/y\n+++ b/y\n@@ -3,10 +3,11 @@\n");
    for i in 0..10 {
        p.push_str(&format!(" unchanged context line number {i} of the module\n"));
    }
    p.push_str("+added\n");
    let out = fold_diff(&p).unwrap().text;
    assert_valid_hunks(&out);
    assert!(out.contains("@@ -12,1 +12,2 @@"), "{out}");

    // Unchanged diffs keep their header text byte for byte.
    let small = "diff --git a/z b/z\n--- a/z\n+++ b/z\n@@ -1,3 +1,3 @@\n a\n-b\n+c\n d\n";
    assert!(fold_diff(small).is_none());
}
