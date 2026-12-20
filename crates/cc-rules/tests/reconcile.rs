//! Gateway reconciliation (C3 R3, Task 2): the R-fixtures (tests/reconcile/R*.json, replayed by the Python and Node
//! bindings too), the matched-share boundary, the spoofed-id rule and a no-panic fuzz over hostile input.
//!
//! Fixture format: `{name, steps: [{call, args, expect | expect_error, forbidden?}]}`. Calls (through the JSON entry
//! points in `cc_rules::api`): `reply_facts {kind, headers: [[name, value]]}`; `parse_logs {kind, page}` (`page` a
//! string is passed as is, any other JSON value as its JSON text); `reconcile {cc_rows, gw_rows, prices, params?}`.
//! `expect` is compared exactly (the whole answer); `expect_error` is the fixed error code; `forbidden` lists strings
//! that must not occur anywhere in the answer text (content the parser must drop).
use cc_rules::api;
use cc_rules::cost::Prices;
use cc_rules::reconcile::{self, CcRow, GwRow, Params, Verdict};
use serde_json::{json, Value};
use std::path::PathBuf;

fn fixtures() -> Vec<(String, Value)> {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests").join("reconcile");
    let mut paths: Vec<PathBuf> = std::fs::read_dir(&dir)
        .unwrap()
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.extension().is_some_and(|x| x == "json"))
        .collect();
    paths.sort();
    paths
        .into_iter()
        .map(|p| {
            let name = p.file_name().unwrap().to_string_lossy().into_owned();
            (name, serde_json::from_str(&std::fs::read_to_string(&p).unwrap()).unwrap())
        })
        .collect()
}

