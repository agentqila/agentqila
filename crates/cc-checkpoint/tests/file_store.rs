//! The local file store: round trip, upsert, torn writes, corruption, foreign files, lock, compaction, size cap,
//! permissions, no content. Run: `cargo test -p cc-checkpoint --test file_store`; the 64 MiB open timing is
//! `cargo test -p cc-checkpoint --release --test file_store -- --ignored`.

use cc_checkpoint::file::{
    FileStore, FileStoreConfig, Loaded, StoreError, JOURNAL_FILE, LOCK_FILE, SNAPSHOT_FILE,
};
use cc_checkpoint::{
    item_digest, out_digest, scope, scope_id, BookConfig, Compat, Digest, ItemFields, Key, Pin,
    PinBook, ScopeHeader,
};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

const NOW: u32 = 1_800_000_000;
const TTL: u32 = 7_200;

fn key() -> Key {
    Key::from_bytes([7; 32])
}

fn compat() -> Compat {
    Compat::from_parts(&[b"test-compat"])
}

fn tmp(name: &str) -> PathBuf {
    static N: AtomicUsize = AtomicUsize::new(0);
    let d = std::env::temp_dir().join(format!(
        "cc-ckpt-{}-{}-{}",
        name,
        std::process::id(),
        N.fetch_add(1, Ordering::Relaxed)
    ));
    let _ = fs::remove_dir_all(&d);
    d
}

/// No ACL work: for the loops that open hundreds of times. Permissions have their own tests.
fn quick() -> FileStoreConfig {
    FileStoreConfig {
        restrict_permissions: false,
        ..FileStoreConfig::default()
    }
}

fn hdr(id: u8, last_used: u32) -> ScopeHeader {
    ScopeHeader {
        scope_id: [id; 16],
        workspace: String::new(),
        compat: compat(),
        last_used,
        expires: last_used + TTL,
    }
}

fn pin(item: u16, level: u8) -> Pin {
    let mut d = [0u8; 16];
    d[..2].copy_from_slice(&item.to_le_bytes());
    d[2] = 0xAA;
    Pin {
        item: d,
        level,
        mask: item
            .is_multiple_of(3)
            .then(|| vec![1, 4, u32::from(item) + 9]),
        out: [level ^ 0x5A; 16],
        at: NOW,
    }
}

fn open(dir: &Path, cfg: FileStoreConfig) -> (FileStore, Loaded) {
    FileStore::open(dir, &key(), compat(), NOW, cfg).expect("open")
}

/// conversation id → item → pin
type View = BTreeMap<Digest, BTreeMap<Digest, Pin>>;

fn view(l: &Loaded) -> View {
    l.conversations
        .iter()
        .map(|c| {
            (
                c.header.scope_id,
                c.pins.iter().map(|p| (p.item, p.clone())).collect(),
            )
        })
        .collect()
}

fn expect(groups: &[(u8, &[Pin])]) -> View {
    let mut v = View::new();
    for (id, pins) in groups {
        let e = v.entry([*id; 16]).or_default();
        for p in *pins {
            e.insert(p.item, p.clone());
        }
    }
    v
}

/// Three appends (conversations 1, 2, 3); returns the journal offsets where records 2 and 3 start and its end.
fn three_records(dir: &Path) -> (Vec<u8>, usize, usize, usize) {
    let (mut s, _) = open(dir, quick());
    s.append(&[(hdr(1, NOW), vec![pin(1, 0), pin(2, 1)])], NOW)
        .unwrap();
    let o2 = s.stats().journal_bytes as usize;
    s.append(&[(hdr(2, NOW), vec![pin(3, 2)])], NOW).unwrap();
    let o3 = s.stats().journal_bytes as usize;
    s.append(&[(hdr(3, NOW), vec![pin(4, 3), pin(6, 1)])], NOW)
        .unwrap();
    let end = s.stats().journal_bytes as usize;
    drop(s);
    let j = fs::read(dir.join(JOURNAL_FILE)).unwrap();
    assert_eq!(j.len(), end);
    (j, o2, o3, end)
}

