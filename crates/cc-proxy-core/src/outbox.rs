//! Durable outbox for MANDATORY usage/audit records (plan 2026-11-07, D7/D8). Python appends lines and fsyncs per
//! batch (D3); this module decides the line format, the live set, what is due and in which order, the backoff and the
//! backlog age. No I/O, no clock reads: callers pass wall-clock milliseconds.
//!
//! # Line format (version 1)
//!
//! ```text
//! cc1 <crc32 of the JSON part, 8 lowercase hex> <JSON object>
//! {"v":1,"kind":"usage","idem_key":"...","created_ms":N,"conn_attempts":N,"data_attempts":N,"next_due_ms":N,"payload":<raw JSON>}
//! ```
//!
//! - `kind`: data records `usage`, `audit`, `admin_audit`; tombstones `ack` (the DB write committed) and
//!   `quarantined` (data failures exhausted). Tombstones carry `payload` `null`.
//! - `payload` is embedded byte-for-byte (validated as JSON, never re-serialised): the outbox stores exactly what the
//!   Postgres sink would have written. Encode rejects a payload with leading/trailing whitespace
//!   (`payload_not_compact`) or a raw CR/LF (`payload_has_newline`); callers pass compact JSON. Cap 1 MiB.
//! - The CRC32 (IEEE) covers the JSON part: a torn tail after a crash or a flipped byte is detected and counted.
//! - `v` is read before anything else, so a future version of any shape is `wrong_version`, not `malformed`.
//! - `idem_key`: 1..=80 bytes (the planned `VARCHAR(80)`), no control characters; enforced at encode AND decode.
//!
//! # Append-only, last wins, tombstones
//!
//! The file is never rewritten in place. A state change (a failure bumps a counter and `next_due_ms`) is a NEW line
//! with the same `idem_key`; the last line of a key wins. An `ack` or `quarantined` line removes the key for good,
//! even if an older duplicate of it appears later in the file. [`live_set`] / [`merge_live`] build the live set;
//! [`compact_plan`] says which lines an atomic rewrite (tmp + fsync + rename, Python's job, on startup or above a size
//! threshold) keeps. A crash between the DB commit and the `ack` line replays the record once more: that is safe only
//! because the insert is `ON CONFLICT (idem_key) DO NOTHING`.
//!
//! Caller contracts: append `ack` only AFTER the DB commit; append every state line after the line it supersedes
//! (last wins by file order); a discriminator must be unique per request. Dead (tombstoned) keys are remembered in
//! memory until the next compaction, so that memory is bounded by the time between compactions.
//!
//! # Keys ([`derive_key`])
//!
//! `"{kind}:{request_id}:{discriminator}"`, where the discriminator is a per-request sequence number or a short content
//! hash chosen by the caller (so several audit decisions of one request differ). When `request_id` is absent or empty,
//! a part contains `:`, or the result exceeds 80 bytes, the key is `"{kind}#{blake3 of the parts, 32 hex}"`. The `#`
//! after the kind keeps hashed and plain keys disjoint; the kind prefix keeps kinds disjoint.
//!
//! # Failures and backoff
//!
//! Two counters per record: `conn_attempts` and `data_attempts`. The next delay uses the counter of the failure that
//! just happened ([`Record::on_failure`]). Base schedule [`backoff`]: after n failures 1, 1, 2, 4, 8, 16, 32, 60, 60 ...
//! seconds (n = 0, 1, 2, ...). Connection failures retry forever; the 5th DATA failure quarantines (`None`), connection
//! failures never do. [`backoff_for`] applies a deterministic ±20 % jitter from a hash of (idem_key, attempt), no RNG
//! and no clock: after a Postgres outage every replica (each with its own file) would otherwise retry against the one
//! database on the same beat. The 60 s cap is a hard maximum INCLUDING jitter: at the cap delays fall in 48..=60 s.
//!
//! [`replay_plan`]: due records (`next_due_ms <= now`) oldest `created_ms` first, ties in file order. A `next_due_ms`
//! more than `SKEW_MS` (120 s, twice the jitter-inclusive cap) ahead of `now` is treated as due: a clock that stepped
//! back must not starve a record, and no scheduled retry is ever that far ahead, so the clamp cannot cause a herd.
//!
//! # Python file rules
//!
//! - Split the file ONLY on `'\n'` (never `str.splitlines`: U+2028/2029/0085 are legal inside JSON strings); a trailing
//!   `'\r'` is tolerated by [`decode`].
//! - On open, if [`tail_fix`] of the last bytes says so, append a `'\n'` first, so the next append cannot glue onto a
//!   torn line. A complete last line without a newline still decodes and is replayed.
//! - Scan in chunks of at most 64 MiB of lines and fold each chunk into the live set with [`merge_live`], so the 1 GiB
//!   cap never needs the whole file in memory at once.
//! - Fail-open: without the outbox (old core, unwritable dir, cap reached) mandatory records fall back to counted
//!   drops plus an alert, never silent loss.
//!
//! Privacy: errors are fixed codes and never carry payload text; this module logs nothing.

