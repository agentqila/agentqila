//! Tests for `outbox` (kept in a sibling file so the module stays readable).
use super::*;

const DATA_KINDS: [Kind; 3] = [Kind::Usage, Kind::Audit, Kind::AdminAudit];

fn rec(key: &str, created: u64, due: u64) -> Record {
    Record { kind: Kind::Usage, idem_key: key.into(), created_ms: created, conn_attempts: 0, data_attempts: 0, next_due_ms: due, payload_json: "{}".into() }
}

fn tomb(kind: Kind, key: &str) -> Record {
    Record { kind, idem_key: key.into(), created_ms: 0, conn_attempts: 0, data_attempts: 0, next_due_ms: 0, payload_json: "null".into() }
}

fn mk(json: &str) -> String {
    format!("cc1 {:08x} {json}", crc32(json.as_bytes()))
}

fn keys(live: &[Live]) -> Vec<&str> {
    live.iter().map(|l| l.record.idem_key.as_str()).collect()
}

#[test]
fn crc32_known_vector() {
    assert_eq!(crc32(b"123456789"), 0xCBF4_3926);
}

#[test]
fn round_trip_all_kinds() {
    for k in [Kind::Usage, Kind::Audit, Kind::AdminAudit, Kind::Ack, Kind::Quarantined] {
        let p = r#"{"a":1,"b":[true,null,"x\n\"y"],"c":{"d":1.5e3}}"#;
        let line = encode(k, "idem-1", p, 1_700_000_000_000).unwrap();
        assert!(line.starts_with("cc1 "));
        let r = decode(&line).unwrap();
        assert_eq!((r.kind, r.idem_key.as_str(), r.created_ms), (k, "idem-1", 1_700_000_000_000));
        assert_eq!((r.conn_attempts, r.data_attempts, r.next_due_ms), (0, 0, 1_700_000_000_000));
        assert_eq!(r.payload_json, p, "payload is not mutated");
        assert_eq!(r.encode().unwrap(), line);
    }
}

#[test]
fn idem_key_rules() {
    assert_eq!(encode(Kind::Usage, "", "{}", 0), Err(OutboxError::EmptyIdemKey));
    assert_eq!(encode(Kind::Usage, &"a".repeat(81), "{}", 0), Err(OutboxError::IdemKeyTooLong));
    assert!(encode(Kind::Usage, &"a".repeat(80), "{}", 0).is_ok());
    for bad in ["a\nb", "a\rb", "a\u{0}b", "a\tb", "a\u{7f}b", "a\u{85}b"] {
        assert_eq!(encode(Kind::Usage, bad, "{}", 0), Err(OutboxError::IdemKeyControlChar));
    }
}

#[test]
fn payload_rules() {
    assert_eq!(encode(Kind::Usage, "k", "{not json", 0), Err(OutboxError::PayloadNotJson));
    assert_eq!(encode(Kind::Usage, "k", "{\n\"a\": 1\n}", 0), Err(OutboxError::PayloadHasNewline));
    assert_eq!(encode(Kind::Usage, "k", " {}", 0), Err(OutboxError::PayloadNotCompact));
    assert_eq!(encode(Kind::Usage, "k", "{} ", 0), Err(OutboxError::PayloadNotCompact));
    let big = format!("\"{}\"", "x".repeat(MAX_PAYLOAD_BYTES));
    assert_eq!(encode(Kind::Usage, "k", &big, 0), Err(OutboxError::PayloadTooLarge));
}

