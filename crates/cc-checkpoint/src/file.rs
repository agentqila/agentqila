//! The local file store (local mode, CR9 / CR11 / CR14): a snapshot plus an append-only journal in one directory.
//!
//! **Layout.** `snapshot.ccp` (the compacted live set) and `journal.ccp` (records appended per flush, one `fsync`
//! per flush), plus `checkpoint.lock`. Each file starts with [`MAGIC`] and a `header` record (file role and
//! generation); then records:
//!
//! ```text
//! sync "ccR1" | len u32 | !len u32 | kind u8 | compat [16] | scope_id [16] | last_used u32 | expires u32
//!             | ws_len u16 | ws | payload | mac [16]
//! ```
//!
//! `len` counts `kind ..= payload`; `!len` makes a damaged length detectable before it is trusted; `mac` is
//! [`record_mac`] (keyed) over `len ..= payload`. Kinds: `header` (file header, payload `role u8, generation u64`),
//! `pins` (payload `count u32` then `count × (len u32, `[`Pin::encode`]`)`), `seen` (an opaque content-free payload
//! for record-once, Task 8). Nothing here is content: digests are keyed, the workspace is an id, the rest are
//! levels, sentence positions and times.
//!
//! **Load** reads the snapshot, then the journal of the same generation, record by record. Later records win
//! (a replaced pin overwrites its earlier value — upsert). A record whose MAC fails is skipped and counted; a
//! damaged length resynchronises on the next record that verifies; a record cut off at the end of the journal (a
//! torn write) is truncated away. A file whose magic or header record does not verify (foreign, damaged, or written
//! under another key) is renamed `<name>.corrupt-<unix>` and the store starts without it. Records under another
//! compat fingerprint and expired conversations are skipped. Nothing here panics on any file content: the worst
//! outcome is a cold start.
//!
//! **Compaction** (on open when the journal holds more than twice the live set or more than 16 MiB, or anything was
//! skipped; on [`FileStore::close`]; and when an append would exceed the size cap) writes the live set to a temp
//! file, `fsync`s it, renames it over the snapshot under the next generation and resets the journal. A crash between
//! the rename and the reset leaves a journal of the old generation, which is then ignored (its records are already
//! in the snapshot). Total size stays within `max_file_bytes` (64 MiB): compaction drops expired conversations and
//! records of another compat, then the least recently used conversations until the snapshot fits in three quarters
//! of the cap (CR12).
//!
//! **Lock.** An exclusive advisory lock on `checkpoint.lock` (std `File::try_lock`: `flock` on Unix, `LockFileEx` on
//! Windows), never waited for: a second process gets [`StoreError::Locked`] and runs with the checkpoint off.
//!
//! **Permissions.** The directory is user-only (Unix: dir 0700, files 0600; Windows: a protected ACL with one entry,
//! this user's SID, set with `icacls` from `%SystemRoot%\System32` by absolute path, inherited by the files). When
//! that cannot be done the store does not open ([`StoreError::Permissions`]). [`restrict_path`] is public for the
//! host's key file.

use crate::book::PinBook;
use crate::compat::{validate_workspace, Compat, ScopeHeader};
use crate::digest::{digest_eq, record_mac, Digest};
use crate::key::Key;
use crate::pin::Pin;
use serde::Serialize;
use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufWriter, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};

/// The snapshot file name.
pub const SNAPSHOT_FILE: &str = "snapshot.ccp";
/// The journal file name.
pub const JOURNAL_FILE: &str = "journal.ccp";
/// The lock file name.
pub const LOCK_FILE: &str = "checkpoint.lock";
const TMP_FILE: &str = "snapshot.ccp.tmp";
/// The first 8 bytes of every store file.
pub const MAGIC: [u8; 8] = *b"CCCKPT\0\x01";
const SYNC: [u8; 4] = *b"ccR1";
const PREFIX: usize = 12;
const MAC_LEN: usize = 16;
/// kind, compat, scope id, last_used, expires, ws_len.
const BODY_FIXED: usize = 1 + 16 + 16 + 4 + 4 + 2;
/// The largest record body (`kind ..= payload`); bigger pin sets are split over several records.
pub const MAX_RECORD_BODY: usize = 4 << 20;
/// The default cap of snapshot plus journal (CR12: 64 MiB).
pub const DEFAULT_MAX_FILE_BYTES: u64 = 64 << 20;
/// The default journal size that makes open compact (16 MiB).
pub const DEFAULT_COMPACT_JOURNAL_BYTES: u64 = 16 << 20;
/// Quarantined (`.corrupt-<unix>`) files kept per store file; older ones are deleted.
const KEEP_CORRUPT: usize = 3;
const ROLE_SNAPSHOT: u8 = 1;
const ROLE_JOURNAL: u8 = 2;
const KIND_HEADER: u8 = 0;
const KIND_PINS: u8 = 1;
const KIND_SEEN: u8 = 2;

/// The store's limits and switches.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FileStoreConfig {
    /// Cap of snapshot plus journal in bytes (CR12: 64 MiB). Compaction keeps the snapshot within three quarters.
    pub max_file_bytes: u64,
    /// A journal larger than this is compacted at open.
    pub compact_journal_bytes: u64,
    /// Make the directory and files user-only, refusing to open when that fails. Off only in tests of other code.
    pub restrict_permissions: bool,
}

impl Default for FileStoreConfig {
    fn default() -> Self {
        FileStoreConfig {
            max_file_bytes: DEFAULT_MAX_FILE_BYTES,
            compact_journal_bytes: DEFAULT_COMPACT_JOURNAL_BYTES,
            restrict_permissions: true,
        }
    }
}

/// Why the store is not available or a write failed; [`StoreError::code`] is the `off_reason` / error code.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StoreError {
    /// Another process holds the store's lock.
    Locked,
    /// The directory or files could not be made user-only.
    Permissions,
    /// An append that does not fit in the size cap even after compaction.
    Full,
    /// A file system error.
    Io(io::ErrorKind),
}

impl StoreError {
    /// `locked`, `permissions`, `full` or `io`.
    pub fn code(&self) -> &'static str {
        match self {
            StoreError::Locked => "locked",
            StoreError::Permissions => "permissions",
            StoreError::Full => "full",
            StoreError::Io(_) => "io",
        }
    }
}

impl std::fmt::Display for StoreError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.code())
    }
}

impl std::error::Error for StoreError {}

impl From<io::Error> for StoreError {
    fn from(e: io::Error) -> Self {
        StoreError::Io(e.kind())
    }
}