use std::collections::{HashMap, HashSet};

use serde_json::value::RawValue;

pub const VERSION: u64 = 1;
pub const MAX_IDEM_KEY_BYTES: usize = 80;
pub const MAX_PAYLOAD_BYTES: usize = 1024 * 1024;
pub const BACKOFF_BASE_MS: u64 = 1_000;
pub const BACKOFF_CAP_MS: u64 = 60_000;
/// The 5th data failure quarantines.
pub const DATA_ATTEMPTS: u32 = 5;
/// `next_due_ms` further ahead than this is treated as clock skew and is due now. Twice the (jitter-inclusive)
/// backoff cap, so a legitimately scheduled retry can never look like skew.
pub const SKEW_MS: u64 = 2 * BACKOFF_CAP_MS;
const PREFIX: &str = "cc1 ";
const HASH_HEX: usize = 32;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Usage,
    Audit,
    AdminAudit,
    /// Tombstone: the DB write committed.
    Ack,
    /// Tombstone: data failures exhausted.
    Quarantined,
}

impl Kind {
    pub fn parse(s: &str) -> Option<Kind> {
        match s {
            "usage" => Some(Kind::Usage),
            "audit" => Some(Kind::Audit),
            "admin_audit" => Some(Kind::AdminAudit),
            "ack" => Some(Kind::Ack),
            "quarantined" => Some(Kind::Quarantined),
            _ => None,
        }
    }
    pub fn as_str(self) -> &'static str {
        match self {
            Kind::Usage => "usage",
            Kind::Audit => "audit",
            Kind::AdminAudit => "admin_audit",
            Kind::Ack => "ack",
            Kind::Quarantined => "quarantined",
        }
    }
    pub fn is_tombstone(self) -> bool {
        matches!(self, Kind::Ack | Kind::Quarantined)
    }
}

/// Failure class of one replay attempt.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FailKind {
    /// Connection/transient: retry forever on the capped schedule.
    Conn,
    /// The database rejected the row: quarantine on the 5th failure.
    Data,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Record {
    pub kind: Kind,
    pub idem_key: String,
    pub created_ms: u64,
    pub conn_attempts: u32,
    pub data_attempts: u32,
    pub next_due_ms: u64,
    /// Raw JSON text exactly as encoded.
    pub payload_json: String,
}

/// A live (not acked, not quarantined) record and the file line that holds its current state.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Live {
    pub line: usize,
    pub record: Record,
}

/// Incrementally built live set (see [`merge_live`]). Remembers dead keys so a later stale duplicate stays dead.
#[derive(Debug, Default, Clone)]
pub struct LiveSet {
    live: HashMap<String, Live>,
    dead: HashSet<String>,
}

