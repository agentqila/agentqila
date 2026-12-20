//! Python binding for the compile checkpoint (C3 R3, cc-checkpoint + `cc_compiler::process`): glue only. The pin
//! book lives in `process`; this module owns the optional local `FileStore` behind one mutex (the flush thread, an
//! explicit flush and close never write at the same time) and the counters `/__cc_status.checkpoint` shows.
//!
//! Every entry point runs under `catch_unwind` and returns a code (`"ok"`, an `off_reason`, or `"panic"`) instead
//! of letting pyo3 raise a `PanicException` (a `BaseException`) into a request thread: a checkpoint fault is a cold
//! start, never a failed request. `touch` and `scope` do not take the store mutex, so a slow flush never delays a
//! request.

// pyo3 0.22's #[pyfunction] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use cc_checkpoint::rows::{decode_conversation, pin_to_row, ConversationRow, PinRow};
use cc_checkpoint::seen::{payload_from_rows, payload_meta, payload_to_rows, with_meta, ConvMeta, SeenLoad, SeenRow};
use cc_checkpoint::{BookConfig, DrainedPin, FileStore, FileStoreConfig, Key, ScopeHeader, SeenBook, SeenConfig, SeenRequest};
use cc_compiler::process;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde_json::json;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

/// Token for `checkpoint_arm_panic` (tests only: a call without it cannot arm the hook by accident).
const TEST_PANIC_TOKEN: &str = "cc-checkpoint: panic on the next entry-point call (tests only)";

/// Armed by `checkpoint_arm_panic`: the next entry point (any) panics inside its shield.
static TEST_PANIC: AtomicBool = AtomicBool::new(false);

/// Dirty pins one flush writes per append (a flush loops until nothing is dirty).
const FLUSH_BATCH: usize = 20_000;
/// Changed record-once conversations one flush writes per append.
const SEEN_FLUSH_BATCH: usize = 64;

type Batch = Vec<(ScopeHeader, Vec<DrainedPin>)>;

struct Runtime {
    /// `file`, `memory`, or `postgres` (a database host loads with `checkpoint_load_rows` and writes what
    /// `checkpoint_drain` hands out).
    store: &'static str,
    file: Option<FileStore>,
    key_fp: String,
    /// The batch `checkpoint_drain` handed to a host store, for `checkpoint_requeue`.
    drained: Batch,
    last_flush: Option<Instant>,
    load_errors: u64,
    flush_errors: u64,
    records_corrupt: u64,
    /// What open refused besides corrupt records (a fault is counted, CR13): records of another compat fingerprint,
    /// files quarantined (a bad magic or header record: another key, a foreign or far oversized file), and the bytes
    /// of a torn journal tail cut away.
    records_other_compat: u64,
    files_quarantined: u64,
    torn_bytes: u64,
    loaded_conversations: u64,
    loaded_pins: u64,
    /// The pin TTL, for the `seen` records' expiry.
    ttl_s: u32,
    /// `seen` payloads read at open, kept until a record-once book is attached (`SeenBook.attach`).
    pending_seen: Vec<(ScopeHeader, Vec<u8>)>,
    seen_loaded: u64,
    seen_invalid: u64,
}

static RUNTIME: Mutex<Option<Runtime>> = Mutex::new(None);

fn runtime() -> std::sync::MutexGuard<'static, Option<Runtime>> {
    RUNTIME.lock().unwrap_or_else(|e| e.into_inner())
}

/// The record-once book the proxy attached (Task 8): flushed and loaded with the pins. Not part of the runtime, so a
/// reopened checkpoint keeps it.
static SEEN: Mutex<Option<Arc<SeenBook>>> = Mutex::new(None);

fn attached_seen() -> Option<Arc<SeenBook>> {
    SEEN.lock().unwrap_or_else(|e| e.into_inner()).clone()
}

/// Load `seen` payloads into `book`, least recently used first (so the most recent end up most recent). Returns
/// `(loaded, invalid)`; a malformed payload loads nothing for its conversation (recorded again).
fn load_seen_into(book: &SeenBook, mut items: Vec<(ScopeHeader, Vec<u8>)>, now: u32) -> (u64, u64) {
    items.sort_by_key(|(h, _)| h.last_used);
    let (mut ok, mut bad) = (0, 0);
    for (h, payload) in items {
        if h.expires <= now {
            continue;
        }
        match book.load(&h.scope_id, &h.workspace, h.last_used, &payload) {
            Ok(_) => ok += 1,
            Err(_) => bad += 1,
        }
    }
    (ok, bad)
}

fn shield<T>(default: T, f: impl FnOnce() -> T) -> T {
    match catch_unwind(AssertUnwindSafe(|| {
        if TEST_PANIC.swap(false, Ordering::SeqCst) {
            panic!("injected checkpoint panic (test hook)");
        }
        f()
    })) {
        Ok(v) => v,
        Err(_) => default,
    }
}

fn book_config(ttl_s: u32) -> BookConfig {
    BookConfig { ttl_s, ..BookConfig::default() }
}

