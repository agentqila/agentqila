//! The checkpoint's pin path in `process` (C3 R3 cache recovery, Task 3).
//!
//! A restart is simulated by `clear_process_cache()` with the checkpoint (its book) kept. The checkpoint and the
//! result cache are process-wide, so every test here holds one lock.

use cc_checkpoint::{item_digest, out_digest, scope, scope_id, BookConfig, ItemFields, Key, Pin};
use cc_compiler::process::{
    checkpoint, checkpoint_missing, clear_process_cache, close_checkpoint, gain_gate, open_checkpoint, process, process_many,
    process_uncached, set_gain_gate, Checkpoint, ProcessRequest,
};
use std::sync::{Arc, Mutex, MutexGuard};

static LOCK: Mutex<()> = Mutex::new(());

fn serial() -> MutexGuard<'static, ()> {
    LOCK.lock().unwrap_or_else(|e| e.into_inner())
}

fn key() -> Key {
    Key::from_bytes(*b"task3-checkpoint-test-key-000001")
}

fn open() -> Arc<Checkpoint> {
    open_checkpoint(key(), BookConfig::default())
}

fn prose(tag: &str, n: usize) -> String {
    (0..n)
        .map(|i| {
            format!(
                "Paragraph {i} of {tag} explains in order to make sure that the proxy handles   request {i}.  \
                 It is resent later, and   it is very important that the result is the same."
            )
        })
        .collect::<Vec<_>>()
        .join("\n\n")
}

/// Tool output over the 6,000-token selection trigger, about two topics.
fn oversized_tool_output(tag: &str) -> String {
    let mut lines = vec![format!("Run report {tag}:")];
    for i in 0..700 {
        if i % 2 == 0 {
            lines.push(format!(
                "Step {i}: the database migration on shard s{i} wrote {} rows and the schema check passed.",
                i * 7
            ));
        } else {
            lines.push(format!(
                "Step {i}: the network client to host h{i} saw a timeout after {} ms and the retry succeeded.",
                i * 3
            ));
        }
    }
    lines.join("\n")
}

fn req<'a>(text: &'a str, scope: &'a str, source_type: &'a str, level: &'a str) -> ProcessRequest<'a> {
    let mut r = ProcessRequest::new(text, source_type, "x");
    r.level = level;
    r.reuse_scope = Some(scope);
    if source_type == "tool" {
        r.dict_compress_enabled = false;
        r.shorthand_enabled = false;
    }
    r
}

fn located(scope_str: &str, r: &ProcessRequest) -> ([u8; 16], [u8; 16]) {
    let sid = scope_id(&key(), scope_str);
    let fields = ItemFields {
        text: r.text,
        source_type: r.source_type,
        source_name: r.source_name,
        dict_compress_enabled: r.dict_compress_enabled,
        shorthand_enabled: r.shorthand_enabled,
        safety_enabled: r.safety_enabled,
        redact_pii: r.redact_pii,
    };
    (sid, item_digest(&key(), &sid, &fields))
}

#[test]
fn process_restores_the_first_level_after_a_restart() {
    let _g = serial();
    let cp = open();
    let sc = scope("proxy", "", "conv-level").unwrap();
    let text = prose("level", 30);
    let first = process(&req(&text, &sc, "llm_call", "O0"));
    assert_eq!(first.checkpoint, "pinned");
    let o2 = process_uncached(&req(&text, &sc, "llm_call", "O2"));
    assert_ne!(first.output, o2.output, "the test needs O0 and O2 to differ");

    clear_process_cache();
    let after = process(&req(&text, &sc, "llm_call", "O2"));
    assert!(after.from_checkpoint);
    assert!(!after.from_cache);
    assert_eq!(after.checkpoint, "restored");
    assert_eq!(after.output, first.output);
    assert_eq!(after.effective_level, "O0");
    assert!(cp.stats().pins_restored >= 1);

    // Back in the result cache: a hit, not a second restore.
    let again = process(&req(&text, &sc, "llm_call", "O3"));
    assert!(again.from_cache && !again.from_checkpoint);
    assert_eq!(again.output, first.output);
    close_checkpoint();
}