/// What open found (counts only; `records_corrupt` feeds `/__cc_status.checkpoint.records_corrupt`).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct OpenReport {
    /// Records applied.
    pub records_loaded: u64,
    /// Records skipped because their MAC, framing or contents did not verify.
    pub records_corrupt: u64,
    /// Records skipped as made under another compat fingerprint.
    pub records_other_compat: u64,
    /// Pins skipped inside verified records because they do not decode or validate.
    pub pins_invalid: u64,
    /// Conversations dropped as expired.
    pub conversations_expired: u64,
    /// Conversations dropped at the size cap (least recently used first).
    pub conversations_evicted: u64,
    /// Bytes of a torn journal tail that were truncated.
    pub torn_bytes: u64,
    /// Files renamed `.corrupt-<unix>` (bad magic or header record, or far over the cap).
    pub files_quarantined: u64,
    /// The journal was of an older generation than the snapshot (a crash during compaction) and was ignored.
    pub stale_journal: bool,
    /// Open compacted the store.
    pub compacted: bool,
    /// Conversations loaded.
    pub conversations: u64,
    /// Pins loaded.
    pub pins: u64,
}

/// What a compaction kept and dropped.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct CompactReport {
    /// Conversations in the new snapshot.
    pub conversations: u64,
    /// Pins in the new snapshot.
    pub pins: u64,
    /// Size of the new snapshot.
    pub bytes: u64,
    /// Conversations dropped as expired.
    pub conversations_expired: u64,
    /// Conversations dropped at the size cap.
    pub conversations_evicted: u64,
    /// Records skipped while reading (corrupt or another compat).
    pub records_skipped: u64,
}

/// What an append wrote.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct AppendReport {
    /// Records written.
    pub records: u64,
    /// Pins written.
    pub pins: u64,
    /// Pins or conversations skipped as invalid (bad pin, bad workspace).
    pub skipped: u64,
    /// The append compacted first to stay within the cap.
    pub compacted: bool,
}

/// Running counts of a store.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct StoreStats {
    /// Successful appends.
    pub appends: u64,
    /// Failed appends.
    pub append_errors: u64,
    /// Compactions done (open, append, close, explicit).
    pub compactions: u64,
    /// Current snapshot size.
    pub snapshot_bytes: u64,
    /// Current journal size.
    pub journal_bytes: u64,
}

/// One stored conversation as loaded.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StoredConversation {
    /// Its latest header (compat is always the store's current one).
    pub header: ScopeHeader,
    /// Its pins (latest value per item).
    pub pins: Vec<Pin>,
    /// Its latest `seen` payload, if any.
    pub seen: Option<Vec<u8>>,
}

/// Everything open loaded.
#[derive(Debug, Clone, Default)]
pub struct Loaded {
    /// Live conversations.
    pub conversations: Vec<StoredConversation>,
    /// Counts.
    pub report: OpenReport,
}

/// What [`Loaded::load_pins_into`] did.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct LoadSummary {
    /// Conversations the book accepted.
    pub conversations: u64,
    /// Pins the book added.
    pub pins: u64,
    /// Conversations the book ignored (compat, expired, workspace).
    pub ignored: u64,
}

impl Loaded {
    /// Hand every conversation's pins to `book` ([`PinBook::load`]); the pins are moved out, `seen` payloads stay.
    pub fn load_pins_into(&mut self, book: &PinBook, now: u32) -> LoadSummary {
        let mut s = LoadSummary::default();
        for c in &mut self.conversations {
            let r = book.load(&c.header, std::mem::take(&mut c.pins), now);
            if r.ignored.is_some() {
                s.ignored += 1;
            } else {
                s.conversations += 1;
                s.pins += r.loaded as u64;
            }
        }
        s
    }
}

// ---- records ----

struct Rec<'a> {
    kind: u8,
    header: ScopeHeader,
    payload: &'a [u8],
}

enum RecErr {
    /// The record runs past the end of the data.
    Torn,
    /// The record does not verify; `Some(end)` when its framing is sound (skip to `end`), `None` to resynchronise.
    Bad(Option<usize>),
}

fn u32_at(b: &[u8], at: usize) -> u32 {
    u32::from_le_bytes([b[at], b[at + 1], b[at + 2], b[at + 3]])
}

#[allow(clippy::too_many_arguments)]
fn encode_record(
    out: &mut Vec<u8>,
    key: &Key,
    kind: u8,
    compat: &Compat,
    scope_id: &Digest,
    last_used: u32,
    expires: u32,
    ws: &str,
    payload: &[u8],
) {
    let len = (BODY_FIXED + ws.len() + payload.len()) as u32;
    let start = out.len();
    out.extend_from_slice(&SYNC);
    out.extend_from_slice(&len.to_le_bytes());
    out.extend_from_slice(&(!len).to_le_bytes());
    out.push(kind);
    out.extend_from_slice(&compat.0);
    out.extend_from_slice(scope_id);
    out.extend_from_slice(&last_used.to_le_bytes());
    out.extend_from_slice(&expires.to_le_bytes());
    out.extend_from_slice(&(ws.len() as u16).to_le_bytes());
    out.extend_from_slice(ws.as_bytes());
    out.extend_from_slice(payload);
    let mac = record_mac(key, &out[start + 4..]);
    out.extend_from_slice(&mac);
}

fn encode_file_header(
    out: &mut Vec<u8>,
    key: &Key,
    compat: &Compat,
    role: u8,
    generation: u64,
    now: u32,
) {
    out.extend_from_slice(&MAGIC);
    let mut payload = [0u8; 9];
    payload[0] = role;
    payload[1..].copy_from_slice(&generation.to_le_bytes());
    encode_record(
        out,
        key,
        KIND_HEADER,
        compat,
        &[0; 16],
        now,
        0,
        "",
        &payload,
    );
}

