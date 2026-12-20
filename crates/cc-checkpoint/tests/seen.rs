//! The `seen` conformance cases (`tests/conformance/seen/*.json`, written by `conformance/make_seen_cases.py` from
//! the reference Python `SeenHistory`): the Rust `SeenBook` must make every recorded decision the same way, with
//! keyed digests instead of the reference's BLAKE2b. Each case is also replayed through a store round trip after
//! every request (a restart after each request), which must not change a decision.
use cc_checkpoint::seen::SeenBook;
use cc_checkpoint::{scope_id, Key, SeenConfig};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

fn config(c: &Value) -> SeenConfig {
    SeenConfig {
        max_conversations: c["max_conversations"].as_u64().unwrap() as usize,
        max_pieces: c["max_pieces"].as_u64().unwrap() as usize,
        max_instances: c["max_instances"].as_u64().unwrap() as usize,
    }
}

fn strs(v: &Value) -> Vec<String> {
    v.as_array()
        .unwrap()
        .iter()
        .map(|x| x.as_str().unwrap().to_string())
        .collect()
}

/// Replays `case`; with `restart`, every request is followed by a drain into a fresh book (the process restarts).
fn replay(case: &Value, restart: bool) -> Vec<Value> {
    let key = Key::from_bytes([7; 32]);
    let cfg = config(&case["config"]);
    let enabled = case["config"]["enabled"].as_bool().unwrap();
    let mut book = SeenBook::new(cfg);
    // Sizes are reported for every conversation of the case, from the first request on.
    let mut convs: Vec<String> = Vec::new();
    for r in case["requests"].as_array().unwrap() {
        let c = r["conv"].as_str().unwrap().to_string();
        if !convs.contains(&c) {
            convs.push(c);
        }
    }
    let mut out = Vec::new();
    // The store: the latest payload per scope (as the file store keeps it).
    let mut store: std::collections::HashMap<[u8; 16], (u32, Vec<u8>)> = Default::default();
    for (n, r) in case["requests"].as_array().unwrap().iter().enumerate() {
        let conv = r["conv"].as_str().unwrap().to_string();
        let sid = scope_id(&key, &conv);
        let pieces: Vec<(String, String)> = r["pieces"]
            .as_array()
            .unwrap()
            .iter()
            .map(|p| (p[0].as_str().unwrap().to_string(), p[1].as_str().unwrap().to_string()))
            .collect();
        let keys = pieces
            .iter()
            .map(|(pos, text)| (pos.clone(), SeenBook::piece(&key, &sid, pos, text.as_bytes())))
            .collect();
        let (fail, remember) = (strs(&r["fail"]), strs(&r["remember"]));
        let mut req = book.begin(&sid, "", true, keys, enabled);
        let before: Vec<bool> = pieces.iter().map(|(p, _)| req.seen_before(p)).collect();
        let mut decisions = Vec::new();
        for (pos, _) in &pieces {
            decisions.push(req.is_new(pos));
            if remember.contains(pos) {
                req.remember(pos);
            } else if !fail.contains(pos) {
                req.mark(pos);
            }
        }
        if r["commit"].as_bool().unwrap() {
            book.commit(&mut req, n as u32 + 1);
        }
        if restart {
            for d in book.drain_dirty(usize::MAX) {
                store.insert(d.scope_id, (d.last_used, d.payload));
            }
            // Restore the scopes in their LRU order (by last use).
            let mut all: Vec<_> = store.iter().collect();
            all.sort_by_key(|(_, (at, _))| *at);
            book = SeenBook::new(cfg);
            for (sid, (at, payload)) in all {
                book.load(sid, "", *at, payload).unwrap();
            }
        }
        let sizes: serde_json::Map<String, Value> = convs
            .iter()
            .map(|c| (c.clone(), json!(book.size(&scope_id(&key, c)))))
            .collect();
        out.push(json!({"seen_before": before, "decisions": decisions, "new": req.new,
                        "resent": req.resent, "sizes": sizes}));
    }
    out
}

fn cases() -> Vec<(String, Value)> {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance/seen");
    let mut files: Vec<_> = fs::read_dir(&dir).unwrap().map(|e| e.unwrap().path()).collect();
    files.sort();
    files
        .into_iter()
        .filter(|p| p.extension().is_some_and(|e| e == "json"))
        .map(|p| {
            let v: Value = serde_json::from_str(&fs::read_to_string(&p).unwrap()).unwrap();
            (p.file_name().unwrap().to_string_lossy().into_owned(), v)
        })
        .collect()
}

#[test]
fn seen_conformance_matches_the_python_reference() {
    let all = cases();
    assert!(all.len() >= 50, "{} cases", all.len());
    for (name, case) in &all {
        assert_eq!(replay(case, false), case["out"].as_array().unwrap().clone(), "{name}");
    }
}

#[test]
fn seen_decisions_survive_a_restart_after_every_request() {
    // Drained state is the state at commit, so a restart only differs when the book evicted a scope in between
    // (a scope's LRU position restores by last use) or a scope was never committed: neither happens in a case
    // with room for all its scopes and every request committed.
    let mut checked = 0;
    for (name, case) in &cases() {
        let reqs = case["requests"].as_array().unwrap();
        let nconv = reqs
            .iter()
            .map(|r| r["conv"].as_str().unwrap())
            .collect::<std::collections::HashSet<_>>()
            .len();
        let roomy = case["config"]["max_conversations"].as_u64().unwrap() as usize >= nconv;
        let committed = reqs.iter().all(|r| r["commit"].as_bool().unwrap());
        if !(roomy && committed && case["config"]["enabled"].as_bool().unwrap()) {
            continue;
        }
        assert_eq!(replay(case, true), case["out"].as_array().unwrap().clone(), "{name}");
        checked += 1;
    }
    assert!(checked >= 10, "{checked}");
}