#[test]
fn process_restores_a_tool_output_selection_under_another_task() {
    let _g = serial();
    open();
    let sc = scope("proxy", "", "conv-select").unwrap();
    let text = oversized_tool_output("select");
    let mut a = req(&text, &sc, "tool", "O2");
    a.task = Some("database migration schema rows");
    let first = process(&a);
    assert!(first.select_applied, "{}", first.select_skip);
    assert_eq!(first.checkpoint, "pinned");
    let mut b = a;
    b.task = Some("network timeout retry host");
    assert_ne!(process_uncached(&b).output, first.output, "the test needs the tasks to select differently");

    clear_process_cache();
    let after = process(&b);
    assert!(after.from_checkpoint);
    assert_eq!(after.output, first.output);
    assert!(after.select_applied);

    // With no task at all, the pinned selection is still replayed.
    clear_process_cache();
    let mut none = a;
    none.task = None;
    let replay = process(&none);
    assert!(replay.from_checkpoint);
    assert_eq!(replay.output, first.output);
    close_checkpoint();
}

#[test]
fn process_with_a_forged_pin_sends_current_parameter_bytes_and_counts_it() {
    let _g = serial();
    let cp = open();
    let sc = scope("proxy", "ws1", "conv-forged").unwrap();
    let prose_text = prose("forged", 30);
    let tool_text = oversized_tool_output("forged");
    process(&req(&prose_text, &sc, "llm_call", "O0"));
    let mut t = req(&tool_text, &sc, "tool", "O2");
    t.task = Some("database migration schema rows");
    let tool_first = process(&t);
    assert!(tool_first.select_applied);

    let (sid, _) = located(&sc, &t);
    let real = cp.lookup(&req(&prose_text, &sc, "llm_call", "O0")).expect("pinned");
    let real_tool = cp.lookup(&t).expect("pinned");
    let forged = [
        // A level other than the one compiled at.
        ("level", &prose_text, "llm_call", Pin { level: 3, ..real.clone() }),
        // An output digest that is not the bytes sent.
        ("out", &prose_text, "llm_call", Pin { out: [7; 16], ..real.clone() }),
        // Sentences the selection did not keep.
        ("mask", &tool_text, "tool", Pin { mask: Some(vec![0, 1, 2, 3]), ..real_tool.clone() }),
    ];
    for (what, text, source, pin) in forged {
        assert!(cp.book().replace(&sid, pin, now()).unwrap(), "{what}");
        clear_process_cache();
        let before = cp.stats().pins_mismatched;
        let mut r = req(text, &sc, source, "O2");
        r.task = Some("network timeout retry host");
        let out = process(&r);
        assert!(!out.from_checkpoint, "{what}");
        assert_eq!(out.checkpoint, "mismatched", "{what}");
        assert_eq!(out.output, process_uncached(&r).output, "{what}: current-parameter bytes");
        assert_eq!(cp.stats().pins_mismatched, before + 1, "{what}");
        // Re-pinned at the current parameters: the next restart restores these bytes.
        let repinned = cp.lookup(&r).expect("re-pinned");
        assert_eq!(repinned.level, 2, "{what}");
        assert_eq!(repinned.out, out_digest(&key(), &sid, &repinned.item, &out.output), "{what}");
        clear_process_cache();
        let restored = process(&r);
        assert!(restored.from_checkpoint, "{what}");
        assert_eq!(restored.output, out.output, "{what}");
    }
    close_checkpoint();
}