fn read_record<'a>(key: &Key, b: &'a [u8], pos: usize) -> Result<(Rec<'a>, usize), RecErr> {
    if b.len().saturating_sub(pos) < PREFIX {
        return Err(RecErr::Torn);
    }
    if b[pos..pos + 4] != SYNC {
        return Err(RecErr::Bad(None));
    }
    let len = u32_at(b, pos + 4);
    if u32_at(b, pos + 8) != !len {
        return Err(RecErr::Bad(None));
    }
    let len = len as usize;
    if !(BODY_FIXED..=MAX_RECORD_BODY).contains(&len) {
        return Err(RecErr::Bad(None));
    }
    let body = pos + PREFIX;
    let end = body + len + MAC_LEN;
    if end > b.len() {
        return Err(RecErr::Torn);
    }
    let mut mac = [0u8; MAC_LEN];
    mac.copy_from_slice(&b[body + len..end]);
    if !digest_eq(&record_mac(key, &b[pos + 4..body + len]), &mac) {
        return Err(RecErr::Bad(Some(end)));
    }
    let bad = RecErr::Bad(Some(end));
    let x = &b[body..body + len];
    let kind = x[0];
    if kind > KIND_SEEN {
        return Err(bad);
    }
    let mut compat = [0u8; 16];
    compat.copy_from_slice(&x[1..17]);
    let mut scope_id = [0u8; 16];
    scope_id.copy_from_slice(&x[17..33]);
    let last_used = u32_at(x, 33);
    let expires = u32_at(x, 37);
    let ws_len = usize::from(u16::from_le_bytes([x[41], x[42]]));
    if BODY_FIXED + ws_len > len {
        return Err(bad);
    }
    let Ok(ws) = std::str::from_utf8(&x[BODY_FIXED..BODY_FIXED + ws_len]) else {
        return Err(bad);
    };
    if validate_workspace(ws).is_err() {
        return Err(bad);
    }
    let header = ScopeHeader {
        scope_id,
        workspace: ws.to_owned(),
        compat: Compat(compat),
        last_used,
        expires,
    };
    Ok((
        Rec {
            kind,
            header,
            payload: &x[BODY_FIXED + ws_len..],
        },
        end,
    ))
}

/// The next offset after `from` where a record verifies, if any. Each candidate whose prefix looks sound costs its
/// length from `budget` (bytes hashed); when the budget runs out the rest of the file is given up, so a file crafted
/// with many plausible prefixes cannot make open hash without end.
fn resync(key: &Key, b: &[u8], from: usize, budget: &mut usize) -> Option<usize> {
    let mut p = from;
    while p + PREFIX <= b.len() {
        let off = b[p..].windows(4).position(|w| w == SYNC)?;
        let q = p + off;
        if q + PREFIX <= b.len() {
            let len = u32_at(b, q + 4);
            if u32_at(b, q + 8) == !len {
                let cost = len as usize;
                if cost > *budget {
                    return None;
                }
                *budget -= cost;
            }
        }
        if read_record(key, b, q).is_ok() {
            return Some(q);
        }
        p = q + 1;
    }
    None
}

/// The file's role and generation and where its records start; `None` for a bad magic or header record.
fn read_file_header(key: &Key, b: &[u8]) -> Option<(u8, u64, usize)> {
    if b.len() < MAGIC.len() || b[..MAGIC.len()] != MAGIC {
        return None;
    }
    let (rec, end) = read_record(key, b, MAGIC.len()).ok()?;
    if rec.kind != KIND_HEADER || rec.payload.len() != 9 {
        return None;
    }
    let role = rec.payload[0];
    let mut g = [0u8; 8];
    g.copy_from_slice(&rec.payload[1..9]);
    Some((role, u64::from_le_bytes(g), end))
}

struct ScanEnd {
    /// End of the last record that verified (or was skipped with sound framing).
    end: usize,
    /// Bytes after `end` that could not be read (a torn tail).
    torn: usize,
    corrupt: u64,
}

fn scan_records(key: &Key, b: &[u8], from: usize, mut apply: impl FnMut(Rec<'_>)) -> ScanEnd {
    let mut pos = from;
    let mut corrupt = 0u64;
    let mut budget = 2 * b.len() + (1 << 20);
    while pos < b.len() {
        match read_record(key, b, pos) {
            Ok((rec, next)) => {
                apply(rec);
                pos = next;
            }
            Err(RecErr::Bad(Some(next))) => {
                corrupt += 1;
                pos = next;
            }
            Err(RecErr::Bad(None)) => match resync(key, b, pos + 1, &mut budget) {
                Some(next) => {
                    corrupt += 1;
                    pos = next;
                }
                None => break,
            },
            Err(RecErr::Torn) => break,
        }
    }
    ScanEnd {
        end: pos,
        torn: b.len() - pos,
        corrupt,
    }
}

fn parse_pins(p: &[u8]) -> Option<Vec<&[u8]>> {
    if p.len() < 4 {
        return None;
    }
    let count = u32_at(p, 0) as usize;
    if count > p.len() / 4 {
        return None;
    }
    let mut out = Vec::with_capacity(count);
    let mut at = 4;
    for _ in 0..count {
        if p.len() - at < 4 {
            return None;
        }
        let n = u32_at(p, at) as usize;
        at += 4;
        if p.len() - at < n {
            return None;
        }
        out.push(&p[at..at + n]);
        at += n;
    }
    (at == p.len()).then_some(out)
}

// ---- the live state built from the files ----

struct ConvState {
    header: ScopeHeader,
    /// Pin and its encoded length.
    pins: HashMap<Digest, (Pin, u32)>,
    pin_bytes: u64,
    seen: Option<Vec<u8>>,
}

impl ConvState {
    /// The bytes this conversation takes in a snapshot.
    fn size(&self) -> u64 {
        let rec = (PREFIX + BODY_FIXED + MAC_LEN + self.header.workspace.len()) as u64;
        let pins = rec + 4 + self.pin_bytes + 4 * self.pins.len() as u64;
        let pins = pins + (self.pin_bytes / (MAX_RECORD_BODY as u64 / 2)) * (rec + 4);
        pins + self.seen.as_ref().map_or(0, |s| rec + s.len() as u64)
    }
}

#[derive(Default)]
struct State {
    convs: HashMap<Digest, ConvState>,
    rep: OpenReport,
}

impl State {
    fn apply(&mut self, rec: Rec<'_>, compat: &Compat) {
        if rec.kind == KIND_HEADER {
            return; // file headers are read separately; a stray one carries nothing
        }
        if rec.header.compat != *compat {
            self.rep.records_other_compat += 1;
            return;
        }
        let pins = if rec.kind == KIND_PINS {
            match parse_pins(rec.payload) {
                Some(p) => Some(p),
                None => {
                    self.rep.records_corrupt += 1;
                    return;
                }
            }
        } else {
            None
        };
        let h = rec.header;
        let conv = self.convs.entry(h.scope_id).or_insert_with(|| ConvState {
            header: h.clone(),
            pins: HashMap::new(),
            pin_bytes: 0,
            seen: None,
        });
        if conv.header.workspace != h.workspace {
            self.rep.records_corrupt += 1;
            return;
        }
        conv.header.last_used = conv.header.last_used.max(h.last_used);
        conv.header.expires = conv.header.expires.max(h.expires);
        self.rep.records_loaded += 1;
        match pins {
            Some(list) => {
                for raw in list {
                    let pin = match Pin::decode(raw) {
                        Ok(p) if p.validate().is_ok() => p,
                        _ => {
                            self.rep.pins_invalid += 1;
                            continue;
                        }
                    };
                    let n = raw.len() as u32;
                    if let Some((_, old)) = conv.pins.insert(pin.item, (pin, n)) {
                        conv.pin_bytes -= u64::from(old);
                    }
                    conv.pin_bytes += u64::from(n);
                }
            }
            None => conv.seen = Some(rec.payload.to_vec()),
        }
    }

    fn drop_expired(&mut self, now: u32) -> u64 {
        let before = self.convs.len();
        self.convs.retain(|_, c| c.header.expires > now);
        (before - self.convs.len()) as u64
    }

    fn live_bytes(&self) -> u64 {
        self.convs.values().map(ConvState::size).sum()
    }

    /// Drop least recently used conversations until the live set is at most `target` bytes.
    fn evict_to(&mut self, target: u64) -> u64 {
        let mut total = self.live_bytes();
        if total <= target {
            return 0;
        }
        let mut order: Vec<(u32, Digest)> = self
            .convs
            .iter()
            .map(|(id, c)| (c.header.last_used, *id))
            .collect();
        order.sort_unstable();
        let mut n = 0;
        for (_, id) in order {
            if total <= target {
                break;
            }
            if let Some(c) = self.convs.remove(&id) {
                total -= c.size();
                n += 1;
            }
        }
        n
    }

    fn into_loaded(self) -> Loaded {
        let mut rep = self.rep;
        rep.conversations = self.convs.len() as u64;
        let mut conversations = Vec::with_capacity(self.convs.len());
        for (_, c) in self.convs {
            rep.pins += c.pins.len() as u64;
            conversations.push(StoredConversation {
                header: c.header,
                pins: c.pins.into_values().map(|(p, _)| p).collect(),
                seen: c.seen,
            });
        }
        Loaded {
            conversations,
            report: rep,
        }
    }
}

/// What reading the two files found besides the state.
#[derive(Default)]
struct Meta {
    generation: u64,
    snapshot_len: u64,
    snapshot_ok: bool,
    /// Valid journal length (after a torn tail), when the journal is usable.
    journal_valid: Option<u64>,
    journal_header_len: u64,
    journal_torn: u64,
    snapshot_torn: bool,
}

// ---- the store ----

/// The local file store (module docs). Not shared between threads without a lock (`&mut self` writes).
pub struct FileStore {
    dir: PathBuf,
    key: Key,
    compat: Compat,
    cfg: FileStoreConfig,
    journal: File,
    journal_len: u64,
    snapshot_len: u64,
    generation: u64,
    stats: StoreStats,
    _lock: File,
}

impl std::fmt::Debug for FileStore {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("FileStore")
            .field("dir", &self.dir)
            .field("compat", &self.compat.to_hex())
            .field("generation", &self.generation)
            .field("stats", &self.stats)
            .finish()
    }
}