/// Open the process-wide checkpoint under `key_hex`, replacing any open one. `file_dir` adds the local store.
fn open(key_hex: &str, ttl_s: u32, file_dir: Option<(&str, bool)>, host_store: &'static str, now: u32) -> &'static str {
    let Ok(key) = Key::from_hex(key_hex) else {
        return "bad_key";
    };
    let mut rt = runtime();
    // A previous runtime flushes and releases its file lock first (it may be this very directory).
    if let Some(old) = rt.take() {
        finish(old, now);
        process::close_checkpoint();
    }
    let compat = process::compat();
    let mut file = None;
    let mut loaded = None;
    if let Some((dir, restrict)) = file_dir {
        let cfg = FileStoreConfig { restrict_permissions: restrict, ..FileStoreConfig::default() };
        match FileStore::open(Path::new(dir), &key, compat, now, cfg) {
            Ok((store, l)) => {
                file = Some(store);
                loaded = Some(l);
            }
            Err(e) => return e.code(),
        }
    }
    let fp = key.fingerprint();
    let cp = process::open_checkpoint(key, book_config(ttl_s));
    let (mut conversations, mut pins, mut corrupt) = (0, 0, 0);
    let (mut other_compat, mut quarantined, mut torn) = (0, 0, 0);
    let mut pending_seen = Vec::new();
    if let Some(mut l) = loaded {
        corrupt = l.report.records_corrupt;
        other_compat = l.report.records_other_compat;
        quarantined = l.report.files_quarantined;
        torn = l.report.torn_bytes;
        let s = l.load_pins_into(cp.book(), now);
        conversations = s.conversations;
        pins = s.pins;
        pending_seen = l
            .conversations
            .into_iter()
            .filter_map(|c| c.seen.map(|p| (c.header, p)))
            .collect();
    }
    let (mut seen_loaded, mut seen_invalid) = (0, 0);
    if let Some(book) = attached_seen() {
        (seen_loaded, seen_invalid) = load_seen_into(&book, std::mem::take(&mut pending_seen), now);
    }
    *rt = Some(Runtime {
        store: if file.is_some() { "file" } else { host_store },
        file,
        key_fp: fp,
        drained: Vec::new(),
        last_flush: None,
        load_errors: 0,
        flush_errors: 0,
        records_corrupt: corrupt,
        records_other_compat: other_compat,
        files_quarantined: quarantined,
        torn_bytes: torn,
        loaded_conversations: conversations,
        loaded_pins: pins,
        ttl_s,
        pending_seen,
        seen_loaded,
        seen_invalid,
    });
    "ok"
}

/// A `seen` record for the file store: the conversation's header and its payload.
type SeenRecord = (ScopeHeader, Vec<u8>);

/// The attached record-once book's changed conversations as store records (`seen` section), up to `max`.
fn drain_seen(rt: &Runtime, compat: cc_checkpoint::Compat, max: usize) -> (Vec<SeenRecord>, Vec<[u8; 16]>) {
    let Some(book) = attached_seen() else {
        return (Vec::new(), Vec::new());
    };
    let drained = book.drain_dirty(max);
    let ids = drained.iter().map(|d| d.scope_id).collect();
    let recs = drained
        .into_iter()
        .map(|d| {
            let h = ScopeHeader {
                scope_id: d.scope_id,
                workspace: d.workspace,
                compat,
                last_used: d.last_used,
                expires: d.last_used.saturating_add(rt.ttl_s),
            };
            (h, d.payload)
        })
        .collect();
    (recs, ids)
}

/// Write what is dirty (the current book, which a gain-gate change replaces), then compact and release the store.
fn finish(mut rt: Runtime, now: u32) -> &'static str {
    let code = flush_rt(&mut rt, now);
    if let Some(f) = rt.file.take() {
        if f.close(now).is_err() && code == "ok" {
            return "io";
        }
    }
    code
}

fn flush_rt(rt: &mut Runtime, now: u32) -> &'static str {
    let Some(cp) = process::checkpoint() else {
        return "closed";
    };
    let book = cp.book();
    book.sweep(now);
    if rt.store == "postgres" {
        // The host drains and writes (`checkpoint_drain`); here only the in-memory expiry runs.
        return "ok";
    }
    let Some(file) = rt.file.as_mut() else {
        // Memory mode: nothing to write; keep the dirty queue from filling up.
        while !book.drain_dirty(FLUSH_BATCH).is_empty() {}
        if let Some(b) = attached_seen() {
            while !b.drain_dirty(SEEN_FLUSH_BATCH).is_empty() {}
        }
        rt.last_flush = Some(Instant::now());
        return "ok";
    };
    file.set_compat(book.compat());
    loop {
        let batch = book.drain_dirty(FLUSH_BATCH);
        if batch.is_empty() {
            break;
        }
        let n: usize = batch.iter().map(|(_, p)| p.len()).sum();
        if let Err(e) = file.append(&batch, now) {
            book.requeue(batch);
            rt.flush_errors += 1;
            return e.code();
        }
        if n < FLUSH_BATCH {
            break;
        }
    }
    loop {
        let (recs, ids) = drain_seen(rt, book.compat(), SEEN_FLUSH_BATCH);
        if recs.is_empty() {
            break;
        }
        let Some(file) = rt.file.as_mut() else {
            break;
        };
        if let Err(e) = file.append_seen(&recs, now) {
            if let Some(b) = attached_seen() {
                b.requeue(&ids);
            }
            rt.flush_errors += 1;
            return e.code();
        }
        if recs.len() < SEEN_FLUSH_BATCH {
            break;
        }
    }
    rt.last_flush = Some(Instant::now());
    "ok"
}

/// Open the local file store in `dir` (created user-only) with the key `key_hex` (64 hex) and load it into the
/// process-wide pin book, replacing any open checkpoint. Returns `"ok"` or the `off_reason`: `bad_key`, `locked`,
/// `permissions`, `io`, `panic`. `restrict_permissions=False` is for tests only.
#[pyfunction]
#[pyo3(signature = (dir, key_hex, ttl_s, now, restrict_permissions=true))]
pub fn checkpoint_open_file(py: Python<'_>, dir: String, key_hex: String, ttl_s: u32, now: u32, restrict_permissions: bool) -> String {
    py.detach(|| shield("panic", || open(&key_hex, ttl_s, Some((&dir, restrict_permissions)), "file", now)).to_string())
}

