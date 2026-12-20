//! Python binding of `cc_proxy_core` (proxy hardening plan 2026-11-07, Task 4): glue only. Primitives cross the
//! boundary; the decisions are in Rust. Callers tolerate an old core without these symbols (fail-open).

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// Seconds the next blocking call of `phase` (`connect`, `header`, `idle`) may wait, or `None` when the overall
/// deadline has passed or a clock input is not finite (fail closed: the caller logs `internal_error`). All times are
/// monotonic milliseconds; timeouts are seconds. NaN, negative and 0 give the D4 default for that phase; only an
/// explicit `inf` disables a phase (or the overall deadline, which the caller must then warn about in /__cc_status).
/// A result below 1 ms means expired for callers. An unknown phase raises `ValueError`.
///
/// Fail-open wrapper contract: cc_proxy.py wraps `getattr(core, "deadline_next", None)` and
/// `getattr(core, "public_error", None)` with a Python fallback table for an old pyd. It may catch only
/// AttributeError/ImportError for that, never ValueError (a ValueError is a caller bug, not a missing symbol).
#[pyfunction]
pub fn deadline_next(start_ms: f64, connect: f64, header: f64, idle: f64, overall: f64, phase: &str, now_ms: f64) -> PyResult<Option<f64>> {
    cc_proxy_core::deadline::deadline_next(start_ms, connect, header, idle, overall, phase, now_ms)
        .map_err(|_| PyValueError::new_err("unknown_phase"))
}

/// `(status, code, message)` for an internal failure kind; unknown kinds give `(500, "internal_error", ...)`.
#[pyfunction]
pub fn public_error(kind: &str) -> (u16, &'static str, &'static str) {
    cc_proxy_core::errors::public(kind)
}

/// Protocol completion tracker (D5) for one streamed reply. `protocol` is `anthropic`, `responses` or `chat`.
/// Thread-safe: the proxy may share an observer across handler threads, so the state sits behind a mutex.
/// Non-streamed (JSON) replies do not use this: Python marks them `complete` / `failed` from the status.
/// An unknown protocol raises `ValueError`.
///
/// Chat contract: each chunk calls `on_event(<any type>, choices[0].finish_reason)`, and the sentinel goes in as the
/// literal `on_event("[DONE]")`. `[DONE]` after a non-empty finish_reason is `complete/terminal_event`; without one it
/// is `incomplete/missing_finish_reason`.
#[pyclass(frozen, name = "CompletionTracker")]
pub struct CompletionTracker {
    inner: std::sync::Mutex<cc_proxy_core::completion::Tracker>,
}

#[pymethods]
impl CompletionTracker {
    #[new]
    fn new(protocol: &str) -> PyResult<Self> {
        let p = cc_proxy_core::completion::Protocol::parse(protocol)
            .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("protocol must be anthropic, responses or chat"))?;
        Ok(Self { inner: std::sync::Mutex::new(cc_proxy_core::completion::Tracker::new(p)) })
    }

    /// Feed one SSE event type (Chat: also the chunk's `finish_reason`, if any).
    #[pyo3(signature = (event_type, finish_reason=None))]
    fn on_event(&self, event_type: &str, finish_reason: Option<&str>) {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).on_event(event_type, finish_reason);
    }

    /// True once the protocol's terminal event arrived.
    fn terminal_seen(&self) -> bool {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).terminal_seen()
    }

    /// `(completion, termination)` strings; the first call's result is final. A complete stream reports
    /// `terminal_event`; `eof` means the upstream closed before any terminal event. Unknown reasons map to `parse_error`.
    fn on_end(&self, reason: &str) -> (&'static str, &'static str) {
        use cc_proxy_core::completion::Termination;
        let r = Termination::parse(reason).unwrap_or(Termination::ParseError);
        let (c, t) = self.inner.lock().unwrap_or_else(|e| e.into_inner()).on_end(r);
        (c.as_str(), t.as_str())
    }
}

/// D10 usage basis for a stream: `measured` | `partial` | `missing`. Every word other than `complete` (including
/// unknown ones) counts as incomplete, so it can never yield `measured`.
#[pyfunction]
pub fn completion_usage_basis(completion: &str, saw_usage: bool) -> &'static str {
    use cc_proxy_core::completion::{usage_basis_for, Completion};
    let c = if completion == "complete" { Completion::Complete } else { Completion::Incomplete };
    usage_basis_for(c, saw_usage)
}

// ---- Outbox (Task 10, D8): format, live set, ordering, backoff in Rust; Python does append + fsync (D3). ----
// Errors are `ValueError(<stable code>)` and never contain payload text. Out-of-range ints and wrong types raise
// `ValueError("bad_argument")` (never OverflowError/TypeError). Fail-open for an old pyd is the caller's job.

use cc_proxy_core::outbox as ob;

