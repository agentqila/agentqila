//! Python binding for attachment observation (cc-attach): glue only. Bytes in, JSON strings out; every decision is
//! made in Rust. Observation must never break a request: a panic becomes an `{"error": "panic"}` report the host
//! records as a skipped step. Arguments borrow immutable Python `bytes`/`str` objects the caller holds, so the GIL is
//! released without copying a request body.

// pyo3 0.22's #[pymethods] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use cc_attach::observer::Observer;
use cc_attach::registry::Limits;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::panic::{catch_unwind, AssertUnwindSafe};

const PANIC_REPORT: &str = r#"{"error":"panic","rows":[],"summary":null}"#;

fn now_s() -> u64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

/// Attachment observer: keys, the capability registry and the bounded registry of one process.
#[pyclass(name = "AttachmentObserver", module = "context_compiler._core", frozen)]
pub struct PyAttachmentObserver {
    inner: Observer,
}

#[pymethods]
impl PyAttachmentObserver {
    /// `secret`: the 32-byte installation secret (the host's key file); limits as in `cc_attach::registry::Limits`.
    #[new]
    #[pyo3(signature = (secret, max_entries=50_000, max_bytes=64 * 1024 * 1024, ttl_s=86_400, max_in_flight=4))]
    fn new(secret: &[u8], max_entries: usize, max_bytes: u64, ttl_s: u64, max_in_flight: usize) -> PyResult<Self> {
        let key: [u8; 32] = secret.try_into().map_err(|_| PyValueError::new_err("secret must be exactly 32 bytes"))?;
        Ok(PyAttachmentObserver { inner: Observer::new(&key, Limits { max_entries, max_bytes, ttl_s, max_in_flight }) })
    }

    /// The report (JSON) of one model request body: `{"summary", "rows", "unparsed", "decision"}`.
    #[pyo3(signature = (body, api, provider, model, scope, account))]
    #[allow(clippy::too_many_arguments)]
    fn observe_request(&self, py: Python<'_>, body: &[u8], api: &str, provider: &str, model: &str, scope: &str,
                       account: &str) -> String {
        // `body` borrows an immutable `bytes` object the caller keeps alive: no copy of a multi-megabyte body.
        py.detach(move || {
            catch_unwind(AssertUnwindSafe(|| {
                let r = self.inner.request(body, api, provider, model, scope, account, now_s());
                let mut v = serde_json::to_value(&r).unwrap_or_default();
                v["decision"] = r.decision().into();
                v.to_string()
            })).unwrap_or_else(|_| PANIC_REPORT.to_string())
        })
    }

    /// The report (JSON) of one Files API upload: the multipart body, its Content-Type and the provider's answer.
    #[pyo3(signature = (content_type, body, response, api, provider, scope, account))]
    #[allow(clippy::too_many_arguments)]
    fn observe_upload(&self, py: Python<'_>, content_type: &str, body: &[u8], response: &[u8], api: &str,
                      provider: &str, scope: &str, account: &str) -> String {
        py.detach(move || {
            catch_unwind(AssertUnwindSafe(|| {
                serde_json::to_string(&self.inner.upload(content_type, body, response, api, provider, scope, account,
                                                         now_s()))
                    .unwrap_or_default()
            })).unwrap_or_else(|_| PANIC_REPORT.to_string())
        })
    }

    /// The keyed account scope of a credential (the credential is never kept).
    fn account_scope(&self, provider: &str, credential: &str) -> String {
        self.inner.account_scope(provider, credential)
    }

    /// Forgets the mapping of a deleted provider file; True when one existed.
    fn forget_file(&self, provider: &str, account: &str, file_id: &str) -> bool {
        catch_unwind(AssertUnwindSafe(|| self.inner.forget_file(provider, account, file_id))).unwrap_or(false)
    }

    /// Registry counters (JSON).
    fn stats(&self) -> String {
        serde_json::to_string(&self.inner.stats()).unwrap_or_default()
    }

    /// `{"version", "digest", "retrieved"}` of the capability registry (JSON).
    fn capabilities(&self) -> String {
        let c = self.inner.capabilities();
        serde_json::json!({"version": c.version, "digest": c.digest(), "retrieved": c.retrieved}).to_string()
    }
}

/// `(media_type, [w, h])` from the first bytes of a file (either may be None), and whether the bytes look binary
/// (a known binary header, or a NUL byte in the first 8 KiB): the SDK file helper's text-or-binary test.
#[pyfunction]
pub fn attach_sniff(head: &[u8]) -> (Option<&'static str>, Option<[u32; 2]>, bool) {
    let (t, dims) = cc_attach::observe::sniff(head);
    let binary = t.is_some() || head[..head.len().min(8192)].contains(&0);
    (t, dims, binary)
}

/// `<8 hex of the keyed name digest>[.<ext>]` for a file name, or "" when `secret` is not 32 bytes. The SDK file
/// helper records this instead of the name.
#[pyfunction]
pub fn attach_file_label(secret: &[u8], name: &str) -> String {
    match <[u8; 32]>::try_from(secret) {
        Ok(k) => cc_attach::observe::file_label(&cc_attach::observe::Keys::new(&k), name),
        Err(_) => String::new(),
    }
}

/// The bundled capability registry, as JSON (for the dashboard and docs).
#[pyfunction]
pub fn attach_capabilities() -> &'static str {
    cc_attach::capability::BUNDLED
}

/// Registers the class and functions.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyAttachmentObserver>()?;
    m.add_function(wrap_pyfunction!(attach_capabilities, m)?)?;
    m.add_function(wrap_pyfunction!(attach_sniff, m)?)?;
    m.add_function(wrap_pyfunction!(attach_file_label, m)?)?;
    Ok(())
}
