//! Matrix sub-kinds (plan 2026-11-05, slice M2): `sub_kind` refines `kind`, never replaces it. Table-driven, positive and
//! negative examples for every refined label, and a guard that `kind` / `detect_content_type` did not move.

use cc_compiler::content_type::{detect_content_type, filler_ratio, kind, sub_kind, FILLER_THRESHOLD, KINDS, SUB_KINDS};

fn lines(n: usize, f: impl Fn(usize) -> String) -> String {
    (0..n).map(f).collect::<Vec<_>>().join("\n")
}

fn python_trace() -> String {
    "Traceback (most recent call last):\n  File \"/srv/app/main.py\", line 41, in run\n    step()\n  File \"/srv/app/steps.py\", line 9, in step\n    load(path)\n  File \"/srv/app/io.py\", line 77, in load\n    return open(path).read()\nFileNotFoundError: [Errno 2] No such file or directory: 'x'".to_string()
}

fn java_trace() -> String {
    "java.lang.IllegalStateException: no value\n\tat com.acme.Store.get(Store.java:88)\n\tat com.acme.Api.handle(Api.java:41)\n\tat com.acme.Main.run(Main.java:12)\n\tat java.base/java.lang.Thread.run(Thread.java:833)".to_string()
}

fn grep_hits() -> String {
    lines(12, |i| format!("src/mod{}/file{}.py:{}:    value = compute({})", i % 3, i, 10 + i, i))
}

fn listing() -> String {
    lines(10, |i| format!("src/pkg{}/module_{}.rs", i % 4, i))
}

fn ls_long() -> String {
    lines(8, |i| format!("-rw-r--r-- 1 user group {} Oct 1 12:00 file{}.txt", 100 + i, i))
}

fn shell() -> String {
    "$ cargo build\n   Compiling foo v0.1.0\n    Finished dev [unoptimized] target(s) in 2.1s\n$ ls\nCargo.toml\nsrc".to_string()
}

fn b64() -> String {
    // 600 chars of mixed-case base64-like text, no spaces
    let alpha = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    (0..600).map(|i| alpha[(i * 7 + i / 3) % 64] as char).collect()
}

fn prose(filler: bool) -> String {
    let plain = "The service stores each record in a shard chosen by the hash of its key. Reads go to the nearest replica. Writes are acknowledged after two replicas confirm them. The nightly job compacts old shards and reports the sizes. Operators can pause the job from the console.";
    let fill = "Basically, the service really just stores each record in a shard that is chosen, quite simply, by the hash of its key. Actually, reads go to the nearest replica. Please note that writes are very much acknowledged in order to be safe after two replicas confirm them. Obviously the nightly job literally compacts old shards.";
    let one = if filler { fill } else { plain };
    (0..4).map(|_| one).collect::<Vec<_>>().join(" ")
}

fn log(repeat: bool) -> String {
    lines(40, |i| {
        if repeat && i % 8 < 5 {
            format!("2026-10-01T10:00:{:02}Z INFO worker[{}] - heartbeat ok id={:08x}", i % 60, 100 + i, i * 7919)
        } else {
            format!("2026-10-01T10:00:{:02}Z WARN worker[{}] - step_{}{} finished in {}ms id={:08x}", i % 60, 100 + i, (b'a' + (i % 26) as u8) as char, (b'a' + (i / 26) as u8) as char, 40 + i, i * 104729)
        }
    })
}