fn text(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn call(step: &Value) -> Result<String, String> {
    let a = &step["args"];
    let kind = a["kind"].as_str().unwrap_or("");
    match step["call"].as_str().unwrap() {
        "reply_facts" => api::reply_facts_json(kind, &a["headers"].to_string()),
        "parse_logs" => match a.get("cc_keys") {
            Some(keys) => api::parse_logs_keyed_json(kind, &text(&a["page"]), &keys.to_string()),
            None => api::parse_logs_json(kind, &text(&a["page"])),
        },
        "reconcile" => api::reconcile_json(
            &a["cc_rows"].to_string(),
            &a["gw_rows"].to_string(),
            &a["prices"].to_string(),
            &a.get("params").map(Value::to_string).unwrap_or_default(),
        ),
        other => panic!("unknown call {other}"),
    }
}

#[test]
fn reconcile_fixtures_pass() {
    let all = fixtures();
    for i in 1..=20 {
        let prefix = format!("R{i:02}-");
        assert!(all.iter().any(|(f, _)| f.starts_with(&prefix)), "no fixture {prefix}");
    }
    let mut errs = Vec::new();
    for (file, case) in &all {
        for (i, step) in case["steps"].as_array().unwrap().iter().enumerate() {
            let at = format!("{file} step {}", i + 1);
            match (call(step), step.get("expect_error").and_then(Value::as_str)) {
                (Ok(got), Some(code)) => errs.push(format!("{at}: want error {code}, got {got}")),
                (Err(e), Some(code)) => {
                    if e != code {
                        errs.push(format!("{at}: want error {code}, got error {e}"));
                    }
                }
                (Err(e), None) => errs.push(format!("{at}: unexpected error {e}")),
                (Ok(got), None) => {
                    let v: Value = serde_json::from_str(&got).unwrap();
                    if v != step["expect"] {
                        errs.push(format!("{at}:\n  want {}\n  got  {got}", step["expect"]));
                    }
                    for f in step.get("forbidden").and_then(Value::as_array).into_iter().flatten() {
                        let f = f.as_str().unwrap();
                        if got.contains(f) {
                            errs.push(format!("{at}: answer contains forbidden {f:?}"));
                        }
                    }
                }
            }
        }
    }
    assert!(errs.is_empty(), "{}", errs.join("\n"));
}

const T: i64 = 1_791_779_400_000;

fn prices() -> Prices {
    Prices::from_json(r#"{"models": [["m-a", {"input": 1.0, "output": 2.0, "cached_input": 0.1}]]}"#).unwrap()
}

fn cc_row(id: &str, input: i64, at: i64, merged: bool) -> CcRow {
    CcRow {
        request_id: id.into(),
        model: "m-a".into(),
        input_tokens: input,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        cache_write_1h_tokens: 0,
        output_tokens: 0,
        at_ms: at,
        gateway_call_id: None,
        merged_metadata: merged,
        gateway_cache_hit: false,
        relay_of: None,
    }
}

fn gw_row(id: &str, input: i64, cost: i64, at: i64, cc_request_id: Option<&str>) -> GwRow {
    GwRow {
        gw_id: id.into(),
        call_id: None,
        cc_request_id: cc_request_id.map(str::to_string),
        model: "m-a".into(),
        input_tokens: input,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        output_tokens: 0,
        cost_micros: Some(cost),
        cache_hit: false,
        at_ms: at,
        error: None,
        cc_key: None,
    }
}

/// 100 CC rows with distinct token counts (no fingerprint collisions), `matched` of them named by a gateway row.
fn share_case(n: usize, matched: usize) -> (Vec<CcRow>, Vec<GwRow>) {
    let cc: Vec<CcRow> = (0..n).map(|i| cc_row(&format!("r{i}"), 1000 + i as i64, T, true)).collect();
    let mut gw: Vec<GwRow> = (0..matched).map(|i| gw_row(&format!("g{i}"), 1000 + i as i64, 1000 + i as i64, T, Some(&format!("r{i}")))).collect();
    // the rest of the gateway side exists but cannot match (other tokens, an hour away)
    gw.extend((matched..n).map(|i| gw_row(&format!("g{i}"), 5_000_000 + i as i64, 1, T + 3_600_000, None)));
    (cc, gw)
}

#[test]
fn matched_share_boundary_is_99_percent_on_each_side() {
    let (cc, gw) = share_case(100, 99);
    let r = reconcile::reconcile(&cc, &gw, &prices(), &Params::default()).unwrap();
    assert_eq!((r.matched, r.unmatched_cc, r.unmatched_gw), (99, 1, 1));
    assert_eq!(r.verdict, Verdict::Ok, "99 of 100 is enough");
    let (cc, gw) = share_case(100, 98);
    let r = reconcile::reconcile(&cc, &gw, &prices(), &Params::default()).unwrap();
    assert_eq!(r.verdict, Verdict::Drift, "98 of 100 is not");
    // 99 of 99 CC rows, but 99 of 101 gateway rows: the gateway side fails the share
    let (cc, mut gw) = share_case(99, 99);
    gw.push(gw_row("x1", 9_000_001, 1, T + 7_200_000, None));
    gw.push(gw_row("x2", 9_000_002, 1, T + 7_200_000, None));
    let r = reconcile::reconcile(&cc, &gw, &prices(), &Params::default()).unwrap();
    assert_eq!(r.verdict, Verdict::Drift);
}

#[test]
fn a_spoofed_request_id_never_matches_by_id() {
    // r_victim is a request CC merged; the attacker's request (merged false) carries cc_request_id = r_victim in its
    // own metadata. With the victim's real row present, both claim the id and neither matches by it.
    let victim = cc_row("r_victim", 1000, T, true);
    let attacker = cc_row("r_attacker", 2000, T, false);
    let real = gw_row("g_real", 1000, 1000, T, Some("r_victim"));
    let spoof = gw_row("g_spoof", 3000, 3000, T + 3_600_000, Some("r_victim"));
    let r = reconcile::reconcile(&[victim, attacker.clone()], &[real, spoof], &prices(), &Params::default()).unwrap();
    assert_eq!(r.matched_by.cc_request_id, 0);
    assert!(r.unmatched_gw_ids.contains(&"g_spoof".to_string()));
    // a gateway row naming the attacker's own (unmerged) request id is not trusted either
    let own = gw_row("g_own", 9999, 9999, T + 3_600_000, Some("r_attacker"));
    let r = reconcile::reconcile(std::slice::from_ref(&attacker), &[own], &prices(), &Params::default()).unwrap();
    assert_eq!((r.matched, r.unmatched_cc, r.unmatched_gw), (0, 1, 1));
    // the same row is trusted once CC records that it merged the id
    let mut merged = attacker;
    merged.merged_metadata = true;
    let own = gw_row("g_own", 9999, 9999, T + 3_600_000, Some("r_attacker"));
    let r = reconcile::reconcile(&[merged], &[own], &prices(), &Params::default()).unwrap();
    assert_eq!(r.matched_by.cc_request_id, 1);
}

#[test]
fn money_sums_are_exact_integers_at_scale() {
    // 0.1 + 0.2 style float drift cannot appear: 100,000 gateway rows of 0.000123456 USD sum to exactly 12,300,000.
    let page = json!({"data": (0..100_000).map(|i| json!({"request_id": format!("c{i}"), "spend": 0.000123456,
        "prompt_tokens": 1, "completion_tokens": 1, "model": "m-a", "startTime": "2026-10-12T04:30:00Z"})).collect::<Vec<_>>()});
    let p = reconcile::parse_logs(reconcile::Kind::Litellm, &page.to_string()).unwrap();
    assert_eq!(p.rows.iter().map(|r| r.cost_micros.unwrap()).sum::<i64>(), 12_300_000);
}

/// Deterministic xorshift for the fuzz.
struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn pick<'a>(&mut self, xs: &[&'a str]) -> &'a str {
        xs[(self.next() % xs.len() as u64) as usize]
    }
}