/// Open the checkpoint with no local store. `store="memory"`: pins live for this process only. `store="postgres"`:
/// a database host feeds the book through `checkpoint_load_rows` and writes what `checkpoint_drain` hands out (a
/// flush here then only expires conversations in memory). Returns `"ok"`, `bad_key`, `bad_store` or `panic`.
#[pyfunction]
#[pyo3(signature = (key_hex, ttl_s, now, store="memory"))]
pub fn checkpoint_open_memory(key_hex: String, ttl_s: u32, now: u32, store: &str) -> String {
    shield("panic", || {
        let host_store = match store {
            "memory" => "memory",
            "postgres" => "postgres",
            _ => return "bad_store",
        };
        open(&key_hex, ttl_s, None, host_store, now)
    })
    .to_string()
}

fn is_checkpoint_scope(scope: &str) -> bool {
    scope.split('\u{1f}').count() == 3
}

/// The 16-byte scope id of a scope string (keyed: a database host's row key), or `None` when no checkpoint is open
/// or the scope is not a checkpoint scope.
#[pyfunction]
pub fn checkpoint_scope_id(py: Python<'_>, scope: &str) -> Option<Py<PyBytes>> {
    shield(None, || {
        let cp = process::checkpoint()?;
        if !is_checkpoint_scope(scope) {
            return None;
        }
        let id = cc_checkpoint::scope_id(cp.key(), scope);
        Some(PyBytes::new(py, &id).unbind())
    })
}

/// Record a host event for status: `flushed` (a database write took the drained batch) or `load_error` (a read
/// failed or timed out). Returns `ok`, `off`, `bad_event` or `panic`.
#[pyfunction]
pub fn checkpoint_note(event: &str) -> String {
    shield("panic", || {
        let mut guard = runtime();
        let Some(rt) = guard.as_mut() else {
            return "off";
        };
        match event {
            "flushed" => rt.last_flush = Some(Instant::now()),
            "load_error" => rt.load_errors += 1,
            _ => return "bad_event",
        }
        "ok"
    })
    .to_string()
}

/// The reuse scope string for a namespace, workspace and conversation (`""` when refused: an empty namespace or
/// conversation, a part over 512 bytes, or the unit separator in a part).
#[pyfunction]
pub fn checkpoint_scope(ns: &str, workspace: &str, conversation: &str) -> String {
    shield(String::new(), || cc_checkpoint::scope(ns, workspace, conversation).unwrap_or_default())
}

/// Record a request of the conversation `scope` (from `checkpoint_scope`) in `workspace` at `now`. Returns `ok`
/// (known conversation), `created` (not in memory yet: a lazy store loads it now), `off` (no checkpoint open),
/// `error` or `panic`.
#[pyfunction]
pub fn checkpoint_touch(scope: &str, workspace: &str, now: u32) -> String {
    shield("panic", || {
        let Some(cp) = process::checkpoint() else {
            return "off";
        };
        let id = cc_checkpoint::scope_id(cp.key(), scope);
        match cp.book().touch(&id, workspace, now) {
            Ok(true) => "created",
            Ok(false) => "ok",
            Err(_) => "error",
        }
    })
    .to_string()
}

/// A conversation row as read: `(workspace_id, scope_id, compat, last_used, expires)` (bytes for the digests, Unix
/// seconds for the times).
type ConvCols<'py> = (String, Bound<'py, PyBytes>, Bound<'py, PyBytes>, i64, i64);
/// A pin row as read: `(item, level, mask or None, out, created_at)`.
type PinCols<'py> = (Bound<'py, PyBytes>, i64, Option<Bound<'py, PyBytes>>, Bound<'py, PyBytes>, i64);

/// Verify and load one stored conversation, read by a database host for the conversation `scope` in `workspace`
/// (what the request asked for, not what the row says). Returns `ok`, `empty` (`conv` is None: nothing stored),
/// `ignored:<why>` (`compat`, `expired`, `workspace`), `row_mismatch` (a row of another conversation or workspace:
/// nothing is loaded), `bad_row` / `bad_digest` / `bad_workspace` (a malformed row), `bad_scope`, `off` or `panic`.
/// Malformed pins are skipped (counted in `pins_invalid`).
#[pyfunction]
#[pyo3(signature = (scope, workspace, conv, pins, now))]
pub fn checkpoint_load_rows(scope: &str, workspace: &str, conv: Option<ConvCols<'_>>, pins: Vec<PinCols<'_>>, now: u32) -> String {
    shield("panic".to_string(), || {
        let Some(cp) = process::checkpoint() else {
            return "off".to_string();
        };
        if !is_checkpoint_scope(scope) {
            return "bad_scope".to_string();
        }
        let Some((ws, sid, compat, last_used, expires)) = conv else {
            return "empty".to_string();
        };
        let row = ConversationRow {
            workspace: ws,
            scope_id: sid.as_bytes().to_vec(),
            compat: compat.as_bytes().to_vec(),
            last_used,
            expires,
        };
        let pin_rows: Vec<PinRow> = pins
            .iter()
            .map(|(item, level, mask, out, at)| PinRow {
                item: item.as_bytes().to_vec(),
                level: *level,
                mask: mask.as_ref().map(|m| m.as_bytes().to_vec()),
                out: out.as_bytes().to_vec(),
                at: *at,
            })
            .collect();
        let id = cc_checkpoint::scope_id(cp.key(), scope);
        let decoded = match decode_conversation(&id, workspace, &row, &pin_rows) {
            Ok(d) => d,
            Err(e) => return e.code().to_string(),
        };
        let report = cp.book().load(&decoded.header, decoded.pins, now);
        if let Some(why) = report.ignored {
            // Rows of another compiler revision are a fault the status counts (CR13), as the file store's are.
            if why == "compat" {
                if let Some(rt) = runtime().as_mut() {
                    rt.records_other_compat += 1;
                }
            }
            return format!("ignored:{why}");
        }
        if let Some(rt) = runtime().as_mut() {
            rt.loaded_conversations += 1;
            rt.loaded_pins += report.loaded as u64;
        }
        "ok".to_string()
    })
}