fn open_rw(path: &Path, truncate: bool) -> io::Result<File> {
    let mut o = OpenOptions::new();
    o.read(true).write(true).create(true).truncate(truncate);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        o.mode(0o600);
    }
    o.open(path)
}

fn create_dir(dir: &Path) -> io::Result<()> {
    let mut b = fs::DirBuilder::new();
    b.recursive(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        b.mode(0o700);
    }
    b.create(dir)
}

#[cfg(unix)]
fn sync_dir(dir: &Path) {
    if let Ok(d) = File::open(dir) {
        let _ = d.sync_all();
    }
}

#[cfg(not(unix))]
fn sync_dir(_dir: &Path) {}

/// Rename `path` to `<name>.corrupt-<now>` (delete it when that fails) and keep only the newest few quarantined
/// copies of that name.
fn quarantine(dir: &Path, name: &str, now: u32) {
    let path = dir.join(name);
    let mut target = dir.join(format!("{name}.corrupt-{now}"));
    let mut n = 1;
    while target.exists() && n < 100 {
        target = dir.join(format!("{name}.corrupt-{now}-{n}"));
        n += 1;
    }
    if fs::rename(&path, &target).is_err() {
        let _ = fs::remove_file(&path);
    }
    let prefix = format!("{name}.corrupt-");
    let Ok(rd) = fs::read_dir(dir) else { return };
    let mut old: Vec<(std::time::SystemTime, PathBuf)> = rd
        .filter_map(Result::ok)
        .filter(|e| e.file_name().to_string_lossy().starts_with(&prefix))
        .filter_map(|e| {
            let m = e.metadata().ok()?;
            Some((m.modified().unwrap_or(std::time::UNIX_EPOCH), e.path()))
        })
        .collect();
    if old.len() > KEEP_CORRUPT {
        old.sort();
        for (_, p) in &old[..old.len() - KEEP_CORRUPT] {
            let _ = fs::remove_file(p);
        }
    }
}