#[test]
fn hostile_input_never_panics() {
    let pieces = [
        "{", "}", "[", "]", ",", ":", "\"", "NaN", "-Infinity", "Infinity", "1e999", "-1", "0.000123456", "null", "true",
        "\"data\"", "\"request_id\"", "\"spend\"", "\"startTime\"", "\"2026-10-12T04:30:00Z\"", "\"metadata\"",
        "\"cc_request_id\"", "\"cost\"", "\"id\"", "\"created_at\"", "\\", "\n", "\u{0}", "é", "\"\\u0000\"", "99999999999999999999",
    ];
    let mut rng = Rng(0x9e37_79b9_7f4a_7c15);
    for _ in 0..20_000 {
        let n = (rng.next() % 40) as usize;
        let s: String = (0..n).map(|_| rng.pick(&pieces)).collect();
        for kind in ["litellm", "portkey", "other"] {
            let _ = api::parse_logs_json(kind, &s);
            let _ = api::reply_facts_json(kind, &s);
        }
        let _ = api::reconcile_json(&s, "[]", "{}", "");
        let _ = api::reconcile_json("[]", &s, "{}", &s);
    }
    // header values that look like numbers in every way
    for v in ["", " ", "1e", "e5", "+", "-", ".", "1..2", "１", "0x1", "1_000", "9".repeat(70).as_str(), "1e-9999", "1e+9999"] {
        let h = json!([["x-litellm-response-cost", v]]).to_string();
        let got: Value = serde_json::from_str(&api::reply_facts_json("litellm", &h).unwrap()).unwrap();
        assert!(got["provisional_cost_micros"].is_null() || got["provisional_cost_micros"].as_i64().is_some(), "{v}");
    }
    // deep nesting is refused, not overflowed
    let deep = format!("{}{}", "[".repeat(100_000), "]".repeat(100_000));
    assert_eq!(api::parse_logs_json("litellm", &deep), Err("invalid_page".into()));
    assert!(api::reconcile_json(&deep, "[]", "{}", "").is_err());
    // too many headers / an oversized page are fixed errors
    let many = Value::Array((0..600).map(|i| json!([format!("h{i}"), "v"])).collect()).to_string();
    assert_eq!(api::reply_facts_json("litellm", &many), Err("invalid_headers".into()));
    let big = " ".repeat(reconcile::MAX_PAGE_BYTES + 1);
    assert_eq!(api::parse_logs_json("portkey", &big), Err("page_too_large".into()));
}

#[test]
fn errors_never_echo_input() {
    let marker = "ECHO_ME_9f2c";
    let cases = [
        api::parse_logs_json(marker, ""),
        api::parse_logs_json("litellm", marker),
        api::reply_facts_json("litellm", marker),
        api::reconcile_json(marker, "[]", "{}", ""),
        api::reconcile_json("[]", marker, "{}", ""),
        api::reconcile_json("[]", "[]", &format!(r#"{{"{marker}": 5}}"#), ""),
        api::reconcile_json("[]", "[]", "{}", &format!(r#"{{"pull_error": "{marker}"}}"#)),
    ];
    for c in cases {
        let e = c.unwrap_err();
        assert!(!e.contains(marker) && !e.contains("ECHO"), "{e}");
    }
}