/// A drained pin: `(item, level, mask or None, out, created_at, replaces or None)`; `replaces` is the out digest of
/// the value this pin replaced after a verified mismatch (the store overwrites exactly that value).
type PinOut = (Py<PyBytes>, i64, Option<Py<PyBytes>>, Py<PyBytes>, i64, Option<Py<PyBytes>>);
/// A drained conversation: `(scope_id, workspace, compat, last_used, expires, [PinOut])`.
type ConvOut = (Py<PyBytes>, String, Py<PyBytes>, u32, u32, Vec<PinOut>);

/// Take up to `max` dirty pins for a database host to write, as column values grouped by conversation (a list of
/// `(scope_id, workspace, compat, last_used, expires, [(item, level, mask, out, created_at, replaces)])`). The batch
/// is kept until the next drain so `checkpoint_requeue` can give it back after a failed write. `None` when no
/// checkpoint is open.
#[pyfunction]
pub fn checkpoint_drain(py: Python<'_>, max: usize) -> Option<Vec<ConvOut>> {
    shield(None, || {
        let cp = process::checkpoint()?;
        let mut guard = runtime();
        let rt = guard.as_mut()?;
        let batch = cp.book().drain_dirty_marked(max);
        let b = |x: &[u8]| PyBytes::new(py, x).unbind();
        let rows = batch
            .iter()
            .map(|(h, pins)| {
                let cols = pins
                    .iter()
                    .filter_map(|d| {
                        let r = pin_to_row(&d.pin).ok()?;
                        Some((b(&r.item), r.level, r.mask.as_deref().map(b), b(&r.out), r.at, d.replaces.as_ref().map(|x| b(x))))
                    })
                    .collect();
                (b(&h.scope_id), h.workspace.clone(), b(&h.compat.0), h.last_used, h.expires, cols)
            })
            .collect();
        rt.drained = batch;
        Some(rows)
    })
}

/// Mark the batch of the last `checkpoint_drain` dirty again (the host's write failed). Counts a flush error.
#[pyfunction]
pub fn checkpoint_requeue() -> String {
    shield("panic", || {
        let Some(cp) = process::checkpoint() else {
            return "off";
        };
        let mut guard = runtime();
        let Some(rt) = guard.as_mut() else {
            return "off";
        };
        cp.book().requeue_marked(std::mem::take(&mut rt.drained));
        rt.flush_errors += 1;
        "ok"
    })
    .to_string()
}

/// Write the dirty pins to the local store (one fsync per batch). Returns `ok` (also for a memory checkpoint),
/// `off` (not open), `closed`, a store error (`locked`, `permissions`, `full`, `io`; the batch is requeued and
/// counted) or `panic`. The GIL is released while writing.
#[pyfunction]
pub fn checkpoint_flush_file(py: Python<'_>, now: u32) -> String {
    py.detach(|| {
        shield("panic", || {
            let mut guard = runtime();
            match guard.as_mut() {
                Some(rt) => flush_rt(rt, now),
                None => "off",
            }
        })
        .to_string()
    })
}

/// Flush, compact and release the store, and close the process-wide checkpoint (later requests take today's path);
/// the attached record-once book is detached (it keeps working in memory). Idempotent: a second call returns `off`.
#[pyfunction]
pub fn checkpoint_close(py: Python<'_>, now: u32) -> String {
    py.detach(|| {
        shield("panic", || {
            let mut guard = runtime();
            let code = match guard.take() {
                Some(rt) => finish(rt, now),
                None => "off",
            };
            process::close_checkpoint();
            // The record-once book belongs to this checkpoint session: a checkpoint opened later (a restarted proxy
            // module) loads into the book its own host attaches.
            *SEEN.lock().unwrap_or_else(|e| e.into_inner()) = None;
            code
        })
        .to_string()
    })
}

/// For a forked child: drop the inherited store handle and book without writing anything (the parent owns the
/// store and its lock) and close the process-wide checkpoint. Never blocks: a mutex the parent's flush thread held
/// at the fork is left alone (`False`; the host's before-fork hook prevents that).
#[pyfunction]
pub fn checkpoint_abandon() -> bool {
    shield(false, || {
        let mut guard = match RUNTIME.try_lock() {
            Ok(g) => g,
            Err(std::sync::TryLockError::Poisoned(e)) => e.into_inner(),
            Err(std::sync::TryLockError::WouldBlock) => return false,
        };
        drop(guard.take());
        process::close_checkpoint();
        true
    })
}

/// `/__cc_status.checkpoint` as JSON (counts and codes only): `enabled`, `store`, `key_fp`, `compat`,
/// `conversations`, `pins`, `dirty`, `last_flush_age_s`, `load_errors`, `flush_errors`, `pins_mismatched`,
/// `pins_dropped`, `records_corrupt`, `records_other_compat`, `files_quarantined`, `torn_bytes`, plus the process
/// counters. `""` on a panic; `{"enabled": false}` when nothing
/// is open.
#[pyfunction]
pub fn checkpoint_status() -> String {
    shield(String::new(), || {
        let guard = runtime();
        let (Some(rt), Some(cp)) = (guard.as_ref(), process::checkpoint()) else {
            return json!({"enabled": false}).to_string();
        };
        let s = cp.stats();
        let store = rt.file.as_ref().map(|f| f.stats());
        json!({
            "enabled": true,
            "store": rt.store,
            "key_fp": rt.key_fp,
            "compat": cp.book().compat().to_hex(),
            "conversations": s.book.conversations,
            "pins": s.book.pins,
            "dirty": s.book.dirty,
            "last_flush_age_s": rt.last_flush.map(|t| t.elapsed().as_secs_f64()),
            "load_errors": rt.load_errors,
            "flush_errors": rt.flush_errors,
            "pins_mismatched": s.pins_mismatched,
            "pins_dropped": s.book.pins_dropped,
            "records_corrupt": rt.records_corrupt,
            "records_other_compat": rt.records_other_compat,
            "files_quarantined": rt.files_quarantined,
            "torn_bytes": rt.torn_bytes,
            "pins_restored": s.pins_restored,
            "pins_pinned": s.pins_pinned,
            "pin_errors": s.pin_errors,
            "pins_capped": s.book.pins_capped,
            "loaded_conversations": rt.loaded_conversations,
            "loaded_pins": rt.loaded_pins,
            "seen_conversations": attached_seen().map(|b| b.conversations()),
            "seen_dirty": attached_seen().map(|b| b.dirty()),
            "seen_loaded": rt.seen_loaded,
            "seen_invalid": rt.seen_invalid,
            "journal_bytes": store.as_ref().map(|x| x.journal_bytes),
            "snapshot_bytes": store.as_ref().map(|x| x.snapshot_bytes),
        })
        .to_string()
    })
}