#[test]
fn decode_enforces_caps() {
    let big = format!("\"{}\"", "x".repeat(MAX_PAYLOAD_BYTES));
    let j = format!(r#"{{"v":1,"kind":"usage","idem_key":"k","created_ms":1,"conn_attempts":0,"data_attempts":0,"next_due_ms":1,"payload":{big}}}"#);
    assert_eq!(decode(&mk(&j)), Err(OutboxError::PayloadTooLarge));
    let k81 = "a".repeat(81);
    let j = format!(r#"{{"v":1,"kind":"usage","idem_key":"{k81}","created_ms":1,"conn_attempts":0,"data_attempts":0,"next_due_ms":1,"payload":{{}}}}"#);
    assert_eq!(decode(&mk(&j)), Err(OutboxError::IdemKeyTooLong));
}

#[test]
fn errors_never_contain_payload() {
    let e = encode(Kind::Usage, "k", "{secret-text", 0).unwrap_err();
    assert!(!format!("{e:?} {}", e.code()).contains("secret"));
}

#[test]
fn decode_typed_errors() {
    let good = encode(Kind::Usage, "k", r#"{"a":1}"#, 10).unwrap();
    assert_eq!(decode(&good[..good.len() - 3]), Err(OutboxError::Torn));
    assert_eq!(decode("cc1 1234"), Err(OutboxError::Torn));
    assert_eq!(decode("cc"), Err(OutboxError::Torn));
    let mut flipped = good.clone();
    flipped.replace_range(4..12, "00000000");
    assert_eq!(decode(&flipped), Err(OutboxError::BadCrc));
    assert_eq!(decode("hello world"), Err(OutboxError::Malformed));
    assert_eq!(decode(""), Err(OutboxError::Malformed));
    // a v2 line of a different shape is WrongVersion, not Malformed
    assert_eq!(decode(&mk(r#"{"v":2,"something":"else"}"#)), Err(OutboxError::WrongVersion));
    assert_eq!(decode(&mk(r#"{"kind":"usage"}"#)), Err(OutboxError::Malformed));
    let uk = mk(r#"{"v":1,"kind":"chat","idem_key":"k","created_ms":1,"conn_attempts":0,"data_attempts":0,"next_due_ms":1,"payload":{}}"#);
    assert_eq!(decode(&uk), Err(OutboxError::UnknownKind));
    let missing = mk(r#"{"v":1,"kind":"usage","created_ms":1,"conn_attempts":0,"data_attempts":0,"next_due_ms":1,"payload":{}}"#);
    assert_eq!(decode(&missing), Err(OutboxError::Malformed));
    let nl = mk(r#"{"v":1,"kind":"usage","idem_key":"a\nb","created_ms":1,"conn_attempts":0,"data_attempts":0,"next_due_ms":1,"payload":{}}"#);
    assert_eq!(decode(&nl), Err(OutboxError::IdemKeyControlChar));
}

#[test]
fn scan_counts_corrupt_lines() {
    let a = encode(Kind::Usage, "a", "{}", 1).unwrap();
    let b = encode(Kind::Audit, "b", "{}", 2).unwrap();
    let torn = &b[..b.len() - 2];
    let (recs, bad) = scan(vec![a.as_str(), "", "garbage", b.as_str(), torn]);
    assert_eq!((recs.len(), bad), (2, 2));
    assert_eq!(recs[0].1.idem_key, "a");
    assert_eq!(recs[1].0, 3, "line index is kept");
    let (r2, b2) = scan(vec![format!("{a}\r").as_str()]);
    assert_eq!((r2.len(), b2), (1, 0));
}

#[test]
fn tail_fix_and_torn_tail_then_good_record() {
    assert!(!tail_fix(b""));
    assert!(!tail_fix(b"abc\n"));
    assert!(tail_fix(b"cc1 12"));
    let good = encode(Kind::Usage, "g", "{}", 5).unwrap();
    // file: torn tail from a crash, then (because tail_fix said so) a newline, then the next append
    let torn = &good[..good.len() - 4];
    let mut file = String::from(torn);
    if tail_fix(file.as_bytes()) {
        file.push('\n');
    }
    file.push_str(&good);
    file.push('\n');
    let (recs, bad) = scan(file.split('\n'));
    assert_eq!(bad, 1);
    assert_eq!(keys_of(&recs), vec!["g"]);
}

fn keys_of(recs: &[(usize, Record)]) -> Vec<&str> {
    recs.iter().map(|(_, r)| r.idem_key.as_str()).collect()
}

#[test]
fn live_set_last_wins_and_tombstones() {
    let mut a2 = rec("a", 1, 50);
    a2.conn_attempts = 2;
    let recs = vec![rec("a", 1, 1), rec("b", 2, 2), a2.clone(), rec("c", 3, 3), tomb(Kind::Ack, "b"), tomb(Kind::Quarantined, "c")];
    let live = live_set(&recs);
    assert_eq!(keys(&live), vec!["a"]);
    assert_eq!(live[0].record, a2, "last state line wins");
    assert_eq!(live[0].line, 2);
}

#[test]
fn ack_before_older_duplicate_stays_dead() {
    let recs = vec![tomb(Kind::Ack, "a"), rec("a", 1, 1), rec("b", 2, 2)];
    assert_eq!(keys(&live_set(&recs)), vec!["b"]);
}

#[test]
fn merge_live_in_chunks_equals_whole() {
    let recs = vec![rec("a", 1, 1), rec("b", 2, 2), tomb(Kind::Ack, "a"), rec("c", 3, 3), rec("b", 2, 9), rec("a", 1, 1), tomb(Kind::Quarantined, "c")];
    let whole = live_set(&recs);
    let mut set = LiveSet::default();
    for (i, chunk) in recs.chunks(2).enumerate() {
        let indexed: Vec<(usize, Record)> = chunk.iter().cloned().enumerate().map(|(j, r)| (i * 2 + j, r)).collect();
        set = merge_live(set, indexed);
    }
    assert_eq!(set.live(), whole);
    assert_eq!(keys(&whole), vec!["b"]);
    assert_eq!(whole[0].record.next_due_ms, 9);
}

#[test]
fn compact_plan_keeps_exactly_live_lines() {
    let mut l = vec![
        encode(Kind::Usage, "a", "{}", 1).unwrap(),
        encode(Kind::Usage, "b", "{}", 2).unwrap(),
        "garbage".to_string(),
        String::new(),
        encode(Kind::Ack, "a", "null", 3).unwrap(),
    ];
    let mut b2 = decode(&l[1]).unwrap();
    b2.conn_attempts = 1;
    l.push(b2.encode().unwrap());
    l.push(encode(Kind::Audit, "c", "{}", 4).unwrap());
    let refs: Vec<&str> = l.iter().map(String::as_str).collect();
    assert_eq!(compact_plan(refs), vec![5, 6]);
}

#[test]
fn ordering_oldest_first_ties_in_file_order() {
    let recs = vec![rec("e", 30, 0), rec("a", 10, 0), rec("x", 20, 0), rec("b", 10, 0), rec("y", 5, 0), rec("c", 10, 0), rec("d", 10, 0)];
    let live = live_set(&recs);
    let plan: Vec<&str> = replay_plan(&live, 100).iter().map(|&i| live[i].record.idem_key.as_str()).collect();
    assert_eq!(plan, vec!["y", "a", "b", "c", "d", "x", "e"]);
}

#[test]
fn not_yet_due_skipped_and_clock_skew_is_due() {
    let live = live_set(&[rec("a", 1, 50), rec("b", 2, 101), rec("c", 3, 100), rec("d", 4, 100 + SKEW_MS), rec("e", 5, 100 + SKEW_MS + 1)]);
    let plan: Vec<&str> = replay_plan(&live, 100).iter().map(|&i| live[i].record.idem_key.as_str()).collect();
    assert_eq!(plan, vec!["a", "c", "e"], "far-future due (clock stepped back) is due");
    assert_eq!(replay_plan(&live_set(&[rec("z", 1, u64::MAX)]), u64::MAX), vec![0], "no overflow at the top of the range");
    assert!(replay_plan(&[], 100).is_empty());
}

#[test]
fn backoff_conn_schedule() {
    let s: Vec<u64> = (0..10).map(|a| backoff(a, FailKind::Conn).unwrap()).collect();
    assert_eq!(s, vec![1000, 1000, 2000, 4000, 8000, 16000, 32000, 60000, 60000, 60000]);
    assert_eq!(backoff(u32::MAX, FailKind::Conn), Some(60_000));
    assert_eq!(backoff(33, FailKind::Conn), Some(60_000));
}

#[test]
fn backoff_data_quarantines_at_fifth_failure() {
    let s: Vec<Option<u64>> = (0..7).map(|a| backoff(a, FailKind::Data)).collect();
    assert_eq!(s, vec![Some(1000), Some(1000), Some(2000), Some(4000), Some(8000), None, None]);
    assert_eq!(backoff(u32::MAX, FailKind::Data), None);
}

#[test]
fn jitter_bounds_deterministic_and_key_dependent() {
    let mut differ = false;
    for a in 0..12u32 {
        let base = backoff(a, FailKind::Conn).unwrap();
        let j = backoff_for("key-1", a, FailKind::Conn).unwrap();
        assert!(j * 10 >= base * 8 && j * 10 <= base * 12, "a={a} base={base} j={j}");
        assert_eq!(j, backoff_for("key-1", a, FailKind::Conn).unwrap());
        differ |= j != backoff_for("key-2", a, FailKind::Conn).unwrap();
    }
    assert!(differ);
    assert_eq!(backoff_for("k", 5, FailKind::Data), None);
    assert!(backoff_for("k", u32::MAX, FailKind::Conn).unwrap() <= BACKOFF_CAP_MS);
    for i in 0..500 {
        let j = backoff_for(&format!("k{i}"), 40, FailKind::Conn).unwrap();
        assert!((48_000..=BACKOFF_CAP_MS).contains(&j), "cap includes jitter: {j}");
    }
}

#[test]
fn two_counters_conn_failures_never_quarantine() {
    let mut r = rec("k", 0, 0);
    for t in 0..10 {
        r = r.on_failure(FailKind::Conn, t).expect("connection failures never quarantine");
    }
    assert_eq!((r.conn_attempts, r.data_attempts), (10, 0));
    r = r.on_failure(FailKind::Data, 100).expect("one data failure is not quarantine");
    assert_eq!(r.data_attempts, 1);
    assert!(r.next_due_ms >= 100 + 800 && r.next_due_ms <= 100 + 1200);
    let mut d = rec("q", 0, 0);
    for i in 0..4 {
        d = d.on_failure(FailKind::Data, i).unwrap();
    }
    assert_eq!(d.on_failure(FailKind::Data, 9), None, "5th data failure quarantines");
}

#[test]
fn derive_key_rules() {
    let a1 = derive_key(Kind::Audit, Some("req-1"), "0").unwrap();
    let a2 = derive_key(Kind::Audit, Some("req-1"), "1").unwrap();
    assert_ne!(a1, a2);
    assert_eq!(a1, "audit:req-1:0");
    assert_eq!(a1, derive_key(Kind::Audit, Some("req-1"), "0").unwrap());
    let n1 = derive_key(Kind::AdminAudit, None, "hash-a").unwrap();
    let n2 = derive_key(Kind::AdminAudit, None, "hash-b").unwrap();
    assert_ne!(n1, n2);
    assert!(n1.starts_with("admin_audit#"));
    assert_eq!(n1, derive_key(Kind::AdminAudit, None, "hash-a").unwrap());
    // usage vs audit of one request never collide
    assert_ne!(derive_key(Kind::Usage, Some("r"), "0").unwrap(), derive_key(Kind::Audit, Some("r"), "0").unwrap());
    // ':' in a part would make the plain form ambiguous, so it is hashed
    assert_ne!(derive_key(Kind::Audit, Some("a:b"), "c").unwrap(), derive_key(Kind::Audit, Some("a"), "b:c").unwrap());
    let long = derive_key(Kind::AdminAudit, Some(&"r".repeat(200)), &"d".repeat(200)).unwrap();
    assert!(long.len() <= MAX_IDEM_KEY_BYTES && long.starts_with("admin_audit#"));
    for k in DATA_KINDS {
        for rid in [None, Some("x"), Some("y".repeat(79).as_str())] {
            assert!(derive_key(k, rid, "zz").unwrap().len() <= MAX_IDEM_KEY_BYTES);
        }
    }
    assert_eq!(derive_key(Kind::Audit, Some("a\nb"), "0"), Err(OutboxError::IdemKeyControlChar));
    assert_eq!(derive_key(Kind::Audit, Some("a"), "\u{0}"), Err(OutboxError::IdemKeyControlChar));
    assert_eq!(derive_key(Kind::Ack, Some("a"), "0"), Err(OutboxError::UnknownKind));
}

#[test]
fn property_round_trip_and_no_raw_newline() {
    let mut seed: u64 = 0x9E37_79B9_7F4A_7C15;
    let mut rnd = move || {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        seed
    };
    let alphabet = ["a", "\n", "\r", "\t", "\"", "\\", "/", "\u{0}", "\u{1f}", "é", "日本", "😀", "\u{2028}", "\u{85}", " ", "{", "]"];
    for i in 0..500 {
        let mut s = String::new();
        for _ in 0..(rnd() % 40) {
            s.push_str(alphabet[(rnd() % alphabet.len() as u64) as usize]);
        }
        let v = serde_json::json!({"s": s, "n": i, "nested": {"arr": [s.clone(), {"deep": [1, -2.5, null]}]}});
        let payload = serde_json::to_string(&v).unwrap();
        let r = Record {
            kind: DATA_KINDS[(rnd() % 3) as usize],
            idem_key: format!("key-{i}-é"),
            created_ms: rnd(),
            conn_attempts: rnd() as u32,
            data_attempts: (rnd() % 5) as u32,
            next_due_ms: rnd(),
            payload_json: payload,
        };
        let line = r.encode().unwrap();
        assert!(!line.contains('\n') && !line.contains('\r'));
        assert_eq!(decode(&line).unwrap(), r);
    }
}

#[test]
fn scheduled_retries_never_look_like_skew() {
    let now = 1_000_000u64;
    for k in 0..200 {
        let mut r = rec(&format!("key-{k}"), 0, 0);
        for _ in 0..30 {
            r = r.on_failure(FailKind::Conn, now).unwrap();
            let live = live_set(std::slice::from_ref(&r));
            assert!(replay_plan(&live, now + 1).is_empty(), "retry at attempt {} replayed early", r.conn_attempts);
            assert_eq!(replay_plan(&live, r.next_due_ms), vec![0]);
        }
    }
}

#[test]
fn skew_clamp_wider_than_cap() {
    let now = 5_000u64;
    let far = live_set(&[rec("a", 1, now + SKEW_MS + 1)]);
    assert_eq!(replay_plan(&far, now), vec![0], "clock stepped back: replay");
    let cap = live_set(&[rec("b", 1, now + BACKOFF_CAP_MS)]);
    assert!(replay_plan(&cap, now).is_empty(), "a scheduled max backoff is not skew");
    const { assert!(SKEW_MS >= 2 * BACKOFF_CAP_MS) };
}

#[test]
fn by_reference_views_match_the_free_functions() {
    let recs = [rec("a", 30, 0), rec("b", 10, 0), rec("c", 10, 999_999), rec("d", 20, 0), tomb(Kind::Ack, "d"), rec("e", 10, 0)];
    let set = merge_live(LiveSet::default(), recs.iter().cloned().enumerate().collect());
    let live = set.live();
    let want: Vec<usize> = replay_plan(&live, 100).into_iter().map(|i| live[i].line).collect();
    assert_eq!(set.replay_lines(100), want);
    assert_eq!(set.backlog_age(100), backlog_age(&live, 100));
    assert_eq!(set.lines(), live.iter().map(|l| l.line).collect::<Vec<_>>());
}