#[test]
fn round_trip_and_book_load() {
    let dir = tmp("rt");
    let (mut s, l) = open(&dir, FileStoreConfig::default());
    assert!(l.conversations.is_empty());
    let a = [pin(1, 0), pin(2, 3), pin(3, 2)];
    let b = [pin(9, 1)];
    let r = s
        .append(&[(hdr(1, NOW), a.to_vec()), (hdr(2, NOW), b.to_vec())], NOW)
        .unwrap();
    assert_eq!((r.records, r.pins, r.skipped), (2, 4, 0));
    // A header-only entry (a touch) is kept too.
    s.append(&[(hdr(3, NOW), vec![])], NOW).unwrap();
    drop(s);

    let (_s, mut l) = open(&dir, FileStoreConfig::default());
    assert_eq!(l.report.records_corrupt, 0);
    let mut want = expect(&[(1, &a), (2, &b)]);
    want.insert([3; 16], BTreeMap::new());
    assert_eq!(view(&l), want);
    let book = PinBook::new(compat(), BookConfig::default());
    let sum = l.load_pins_into(&book, NOW + 1);
    assert_eq!((sum.conversations, sum.pins, sum.ignored), (3, 4, 0));
    assert_eq!(
        book.get(&[1; 16], &pin(2, 3).item, NOW + 1),
        Some(pin(2, 3))
    );
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn a_replaced_pin_overwrites_its_first_value() {
    let dir = tmp("upsert");
    let book = PinBook::new(compat(), BookConfig::default());
    let sid = [5u8; 16];
    let (mut s, _) = open(&dir, quick());
    book.insert_if_absent(&sid, "", pin(1, 0), NOW).unwrap();
    s.append(&book.drain_dirty(2_000), NOW).unwrap();
    assert!(book.replace(&sid, pin(1, 2), NOW).unwrap());
    s.append(&book.drain_dirty(2_000), NOW).unwrap();
    drop(s);
    let (s, l) = open(&dir, quick());
    assert_eq!(view(&l), expect(&[(5, &[pin(1, 2)])]));
    // ... and after compaction too.
    s.close(NOW).unwrap();
    let (_s, l) = open(&dir, quick());
    assert_eq!(view(&l), expect(&[(5, &[pin(1, 2)])]));
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn a_torn_last_record_at_every_offset_keeps_the_earlier_ones() {
    let dir = tmp("torn");
    let (j, _o2, o3, end) = three_records(&dir);
    let before = expect(&[(1, &[pin(1, 0), pin(2, 1)]), (2, &[pin(3, 2)])]);
    for cut in o3..end {
        fs::write(dir.join(JOURNAL_FILE), &j[..cut]).unwrap();
        let (mut s, l) = open(&dir, quick());
        assert_eq!(view(&l), before, "cut at {cut}");
        assert_eq!(l.report.torn_bytes, (cut - o3) as u64, "cut at {cut}");
        assert_eq!(l.report.records_corrupt, 0, "cut at {cut}");
        // The torn bytes are gone: a new append follows the last sound record and loads.
        s.append(&[(hdr(4, NOW), vec![pin(7, 0)])], NOW).unwrap();
        drop(s);
        let (_s, l) = open(&dir, quick());
        let mut want = before.clone();
        want.extend(expect(&[(4, &[pin(7, 0)])]));
        assert_eq!(view(&l), want, "cut at {cut}, after append");
        assert_eq!(l.report.torn_bytes, 0);
    }
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn a_flipped_byte_anywhere_in_a_record_skips_that_record_only() {
    let dir = tmp("flip");
    let (j, o2, o3, end) = three_records(&dir);
    let a = expect(&[(1, &[pin(1, 0), pin(2, 1)])]);
    let b = expect(&[(2, &[pin(3, 2)])]);
    let c = expect(&[(3, &[pin(4, 3), pin(6, 1)])]);
    // Middle record: every byte (sync, len, !len, kind, compat, scope, times, ws_len, payload, mac).
    for at in o2..o3 {
        let _ = fs::remove_file(dir.join(SNAPSHOT_FILE)); // the previous open compacted
        let mut m = j.clone();
        m[at] ^= 0x01;
        fs::write(dir.join(JOURNAL_FILE), &m).unwrap();
        let (_s, l) = open(&dir, quick());
        let mut want = a.clone();
        want.extend(c.clone());
        assert_eq!(view(&l), want, "flip at {at}");
        assert_eq!(l.report.records_corrupt, 1, "flip at {at}");
        assert!(l.report.compacted, "a corrupt record makes open compact");
    }
    // Last record: dropped (as corrupt or as a torn tail), the others load.
    for at in o3..end {
        let _ = fs::remove_file(dir.join(SNAPSHOT_FILE));
        let mut m = j.clone();
        m[at] ^= 0x80;
        fs::write(dir.join(JOURNAL_FILE), &m).unwrap();
        let (_s, l) = open(&dir, quick());
        let mut want = a.clone();
        want.extend(b.clone());
        assert_eq!(view(&l), want, "flip at {at}");
    }
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn a_flipped_byte_in_the_snapshot_skips_that_conversation_only() {
    let dir = tmp("snapflip");
    let (mut s, _) = open(&dir, quick());
    // Items 1, 2, 4: no masks, so the three records have the same size.
    for (id, item) in [(1u8, 1u16), (2, 2), (3, 4)] {
        s.append(&[(hdr(id, NOW), vec![pin(item, 1)])], NOW)
            .unwrap();
    }
    s.close(NOW).unwrap();
    let snap = fs::read(dir.join(SNAPSHOT_FILE)).unwrap();
    let journal = fs::read(dir.join(JOURNAL_FILE)).unwrap();
    // Records are written in scope-id order and are the same size: the second conversation's record is the middle third.
    let hdr_len = 88;
    let rec = (snap.len() - hdr_len) / 3;
    assert_eq!(hdr_len + 3 * rec, snap.len());
    for at in hdr_len + rec..hdr_len + 2 * rec {
        let mut m = snap.clone();
        m[at] ^= 0x10;
        fs::write(dir.join(SNAPSHOT_FILE), &m).unwrap();
        fs::write(dir.join(JOURNAL_FILE), &journal).unwrap();
        let (_s, l) = open(&dir, quick());
        assert_eq!(
            view(&l),
            expect(&[(1, &[pin(1, 1)]), (3, &[pin(4, 1)])]),
            "flip at {at}"
        );
    }
    fs::remove_dir_all(&dir).ok();
}

fn corrupt_files(dir: &Path) -> Vec<String> {
    fs::read_dir(dir)
        .unwrap()
        .filter_map(|e| e.ok())
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .filter(|n| n.contains(".corrupt-"))
        .collect()
}

#[test]
fn a_bad_file_header_quarantines_the_file_and_starts_empty() {
    let dir = tmp("hdr");
    let (j, _, _, _) = three_records(&dir);
    // Every byte of the magic (8) and the header record (80).
    for at in 0..88 {
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        let mut m = j.clone();
        m[at] ^= 0x04;
        fs::write(dir.join(JOURNAL_FILE), &m).unwrap();
        let (mut s, l) = open(&dir, quick());
        assert!(l.conversations.is_empty(), "flip at {at}");
        assert_eq!(l.report.files_quarantined, 1, "flip at {at}");
        let q = corrupt_files(&dir);
        assert_eq!(q.len(), 1, "flip at {at}");
        assert!(q[0].starts_with(&format!("{JOURNAL_FILE}.corrupt-{NOW}")));
        // The store works afterwards.
        s.append(&[(hdr(9, NOW), vec![pin(1, 1)])], NOW).unwrap();
        drop(s);
        let (_s, l) = open(&dir, quick());
        assert_eq!(view(&l), expect(&[(9, &[pin(1, 1)])]));
    }
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn foreign_files_and_another_key_give_a_cold_start() {
    let dir = tmp("foreign");
    fs::create_dir_all(&dir).unwrap();
    fs::write(dir.join(SNAPSHOT_FILE), b"not a checkpoint at all").unwrap();
    fs::write(dir.join(JOURNAL_FILE), vec![0u8; 5000]).unwrap();
    let (s, l) = open(&dir, quick());
    assert!(l.conversations.is_empty());
    assert_eq!(l.report.files_quarantined, 2);
    drop(s);
    // Written under one key, opened under another: nothing verifies, nothing loads, nothing crashes.
    let dir2 = tmp("otherkey");
    three_records(&dir2);
    let (_s, l) =
        FileStore::open(&dir2, &Key::from_bytes([8; 32]), compat(), NOW, quick()).unwrap();
    assert!(l.conversations.is_empty());
    assert_eq!(l.report.files_quarantined, 1);
    // An empty file, a truncated magic.
    for bytes in [&b""[..], &b"CCCK"[..]] {
        let d = tmp("short");
        fs::create_dir_all(&d).unwrap();
        fs::write(d.join(SNAPSHOT_FILE), bytes).unwrap();
        let (_s, l) = open(&d, quick());
        assert!(l.conversations.is_empty());
        assert_eq!(l.report.files_quarantined, 1);
        fs::remove_dir_all(&d).ok();
    }
    // Quarantined copies are bounded.
    let d = tmp("many");
    for i in 0..6 {
        fs::create_dir_all(&d).unwrap();
        fs::write(d.join(SNAPSHOT_FILE), b"junk").unwrap();
        let _ = FileStore::open(&d, &key(), compat(), NOW + i, quick()).unwrap();
    }
    assert_eq!(corrupt_files(&d).len(), 3);
    for d in [dir, dir2, d] {
        fs::remove_dir_all(&d).ok();
    }
}

#[test]
fn a_file_of_fake_record_prefixes_opens_quickly() {
    // Valid magic and header, then 2 MiB of plausible prefixes that each claim (nearly) the rest of the file: without
    // a bound on resynchronisation each would be hashed in full.
    let dir = tmp("fake");
    let (j, o2, _, _) = three_records(&dir);
    let mut m = j[..o2].to_vec();
    m.push(0); // a broken prefix first, so every fake one below is a resynchronisation candidate
    let fill = 2 << 20;
    while m.len() < o2 + fill {
        let left = (o2 + fill - m.len()) as u32;
        let len = left.saturating_sub(40).max(43);
        m.extend_from_slice(b"ccR1");
        m.extend_from_slice(&len.to_le_bytes());
        m.extend_from_slice(&(!len).to_le_bytes());
    }
    fs::write(dir.join(JOURNAL_FILE), &m).unwrap();
    let t = std::time::Instant::now();
    let (_s, l) = open(&dir, quick());
    assert!(
        t.elapsed() < std::time::Duration::from_secs(20),
        "{:?}",
        t.elapsed()
    );
    assert_eq!(view(&l), expect(&[(1, &[pin(1, 0), pin(2, 1)])]));
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn another_compat_and_expired_conversations_are_skipped_and_compacted_away() {
    let dir = tmp("compat");
    let old = Compat::from_parts(&[b"older compiler"]);
    let (mut s, _) = open(&dir, quick());
    let mut h_old = hdr(1, NOW);
    h_old.compat = old;
    s.append(&[(h_old, vec![pin(1, 1)])], NOW).unwrap();
    // Expired at NOW: last used 3 h ago.
    s.append(&[(hdr(2, NOW - 3 * 3600), vec![pin(2, 1)])], NOW)
        .unwrap();
    s.append(&[(hdr(3, NOW), vec![pin(3, 1)])], NOW).unwrap();
    drop(s);
    let (s, l) = open(&dir, quick());
    assert_eq!(view(&l), expect(&[(3, &[pin(3, 1)])]));
    assert_eq!(l.report.records_other_compat, 1);
    assert_eq!(l.report.conversations_expired, 1);
    assert!(l.report.compacted);
    drop(s);
    // Compacted away: the next open sees only the live record.
    let (_s, l) = open(&dir, quick());
    assert_eq!(l.report.records_other_compat, 0);
    assert_eq!(l.report.conversations_expired, 0);
    assert_eq!(l.report.records_loaded, 1);
    assert!(!l.report.compacted);
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn a_second_store_on_the_same_dir_is_refused_without_waiting() {
    let dir = tmp("lock");
    let (s, _) = open(&dir, FileStoreConfig::default());
    let t = std::time::Instant::now();
    let second = FileStore::open(&dir, &key(), compat(), NOW, FileStoreConfig::default());
    assert_eq!(second.err(), Some(StoreError::Locked));
    assert_eq!(StoreError::Locked.code(), "locked");
    assert!(t.elapsed() < std::time::Duration::from_secs(3));
    drop(s);
    let (_s, _) = open(&dir, FileStoreConfig::default());
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn compaction_keeps_exactly_the_live_set() {
    let dir = tmp("compact");
    let (mut s, _) = open(&dir, quick());
    let mut want = View::new();
    for round in 0..20u8 {
        for id in 1..=5u8 {
            let p = pin(u16::from(round % 4) + 10 * u16::from(id), (round / 4) % 4);
            want.entry([id; 16]).or_default().insert(p.item, p.clone());
            s.append(&[(hdr(id, NOW + u32::from(round)), vec![p])], NOW)
                .unwrap();
        }
    }
    // One conversation that expires before the close.
    s.append(&[(hdr(6, NOW - TTL), vec![pin(99, 1)])], NOW - TTL)
        .unwrap();
    s.append_seen(&[(hdr(1, NOW), b"seen-v1".to_vec())], NOW)
        .unwrap();
    s.append_seen(&[(hdr(1, NOW), b"seen-v2".to_vec())], NOW)
        .unwrap();
    let r = s.close(NOW).unwrap();
    assert_eq!((r.conversations, r.conversations_expired), (5, 1));
    assert_eq!(r.pins, want.values().map(|m| m.len() as u64).sum::<u64>());
    // After the close the journal holds only its header and the snapshot the live set.
    assert_eq!(fs::metadata(dir.join(JOURNAL_FILE)).unwrap().len(), 88);
    assert_eq!(
        fs::metadata(dir.join(SNAPSHOT_FILE)).unwrap().len(),
        r.bytes
    );
    let (_s, l) = open(&dir, quick());
    assert_eq!(view(&l), want);
    assert!(!l.report.compacted);
    let seen: Vec<_> = l
        .conversations
        .iter()
        .filter_map(|c| c.seen.clone())
        .collect();
    assert_eq!(seen, vec![b"seen-v2".to_vec()]);
    let last_used: BTreeSet<u32> = l.conversations.iter().map(|c| c.header.last_used).collect();
    assert_eq!(last_used, BTreeSet::from([NOW + 19]));
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn open_compacts_a_journal_much_larger_than_the_live_set() {
    let dir = tmp("grow");
    let (mut s, _) = open(&dir, quick());
    for i in 0..300u32 {
        s.append(&[(hdr(1, NOW), vec![pin(1, (i % 4) as u8)])], NOW)
            .unwrap();
    }
    drop(s);
    let (s, l) = open(&dir, quick());
    assert!(l.report.compacted);
    assert_eq!(view(&l), expect(&[(1, &[pin(1, 3)])]));
    assert_eq!(s.stats().journal_bytes, 88);
    assert!(s.stats().snapshot_bytes < 400);
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn a_crash_between_snapshot_rename_and_journal_reset_ignores_the_old_journal() {
    let dir = tmp("stale");
    let (mut s, _) = open(&dir, quick());
    s.append(&[(hdr(1, NOW), vec![pin(1, 0)])], NOW).unwrap();
    let old_journal = fs::read(dir.join(JOURNAL_FILE)).unwrap();
    s.append(&[(hdr(1, NOW), vec![pin(1, 3)])], NOW).unwrap();
    s.compact(NOW).unwrap();
    drop(s);
    fs::write(dir.join(JOURNAL_FILE), &old_journal).unwrap();
    let (_s, l) = open(&dir, quick());
    assert!(l.report.stale_journal);
    assert!(l.report.compacted);
    assert_eq!(view(&l), expect(&[(1, &[pin(1, 3)])]));
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn a_stale_temp_file_from_a_dead_compaction_is_removed() {
    let dir = tmp("tmpfile");
    fs::create_dir_all(&dir).unwrap();
    fs::write(dir.join("snapshot.ccp.tmp"), b"half a snapshot").unwrap();
    let (_s, l) = open(&dir, quick());
    assert!(l.conversations.is_empty());
    assert!(!dir.join("snapshot.ccp.tmp").exists());
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn the_size_cap_evicts_the_least_recently_used_conversations() {
    let dir = tmp("cap");
    let cfg = FileStoreConfig {
        max_file_bytes: 64 * 1024,
        restrict_permissions: false,
        ..FileStoreConfig::default()
    };
    let (mut s, _) = FileStore::open(&dir, &key(), compat(), NOW, cfg.clone()).unwrap();
    let pins: Vec<Pin> = (0..100u16).map(|i| pin(i * 3 + 1, 1)).collect();
    for id in 1..=40u8 {
        s.append(&[(hdr(id, NOW + u32::from(id)), pins.clone())], NOW + 50)
            .unwrap();
        let st = s.stats();
        assert!(
            st.snapshot_bytes + st.journal_bytes <= cfg.max_file_bytes,
            "after {id}"
        );
    }
    assert!(s.stats().compactions > 0);
    drop(s);
    let (mut s, l) = FileStore::open(&dir, &key(), compat(), NOW + 50, cfg.clone()).unwrap();
    let ids: BTreeSet<u8> = l
        .conversations
        .iter()
        .map(|c| c.header.scope_id[0])
        .collect();
    assert!(ids.contains(&40) && !ids.contains(&1), "{ids:?}");
    let lo = *ids.iter().next().unwrap();
    assert_eq!(ids, (lo..=40).collect(), "only the newest survive");
    // A single flush larger than the cap is refused, and the store keeps working.
    let huge: Vec<Pin> = (0..2_000u16).map(|i| pin(i * 3 + 1, 2)).collect();
    assert_eq!(
        s.append(&[(hdr(77, NOW + 60), huge)], NOW + 60).err(),
        Some(StoreError::Full)
    );
    s.append(&[(hdr(78, NOW + 60), vec![pin(1, 0)])], NOW + 60)
        .unwrap();
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn invalid_pins_and_workspaces_are_not_written() {
    let dir = tmp("invalid");
    let (mut s, _) = open(&dir, quick());
    let mut bad = pin(1, 1);
    bad.level = 9;
    let mut h = hdr(2, NOW);
    h.workspace = "a\nb".into();
    let r = s
        .append(
            &[(hdr(1, NOW), vec![bad, pin(2, 1)]), (h, vec![pin(3, 1)])],
            NOW,
        )
        .unwrap();
    assert_eq!((r.pins, r.skipped), (1, 3));
    drop(s);
    let (_s, l) = open(&dir, quick());
    assert_eq!(view(&l), expect(&[(1, &[pin(2, 1)])]));
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn no_content_is_written() {
    let dir = tmp("content");
    let k = key();
    let text = "TOP SECRET PROMPT TEXT about project nightingale 4242";
    let sid = scope_id(&k, &scope("proxy", "ws_one", "conv-abc").unwrap());
    let fields = ItemFields {
        text,
        source_type: "tool",
        source_name: "read_file",
        dict_compress_enabled: true,
        shorthand_enabled: false,
        safety_enabled: true,
        redact_pii: false,
    };
    let item = item_digest(&k, &sid, &fields);
    let p = Pin {
        item,
        level: 2,
        mask: Some(vec![0, 3]),
        out: out_digest(&k, &sid, &item, "compressed output text nightingale"),
        at: NOW,
    };
    let mut h = hdr(0, NOW);
    h.scope_id = sid;
    h.workspace = "ws_one".into();
    let (mut s, _) = open(&dir, quick());
    s.append(&[(h.clone(), vec![p])], NOW).unwrap();
    let journal = fs::read(dir.join(JOURNAL_FILE)).unwrap();
    s.close(NOW).unwrap();
    let snapshot = fs::read(dir.join(SNAPSHOT_FILE)).unwrap();
    for bytes in [&journal, &snapshot] {
        for needle in ["nightingale", "conv-abc", "read_file", "proxy", "SECRET"] {
            assert!(
                !bytes.windows(needle.len()).any(|w| w == needle.as_bytes()),
                "{needle} found"
            );
        }
    }
    fs::remove_dir_all(&dir).ok();
}

#[cfg(unix)]
#[test]
fn files_are_user_only() {
    use std::os::unix::fs::PermissionsExt;
    let dir = tmp("perm");
    let (mut s, _) = open(&dir, FileStoreConfig::default());
    s.append(&[(hdr(1, NOW), vec![pin(1, 1)])], NOW).unwrap();
    s.close(NOW).unwrap();
    assert_eq!(
        fs::metadata(&dir).unwrap().permissions().mode() & 0o777,
        0o700
    );
    for f in [SNAPSHOT_FILE, JOURNAL_FILE, LOCK_FILE] {
        assert_eq!(
            fs::metadata(dir.join(f)).unwrap().permissions().mode() & 0o777,
            0o600,
            "{f}"
        );
    }
    fs::remove_dir_all(&dir).ok();
}

#[cfg(windows)]
#[test]
fn files_are_user_only() {
    let dir = tmp("perm");
    let (mut s, _) = open(&dir, FileStoreConfig::default());
    s.append(&[(hdr(1, NOW), vec![pin(1, 1)])], NOW).unwrap();
    s.close(NOW).unwrap();
    let icacls = PathBuf::from(std::env::var_os("SystemRoot").unwrap())
        .join("System32")
        .join("icacls.exe");
    let entries = |p: &Path| -> Vec<String> {
        let out = std::process::Command::new(&icacls).arg(p).output().unwrap();
        assert!(out.status.success());
        String::from_utf8_lossy(&out.stdout)
            .lines()
            .filter(|l| l.contains(":("))
            .map(|l| l.trim().to_owned())
            .collect()
    };
    let d = entries(&dir);
    assert_eq!(d.len(), 1, "{d:?}");
    assert!(
        !d[0].contains("(I)"),
        "the directory inherits nothing: {d:?}"
    );
    for f in [SNAPSHOT_FILE, JOURNAL_FILE, LOCK_FILE] {
        let e = entries(&dir.join(f));
        assert_eq!(e.len(), 1, "{f}: {e:?}");
    }
    // The helper for the host's key file.
    let keyfile = dir.join("checkpoint.key");
    fs::write(&keyfile, "00").unwrap();
    assert!(cc_checkpoint::file::restrict_path(&keyfile, false));
    let e = entries(&keyfile);
    assert_eq!(e.len(), 1, "{e:?}");
    assert!(!e[0].contains("(I)"), "{e:?}");
    fs::remove_dir_all(&dir).ok();
}

/// 64 MiB open ≤ 1 s. Release build only: `cargo test -p cc-checkpoint --release --test file_store -- --ignored`.
#[test]
#[ignore]
fn open_64_mib_within_one_second() {
    let dir = tmp("perf");
    let big = FileStoreConfig {
        max_file_bytes: 256 << 20,
        restrict_permissions: false,
        ..FileStoreConfig::default()
    };
    let (mut s, _) = FileStore::open(&dir, &key(), compat(), NOW, big).unwrap();
    let mut total = 0usize;
    let mut id = 0u32;
    while s.stats().snapshot_bytes + s.stats().journal_bytes < 63 << 20 {
        id += 1;
        let mut h = hdr(0, NOW);
        h.scope_id[..4].copy_from_slice(&id.to_le_bytes());
        let pins: Vec<Pin> = (0..20_000u32)
            .map(|i| {
                let mut item = [0u8; 16];
                item[..4].copy_from_slice(&i.to_le_bytes());
                item[4..8].copy_from_slice(&id.to_le_bytes());
                Pin {
                    item,
                    level: (i % 4) as u8,
                    mask: None,
                    out: [3; 16],
                    at: NOW,
                }
            })
            .collect();
        total += pins.len();
        s.append(&[(h, pins)], NOW).unwrap();
    }
    s.close(NOW).unwrap();
    let size = fs::metadata(dir.join(SNAPSHOT_FILE)).unwrap().len();
    assert!(((60 << 20)..=(64 << 20)).contains(&size), "{size}");
    let t = std::time::Instant::now();
    let (_s, l) = FileStore::open(&dir, &key(), compat(), NOW, FileStoreConfig::default()).unwrap();
    let took = t.elapsed();
    assert!(!l.report.compacted);
    assert_eq!(l.report.pins as usize, total);
    eprintln!("open of {size} bytes ({total} pins): {took:?}");
    assert!(took < std::time::Duration::from_secs(1), "{took:?}");
    fs::remove_dir_all(&dir).ok();
}

// ---- `checkpoint status` / `checkpoint clear` without the key (Task 7) ----

#[test]
fn inspect_counts_live_conversations_and_pins_without_the_key() {
    let dir = tmp("inspect");
    let empty = cc_checkpoint::file::inspect(&dir, NOW).unwrap();
    assert!(!empty.exists && empty.conversations == 0 && empty.pins == 0);
    let (mut s, _) = open(&dir, quick());
    s.append(&[(hdr(1, NOW), vec![pin(1, 0), pin(2, 1)])], NOW).unwrap();
    s.append(&[(hdr(1, NOW + 5), vec![pin(2, 3)])], NOW).unwrap(); // a replaced pin: still one pin
    s.append(&[(hdr(2, NOW), vec![pin(3, 2)])], NOW).unwrap();
    s.append(&[(hdr(3, NOW - 2 * TTL), vec![pin(4, 2)])], NOW).unwrap(); // expired
    // While the store is open its lock is held: inspect still reads, and says so.
    let i = cc_checkpoint::file::inspect(&dir, NOW).unwrap();
    assert!(i.exists && i.locked);
    assert_eq!((i.conversations, i.pins, i.conversations_expired), (2, 3, 1));
    assert!(i.journal_bytes > 0 && i.records >= 4 && i.records_unreadable == 0);
    drop(s);
    let i = cc_checkpoint::file::inspect(&dir, NOW).unwrap();
    assert!(!i.locked);
    assert_eq!((i.conversations, i.pins), (2, 3));
    // Inspect never needs the key and never writes: a store under another key reads the same counts.
    let before = fs::read(dir.join(JOURNAL_FILE)).unwrap();
    let _ = cc_checkpoint::file::inspect(&dir, NOW).unwrap();
    assert_eq!(fs::read(dir.join(JOURNAL_FILE)).unwrap(), before);
    // Garbage is counted, never trusted to crash.
    fs::write(dir.join(JOURNAL_FILE), b"CCCKPT\0\x01ccR1\xff\xff\xff\xff\0\0\0\0junk").unwrap();
    let i = cc_checkpoint::file::inspect(&dir, NOW).unwrap();
    assert!(i.records_unreadable > 0);
    fs::remove_dir_all(&dir).ok();
}

#[test]
fn clear_dir_removes_the_store_files_and_refuses_while_locked() {
    let dir = tmp("clear");
    let (mut s, _) = open(&dir, quick());
    s.append(&[(hdr(1, NOW), vec![pin(1, 0)])], NOW).unwrap();
    assert_eq!(
        cc_checkpoint::file::clear_dir(&dir).err(),
        Some(StoreError::Locked)
    );
    assert!(dir.join(JOURNAL_FILE).exists());
    s.close(NOW).unwrap();
    fs::write(dir.join(format!("{JOURNAL_FILE}.corrupt-1")), b"x").unwrap();
    fs::write(dir.join("unrelated.txt"), b"keep").unwrap();
    let removed = cc_checkpoint::file::clear_dir(&dir).unwrap();
    assert_eq!(removed, 3); // snapshot (from close), journal, the quarantined copy
    assert!(!dir.join(SNAPSHOT_FILE).exists() && !dir.join(JOURNAL_FILE).exists());
    assert!(dir.join("unrelated.txt").exists());
    let (_s, l) = open(&dir, quick());
    assert!(l.conversations.is_empty());
    drop(_s);
    // A missing directory is nothing to clear.
    assert_eq!(cc_checkpoint::file::clear_dir(&dir.join("absent")).unwrap(), 0);
    fs::remove_dir_all(&dir).ok();
}