fn outbox_err(e: ob::OutboxError) -> PyErr {
    PyValueError::new_err(e.code())
}

fn bad_argument() -> PyErr {
    PyValueError::new_err("bad_argument")
}

/// Extract or `ValueError("bad_argument")`: OverflowError/TypeError from pyo3 never reach the caller.
fn arg<'a, 'py, T: FromPyObject<'a, 'py>>(o: &'a Bound<'py, PyAny>) -> PyResult<T> {
    o.extract::<T>().map_err(|_| bad_argument())
}

fn kind_arg(o: &Bound<'_, PyAny>) -> PyResult<ob::Kind> {
    ob::Kind::parse(&arg::<String>(o)?).ok_or_else(|| outbox_err(ob::OutboxError::UnknownKind))
}

fn fail_arg(o: &Bound<'_, PyAny>) -> PyResult<ob::FailKind> {
    match arg::<String>(o)?.as_str() {
        "conn" => Ok(ob::FailKind::Conn),
        "data" => Ok(ob::FailKind::Data),
        _ => Err(PyValueError::new_err("unknown_fail_kind")),
    }
}

/// `(kind, idem_key, created_ms, conn_attempts, data_attempts, next_due_ms, payload_json)`.
type OutboxTuple = (&'static str, String, u64, u32, u32, u64, String);

fn outbox_tuple(r: ob::Record) -> OutboxTuple {
    (r.kind.as_str(), r.idem_key, r.created_ms, r.conn_attempts, r.data_attempts, r.next_due_ms, r.payload_json)
}

fn lines_arg(o: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    arg::<Vec<String>>(o)
}

/// New record line (no trailing newline). `payload_json` is compact JSON, stored byte-for-byte.
#[pyfunction]
pub fn outbox_encode(kind: &Bound<'_, PyAny>, idem_key: &Bound<'_, PyAny>, payload_json: &Bound<'_, PyAny>, created_ms: &Bound<'_, PyAny>) -> PyResult<String> {
    ob::encode(kind_arg(kind)?, &arg::<String>(idem_key)?, &arg::<String>(payload_json)?, arg(created_ms)?).map_err(outbox_err)
}

/// `ack` / `quarantined` tombstone line for `idem_key` at `now_ms`.
#[pyfunction]
pub fn outbox_tombstone(kind: &Bound<'_, PyAny>, idem_key: &Bound<'_, PyAny>, now_ms: &Bound<'_, PyAny>) -> PyResult<String> {
    let k = kind_arg(kind)?;
    if !k.is_tombstone() {
        return Err(outbox_err(ob::OutboxError::UnknownKind));
    }
    ob::encode(k, &arg::<String>(idem_key)?, "null", arg(now_ms)?).map_err(outbox_err)
}

#[pyfunction]
pub fn outbox_decode(line: &Bound<'_, PyAny>) -> PyResult<OutboxTuple> {
    ob::decode(&arg::<String>(line)?).map(outbox_tuple).map_err(outbox_err)
}

/// `([(line_idx, record)], corrupt_count)` for one chunk of lines (split on '\n' only; at most 64 MiB per chunk).
#[pyfunction]
pub fn outbox_scan(lines: &Bound<'_, PyAny>) -> PyResult<(Vec<(usize, OutboxTuple)>, usize)> {
    let lines = lines_arg(lines)?;
    let (recs, bad) = ob::scan(lines.iter().map(String::as_str));
    Ok((recs.into_iter().map(|(i, r)| (i, outbox_tuple(r))).collect(), bad))
}

/// Line to append after a failure (`fail_kind` `conn` | `data`) of the record in `line`, or `None` = quarantine
/// (append `outbox_tombstone("quarantined", ...)`).
#[pyfunction]
pub fn outbox_on_failure(line: &Bound<'_, PyAny>, fail_kind: &Bound<'_, PyAny>, now_ms: &Bound<'_, PyAny>) -> PyResult<Option<String>> {
    let r = ob::decode(&arg::<String>(line)?).map_err(outbox_err)?;
    match r.on_failure(fail_arg(fail_kind)?, arg(now_ms)?) {
        Some(next) => next.encode().map(Some).map_err(outbox_err),
        None => Ok(None),
    }
}

/// Collision-free idempotency key (`request_id` may be `None`).
#[pyfunction]
pub fn outbox_derive_key(kind: &Bound<'_, PyAny>, request_id: &Bound<'_, PyAny>, discriminator: &Bound<'_, PyAny>) -> PyResult<String> {
    let rid: Option<String> = arg(request_id)?;
    ob::derive_key(kind_arg(kind)?, rid.as_deref(), &arg::<String>(discriminator)?).map_err(outbox_err)
}

/// Base backoff ms after `attempt` failures; `None` = quarantine.
#[pyfunction]
pub fn outbox_backoff(attempt: &Bound<'_, PyAny>, fail_kind: &Bound<'_, PyAny>) -> PyResult<Option<u64>> {
    Ok(ob::backoff(arg(attempt)?, fail_arg(fail_kind)?))
}

/// Jittered backoff ms (deterministic ±20 % from idem_key and attempt); `None` = quarantine.
#[pyfunction]
pub fn outbox_backoff_for(idem_key: &Bound<'_, PyAny>, attempt: &Bound<'_, PyAny>, fail_kind: &Bound<'_, PyAny>) -> PyResult<Option<u64>> {
    Ok(ob::backoff_for(&arg::<String>(idem_key)?, arg(attempt)?, fail_arg(fail_kind)?))
}

/// True when the file's last bytes do not end in b"\n": write a newline before the next append.
#[pyfunction]
pub fn outbox_tail_fix(last_bytes: &Bound<'_, PyAny>) -> PyResult<bool> {
    Ok(ob::tail_fix(&arg::<Vec<u8>>(last_bytes)?))
}

/// Line indices an atomic compaction keeps (one call for the whole file; `OutboxLiveSet` for chunked files).
#[pyfunction]
pub fn outbox_compact_plan(lines: &Bound<'_, PyAny>) -> PyResult<Vec<usize>> {
    let lines = lines_arg(lines)?;
    Ok(ob::compact_plan(lines.iter().map(String::as_str)))
}

/// Live set built chunk by chunk (`feed`), so a file up to the 1 GiB cap never has to be loaded at once.
#[pyclass(module = "context_compiler._core")]
pub struct OutboxLiveSet {
    inner: std::sync::Mutex<ob::LiveSet>,
}

impl OutboxLiveSet {
    fn guard(&self) -> std::sync::MutexGuard<'_, ob::LiveSet> {
        self.inner.lock().unwrap_or_else(|p| p.into_inner())
    }
}

