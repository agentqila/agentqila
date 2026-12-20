//! Hostile and random bodies: nothing panics, every listed slot reads back as a string, the Anthropic views agree
//! with the moved walkers, and writing a slot's own text back changes nothing.
use cc_shape::path::{at, PathPart};
use cc_shape::{anthropic, compress_slots, set_slots, slots, text_of, Edit, Family, Mode, Slot};
use serde_json::{json, Value};

/// A small deterministic generator (xorshift), so the cases are the same on every run.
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

const KEYS: [&str; 22] = [
    "type", "text", "content", "role", "tool_calls", "function", "arguments", "input", "tool_use_id", "id", "name",
    "source", "data", "system", "messages", "refusal", "tool_call_id", "is_error", "function_call", "choices",
    "message", "image_url",
];
const STRS: [&str; 16] = [
    "text", "tool_use", "tool_result", "document", "user", "assistant", "system", "developer", "tool", "function",
    "Task", "content", "{\"a\":\"b\",\"c\":[\"d\"]}", "{\"broken", "", "secret sk-123",
];

fn gen(r: &mut Rng, depth: usize) -> Value {
    let k = r.next() % if depth > 6 { 4 } else { 7 };
    match k {
        0 => Value::Null,
        1 => json!(r.next() % 3),
        2 | 3 => Value::String(r.pick(&STRS).to_string()),
        4 | 5 => {
            let mut m = serde_json::Map::new();
            for _ in 0..(r.next() % 5) {
                m.insert(r.pick(&KEYS).to_string(), gen(r, depth + 1));
            }
            Value::Object(m)
        }
        _ => Value::Array((0..(r.next() % 4)).map(|_| gen(r, depth + 1)).collect()),
    }
}

fn body(r: &mut Rng) -> Value {
    let msgs: Vec<Value> = (0..(r.next() % 5)).map(|_| gen(r, 1)).collect();
    let mut b = json!({"messages": msgs});
    if r.next().is_multiple_of(2) {
        b["system"] = gen(r, 1);
    }
    if r.next().is_multiple_of(3) {
        b["choices"] = json!([{"message": gen(r, 2)}]);
        b["content"] = gen(r, 1);
    }
    b
}

fn check(b: &Value) {
    for fam in [Family::Anthropic, Family::OpenaiChat] {
        let mut all: Vec<Slot> = slots(fam, b);
        all.extend(cc_shape::reply_slots(fam, b));
        all.extend(cc_shape::moderation_pieces(fam, b));
        all.extend(cc_shape::vault_slots(fam, b));
        for s in &all {
            assert!(text_of(b, &s.path, s.inner.as_deref()).is_some(), "slot does not read back: {:?}", s.to_json());
        }
        let _ = cc_shape::tool_events(fam, b);
        let _ = cc_shape::conversation_key_input(fam, b);
        let _ = cc_shape::starts_turn(fam, b);
        let mut c = b.clone();
        cc_shape::add_moderation_notice(fam, &mut c, "n");
        // writing every slot's own text back is not a change
        let edits: Vec<Edit> = all
            .iter()
            .map(|s| Edit {
                path: s.path.clone(),
                inner: s.inner.clone(),
                text: text_of(b, &s.path, s.inner.as_deref()).unwrap_or_default(),
            })
            .collect();
        let mut d = b.clone();
        assert_eq!(set_slots(&mut d, &edits), 0);
        assert_eq!(&d, b);
    }
    // the Anthropic compress view is exactly the moved walker, sources included
    let pieces = anthropic::guard_pieces(b);
    let comp = compress_slots(Family::Anthropic, b);
    assert_eq!(pieces.len(), comp.len());
    for ((p, src), s) in pieces.iter().zip(&comp) {
        assert_eq!(p, &s.path);
        assert_eq!(*src, s.source.as_str());
        assert_eq!(s.mode, Mode::Compress);
    }
    let scan = anthropic::scan_only_slots(b);
    let rest: Vec<_> = slots(Family::Anthropic, b).into_iter().filter(|s| s.mode == Mode::ScanOnly).collect();
    assert_eq!(scan.len(), rest.len());
    for ((p, src), s) in scan.iter().zip(&rest) {
        assert_eq!(p, &s.path);
        assert_eq!(*src, s.source.as_str());
    }
}

#[test]
fn random_bodies_never_panic_and_slots_read_back() {
    let mut r = Rng(0x9E37_79B9_7F4A_7C15);
    for _ in 0..3000 {
        let b = body(&mut r);
        check(&b);
    }
}

