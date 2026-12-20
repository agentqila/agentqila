//! Cost of the checkpoint on the `process` paths (C3 R3 cache recovery, Task 3).
//!
//!     cargo bench -p cc-compiler --bench checkpoint_miss
//!
//! - miss-path overhead: what a result-cache miss in a checkpoint scope adds before compiling — the scope check, the
//!   keyed scope and item digests and the book read — for an 8 KiB item in a conversation of 10,000 pins, with and
//!   without a pin; and the recording cost (keyed output digest and insert). The lookup's p95 must stay within
//!   20 µs (the bench exits non-zero otherwise).
//! - hit path: `process` on a cached item with no checkpoint open and with one open (the hit path does not consult
//!   the checkpoint, so the two should be within noise).
//!
//! No benchmark framework (no new dependencies): each case is timed per call over many calls and reported as
//! p50 / p95 in microseconds.

use cc_checkpoint::{item_digest, out_digest, scope, scope_id, BookConfig, ItemFields, Key, Pin};
use cc_compiler::process::{close_checkpoint, open_checkpoint, process, ProcessRequest};
use std::hint::black_box;
use std::time::Instant;

const ROUNDS: usize = 20_000;
const LOOKUP_P95_LIMIT_US: f64 = 20.0;

fn percentiles(mut ns: Vec<u128>) -> (f64, f64) {
    ns.sort_unstable();
    let at = |q: f64| ns[((ns.len() as f64 - 1.0) * q) as usize] as f64 / 1000.0;
    (at(0.50), at(0.95))
}

fn time(mut f: impl FnMut()) -> (f64, f64) {
    for _ in 0..1000 {
        f();
    }
    let mut ns = Vec::with_capacity(ROUNDS);
    for _ in 0..ROUNDS {
        let t = Instant::now();
        f();
        ns.push(t.elapsed().as_nanos());
    }
    percentiles(ns)
}

fn text_8k(tag: &str) -> String {
    let mut s = String::new();
    let mut i = 0;
    while s.len() < 8 * 1024 {
        s.push_str(&format!("Line {i} of {tag}: the proxy resends the conversation and compiles it again.\n"));
        i += 1;
    }
    s.truncate(8 * 1024);
    s
}

fn now() -> u32 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs() as u32)
}

fn main() {
    let key = Key::from_bytes(*b"bench-checkpoint-key-00000000001");
    let cp = open_checkpoint(key.clone(), BookConfig::default());
    let sc = scope("proxy", "ws-bench", "conv-bench").expect("scope");
    let sid = scope_id(&key, &sc);
    fn fields(text: &str) -> ItemFields<'_> {
        ItemFields {
        text,
        source_type: "llm_call",
        source_name: "assistant",
        dict_compress_enabled: true,
        shorthand_enabled: true,
        safety_enabled: true,
        redact_pii: false,
        }
    }
    // A conversation of 10,000 pins.
    for i in 0..10_000 {
        let t = format!("filler item {i}");
        let item = item_digest(&key, &sid, &fields(&t));
        let pin = Pin { item, level: 2, mask: None, out: [1; 16], at: now() };
        cp.book().insert_if_absent(&sid, "ws-bench", pin, now()).expect("insert");
    }
    let pinned_text = text_8k("pinned");
    let unpinned_text = text_8k("unpinned");
    let pinned_item = item_digest(&key, &sid, &fields(&pinned_text));
    cp.book()
        .insert_if_absent(&sid, "ws-bench", Pin { item: pinned_item, level: 0, mask: None, out: [2; 16], at: now() }, now())
        .expect("insert");
    let mut pinned_req = ProcessRequest::new(&pinned_text, "llm_call", "assistant");
    pinned_req.reuse_scope = Some(&sc);
    let mut unpinned_req = pinned_req;
    unpinned_req.text = &unpinned_text;
    assert!(cp.lookup(&pinned_req).is_some() && cp.lookup(&unpinned_req).is_none());

    let (l50, l95) = time(|| {
        black_box(cp.lookup(black_box(&pinned_req)));
    });
    println!("miss path, lookup (8 KiB, pin present):   p50 {l50:7.2} us   p95 {l95:7.2} us");
    let (u50, u95) = time(|| {
        black_box(cp.lookup(black_box(&unpinned_req)));
    });
    println!("miss path, lookup (8 KiB, no pin):        p50 {u50:7.2} us   p95 {u95:7.2} us");
    let output = text_8k("output");
    let (r50, r95) = time(|| {
        black_box(out_digest(&key, &sid, &pinned_item, black_box(&output)));
    });
    println!("miss path, output digest (8 KiB):         p50 {r50:7.2} us   p95 {r95:7.2} us");

    // Hit path: the same cached item, without and with a checkpoint open.
    let hit_text = text_8k("hit");
    let mut hit_req = ProcessRequest::new(&hit_text, "llm_call", "assistant");
    hit_req.reuse_scope = Some(&sc);
    close_checkpoint();
    process(&hit_req);
    let (h50, h95) = time(|| {
        black_box(process(black_box(&hit_req)));
    });
    println!("hit path, no checkpoint:                  p50 {h50:7.2} us   p95 {h95:7.2} us");
    open_checkpoint(key, BookConfig::default());
    let (c50, c95) = time(|| {
        black_box(process(black_box(&hit_req)));
    });
    println!("hit path, checkpoint open:                p50 {c50:7.2} us   p95 {c95:7.2} us");
    close_checkpoint();

    let worst = l95.max(u95);
    if worst > LOOKUP_P95_LIMIT_US {
        eprintln!("FAIL: miss-path lookup p95 {worst:.2} us > {LOOKUP_P95_LIMIT_US} us");
        std::process::exit(1);
    }
    println!("ok: miss-path lookup p95 {worst:.2} us <= {LOOKUP_P95_LIMIT_US} us");
}