#[test]
fn positive_and_negative_examples() {
    let json_records = format!("[{}]", (0..6).map(|i| format!("{{\"id\": {i}, \"name\": \"n{i}\"}}")).collect::<Vec<_>>().join(", "));
    let json_mixed = "[{\"id\": 1}, {\"id\": 2, \"x\": 3}, {\"id\": 3}, {\"id\": 4}, {\"id\": 5}]".to_string();
    let json_plain = "{\"name\": \"a\", \"nested\": {\"k\": [1, 2, 3]}}".to_string();
    let diff = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n-a\n+b\n c".to_string();
    let html = "<!doctype html><html><body><p>hello</p></body></html>".to_string();
    let table = "a,b,c\n1,2,3\n4,5,6\n7,8,9\n1,1,1\n2,2,2".to_string();
    let code = "def f(x):\n    return x + 1\n\nclass A:\n    import os\n".to_string();
    let cases: Vec<(&str, String, &str)> = vec![
        ("json records", json_records, "json_records"),
        ("json with a different key set stays json", json_mixed, "json"),
        ("plain json", json_plain, "json"),
        ("diff keeps its kind", diff, "diff"),
        ("html keeps its kind", html, "html"),
        ("table keeps its kind", table, "table"),
        ("python trace", python_trace(), "stack_trace"),
        ("java trace", java_trace(), "stack_trace"),
        ("grep hits", grep_hits(), "grep_hits"),
        ("file listing", listing(), "file_listing"),
        ("ls -l listing", ls_long(), "file_listing"),
        ("shell session", shell(), "shell_output"),
        ("base64 blob", b64(), "base64_blob"),
        ("data uri blob", format!("data:image/png;base64,{}", b64()), "base64_blob"),
        ("log with repeats", log(true), "log_repeats"),
        ("log with unique lines", log(false), "log_unique"),
        ("filler prose", prose(true), "filler_prose"),
        ("plain prose", prose(false), "text"),
        ("source code stays code", code, "code"),
    ];
    for (name, text, want) in cases {
        assert_eq!(sub_kind(&text), want, "{name}");
        assert!(SUB_KINDS.contains(&sub_kind(&text)), "{name}: label not in SUB_KINDS");
    }
}

#[test]
fn near_misses_are_not_refined() {
    // A numbered list of words, a prose paragraph with a colon, a short hex id, two frame-like lines, a short blob.
    let negatives: Vec<(&str, String, &str)> = vec![
        ("two frames only", "Traceback (most recent call last):\n  File \"a.py\", line 1, in f\n  File \"b.py\", line 2, in g\nError".to_string(), "text"),
        ("four words per line", lines(8, |i| format!("item number {i} here")), "text"),
        ("short base64", "QUJDREVGR0hJSktMTU5PUA==".to_string(), "text"),
        ("prose with spaces is not a blob", prose(false).repeat(3), "text"),
        ("four paths among prose", format!("{}\nnote one\nnote two\nnote three", lines(3, |i| format!("a/b{i}.rs"))), "text"),
        ("dollar amounts are not a shell prompt", "Total: $ 5\nTax: $ 1\nSum: $ 6\nPaid".to_string(), "yaml"),
    ];
    for (name, text, base) in negatives {
        let got = sub_kind(&text);
        assert!(!matches!(got, "stack_trace" | "grep_hits" | "file_listing" | "shell_output" | "base64_blob"), "{name}: got {got}");
        assert_eq!(got, base, "{name}");
    }
}

#[test]
fn unrefined_sub_kind_equals_kind_and_kind_is_untouched() {
    let samples = [python_trace(), grep_hits(), listing(), shell(), b64(), prose(true), prose(false), log(true), log(false),
                   "plain words".to_string(), String::new(), "{\"a\": 1}".to_string()];
    for s in &samples {
        let sk = sub_kind(s);
        // A refinement only ever starts from the kind the passes already see.
        let k = kind(s);
        let ok = sk == k
            || matches!((k, sk), ("json", "json_records") | ("logs", "log_repeats" | "log_unique") | ("code", "grep_hits")
                | ("text" | "document" | "yaml" | "logs" | "code", "stack_trace" | "shell_output" | "base64_blob" | "file_listing")
                | ("text" | "document", "filler_prose"));
        assert!(ok, "kind {k} -> sub_kind {sk}");
        assert!(KINDS.contains(&k) && KINDS.contains(&detect_content_type(s)));
    }
}

#[test]
fn filler_ratio_measures_the_share_of_filler_words() {
    assert_eq!(filler_ratio(""), 0.0);
    assert_eq!(filler_ratio("the cat sat"), 0.0);
    // 1 of 4 words
    assert!((filler_ratio("it is really good") - 0.25).abs() < 1e-9);
    // a phrase counts all its words: 4 of 6
    assert!((filler_ratio("in order to win the game") - 0.5).abs() < 1e-9);
    assert!(filler_ratio(&prose(true)) >= FILLER_THRESHOLD, "{}", filler_ratio(&prose(true)));
    assert!(filler_ratio(&prose(false)) < FILLER_THRESHOLD, "{}", filler_ratio(&prose(false)));
    // case does not matter
    assert_eq!(filler_ratio("REALLY good"), filler_ratio("really good"));
}