/// Make `path` user-only (a key file: mode 0600; a directory: 0700; on Windows a protected single-entry ACL).
/// `False` when that failed.
#[pyfunction]
pub fn checkpoint_restrict_path(path: &str, is_dir: bool) -> bool {
    shield(false, || cc_checkpoint::file::restrict_path(Path::new(path), is_dir))
}

/// The process counters of the open checkpoint as `(restored, pinned, mismatched, errors)`, or `None` when none is
/// open. Atomic loads only (never the runtime's lock a flush holds), so a host can take them around a request: the
/// difference is that request's outcome counts, prefetched items included.
#[pyfunction]
pub fn checkpoint_counters() -> Option<(u64, u64, u64, u64)> {
    shield(None, || {
        let s = process::checkpoint()?.stats();
        Some((s.pins_restored, s.pins_pinned, s.pins_mismatched, s.pin_errors))
    })
}

/// `checkpoint status` of a local store without the key or its lock: sizes and counts as JSON
/// (`cc_checkpoint::file::inspect`), `""` when a file exists but cannot be read.
#[pyfunction]
pub fn checkpoint_inspect_file(py: Python<'_>, dir: String, now: u32) -> String {
    py.detach(|| {
        shield(String::new(), || match cc_checkpoint::file::inspect(Path::new(&dir), now) {
            Ok(i) => serde_json::to_string(&i).unwrap_or_default(),
            Err(_) => String::new(),
        })
    })
}

/// `checkpoint clear` of a local store: removes its files under the store's lock. Returns `ok:<files removed>`,
/// `locked` (a process has it open), `io`, `permissions` or `panic`.
#[pyfunction]
pub fn checkpoint_clear_file(py: Python<'_>, dir: String) -> String {
    py.detach(|| {
        shield("panic".to_string(), || match cc_checkpoint::file::clear_dir(Path::new(&dir)) {
            Ok(n) => format!("ok:{n}"),
            Err(e) => e.code().to_string(),
        })
    })
}

/// Arm the test hook: the next `checkpoint_*` call panics inside its shield (and returns its panic default).
#[pyfunction]
pub fn checkpoint_arm_panic(token: &str) -> bool {
    if token == TEST_PANIC_TOKEN {
        TEST_PANIC.store(true, Ordering::SeqCst);
        true
    } else {
        false
    }
}

/// A drained record-once conversation for a database host: `(scope_id, workspace, last_used, expires,
/// [(instance, last_order, seen)], model or None, uses_1h)` (the model and 1-hour flag go to the conversation row).
/// The rows are `None` when only the guard's meta changed since the last drain (C3 G7): the host writes the meta and
/// leaves the stored instance rows alone (another replica may have stored newer ones meanwhile).
type SeenOut = (Py<PyBytes>, String, u32, u32, Option<Vec<(u16, Py<PyBytes>, Py<PyBytes>)>>, Option<String>, bool);

/// One drained record-once conversation as a [`SeenOut`] (`None` when its payload does not decode).
fn seen_out(py: Python<'_>, d: &cc_checkpoint::SeenDrained, ttl_s: u32) -> Option<SeenOut> {
    let b = |x: &[u8]| PyBytes::new(py, x).unbind();
    let rows = payload_to_rows(&d.payload).ok()?;
    let meta = payload_meta(&d.payload).ok().flatten();
    let rows = (!d.meta_only).then(|| rows.into_iter().map(|(i, l, s)| (i, b(&l), b(&s))).collect());
    let uses_1h = meta.as_ref().is_some_and(|m| m.uses_1h);
    Some((b(&d.scope_id), d.workspace.clone(), d.last_used, d.last_used.saturating_add(ttl_s), rows,
          meta.map(|m| m.model), uses_1h))
}

/// Take up to `max` changed record-once conversations of the attached book as database rows (one per instance, each
/// at most 1 MiB). `[]` when nothing is attached or changed; `None` when no checkpoint is open. A failed write gives
/// them back with `checkpoint_requeue_seen(scope_ids)`.
#[pyfunction]
pub fn checkpoint_drain_seen(py: Python<'_>, max: usize) -> Option<Vec<SeenOut>> {
    shield(None, || {
        let cp = process::checkpoint()?;
        let guard = runtime();
        let rt = guard.as_ref()?;
        let _ = cp;
        let Some(book) = attached_seen() else {
            return Some(Vec::new());
        };
        Some(book.drain_dirty(max).iter().filter_map(|d| seen_out(py, d, rt.ttl_s)).collect())
    })
}