#[test]
fn process_never_applies_another_scopes_pin() {
    let _g = serial();
    let cp = open();
    let text = prose("scopes", 30);
    let sc_a = scope("proxy", "ws-a", "conv-1").unwrap();
    let a = process(&req(&text, &sc_a, "llm_call", "O0"));
    let pin_a = cp.lookup(&req(&text, &sc_a, "llm_call", "O0")).expect("pinned");

    // (other scope, workspace, copy the pin as is (true) or under the other scope's item digest (false))
    let cases = [
        (scope("proxy", "ws-b", "conv-1").unwrap(), "ws-b", true), // another workspace
        (scope("proxy", "ws-a", "conv-2").unwrap(), "ws-a", true), // another conversation
        (scope("proxy", "ws-c", "conv-1").unwrap(), "ws-c", false),
        (scope("proxy", "ws-a", "conv-3").unwrap(), "ws-a", false),
    ];
    for (sc_b, ws, as_is) in cases {
        let rb = req(&text, &sc_b, "llm_call", "O2");
        let (sid_b, item_b) = located(&sc_b, &rb);
        assert_ne!(item_b, pin_a.item, "item digests are bound to their scope");
        let copied = if as_is { pin_a.clone() } else { Pin { item: item_b, ..pin_a.clone() } };
        cp.book().insert_if_absent(&sid_b, ws, copied, now()).unwrap();
        clear_process_cache();
        let before = cp.stats().pins_mismatched;
        let b = process(&rb);
        assert!(!b.from_checkpoint, "{sc_b:?}");
        assert_eq!(b.output, process_uncached(&rb).output, "{sc_b:?}");
        assert_ne!(b.output, a.output, "{sc_b:?}");
        if as_is {
            assert_eq!(b.checkpoint, "pinned", "a copied pin is never found: {sc_b:?}");
        } else {
            assert_eq!(b.checkpoint, "mismatched", "the output digest is bound to its scope: {sc_b:?}");
            assert_eq!(cp.stats().pins_mismatched, before + 1);
        }
    }
    close_checkpoint();
}

#[test]
fn process_result_cache_is_keyed_by_workspace() {
    let _g = serial();
    open();
    let text = prose("workspaces", 12);
    let one = scope("proxy", "ws-one", "conv-same").unwrap();
    let two = scope("proxy", "ws-two", "conv-same").unwrap();
    let a = process(&req(&text, &one, "llm_call", "O2"));
    let b = process(&req(&text, &two, "llm_call", "O2"));
    assert!(!a.from_cache && !b.from_cache, "two workspaces, same text: two misses");
    assert_eq!((a.checkpoint, b.checkpoint), ("pinned", "pinned"));
    assert!(process(&req(&text, &one, "llm_call", "O2")).from_cache);
    close_checkpoint();
}

#[test]
fn process_without_a_checkpoint_or_its_scope_takes_todays_path() {
    let _g = serial();
    close_checkpoint();
    let text = prose("today", 25);
    let sc = scope("proxy", "", "conv-today").unwrap();
    let out = process(&req(&text, &sc, "llm_call", "O0"));
    assert_eq!(out.checkpoint, "");
    assert_eq!(out.output, process_uncached(&req(&text, &sc, "llm_call", "O0")).output);

    let cp = open();
    for other in ["conv-plain", "a\u{1f}b", "\u{1f}ws\u{1f}c", "p\u{1f}w\u{1f}", "a\u{1f}b\u{1f}c\u{1f}d"] {
        let r = req(&text, other, "llm_call", "O1");
        let out = process(&r);
        assert_eq!(out.checkpoint, "", "{other:?}");
        assert!(cp.lookup(&r).is_none());
    }
    assert_eq!(cp.stats().pins_pinned, 0);
    close_checkpoint();
}

#[test]
fn process_many_takes_the_pin_path() {
    let _g = serial();
    let cp = open();
    let sc = scope("proxy", "", "conv-many").unwrap();
    let texts: Vec<String> = (0..24).map(|i| prose(&format!("many-{i}"), 6 + i % 5)).collect();
    let first: Vec<_> = texts.iter().map(|t| req(t, &sc, "llm_call", "O0")).collect();
    let a = process_many(&first, 4);
    assert!(a.iter().all(|o| o.checkpoint == "pinned"));
    clear_process_cache();
    let later: Vec<_> = texts.iter().map(|t| req(t, &sc, "llm_call", "O3")).collect();
    let b = process_many(&later, 4);
    assert!(b.iter().all(|o| o.from_checkpoint));
    assert_eq!(
        a.iter().map(|o| &o.output).collect::<Vec<_>>(),
        b.iter().map(|o| &o.output).collect::<Vec<_>>()
    );
    assert!(cp.stats().pins_restored >= 24);
    close_checkpoint();
}