#[test]
fn a_deep_value_built_in_memory_is_not_walked_past_the_cap() {
    let mut v = json!("s");
    // built by hand: json! serializes interpolated values recursively
    for _ in 0..5000 {
        let mut m = serde_json::Map::new();
        m.insert("a".into(), v);
        v = Value::Object(m);
    }
    let mut b = json!({"messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "f", "input": null}]}]});
    b["messages"][0]["content"][0]["input"] = v;
    for fam in [Family::Anthropic, Family::OpenaiChat] {
        assert!(slots(fam, &b).is_empty());
    }
    // take it apart iteratively so the drop does not recurse 5000 deep
    let mut cur = b["messages"][0]["content"][0]["input"].take();
    while let Value::Object(mut m) = cur {
        cur = m.remove("a").unwrap_or(Value::Null);
    }
}

#[test]
fn deep_and_huge_arguments_stay_one_slot_or_parse() {
    let deep = "[".repeat(10_000) + &"]".repeat(10_000);
    let huge = format!("{{\"q\":\"{}\"}}", "y".repeat(1_000_000));
    let b = json!({"messages": [{"role": "assistant", "tool_calls": [
        {"function": {"arguments": deep}}, {"function": {"arguments": huge}}]}]});
    let s = slots(Family::OpenaiChat, &b);
    assert_eq!(s.len(), 2);
    assert_eq!(s[0].inner, None);
    assert_eq!(s[1].inner, Some(vec![PathPart::Owned("q".into())]));
    assert_eq!(text_of(&b, &s[1].path, s[1].inner.as_deref()).map(|t| t.len()), Some(1_000_000));
    assert!(at(&b, &s[0].path).is_some());
}

/// Fix round 1 (I-2): an `arguments` string with many values is parsed once per walk, not once per value. Listing
/// its slots, reading their texts, the bindings' JSON view and writing every value back are each linear in its
/// size: quadrupling the values at most about quadruples the time (a walk that re-parsed per value would take 16x).
/// A ratio, not a clock: it holds in debug and release builds.
#[test]
fn many_argument_values_are_linear() {
    use cc_shape::{json as sj, slot_texts};
    use std::time::{Duration, Instant};
    fn body(n: usize, flat: bool) -> Value {
        let inner = if flat {
            Value::Object((0..n).map(|i| (format!("k{i}"), json!(format!("value {i}")))).collect())
        } else {
            json!({"list": (0..n).map(|i| json!(format!("item {i}"))).collect::<Vec<_>>()})
        };
        json!({"messages": [{"role": "assistant", "content": null, "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": "f", "arguments": inner.to_string()}}]}]})
    }
    /// The fastest of three runs of each operation: slots, slot_texts, the JSON view, set_slots.
    fn run(body: &Value, n: usize) -> [Duration; 4] {
        let raw = body.to_string();
        let mut best = [Duration::MAX; 4];
        for _ in 0..3 {
            let t = Instant::now();
            let s = slots(Family::OpenaiChat, body);
            let a = t.elapsed();
            assert_eq!(s.len(), n);
            let t = Instant::now();
            let texts = slot_texts(body, &s);
            let b = t.elapsed();
            assert!(texts.iter().all(Option::is_some));
            let t = Instant::now();
            let listed = sj::slots("openai_chat", &raw).unwrap();
            let c = t.elapsed();
            assert!(listed.len() > n);
            let edits: Vec<Edit> =
                s.iter().map(|x| Edit { path: x.path.clone(), inner: x.inner.clone(), text: "[EMAIL_1]".into() }).collect();
            let mut out = body.clone();
            let t = Instant::now();
            assert_eq!(set_slots(&mut out, &edits), n);
            let d = t.elapsed();
            for (k, x) in [a, b, c, d].into_iter().enumerate() {
                best[k] = best[k].min(x);
            }
        }
        best
    }
    // A ratio, so it holds in debug and release: quadrupling the values at most about quadruples the time of a linear
    // walk (16x for a quadratic one), so 8x separates them with room for noise; the best of three runs and a small
    // floor keep a sub-millisecond operation from failing on a timer tick.
    let ops = ["slots", "slot_texts", "json slots", "set_slots"];
    for flat in [true, false] {
        let small = run(&body(4000, flat), 4000);
        let large = run(&body(16000, flat), 16000);
        for k in 0..4 {
            let (s, l) = (small[k].as_secs_f64(), large[k].as_secs_f64());
            assert!(l < 8.0 * s + 0.003, "{} is not linear: 4000 in {:?}, 16000 in {:?}", ops[k], small[k], large[k]);
        }
    }
}