#[pymethods]
impl OutboxLiveSet {
    #[new]
    fn new() -> Self {
        Self { inner: std::sync::Mutex::new(ob::LiveSet::default()) }
    }

    /// Fold a chunk of lines whose first line has file index `first_line_idx`; returns the chunk's corrupt count.
    fn feed(&self, lines: &Bound<'_, PyAny>, first_line_idx: &Bound<'_, PyAny>) -> PyResult<usize> {
        let lines = lines_arg(lines)?;
        let base: usize = arg(first_line_idx)?;
        let (recs, bad) = ob::scan(lines.iter().map(String::as_str));
        let mut g = self.guard();
        let set = std::mem::take(&mut *g);
        *g = ob::merge_live(set, recs.into_iter().map(|(i, r)| (base.saturating_add(i), r)).collect());
        Ok(bad)
    }

    /// `[(line_idx, record)]` in file order.
    fn live_records(&self) -> Vec<(usize, OutboxTuple)> {
        self.guard().live().into_iter().map(|l| (l.line, outbox_tuple(l.record))).collect()
    }

    /// File line indices to replay now, oldest first.
    fn replay_plan(&self, now_ms: &Bound<'_, PyAny>) -> PyResult<Vec<usize>> {
        let now: u64 = arg(now_ms)?;
        Ok(self.guard().replay_lines(now))
    }

    fn backlog_age(&self, now_ms: &Bound<'_, PyAny>) -> PyResult<u64> {
        let now: u64 = arg(now_ms)?;
        Ok(self.guard().backlog_age(now))
    }

    /// Line indices a compaction keeps.
    fn compact_keep(&self) -> Vec<usize> {
        self.guard().lines()
    }

    fn __len__(&self) -> usize {
        self.guard().len()
    }
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(deadline_next, m)?)?;
    m.add_function(wrap_pyfunction!(public_error, m)?)?;
    m.add_function(wrap_pyfunction!(completion_usage_basis, m)?)?;
    m.add_function(wrap_pyfunction!(outbox_encode, m)?)?;
    m.add_function(wrap_pyfunction!(outbox_tombstone, m)?)?;
    m.add_function(wrap_pyfunction!(outbox_decode, m)?)?;
    m.add_function(wrap_pyfunction!(outbox_scan, m)?)?;
    m.add_function(wrap_pyfunction!(outbox_on_failure, m)?)?;
    m.add_function(wrap_pyfunction!(outbox_derive_key, m)?)?;
    m.add_function(wrap_pyfunction!(outbox_backoff, m)?)?;
    m.add_function(wrap_pyfunction!(outbox_backoff_for, m)?)?;
    m.add_function(wrap_pyfunction!(outbox_tail_fix, m)?)?;
    m.add_function(wrap_pyfunction!(outbox_compact_plan, m)?)?;
    m.add_class::<OutboxLiveSet>()?;
    m.add_class::<CompletionTracker>()?;
    Ok(())
}