/// The bytes of a store file: `Ok(None)` when it does not exist or was quarantined for being far over the cap.
fn read_capped(
    dir: &Path,
    name: &str,
    cfg: &FileStoreConfig,
    now: u32,
    rep: &mut OpenReport,
) -> io::Result<Option<Vec<u8>>> {
    let path = dir.join(name);
    let meta = match fs::metadata(&path) {
        Ok(m) => m,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e),
    };
    if !meta.is_file() || meta.len() > cfg.max_file_bytes.saturating_mul(2) {
        quarantine(dir, name, now);
        rep.files_quarantined += 1;
        return Ok(None);
    }
    match fs::read(&path) {
        Ok(b) => Ok(Some(b)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}

/// Read snapshot then journal into a state (module docs for every rule): a torn journal tail is truncated and bad
/// files are quarantined.
fn load_files(
    dir: &Path,
    key: &Key,
    compat: &Compat,
    cfg: &FileStoreConfig,
    now: u32,
) -> io::Result<(State, Meta)> {
    let mut st = State::default();
    let mut meta = Meta::default();
    if let Some(b) = read_capped(dir, SNAPSHOT_FILE, cfg, now, &mut st.rep)? {
        match read_file_header(key, &b) {
            Some((ROLE_SNAPSHOT, generation, start)) => {
                let end = scan_records(key, &b, start, |r| st.apply(r, compat));
                st.rep.records_corrupt += end.corrupt;
                meta.snapshot_torn = end.torn > 0;
                meta.generation = generation;
                meta.snapshot_len = b.len() as u64;
                meta.snapshot_ok = true;
            }
            _ => {
                quarantine(dir, SNAPSHOT_FILE, now);
                st.rep.files_quarantined += 1;
            }
        }
    }
    if let Some(b) = read_capped(dir, JOURNAL_FILE, cfg, now, &mut st.rep)? {
        match read_file_header(key, &b) {
            Some((ROLE_JOURNAL, generation, start)) => {
                if meta.snapshot_ok && generation != meta.generation {
                    st.rep.stale_journal = true;
                } else {
                    let end = scan_records(key, &b, start, |r| st.apply(r, compat));
                    st.rep.records_corrupt += end.corrupt;
                    if end.torn > 0 {
                        let f = OpenOptions::new()
                            .write(true)
                            .open(dir.join(JOURNAL_FILE))?;
                        f.set_len(end.end as u64)?;
                        f.sync_all()?;
                        st.rep.torn_bytes += end.torn as u64;
                        meta.journal_torn = end.torn as u64;
                    }
                    meta.generation = generation.max(meta.generation);
                    meta.journal_valid = Some(end.end as u64);
                    meta.journal_header_len = start as u64;
                }
            }
            _ => {
                quarantine(dir, JOURNAL_FILE, now);
                st.rep.files_quarantined += 1;
            }
        }
    }
    st.rep.conversations_expired += st.drop_expired(now);
    Ok((st, meta))
}

fn file_header_len() -> u64 {
    (MAGIC.len() + PREFIX + BODY_FIXED + 9 + MAC_LEN) as u64
}

/// Append the records of one conversation's pins (split to fit [`MAX_RECORD_BODY`]); a header-only record when
/// there are none. Returns `(records, pins, skipped)`.
fn encode_pins<'p>(
    out: &mut Vec<u8>,
    key: &Key,
    h: &ScopeHeader,
    pins: impl Iterator<Item = &'p Pin>,
) -> (u64, u64, u64) {
    let room = MAX_RECORD_BODY - BODY_FIXED - h.workspace.len() - 4;
    let (mut records, mut written, mut skipped) = (0u64, 0u64, 0u64);
    let mut entries: Vec<u8> = Vec::new();
    let mut count = 0u32;
    let flush = |out: &mut Vec<u8>, entries: &mut Vec<u8>, count: &mut u32| {
        let mut payload = Vec::with_capacity(4 + entries.len());
        payload.extend_from_slice(&count.to_le_bytes());
        payload.extend_from_slice(entries);
        encode_record(
            out,
            key,
            KIND_PINS,
            &h.compat,
            &h.scope_id,
            h.last_used,
            h.expires,
            &h.workspace,
            &payload,
        );
        entries.clear();
        *count = 0;
    };
    for p in pins {
        let Ok(e) = p.encode() else {
            skipped += 1;
            continue;
        };
        if count > 0 && entries.len() + 4 + e.len() > room {
            flush(out, &mut entries, &mut count);
            records += 1;
        }
        entries.extend_from_slice(&(e.len() as u32).to_le_bytes());
        entries.extend_from_slice(&e);
        count += 1;
        written += 1;
    }
    if count > 0 || records == 0 {
        flush(out, &mut entries, &mut count);
        records += 1;
    }
    (records, written, skipped)
}

impl FileStore {
    /// Open (creating if needed) the store in `dir` for pins under `compat`, load it, and compact when due.
    ///
    /// Refusals: [`StoreError::Locked`] (another process has it: run with the checkpoint off),
    /// [`StoreError::Permissions`], [`StoreError::Io`]. File contents never cause an error: bad records and files are
    /// skipped, truncated or quarantined and counted in [`Loaded::report`].
    pub fn open(
        dir: &Path,
        key: &Key,
        compat: Compat,
        now: u32,
        cfg: FileStoreConfig,
    ) -> Result<(FileStore, Loaded), StoreError> {
        create_dir(dir)?;
        if cfg.restrict_permissions && !restrict_dir(dir) {
            return Err(StoreError::Permissions);
        }
        let lock = open_rw(&dir.join(LOCK_FILE), false)?;
        match lock.try_lock() {
            Ok(()) => {}
            Err(fs::TryLockError::WouldBlock) => return Err(StoreError::Locked),
            Err(fs::TryLockError::Error(e)) => return Err(e.into()),
        }
        // The lock is held from here; a stale temp file is a compaction that died.
        let _ = fs::remove_file(dir.join(TMP_FILE));
        let (mut st, meta) = load_files(dir, key, &compat, &cfg, now)?;
        let live = st.live_bytes();
        let journal_data = meta
            .journal_valid
            .map_or(0, |v| v.saturating_sub(meta.journal_header_len));
        let journal_len = meta.journal_valid.unwrap_or(0);
        let due = st.rep.stale_journal
            || st.rep.files_quarantined > 0
            || st.rep.records_corrupt > 0
            || st.rep.records_other_compat > 0
            || st.rep.pins_invalid > 0
            || st.rep.conversations_expired > 0
            || meta.snapshot_torn
            || journal_data > cfg.compact_journal_bytes
            || journal_data > 2 * live
            || meta.snapshot_len + journal_len > cfg.max_file_bytes;
        let journal = open_rw(&dir.join(JOURNAL_FILE), false)?;
        if cfg.restrict_permissions && !restrict_files(dir) {
            return Err(StoreError::Permissions);
        }
        let mut store = FileStore {
            dir: dir.to_owned(),
            key: key.clone(),
            compat,
            cfg,
            journal,
            journal_len,
            snapshot_len: meta.snapshot_len,
            generation: meta.generation,
            stats: StoreStats::default(),
            _lock: lock,
        };
        if due {
            let r = store.write_compacted(&mut st, now)?;
            st.rep.conversations_evicted += r.conversations_evicted;
            st.rep.compacted = true;
        } else if meta.journal_valid.is_none() {
            store.reset_journal(now)?;
        }
        store.sync_stats();
        Ok((store, st.into_loaded()))
    }

    /// The compat fingerprint compaction keeps. [`FileStore::append`] follows the batches' fingerprint on its own;
    /// set it when the book changes epoch with nothing to flush.
    pub fn set_compat(&mut self, compat: Compat) {
        self.compat = compat;
    }

    /// The store's directory.
    pub fn dir(&self) -> &Path {
        &self.dir
    }

    /// Running counts.
    pub fn stats(&self) -> StoreStats {
        self.stats.clone()
    }

    fn sync_stats(&mut self) {
        self.stats.snapshot_bytes = self.snapshot_len;
        self.stats.journal_bytes = self.journal_len;
    }