impl LiveSet {
    pub fn push(&mut self, line: usize, record: Record) {
        if record.kind.is_tombstone() {
            self.live.remove(&record.idem_key);
            self.dead.insert(record.idem_key);
        } else if !self.dead.contains(&record.idem_key) {
            self.live.insert(record.idem_key.clone(), Live { line, record });
        }
    }
    /// Live records in file order of their current line.
    pub fn live(&self) -> Vec<Live> {
        let mut v: Vec<Live> = self.live.values().cloned().collect();
        v.sort_by_key(|l| l.line);
        v
    }
    pub fn len(&self) -> usize {
        self.live.len()
    }
    /// File line indices of the live records, in file order (no payload clones).
    pub fn lines(&self) -> Vec<usize> {
        let mut v: Vec<usize> = self.live.values().map(|l| l.line).collect();
        v.sort_unstable();
        v
    }
    /// [`replay_plan`] over the set by reference: file line indices to replay now (no payload clones).
    pub fn replay_lines(&self, now_ms: u64) -> Vec<usize> {
        let mut due: Vec<(u64, usize)> =
            self.live.values().filter(|l| is_due(l.record.next_due_ms, now_ms)).map(|l| (l.record.created_ms, l.line)).collect();
        due.sort_unstable(); // (created_ms, line) is unique per live record
        due.into_iter().map(|(_, line)| line).collect()
    }
    /// [`backlog_age`] over the set by reference.
    pub fn backlog_age(&self, now_ms: u64) -> u64 {
        self.live.values().map(|l| l.record.created_ms).min().map_or(0, |oldest| now_ms.saturating_sub(oldest))
    }
    pub fn is_empty(&self) -> bool {
        self.live.is_empty()
    }
}

/// Typed errors with stable codes. Never contain payload content.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OutboxError {
    EmptyIdemKey,
    IdemKeyTooLong,
    IdemKeyControlChar,
    PayloadTooLarge,
    PayloadNotJson,
    PayloadHasNewline,
    PayloadNotCompact,
    UnknownKind,
    /// Line is cut short (missing prefix/CRC, or the JSON does not parse and the CRC does not match).
    Torn,
    BadCrc,
    WrongVersion,
    Malformed,
}

impl OutboxError {
    pub fn code(self) -> &'static str {
        match self {
            OutboxError::EmptyIdemKey => "empty_idem_key",
            OutboxError::IdemKeyTooLong => "idem_key_too_long",
            OutboxError::IdemKeyControlChar => "idem_key_control_char",
            OutboxError::PayloadTooLarge => "payload_too_large",
            OutboxError::PayloadNotJson => "payload_not_json",
            OutboxError::PayloadHasNewline => "payload_has_newline",
            OutboxError::PayloadNotCompact => "payload_not_compact",
            OutboxError::UnknownKind => "unknown_kind",
            OutboxError::Torn => "torn",
            OutboxError::BadCrc => "bad_crc",
            OutboxError::WrongVersion => "wrong_version",
            OutboxError::Malformed => "malformed",
        }
    }
}

pub fn crc32(data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &b in data {
        crc ^= u32::from(b);
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
        }
    }
    !crc
}

fn check_idem_key(k: &str) -> Result<(), OutboxError> {
    if k.is_empty() {
        return Err(OutboxError::EmptyIdemKey);
    }
    if k.len() > MAX_IDEM_KEY_BYTES {
        return Err(OutboxError::IdemKeyTooLong);
    }
    if k.chars().any(char::is_control) {
        return Err(OutboxError::IdemKeyControlChar);
    }
    Ok(())
}

fn check_payload(p: &str) -> Result<(), OutboxError> {
    if p.len() > MAX_PAYLOAD_BYTES {
        return Err(OutboxError::PayloadTooLarge);
    }
    if p.trim() != p {
        return Err(OutboxError::PayloadNotCompact);
    }
    if serde_json::from_str::<&RawValue>(p).is_err() {
        return Err(OutboxError::PayloadNotJson);
    }
    // Valid JSON can hold raw CR/LF only as whitespace between tokens; rejected rather than rewritten.
    if p.bytes().any(|b| b == b'\n' || b == b'\r') {
        return Err(OutboxError::PayloadHasNewline);
    }
    Ok(())
}

/// New record line (no failures yet, due at `created_ms`). Also used for tombstones (`payload_json` `"null"`).
pub fn encode(kind: Kind, idem_key: &str, payload_json: &str, created_ms: u64) -> Result<String, OutboxError> {
    Record { kind, idem_key: idem_key.to_string(), created_ms, conn_attempts: 0, data_attempts: 0, next_due_ms: created_ms, payload_json: payload_json.to_string() }.encode()
}