/// Mark record-once conversations changed again after a failed database write (`scope_ids` from
/// `checkpoint_drain_seen`). Counts a flush error.
#[pyfunction]
pub fn checkpoint_requeue_seen(scope_ids: Vec<Vec<u8>>) -> String {
    shield("panic", || {
        let ids: Vec<[u8; 16]> = scope_ids.iter().filter_map(|x| <[u8; 16]>::try_from(x.as_slice()).ok()).collect();
        if let Some(b) = attached_seen() {
            b.requeue(&ids);
        }
        if let Some(rt) = runtime().as_mut() {
            rt.flush_errors += 1;
        }
        "ok"
    })
    .to_string()
}

/// Load one conversation's record-once rows, read by a database host for the conversation `scope` in `workspace`
/// (rows read by the scope id the host asked for). Returns `ok`, `exists` (the process already has it), `empty`,
/// `bad_seen` (malformed: nothing loaded, the conversation is recorded again), `detached` (no record-once book),
/// `bad_scope`, `off` or `panic`.
///
/// `newer=True` (read-through across replicas, SO18): the rows were stored by another replica after this process's
/// copy, so they replace it unless this process has uncommitted changes of its own (`exists`).
#[pyfunction]
#[pyo3(signature = (scope, workspace, last_used, rows, model=None, uses_1h=false, newer=false))]
#[allow(clippy::too_many_arguments)]
pub fn checkpoint_load_seen(scope: &str, workspace: &str, last_used: i64, rows: Vec<(i64, Vec<u8>, Vec<u8>)>, model: Option<String>, uses_1h: bool, newer: bool) -> String {
    shield("panic", || {
        let Some(cp) = process::checkpoint() else {
            return "off";
        };
        if !is_checkpoint_scope(scope) {
            return "bad_scope";
        }
        if rows.is_empty() {
            return "empty";
        }
        let Some(book) = attached_seen() else {
            return "detached";
        };
        let mut parsed: Vec<SeenRow> = Vec::with_capacity(rows.len());
        for (i, l, s) in rows {
            let Ok(i) = u16::try_from(i) else {
                return "bad_seen";
            };
            parsed.push((i, l, s));
        }
        let lu = u32::try_from(last_used.max(0)).unwrap_or(u32::MAX);
        let id = cc_checkpoint::scope_id(cp.key(), scope);
        // The conversation row's model and 1-hour flag are the guard's view of its last call (CR17).
        let meta = model.filter(|m| !m.is_empty()).map(|model| ConvMeta { at: lu, uses_1h, model });
        let result = payload_from_rows(&parsed).and_then(|p| {
            let p = with_meta(p, meta.as_ref());
            if newer {
                book.load_newer(&id, workspace, lu, &p)
            } else {
                book.load(&id, workspace, lu, &p)
            }
        });
        let mut guard = runtime();
        match result {
            Ok(SeenLoad::Loaded) => {
                if let Some(rt) = guard.as_mut() {
                    rt.seen_loaded += 1;
                }
                "ok"
            }
            Ok(SeenLoad::Exists) => "exists",
            Err(_) => {
                if let Some(rt) = guard.as_mut() {
                    rt.seen_invalid += 1;
                }
                "bad_seen"
            }
        }
    })
    .to_string()
}

// ── Across replicas (C3 R3 SO16, SO18): read-through and write-through ──────────────────────────────────────────

/// One `checkpoint_missing` item: the `process()` arguments in order, as for `process_prefetch`.
type MissingItem = (String, String, String, String, bool, bool, bool, String, bool, Option<String>, Option<String>);

/// The item digests a compile of `items` would find neither in the result cache nor in the book, grouped by scope
/// id (`[(scope_id, [item])]`, see `cc_compiler::process::checkpoint_missing`); `[]` when nothing is missing, no
/// checkpoint is open, or on a panic. Pure Rust lookups, the GIL released.
#[pyfunction]
pub fn checkpoint_missing(py: Python<'_>, items: Vec<MissingItem>) -> Vec<(Py<PyBytes>, Vec<Py<PyBytes>>)> {
    let found = py.detach(|| {
        shield(Vec::new(), || {
            let reqs: Vec<process::ProcessRequest> = items
                .iter()
                .map(|i| process::ProcessRequest {
                    text: &i.0,
                    source_type: &i.1,
                    source_name: &i.2,
                    level: &i.3,
                    dict_compress_enabled: i.4,
                    shorthand_enabled: i.5,
                    safety_enabled: i.6,
                    model: &i.7,
                    redact_pii: i.8,
                    task: i.9.as_deref(),
                    reuse_scope: i.10.as_deref(),
                    // pins are keyed by reuse scope, which budgets do not enter
                    budgets: None,
                })
                .collect();
            process::checkpoint_missing(&reqs)
        })
    });
    let b = |x: &[u8]| PyBytes::new(py, x).unbind();
    found.into_iter().map(|(sid, items)| (b(&sid), items.iter().map(|i| b(i)).collect())).collect()
}

/// What one write-through took from the books, kept until `checkpoint_writethrough_done` (a failed write gives it
/// back for the flusher).
struct Pending {
    pins: Option<(ScopeHeader, Vec<DrainedPin>)>,
    seen: Option<[u8; 16]>,
}

/// Write-throughs in flight, by token. At most `MAX_PENDING`: beyond that the oldest is given back to the flusher
/// (its rows are written twice at worst: every write is idempotent).
static PENDING: Mutex<Vec<(u64, Pending)>> = Mutex::new(Vec::new());
static NEXT_TOKEN: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);
const MAX_PENDING: usize = 1024;

fn give_back(p: Pending) {
    if let (Some(batch), Some(cp)) = (p.pins, process::checkpoint()) {
        cp.book().requeue_marked(vec![batch]);
    }
    if let (Some(sid), Some(book)) = (p.seen, attached_seen()) {
        book.requeue(&[sid]);
    }
}

/// A write-through batch: `(token, conversation or None, record-once conversation or None)` in the shapes of
/// `checkpoint_drain` / `checkpoint_drain_seen`.
type WriteThrough = (u64, Option<ConvOut>, Option<SeenOut>);

