//! The conformance cases (`tests/conformance/<group>/*.json`, written by `make_cases.py`), run through
//! `cc_shape::json` — the exact calls the Python and Node bindings make. Each case is `{name, op, in, out}`; the
//! answer must contain every key of `out` with the same value (objects compared the same way, nested; arrays and
//! scalars exactly). `in.raw` is sent as that exact text in place of the body; errors answer `{"error": code}`.
use cc_shape::json as sj;
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

/// The case directories (also named so `scripts/check_parity.py` sees this runner).
const GROUPS: [&str; 24] = [
    "conformance/slots",
    "conformance/reply",
    "conformance/moderation",
    "conformance/vault",
    "conformance/guard",
    "conformance/compress",
    "conformance/notice",
    "conformance/turn",
    "conformance/tools",
    "conformance/conv",
    "conformance/responses_route",
    "conformance/responses_slots",
    "conformance/responses_reply",
    "conformance/responses_moderation",
    "conformance/responses_vault",
    "conformance/responses_guard",
    "conformance/responses_compress",
    "conformance/responses_notice",
    "conformance/responses_turn",
    "conformance/responses_tools",
    "conformance/responses_conv",
    "conformance/responses_unknown",
    "conformance/cohere_chat",
    "conformance/gemini",
];

fn contains(got: &Value, want: &Value) -> bool {
    match (got, want) {
        (Value::Object(g), Value::Object(w)) => w.iter().all(|(k, v)| g.get(k).is_some_and(|gv| contains(gv, v))),
        (Value::Array(g), Value::Array(w)) => g.len() == w.len() && g.iter().zip(w).all(|(a, b)| contains(a, b)),
        _ => got == want,
    }
}

fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v[k].as_str().unwrap_or_else(|| panic!("missing string {k} in case input"))
}

/// The document text a case sends: `raw`, else `field` serialized.
fn doc(input: &Value, field: &str) -> String {
    input["raw"].as_str().map_or_else(|| input[field].to_string(), str::to_string)
}

fn answer(r: Result<String, sj::Error>) -> Value {
    r.map_or_else(|e| json!({"error": e.code()}), |t| serde_json::from_str(&t).expect("the answer is JSON"))
}

fn run(op: &str, input: &Value) -> Value {
    let fam = || s(input, "family");
    match op {
        "slots" => answer(sj::slots(fam(), &doc(input, "body"))),
        "compress_slots" => answer(sj::compress_slots(fam(), &doc(input, "body"))),
        "scan_only_slots" => answer(sj::scan_only_slots(fam(), &doc(input, "body"))),
        "guard_pieces" => answer(sj::guard_pieces(fam(), &doc(input, "body"))),
        "moderation_pieces" => answer(sj::moderation_pieces(fam(), &doc(input, "body"))),
        "vault_slots" => answer(sj::vault_slots(fam(), &doc(input, "body"))),
        "reply_slots" => answer(sj::reply_slots(fam(), &doc(input, "reply"))),
        "tool_events" => answer(sj::tool_events(fam(), &doc(input, "body"))),
        "conversation_key_input" => answer(sj::conversation_key_input(fam(), &doc(input, "body"))),
        "starts_turn" => sj::starts_turn(fam(), &doc(input, "body")).map_or_else(|e| json!({"error": e.code()}), Value::Bool),
        "add_moderation_notice" => answer(sj::add_moderation_notice(fam(), &doc(input, "body"), s(input, "text"))),
        "route" => json!(sj::route(s(input, "method"), s(input, "path"))),
        "try_slots" => answer(sj::try_slots(fam(), &doc(input, "body"))),
        "set_slots" => answer(sj::set_slots(&doc(input, "body"), &input["edits"].to_string())),
        other => panic!("unknown op {other}"),
    }
}

#[test]
fn conformance_cases() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests");
    let mut n = 0;
    let mut failures = Vec::new();
    for g in GROUPS {
        let mut files: Vec<_> = fs::read_dir(root.join(g)).expect("group dir").map(|e| e.expect("entry").path()).collect();
        files.sort();
        assert!(!files.is_empty(), "{g} has no cases");
        for f in files {
            let case: Value = serde_json::from_str(&fs::read_to_string(&f).expect("read")).expect("case json");
            let got = run(s(&case, "op"), &case["in"]);
            if !contains(&got, &case["out"]) {
                let mut g = got.to_string();
                g.truncate(2000);
                failures.push(format!("{}: {}\n  got: {g}", f.display(), case["name"]));
            }
            n += 1;
        }
    }
    assert!(failures.is_empty(), "{} of {n} cases failed:\n{}", failures.len(), failures.join("\n"));
    assert!(n >= 170, "only {n} cases");
}