impl Record {
    /// Encode this state as one line (no trailing newline). Validates like [`encode`].
    pub fn encode(&self) -> Result<String, OutboxError> {
        check_idem_key(&self.idem_key)?;
        check_payload(&self.payload_json)?;
        let key = serde_json::to_string(&self.idem_key).map_err(|_| OutboxError::Malformed)?;
        let json = format!(
            r#"{{"v":{VERSION},"kind":"{}","idem_key":{key},"created_ms":{},"conn_attempts":{},"data_attempts":{},"next_due_ms":{},"payload":{}}}"#,
            self.kind.as_str(),
            self.created_ms,
            self.conn_attempts,
            self.data_attempts,
            self.next_due_ms,
            self.payload_json
        );
        Ok(format!("{PREFIX}{:08x} {json}", crc32(json.as_bytes())))
    }

    /// The next state after a failure of `kind` at `now_ms` (append it as a new line), or `None` = quarantine (append
    /// a `quarantined` tombstone). Only `data_attempts` reaching 5 quarantines.
    pub fn on_failure(&self, kind: FailKind, now_ms: u64) -> Option<Record> {
        let mut next = self.clone();
        let n = match kind {
            FailKind::Conn => {
                next.conn_attempts = next.conn_attempts.saturating_add(1);
                next.conn_attempts
            }
            FailKind::Data => {
                next.data_attempts = next.data_attempts.saturating_add(1);
                next.data_attempts
            }
        };
        let delay = backoff_for(&self.idem_key, n, kind)?;
        next.next_due_ms = now_ms.saturating_add(delay);
        Some(next)
    }
}

#[derive(serde::Deserialize)]
struct VersionOnly {
    v: Option<u64>,
}

#[derive(serde::Deserialize)]
struct Wire<'a> {
    kind: String,
    idem_key: String,
    created_ms: u64,
    conn_attempts: u32,
    data_attempts: u32,
    next_due_ms: u64,
    #[serde(borrow)]
    payload: &'a RawValue,
}

pub fn decode(line: &str) -> Result<Record, OutboxError> {
    let line = line.strip_suffix('\r').unwrap_or(line);
    let Some(rest) = line.strip_prefix(PREFIX) else {
        return Err(if !line.is_empty() && PREFIX.starts_with(line) { OutboxError::Torn } else { OutboxError::Malformed });
    };
    let b = rest.as_bytes();
    if b.len() < 9 {
        return Err(OutboxError::Torn);
    }
    if b[8] != b' ' || !b[..8].iter().all(u8::is_ascii_hexdigit) {
        return Err(OutboxError::Malformed);
    }
    // The first 9 bytes are ASCII, so these slices are on char boundaries.
    let want = u32::from_str_radix(&rest[..8], 16).map_err(|_| OutboxError::Malformed)?;
    let json = &rest[9..];
    if crc32(json.as_bytes()) != want {
        return Err(if serde_json::from_str::<&RawValue>(json).is_ok() { OutboxError::BadCrc } else { OutboxError::Torn });
    }
    match serde_json::from_str::<VersionOnly>(json) {
        Ok(VersionOnly { v: Some(VERSION) }) => {}
        Ok(VersionOnly { v: Some(_) }) => return Err(OutboxError::WrongVersion),
        _ => return Err(OutboxError::Malformed),
    }
    let w: Wire = serde_json::from_str(json).map_err(|_| OutboxError::Malformed)?;
    let kind = Kind::parse(&w.kind).ok_or(OutboxError::UnknownKind)?;
    check_idem_key(&w.idem_key)?;
    let payload_json = w.payload.get().to_string();
    check_payload(&payload_json)?;
    Ok(Record { kind, idem_key: w.idem_key, created_ms: w.created_ms, conn_attempts: w.conn_attempts, data_attempts: w.data_attempts, next_due_ms: w.next_due_ms, payload_json })
}

/// Decode every non-blank line; returns `(line index, record)` for good lines (file order) and the corrupt count.
pub fn scan<'a, I: IntoIterator<Item = &'a str>>(lines: I) -> (Vec<(usize, Record)>, usize) {
    let mut recs = Vec::new();
    let mut bad = 0;
    for (i, l) in lines.into_iter().enumerate() {
        if l.trim().is_empty() {
            continue;
        }
        match decode(l) {
            Ok(r) => recs.push((i, r)),
            Err(_) => bad += 1,
        }
    }
    (recs, bad)
}

/// `true` when the file's last bytes do not end in `'\n'`: append a newline before the next record.
pub fn tail_fix(last_bytes: &[u8]) -> bool {
    last_bytes.last().is_some_and(|&b| b != b'\n')
}