/// Take what one conversation (`scope`) has dirty — its header and new or replaced pins, and its changed record-once
/// payload — for a database host to write now (SO16 write-through). `None` when nothing is dirty, no checkpoint is
/// open, the scope is not a checkpoint scope, or on a panic. The caller must report the outcome with
/// `checkpoint_writethrough_done(token, ok)`; until then the batch is held (a failed write requeues it).
#[pyfunction]
pub fn checkpoint_drain_scope(py: Python<'_>, scope: &str) -> Option<WriteThrough> {
    shield(None, || {
        let cp = process::checkpoint()?;
        if !is_checkpoint_scope(scope) {
            return None;
        }
        let sid = cc_checkpoint::scope_id(cp.key(), scope);
        let pins = cp.book().drain_scope(&sid);
        let seen = attached_seen().and_then(|b| b.drain_scope(&sid));
        if pins.is_none() && seen.is_none() {
            return None;
        }
        let ttl = runtime().as_ref().map_or(cc_checkpoint::book::DEFAULT_TTL_S, |rt| rt.ttl_s);
        let b = |x: &[u8]| PyBytes::new(py, x).unbind();
        let conv = pins.as_ref().map(|(h, ps)| {
            let cols = ps
                .iter()
                .filter_map(|d| {
                    let r = pin_to_row(&d.pin).ok()?;
                    Some((b(&r.item), r.level, r.mask.as_deref().map(b), b(&r.out), r.at, d.replaces.as_ref().map(|x| b(x))))
                })
                .collect();
            (b(&h.scope_id), h.workspace.clone(), b(&h.compat.0), h.last_used, h.expires, cols)
        });
        let seen_row = seen.as_ref().and_then(|d| seen_out(py, d, ttl));
        let token = NEXT_TOKEN.fetch_add(1, Ordering::Relaxed);
        let mut pending = PENDING.lock().unwrap_or_else(|e| e.into_inner());
        pending.push((token, Pending { pins, seen: seen.map(|d| d.scope_id) }));
        while pending.len() > MAX_PENDING {
            let (_, old) = pending.remove(0);
            give_back(old);
        }
        Some((token, conv, seen_row))
    })
}

/// The outcome of a write-through: `ok` (the store took it) or not (the batch goes back to the flusher, counted as
/// a flush error). Returns `ok`, `unknown` (no such token: already settled or given back) or `panic`.
#[pyfunction]
pub fn checkpoint_writethrough_done(token: u64, ok: bool) -> String {
    shield("panic", || {
        let p = {
            let mut pending = PENDING.lock().unwrap_or_else(|e| e.into_inner());
            let Some(i) = pending.iter().position(|(t, _)| *t == token) else {
                return "unknown";
            };
            pending.remove(i).1
        };
        if !ok {
            give_back(p);
            if let Some(rt) = runtime().as_mut() {
                rt.flush_errors += 1;
            }
        }
        "ok"
    })
    .to_string()
}

fn unix_now() -> u32 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| u32::try_from(d.as_secs()).unwrap_or(u32::MAX))
}

/// Record-once (C3 R3 Task 8, `cc_checkpoint::seen`): which pieces of each conversation were already sent in an
/// earlier request, so a resent piece is processed but not recorded again. Without a checkpoint, conversations are
/// keyed under this book's own random key (`key_hex`) by workspace and conversation; once `attach`ed, a request with
/// a checkpoint scope is keyed by its scope id under the checkpoint key and saved and restored with the pins.
#[pyclass(name = "SeenBook", module = "context_compiler._core", frozen)]
pub struct PySeenBook {
    book: Arc<SeenBook>,
    key: Key,
}

#[pymethods]
impl PySeenBook {
    #[new]
    #[pyo3(signature = (key_hex, max_conversations=64, max_pieces=50_000, max_instances=8))]
    fn new(key_hex: &str, max_conversations: usize, max_pieces: usize, max_instances: usize) -> PyResult<Self> {
        let key = Key::from_hex(key_hex).map_err(|e| pyo3::exceptions::PyValueError::new_err(e.code()))?;
        let cfg = SeenConfig { max_conversations, max_pieces, max_instances };
        Ok(PySeenBook { book: Arc::new(SeenBook::new(cfg)), key })
    }

    /// Make this the process's record-once book: its checkpoint-scoped conversations are flushed with the pins, and
    /// those the store held at open are loaded now. Returns the number loaded.
    fn attach(&self) -> u64 {
        shield(0, || {
            *SEEN.lock().unwrap_or_else(|e| e.into_inner()) = Some(self.book.clone());
            let mut guard = runtime();
            let Some(rt) = guard.as_mut() else {
                return 0;
            };
            let pending = std::mem::take(&mut rt.pending_seen);
            let (ok, bad) = load_seen_into(&self.book, pending, unix_now());
            rt.seen_loaded += ok;
            rt.seen_invalid += bad;
            ok
        })
    }

    /// Stop saving this book with the checkpoint (it keeps working in memory).
    fn detach(&self) {
        shield((), || {
            let mut g = SEEN.lock().unwrap_or_else(|e| e.into_inner());
            if g.as_ref().is_some_and(|b| Arc::ptr_eq(b, &self.book)) {
                *g = None;
            }
        })
    }