    /// Append one flush (a [`PinBook::drain_dirty`] batch: headers with their new or replaced pins) to the journal
    /// with one `fsync`. A replaced pin overwrites its earlier value at the next load (upsert). Compacts first when
    /// the append would exceed the size cap; [`StoreError::Full`] when it still would not fit. On an error nothing
    /// of the batch counts as written: the host requeues it ([`PinBook::requeue`]).
    pub fn append(
        &mut self,
        batch: &[(ScopeHeader, Vec<Pin>)],
        now: u32,
    ) -> Result<AppendReport, StoreError> {
        let mut rep = AppendReport::default();
        let mut buf = Vec::new();
        for (h, pins) in batch {
            if validate_workspace(&h.workspace).is_err() {
                rep.skipped += 1 + pins.len() as u64;
                continue;
            }
            let (r, p, s) = encode_pins(&mut buf, &self.key, h, pins.iter());
            rep.records += r;
            rep.pins += p;
            rep.skipped += s;
        }
        if let Some((h, _)) = batch.last() {
            self.compat = h.compat;
        }
        self.write_journal(&buf, now, &mut rep)?;
        Ok(rep)
    }

    /// Append `seen` payloads (record-once, Task 8) per conversation; the latest payload per conversation wins. The
    /// payload must be content-free (keyed digests only). Same fsync, cap and error rules as [`FileStore::append`].
    pub fn append_seen(
        &mut self,
        batch: &[(ScopeHeader, Vec<u8>)],
        now: u32,
    ) -> Result<AppendReport, StoreError> {
        let mut rep = AppendReport::default();
        let mut buf = Vec::new();
        for (h, payload) in batch {
            if validate_workspace(&h.workspace).is_err()
                || BODY_FIXED + h.workspace.len() + payload.len() > MAX_RECORD_BODY
            {
                rep.skipped += 1;
                continue;
            }
            encode_record(
                &mut buf,
                &self.key,
                KIND_SEEN,
                &h.compat,
                &h.scope_id,
                h.last_used,
                h.expires,
                &h.workspace,
                payload,
            );
            rep.records += 1;
        }
        self.write_journal(&buf, now, &mut rep)?;
        Ok(rep)
    }

    fn write_journal(
        &mut self,
        buf: &[u8],
        now: u32,
        rep: &mut AppendReport,
    ) -> Result<(), StoreError> {
        if buf.is_empty() {
            return Ok(());
        }
        let fits = |s: &FileStore| {
            s.snapshot_len + s.journal_len + buf.len() as u64 <= s.cfg.max_file_bytes
        };
        if !fits(self) {
            if let Err(e) = self.compact(now) {
                self.stats.append_errors += 1;
                return Err(e);
            }
            rep.compacted = true;
            if !fits(self) {
                self.stats.append_errors += 1;
                return Err(StoreError::Full);
            }
        }
        let start = self.journal_len;
        let res = (|| -> io::Result<()> {
            self.journal.seek(SeekFrom::Start(start))?;
            self.journal.write_all(buf)?;
            self.journal.sync_data()
        })();
        match res {
            Ok(()) => {
                self.journal_len += buf.len() as u64;
                self.stats.appends += 1;
                self.sync_stats();
                Ok(())
            }
            Err(e) => {
                // Best effort: cut the partial write so the next append follows a sound record (a torn tail left
                // here is truncated at the next open anyway).
                let _ = self.journal.set_len(start);
                self.stats.append_errors += 1;
                Err(e.into())
            }
        }
    }

    /// Rewrite the snapshot with the live set (expired, other-compat and corrupt records dropped; least recently used
    /// conversations evicted to three quarters of the cap) and reset the journal.
    pub fn compact(&mut self, now: u32) -> Result<CompactReport, StoreError> {
        let (mut st, _meta) = load_files(&self.dir, &self.key, &self.compat, &self.cfg, now)?;
        self.write_compacted(&mut st, now)
    }

    /// Compact and release the lock (a clean shutdown, after the final flush).
    pub fn close(mut self, now: u32) -> Result<CompactReport, StoreError> {
        self.compact(now)
    }

    fn write_compacted(&mut self, st: &mut State, now: u32) -> Result<CompactReport, StoreError> {
        let mut rep = CompactReport {
            conversations_expired: st.rep.conversations_expired + st.drop_expired(now),
            records_skipped: st.rep.records_corrupt + st.rep.records_other_compat,
            ..CompactReport::default()
        };
        let target = (self.cfg.max_file_bytes / 4 * 3).saturating_sub(file_header_len());
        rep.conversations_evicted = st.evict_to(target);
        let generation = self.generation + 1;
        let tmp = self.dir.join(TMP_FILE);
        let written = (|| -> io::Result<u64> {
            let f = open_rw(&tmp, true)?;
            let mut w = BufWriter::with_capacity(1 << 20, f);
            let mut buf = Vec::new();
            encode_file_header(
                &mut buf,
                &self.key,
                &self.compat,
                ROLE_SNAPSHOT,
                generation,
                now,
            );
            let mut total = 0u64;
            let mut ids: Vec<&Digest> = st.convs.keys().collect();
            ids.sort_unstable();
            for id in ids {
                let c = &st.convs[id];
                encode_pins(
                    &mut buf,
                    &self.key,
                    &c.header,
                    c.pins.values().map(|(p, _)| p),
                );
                if let Some(s) = &c.seen {
                    let h = &c.header;
                    encode_record(
                        &mut buf,
                        &self.key,
                        KIND_SEEN,
                        &h.compat,
                        &h.scope_id,
                        h.last_used,
                        h.expires,
                        &h.workspace,
                        s,
                    );
                }
                rep.conversations += 1;
                rep.pins += c.pins.len() as u64;
                if buf.len() >= 1 << 20 {
                    w.write_all(&buf)?;
                    total += buf.len() as u64;
                    buf.clear();
                }
            }
            w.write_all(&buf)?;
            total += buf.len() as u64;
            let f = w.into_inner().map_err(|e| e.into_error())?;
            f.sync_all()?;
            Ok(total)
        })();
        let written = match written {
            Ok(n) => n,
            Err(e) => {
                let _ = fs::remove_file(&tmp);
                return Err(e.into());
            }
        };
        fs::rename(&tmp, self.dir.join(SNAPSHOT_FILE))?;
        sync_dir(&self.dir);
        self.generation = generation;
        self.snapshot_len = written;
        rep.bytes = written;
        self.reset_journal(now)?;
        self.stats.compactions += 1;
        self.sync_stats();
        Ok(rep)
    }