/// Fold one chunk of `(line index, record)` (in file order, after earlier chunks) into the live set.
pub fn merge_live(mut set: LiveSet, new_records: Vec<(usize, Record)>) -> LiveSet {
    for (line, r) in new_records {
        set.push(line, r);
    }
    set
}

/// Live set of records given in file order (index = position in `records`).
pub fn live_set(records: &[Record]) -> Vec<Live> {
    merge_live(LiveSet::default(), records.iter().cloned().enumerate().collect()).live()
}

/// Line indices an atomic compaction keeps: exactly the current line of each live record, in file order.
pub fn compact_plan<'a, I: IntoIterator<Item = &'a str>>(lines: I) -> Vec<usize> {
    let (recs, _) = scan(lines);
    merge_live(LiveSet::default(), recs).live().into_iter().map(|l| l.line).collect()
}

fn is_due(next_due_ms: u64, now_ms: u64) -> bool {
    next_due_ms <= now_ms || next_due_ms - now_ms > SKEW_MS
}

/// Indices into `live` to replay now: due only (or skewed far ahead), oldest `created_ms` first, ties in file order.
pub fn replay_plan(live: &[Live], now_ms: u64) -> Vec<usize> {
    let mut idx: Vec<usize> = (0..live.len()).filter(|&i| is_due(live[i].record.next_due_ms, now_ms)).collect();
    idx.sort_by_key(|&i| (live[i].record.created_ms, live[i].line)); // stable and explicit on ties
    idx
}

/// Base delay in ms after `attempt` failures of `kind`, or `None` = quarantine (data, from the 5th failure).
pub fn backoff(attempt: u32, kind: FailKind) -> Option<u64> {
    if kind == FailKind::Data && attempt >= DATA_ATTEMPTS {
        return None;
    }
    let exp = attempt.saturating_sub(1);
    if exp >= 6 {
        return Some(BACKOFF_CAP_MS);
    }
    Some((BACKOFF_BASE_MS << exp).min(BACKOFF_CAP_MS))
}

/// [`backoff`] with deterministic ±20 % jitter from a hash of (idem_key, attempt).
pub fn backoff_for(idem_key: &str, attempt: u32, kind: FailKind) -> Option<u64> {
    let base = backoff(attempt, kind)?;
    let mut h = blake3::Hasher::new();
    h.update(idem_key.as_bytes());
    h.update(&[0]);
    h.update(&attempt.to_le_bytes());
    let mut eight = [0u8; 8];
    eight.copy_from_slice(&h.finalize().as_bytes()[..8]);
    let permille = 800 + u64::from_le_bytes(eight) % 401; // 800..=1200
    Some((base * permille / 1000).min(BACKOFF_CAP_MS)) // the cap is a hard maximum, jitter included
}

/// `now - oldest created_ms` over live records; 0 when empty or when every record is from the future.
pub fn backlog_age(live: &[Live], now_ms: u64) -> u64 {
    live.iter().map(|l| l.record.created_ms).min().map_or(0, |oldest| now_ms.saturating_sub(oldest))
}

/// Collision-free idempotency key for a data record (see the module header). Tombstone kinds are not keyed.
pub fn derive_key(kind: Kind, request_id: Option<&str>, discriminator: &str) -> Result<String, OutboxError> {
    if kind.is_tombstone() {
        return Err(OutboxError::UnknownKind);
    }
    let rid = request_id.unwrap_or("");
    if rid.chars().chain(discriminator.chars()).any(char::is_control) {
        return Err(OutboxError::IdemKeyControlChar);
    }
    let k = kind.as_str();
    if !rid.is_empty() && !rid.contains(':') && !discriminator.contains(':') {
        let plain = format!("{k}:{rid}:{discriminator}");
        if plain.len() <= MAX_IDEM_KEY_BYTES {
            return Ok(plain);
        }
    }
    let mut h = blake3::Hasher::new();
    for part in [k, rid, discriminator] {
        h.update(&(part.len() as u64).to_le_bytes());
        h.update(part.as_bytes());
    }
    h.update(&[u8::from(request_id.is_some())]);
    let hex = h.finalize().to_hex();
    Ok(format!("{k}#{}", &hex[..HASH_HEX]))
}

#[cfg(test)]
#[path = "outbox_tests.rs"]
mod tests;