    /// Start one request. `pieces` is the ordered `(position, text bytes)` list; `scope` the conversation's
    /// checkpoint scope (`""`: none). A disabled request remembers nothing and calls every piece new.
    #[pyo3(signature = (conversation, workspace, scope, pieces, enabled=true))]
    fn begin(&self, conversation: &str, workspace: &str, scope: &str, pieces: Vec<(String, Vec<u8>)>, enabled: bool) -> PySeenRequest {
        let book = self.book.clone();
        let req = shield(None, || {
            let (key, sid, persist) = self.resolve(conversation, workspace, scope);
            let keys = pieces
                .iter()
                .map(|(pos, text)| (pos.clone(), SeenBook::piece(&key, &sid, pos, text)))
                .collect();
            Some(book.begin(&sid, workspace, persist, keys, enabled))
        });
        // On a fault every piece is new (recorded), as with a disabled book: never a skipped record.
        let req = req.unwrap_or_else(|| book.begin(&[0; 16], "", false, Vec::new(), false));
        PySeenRequest { book, req: Mutex::new(req) }
    }

    /// Note the guard's view of the conversation's last call (model id, 1-hour cache, when), saved with what was
    /// seen so a restarted proxy can tell the guard the conversation is still warm (CR17). Checkpoint scopes only.
    #[pyo3(signature = (conversation, workspace, scope, model, uses_1h, at=None))]
    fn note_meta(&self, conversation: &str, workspace: &str, scope: &str, model: &str, uses_1h: bool, at: Option<u32>) {
        shield((), || {
            let (_, sid, persist) = self.resolve(conversation, workspace, scope);
            if persist {
                self.book.note_meta(&sid, model, uses_1h, at.unwrap_or_else(unix_now));
            }
        })
    }

    /// What a restart restored for the conversation, once: `(last_call_at, uses_1h, model)` or None.
    #[pyo3(signature = (conversation, workspace="", scope=""))]
    fn take_restored(&self, conversation: &str, workspace: &str, scope: &str) -> Option<(u32, bool, String)> {
        shield(None, || {
            let (_, sid, persist) = self.resolve(conversation, workspace, scope);
            if !persist {
                return None;
            }
            self.book.take_restored(&sid).map(|m| (m.at, m.uses_1h, m.model))
        })
    }

    /// Seen digests held for the conversation.
    #[pyo3(signature = (conversation, workspace="", scope=""))]
    fn size(&self, conversation: &str, workspace: &str, scope: &str) -> usize {
        shield(0, || {
            let (_, sid, _) = self.resolve(conversation, workspace, scope);
            self.book.size(&sid)
        })
    }

    /// Conversations held.
    fn conversations(&self) -> usize {
        shield(0, || self.book.conversations())
    }
}

impl PySeenBook {
    /// The key, scope id and persistence of a request: the checkpoint's when this book is attached, a checkpoint is
    /// open and the request has a scope; else this book's own key over workspace and conversation.
    fn resolve(&self, conversation: &str, workspace: &str, scope: &str) -> (Key, [u8; 16], bool) {
        let attached = attached_seen().is_some_and(|b| Arc::ptr_eq(&b, &self.book));
        if attached && is_checkpoint_scope(scope) {
            if let Some(cp) = process::checkpoint() {
                let key = cp.key().clone();
                let sid = cc_checkpoint::scope_id(&key, scope);
                return (key, sid, true);
            }
        }
        let local = format!("{workspace}\u{1f}{conversation}");
        (self.key.clone(), cc_checkpoint::scope_id(&self.key, &local), false)
    }
}

/// One request's view of a `SeenBook` (the proxy's `RequestPieces`): per piece, record it or not.
#[pyclass(name = "SeenRequest", module = "context_compiler._core", frozen)]
pub struct PySeenRequest {
    book: Arc<SeenBook>,
    req: Mutex<SeenRequest>,
}

impl PySeenRequest {
    fn with<T>(&self, f: impl FnOnce(&mut SeenRequest) -> T) -> T {
        f(&mut self.req.lock().unwrap_or_else(|e| e.into_inner()))
    }
}

#[pymethods]
impl PySeenRequest {
    /// True when the piece at `position` is new to this conversation (record it); False when it was sent unchanged
    /// in an earlier request. Unknown positions are new.
    fn is_new(&self, position: &str) -> bool {
        shield(true, || self.with(|r| r.is_new(position)))
    }

    /// True when the piece at `position` was sent unchanged in an earlier request (counts nothing).
    fn seen_before(&self, position: &str) -> bool {
        shield(false, || self.with(|r| r.seen_before(position)))
    }

    /// `not is_new(position)` without counting it.
    fn was_sent(&self, position: &str) -> bool {
        self.seen_before(position)
    }

    /// Keep the piece at `position` for later requests without counting it.
    fn remember(&self, position: &str) {
        shield((), || self.with(|r| r.remember(position)))
    }

    /// The piece at `position` was processed (and recorded, when new).
    fn mark(&self, position: &str) {
        shield((), || self.with(|r| r.mark(position)))
    }

    /// Remember this request's marked pieces and its shape for later requests.
    #[pyo3(signature = (now=None))]
    fn commit(&self, now: Option<u32>) {
        let now = now.unwrap_or_else(unix_now);
        shield((), || self.with(|r| self.book.commit(r, now)))
    }

    /// Pieces counted new.
    #[getter(new)]
    fn new_count(&self) -> u64 {
        self.with(|r| r.new)
    }

    /// Pieces counted resent.
    #[getter]
    fn resent(&self) -> u64 {
        self.with(|r| r.resent)
    }
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(checkpoint_open_file, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_open_memory, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_scope, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_touch, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_scope_id, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_note, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_load_rows, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_drain, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_requeue, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_flush_file, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_close, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_abandon, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_status, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_restrict_path, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_counters, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_inspect_file, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_clear_file, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_arm_panic, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_drain_seen, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_requeue_seen, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_load_seen, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_missing, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_drain_scope, m)?)?;
    m.add_function(wrap_pyfunction!(checkpoint_writethrough_done, m)?)?;
    m.add_class::<PySeenBook>()?;
    m.add_class::<PySeenRequest>()?;
    m.add("CHECKPOINT_TEST_PANIC_TOKEN", TEST_PANIC_TOKEN)?;
    Ok(())
}