    /// Empty the journal and give it a header of the current generation. The file is reopened by path, so a journal
    /// that a compaction quarantined is replaced rather than written through the old handle.
    fn reset_journal(&mut self, now: u32) -> io::Result<()> {
        self.journal = open_rw(&self.dir.join(JOURNAL_FILE), false)?;
        let mut buf = Vec::new();
        encode_file_header(
            &mut buf,
            &self.key,
            &self.compat,
            ROLE_JOURNAL,
            self.generation,
            now,
        );
        self.journal.set_len(0)?;
        self.journal.seek(SeekFrom::Start(0))?;
        self.journal.write_all(&buf)?;
        self.journal.sync_all()?;
        self.journal_len = buf.len() as u64;
        Ok(())
    }

    /// Drop everything stored (`checkpoint clear`): an empty snapshot and journal of a new generation.
    pub fn clear(&mut self, now: u32) -> Result<(), StoreError> {
        let mut st = State::default();
        self.write_compacted(&mut st, now).map(|_| ())
    }
}

// ---- inspection and clearing without the key (`agentqila checkpoint status | clear`) ----

/// What `checkpoint status` shows of a local store without the key (CR21): sizes and counts only. Records are read
/// by their framing and **not verified** (that needs the key), so a forged file can change these numbers, but it
/// never reaches a process: a process verifies every record when it opens the store.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct Inspection {
    /// The directory exists.
    pub exists: bool,
    /// Another process (a running proxy) holds the store's lock.
    pub locked: bool,
    /// Snapshot size in bytes (0 when absent).
    pub snapshot_bytes: u64,
    /// Journal size in bytes (0 when absent).
    pub journal_bytes: u64,
    /// Quarantined `.corrupt-<unix>` copies in the directory.
    pub quarantined_files: u64,
    /// The snapshot's generation, when it has a readable header.
    pub generation: Option<u64>,
    /// Well-framed records read (file headers excluded).
    pub records: u64,
    /// Places where the framing broke (the rest of that file is not read).
    pub records_unreadable: u64,
    /// Conversations not yet expired at `now`.
    pub conversations: u64,
    /// Conversations past their expiry (dropped at the next open).
    pub conversations_expired: u64,
    /// Distinct pins of the live conversations (a replaced pin counts once).
    pub pins: u64,
    /// Distinct compat fingerprints among the live conversations' records (more than one: a compiler change).
    pub compats: u64,
}

/// One record by its framing only.
struct Frame<'a> {
    kind: u8,
    compat: [u8; 16],
    scope_id: Digest,
    expires: u32,
    payload: &'a [u8],
    next: usize,
}

fn frame(b: &[u8], pos: usize) -> Option<Frame<'_>> {
    if b.len().saturating_sub(pos) < PREFIX || b[pos..pos + 4] != SYNC {
        return None;
    }
    let len = u32_at(b, pos + 4);
    if u32_at(b, pos + 8) != !len {
        return None;
    }
    let len = len as usize;
    if !(BODY_FIXED..=MAX_RECORD_BODY).contains(&len) {
        return None;
    }
    let body = pos + PREFIX;
    let end = body + len + MAC_LEN;
    if end > b.len() {
        return None;
    }
    let x = &b[body..body + len];
    let ws_len = usize::from(u16::from_le_bytes([x[41], x[42]]));
    if BODY_FIXED + ws_len > len {
        return None;
    }
    let mut compat = [0u8; 16];
    compat.copy_from_slice(&x[1..17]);
    let mut scope_id = [0u8; 16];
    scope_id.copy_from_slice(&x[17..33]);
    Some(Frame {
        kind: x[0],
        compat,
        scope_id,
        expires: u32_at(x, 37),
        payload: &x[BODY_FIXED + ws_len..],
        next: end,
    })
}

/// The file's generation and where its records start, by framing only.
fn frame_file_header(b: &[u8]) -> Option<(u64, usize)> {
    if b.len() < MAGIC.len() || b[..MAGIC.len()] != MAGIC {
        return None;
    }
    let f = frame(b, MAGIC.len())?;
    if f.kind != KIND_HEADER || f.payload.len() != 9 {
        return None;
    }
    let mut g = [0u8; 8];
    g.copy_from_slice(&f.payload[1..9]);
    Some((u64::from_le_bytes(g), f.next))
}

#[derive(Default)]
struct Inspected {
    expires: u32,
    compats: std::collections::HashSet<[u8; 16]>,
    items: std::collections::HashSet<Digest>,
}

fn inspect_file(b: &[u8], convs: &mut HashMap<Digest, Inspected>, out: &mut Inspection) {
    let Some((_, mut pos)) = frame_file_header(b) else {
        out.records_unreadable += 1;
        return;
    };
    while pos < b.len() {
        let Some(f) = frame(b, pos) else {
            out.records_unreadable += 1;
            return;
        };
        pos = f.next;
        if f.kind == KIND_HEADER || f.kind > KIND_SEEN {
            continue;
        }
        out.records += 1;
        let c = convs.entry(f.scope_id).or_default();
        c.expires = c.expires.max(f.expires);
        c.compats.insert(f.compat);
        if f.kind == KIND_PINS {
            for raw in parse_pins(f.payload).unwrap_or_default() {
                if let Ok(p) = Pin::decode(raw) {
                    c.items.insert(p.item);
                }
            }
        }
    }
}