#[test]
fn process_gain_gate_change_starts_a_new_epoch() {
    let _g = serial();
    let cp = open();
    let sc = scope("proxy", "", "conv-gate").unwrap();
    let text = prose("gate", 20);
    process(&req(&text, &sc, "llm_call", "O0"));
    assert!(cp.lookup(&req(&text, &sc, "llm_call", "O0")).is_some());
    let old = gain_gate();
    let mut gate = old;
    gate.min_gain_tokens += 1;
    set_gain_gate(gate);
    let now_cp = checkpoint().expect("still open");
    assert_ne!(now_cp.book().compat(), cp.book().compat());
    assert!(now_cp.lookup(&req(&text, &sc, "llm_call", "O0")).is_none(), "old epoch's pins dropped");
    assert_eq!(now_cp.stats().pins_pinned, cp.stats().pins_pinned, "counts carry over");
    set_gain_gate(old);
    assert_eq!(checkpoint().unwrap().book().compat(), cp.book().compat());
    close_checkpoint();
}

fn now() -> u32 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_secs() as u32
}

#[test]
fn checkpoint_missing_names_what_another_replica_must_read_then_restores_its_bytes() {
    // C3 R3 SO16: replica A compiles and writes its new pins through (drain_scope); replica B (an empty result cache
    // and book under the same key) asks which items it lacks, loads exactly those pins and sends A's bytes.
    let _g = serial();
    let a = open();
    let sc = scope("proxy", "ws_a", "conv-replicas").unwrap();
    let (t1, t2) = (prose("replica-one", 30), prose("replica-two", 20));
    let first = process(&req(&t1, &sc, "llm_call", "O0"));
    assert_eq!(first.checkpoint, "pinned");
    let (sid, item1) = located(&sc, &req(&t1, &sc, "llm_call", "O0"));
    assert!(checkpoint_missing(&[req(&t1, &sc, "llm_call", "O2")]).is_empty(), "in the result cache");
    let missing = checkpoint_missing(&[req(&t1, &sc, "llm_call", "O2"), req(&t2, &sc, "llm_call", "O2"),
                                       req(&t1, &sc, "llm_call", "O3")]);
    let (_, item2) = located(&sc, &req(&t2, &sc, "llm_call", "O2"));
    assert_eq!(missing, vec![(sid, vec![item2])], "only the uncompiled item, once");
    let mut plain = req(&t2, &sc, "llm_call", "O2");
    plain.reuse_scope = None;
    assert!(checkpoint_missing(&[plain]).is_empty(), "no scope: never asked");
    let written = a.book().drain_scope(&sid).expect("write-through batch");
    assert_eq!(written.1.len(), 1);
    close_checkpoint();

    clear_process_cache();
    let b = open(); // replica B: same key, empty book
    let missing = checkpoint_missing(&[req(&t1, &sc, "llm_call", "O2")]);
    assert_eq!(missing, vec![(sid, vec![item1])]);
    let pins = written.1.into_iter().map(|d| d.pin).collect();
    assert_eq!(b.book().load(&written.0, pins, now()).loaded, 1);
    assert!(checkpoint_missing(&[req(&t1, &sc, "llm_call", "O2")]).is_empty(), "pinned now");
    let after = process(&req(&t1, &sc, "llm_call", "O2"));
    assert_eq!(after.checkpoint, "restored");
    assert_eq!(after.output, first.output);
    close_checkpoint();
    assert!(checkpoint_missing(&[req(&t1, &sc, "llm_call", "O2")]).is_empty(), "no checkpoint open");
}