/// Read the store in `dir` without the key and without its lock (a running proxy may hold it): sizes and counts
/// for `checkpoint status`. Never writes. Errors only when a file exists but cannot be read.
pub fn inspect(dir: &Path, now: u32) -> io::Result<Inspection> {
    let mut out = Inspection::default();
    if !dir.is_dir() {
        return Ok(out);
    }
    out.exists = true;
    if let Ok(lock) = OpenOptions::new()
        .read(true)
        .write(true)
        .open(dir.join(LOCK_FILE))
    {
        out.locked = matches!(lock.try_lock(), Err(fs::TryLockError::WouldBlock));
    }
    if let Ok(rd) = fs::read_dir(dir) {
        out.quarantined_files = rd
            .filter_map(Result::ok)
            .filter(|e| e.file_name().to_string_lossy().contains(".corrupt-"))
            .count() as u64;
    }
    let read = |name: &str| match fs::read(dir.join(name)) {
        Ok(b) => Ok(Some(b)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    };
    let mut convs: HashMap<Digest, Inspected> = HashMap::new();
    if let Some(b) = read(SNAPSHOT_FILE)? {
        out.snapshot_bytes = b.len() as u64;
        out.generation = frame_file_header(&b).map(|(g, _)| g);
        inspect_file(&b, &mut convs, &mut out);
    }
    if let Some(b) = read(JOURNAL_FILE)? {
        out.journal_bytes = b.len() as u64;
        // A journal of another generation than the snapshot is already in it (a crash during compaction).
        let stale = matches!((out.generation, frame_file_header(&b)), (Some(g), Some((jg, _))) if jg != g);
        if !stale {
            inspect_file(&b, &mut convs, &mut out);
        }
    }
    let mut compats = std::collections::HashSet::new();
    for c in convs.values() {
        if c.expires > now {
            out.conversations += 1;
            out.pins += c.items.len() as u64;
            compats.extend(c.compats.iter().copied());
        } else {
            out.conversations_expired += 1;
        }
    }
    out.compats = compats.len() as u64;
    Ok(out)
}

/// Delete the store files in `dir` (snapshot, journal, a stale temp file and quarantined copies) under the store's
/// lock: [`StoreError::Locked`] while a process has the store open (stop it first). Other files are left alone.
/// Returns how many files were removed; a missing directory removes nothing.
pub fn clear_dir(dir: &Path) -> Result<u64, StoreError> {
    if !dir.is_dir() {
        return Ok(0);
    }
    let lock = open_rw(&dir.join(LOCK_FILE), false)?;
    match lock.try_lock() {
        Ok(()) => {}
        Err(fs::TryLockError::WouldBlock) => return Err(StoreError::Locked),
        Err(fs::TryLockError::Error(e)) => return Err(e.into()),
    }
    let snap_q = format!("{SNAPSHOT_FILE}.corrupt-");
    let journal_q = format!("{JOURNAL_FILE}.corrupt-");
    let mut removed = 0u64;
    for e in fs::read_dir(dir)?.filter_map(Result::ok) {
        let name = e.file_name().to_string_lossy().into_owned();
        let ours = name == SNAPSHOT_FILE
            || name == JOURNAL_FILE
            || name == TMP_FILE
            || name.starts_with(&snap_q)
            || name.starts_with(&journal_q);
        if ours && e.path().is_file() {
            fs::remove_file(e.path())?;
            removed += 1;
        }
    }
    drop(lock);
    Ok(removed)
}

// ---- permissions ----

fn restrict_dir(dir: &Path) -> bool {
    restrict_path(dir, true)
}

/// Make the existing store files user-only (Unix: 0600; Windows: they inherit the directory's single entry).
fn restrict_files(dir: &Path) -> bool {
    #[cfg(unix)]
    {
        [SNAPSHOT_FILE, JOURNAL_FILE, LOCK_FILE]
            .iter()
            .map(|n| dir.join(n))
            .filter(|p| p.exists())
            .all(|p| restrict_path(&p, false))
    }
    #[cfg(windows)]
    {
        win::reset_children(dir)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = dir;
        false
    }
}

/// Make `path` readable and writable by this user only: Unix mode 0700 (directory) or 0600 (file); Windows a
/// protected ACL whose only entry is this user's SID with full control (inherited by new files in a directory), set
/// through `%SystemRoot%\System32\icacls.exe` by absolute path and checked afterwards. `false` when that cannot be
/// done or another explicit entry remains; the caller then does not use the path (fail closed).
pub fn restrict_path(path: &Path, is_dir: bool) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = if is_dir { 0o700 } else { 0o600 };
        fs::set_permissions(path, fs::Permissions::from_mode(mode)).is_ok()
    }
    #[cfg(windows)]
    {
        win::restrict(path, is_dir)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (path, is_dir);
        false
    }
}

#[cfg(windows)]
mod win {
    use std::os::windows::process::CommandExt;
    use std::path::{Path, PathBuf};
    use std::process::{Command, Output, Stdio};
    use std::sync::OnceLock;
    use std::time::{Duration, Instant};

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;

    /// A Windows system tool by absolute path (never a PATH lookup).
    fn sys32(exe: &str) -> PathBuf {
        let root = std::env::var_os("SystemRoot").unwrap_or_else(|| r"C:\Windows".into());
        PathBuf::from(root).join("System32").join(exe)
    }

    fn run(exe: &str, args: &[&std::ffi::OsStr]) -> Option<Output> {
        let mut child = Command::new(sys32(exe))
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .ok()?;
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            match child.try_wait() {
                Ok(Some(_)) => return child.wait_with_output().ok(),
                Ok(None) if Instant::now() < deadline => {
                    std::thread::sleep(Duration::from_millis(5))
                }
                _ => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
            }
        }
    }

    /// This process's user SID (`whoami /user`), once.
    fn user_sid() -> Option<&'static str> {
        static SID: OnceLock<Option<String>> = OnceLock::new();
        SID.get_or_init(|| {
            let out = run(
                "whoami.exe",
                &[
                    "/user".as_ref(),
                    "/fo".as_ref(),
                    "csv".as_ref(),
                    "/nh".as_ref(),
                ],
            )?;
            if !out.status.success() {
                return None;
            }
            let text = String::from_utf8_lossy(&out.stdout);
            let last = text
                .trim()
                .rsplit(',')
                .next()?
                .trim()
                .trim_matches('"')
                .to_owned();
            (last.starts_with("S-1-")
                && last
                    .chars()
                    .all(|c| c.is_ascii_digit() || c == 'S' || c == '-'))
            .then_some(last)
        })
        .as_deref()
    }

    pub(super) fn restrict(path: &Path, is_dir: bool) -> bool {
        let Some(sid) = user_sid() else { return false };
        let grant = if is_dir {
            format!("*{sid}:(OI)(CI)F")
        } else {
            format!("*{sid}:F")
        };
        let p = path.as_os_str();
        let done = run(
            "icacls.exe",
            &[
                p,
                "/inheritance:r".as_ref(),
                "/grant:r".as_ref(),
                grant.as_ref(),
                "/Q".as_ref(),
            ],
        );
        if !done.is_some_and(|o| o.status.success()) {
            return false;
        }
        // Exactly one entry must be left (ours): a path that carries other explicit entries is not used.
        let Some(shown) = run("icacls.exe", &[p]) else {
            return false;
        };
        shown.status.success()
            && String::from_utf8_lossy(&shown.stdout)
                .lines()
                .filter(|l| l.contains(":("))
                .count()
                == 1
    }

    /// Let the files in `dir` inherit its ACL only (drops explicit entries a file may carry).
    pub(super) fn reset_children(dir: &Path) -> bool {
        let has_files = std::fs::read_dir(dir).is_ok_and(|mut d| d.next().is_some());
        if !has_files {
            return true;
        }
        let pattern = dir.join("*");
        run(
            "icacls.exe",
            &[pattern.as_os_str(), "/reset".as_ref(), "/Q".as_ref()],
        )
        .is_some_and(|o| o.status.success())
    }
}
