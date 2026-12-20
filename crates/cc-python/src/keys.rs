//! Python binding of envelope encryption (`cc_safety::envelope`): glue only. A key service adapter written in Python
//! (AWS KMS, Azure Key Vault, GCP KMS) implements the Rust `KeyProvider` contract through three methods; every
//! decision (format, AAD, cache, rotation, refusal codes) is Rust's.
//!
//! Provider object protocol (Python):
//! * `describe() -> {"provider", "key_id", "key_version", "state"}`
//! * `wrap(dek: bytes, context: str) -> (key_id: str, key_version: int, blob: bytes)`
//! * `unwrap(key_id: str, key_version: int, blob: bytes, context: str) -> bytes`
//!
//! A provider reports a failure by raising an exception with a `code` attribute (`key_disabled`, `key_destroyed`,
//! `key_not_found`, `key_denied`, `key_unavailable`); anything else is `key_unavailable`. Errors surface here as
//! `ValueError("<code>: <reason>")`, never with key material or input.

// pyo3 0.22's #[pyfunction] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use std::sync::Arc;

use cc_safety::envelope::{
    self, AuditEvent, CacheConfig, EncContext, EnvelopeCrypto, KeyError, KeyInfo, KeyProvider, KeyState, LocalProvider,
    WrappedDek,
};
use cc_safety::privacy::PrivacyMode;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};
use zeroize::Zeroizing;

fn to_err(e: KeyError) -> PyErr {
    PyValueError::new_err(format!("{}: {}", e.code(), e.reason()))
}

/// The error code of a Python exception raised by a provider.
fn code_of(py: Python<'_>, e: &PyErr) -> KeyError {
    match e.value(py).getattr("code").and_then(|c| c.extract::<String>()) {
        Ok(c) => KeyError::from_code(&c),
        Err(_) => KeyError::Unavailable,
    }
}

struct PyProvider {
    obj: Py<PyAny>,
}

impl KeyProvider for PyProvider {
    fn describe(&self) -> Result<KeyInfo, KeyError> {
        Python::attach(|py| {
            let r = self.obj.call_method0(py, "describe").map_err(|e| code_of(py, &e))?;
            let d = r.bind(py).cast::<PyDict>().map_err(|_| KeyError::Unavailable)?;
            let get = |k: &str| -> Option<Bound<'_, PyAny>> { d.get_item(k).ok().flatten() };
            Ok(KeyInfo {
                provider: get("provider").and_then(|v| v.extract().ok()).unwrap_or_default(),
                key_id: get("key_id").and_then(|v| v.extract().ok()).unwrap_or_default(),
                key_version: get("key_version").and_then(|v| v.extract().ok()).unwrap_or(0),
                state: KeyState::parse(&get("state").and_then(|v| v.extract::<String>().ok()).unwrap_or_default()),
            })
        })
    }

    fn wrap_dek(&self, dek: &[u8; 32], ctx: &EncContext) -> Result<WrappedDek, KeyError> {
        Python::attach(|py| {
            let r = self
                .obj
                .call_method1(py, "wrap", (PyBytes::new(py, dek), ctx.label()))
                .map_err(|e| code_of(py, &e))?;
            let (key_id, key_version, blob): (String, u32, Vec<u8>) = r.extract(py).map_err(|_| KeyError::Unavailable)?;
            if key_id.is_empty() || blob.is_empty() {
                return Err(KeyError::Unavailable);
            }
            Ok(WrappedDek { key_id, key_version, blob })
        })
    }

    fn unwrap_dek(&self, w: &WrappedDek, ctx: &EncContext) -> Result<Zeroizing<[u8; 32]>, KeyError> {
        Python::attach(|py| {
            let r = self
                .obj
                .call_method1(py, "unwrap", (w.key_id.as_str(), w.key_version, PyBytes::new(py, &w.blob), ctx.label()))
                .map_err(|e| code_of(py, &e))?;
            let v: Vec<u8> = r.extract(py).map_err(|_| KeyError::Unavailable)?;
            let v = Zeroizing::new(v);
            let arr: [u8; 32] = v.as_slice().try_into().map_err(|_| KeyError::Malformed)?;
            Ok(Zeroizing::new(arr))
        })
    }
}

fn key32(hex: &str) -> PyResult<[u8; 32]> {
    crate::parse_vault_key(Some(hex))
}

fn ctx_of(org: &str, workspace: &str, column: &str) -> EncContext {
    EncContext::new(org, workspace, column)
}

/// Envelope encryption over a key provider. `provider` is a Python adapter (see module docs); with no provider and a
/// `local_key` (64 hex), the installation key wraps DEKs locally. `legacy_key` (64 hex) lets `ccenc1:` values read.
/// `audit(event: dict)` is called for every wrap, unwrap (cache hit or not) and rewrap; errors in it are ignored.
#[pyclass(name = "EnvelopeCrypto")]
pub struct PyEnvelope {
    inner: Arc<EnvelopeCrypto>,
}

#[pymethods]
impl PyEnvelope {
    #[new]
    #[pyo3(signature = (provider=None, local_key=None, legacy_key=None, ttl_s=30.0, max_entries=1024, audit=None))]
    fn new(
        provider: Option<Py<PyAny>>,
        local_key: Option<&str>,
        legacy_key: Option<&str>,
        ttl_s: f64,
        max_entries: usize,
        audit: Option<Py<PyAny>>,
    ) -> PyResult<Self> {
        let prov: Arc<dyn KeyProvider> = match (provider, local_key) {
            (Some(p), _) => Arc::new(PyProvider { obj: p }),
            (None, Some(k)) if !k.is_empty() => Arc::new(LocalProvider::new(key32(k)?)),
            _ => return Err(to_err(KeyError::BadKey)),
        };
        let legacy = match legacy_key {
            Some(k) if !k.is_empty() => Some(key32(k)?),
            _ => None,
        };
        let sink: Option<envelope::AuditSink> = audit.map(|cb| {
            Arc::new(move |e: &AuditEvent| {
                Python::attach(|py| {
                    let d = PyDict::new(py);
                    let _ = d.set_item("op", e.op);
                    let _ = d.set_item("key_id", &e.key_id);
                    let _ = d.set_item("key_version", e.key_version);
                    let _ = d.set_item("outcome", e.outcome);
                    let _ = d.set_item("cache_hit", e.cache_hit);
                    let _ = d.set_item("context", &e.context);
                    let _ = cb.call1(py, (d,));
                })
            }) as envelope::AuditSink
        });
        let cfg = CacheConfig { ttl_ms: (ttl_s.max(0.0) * 1000.0) as u64, max_entries };
        Ok(PyEnvelope { inner: Arc::new(EnvelopeCrypto::new(prov, legacy, cfg, sink)) })
    }

    /// Seal one value under a fresh DEK.
    fn encrypt(&self, text: &str, org: &str, workspace: &str, column: &str) -> PyResult<String> {
        self.inner.encrypt(text, &ctx_of(org, workspace, column)).map_err(to_err)
    }

    /// Seal several values under one DEK and one wrap.
    fn encrypt_batch(&self, texts: Vec<String>, org: &str, workspace: &str, column: &str) -> PyResult<Vec<String>> {
        let refs: Vec<&str> = texts.iter().map(|s| s.as_str()).collect();
        self.inner.encrypt_batch(&refs, &ctx_of(org, workspace, column)).map_err(to_err)
    }

    /// Open a `ccenc2:` value (or a legacy `ccenc1:` one when a legacy key was given).
    fn decrypt(&self, stored: &str, org: &str, workspace: &str, column: &str) -> PyResult<String> {
        self.inner.decrypt(stored, &ctx_of(org, workspace, column)).map_err(to_err)
    }

    /// Re-wrap the DEK of `stored` under this instance's current key, reading it through `source` (default: this
    /// instance). The data ciphertext is not touched.
    #[pyo3(signature = (stored, org, workspace, column, source=None))]
    fn rewrap(&self, stored: &str, org: &str, workspace: &str, column: &str, source: Option<PyRef<'_, PyEnvelope>>) -> PyResult<String> {
        let ctx = ctx_of(org, workspace, column);
        let from = source.as_ref().map(|s| s.inner.as_ref()).unwrap_or(self.inner.as_ref());
        envelope::rewrap(from, self.inner.as_ref(), stored, &ctx).map_err(to_err)
    }

    /// Drop cached DEKs: all, or those of one key id. Call after a key is disabled, rotated or re-pointed.
    #[pyo3(signature = (key_id=None))]
    fn invalidate(&self, key_id: Option<&str>) {
        self.inner.invalidate(key_id)
    }

    /// Number of DEKs in the cache.
    fn cache_len(&self) -> usize {
        self.inner.cache_len()
    }

    /// `{"provider", "key_id", "key_version", "state"}` as the provider reports it.
    fn describe<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let i = self.inner.describe().map_err(to_err)?;
        let d = PyDict::new(py);
        d.set_item("provider", i.provider)?;
        d.set_item("key_id", i.key_id)?;
        d.set_item("key_version", i.key_version)?;
        d.set_item("state", i.state.as_str())?;
        Ok(d)
    }
}

/// `(text, protection, [(token, value)], secrets_redacted, restorable)` as `privacy_protect`, with Encrypted sealed
/// through `crypto` (envelope). A key-service failure raises `ValueError("<code>: <reason>")`: nothing is stored.
#[pyfunction]
#[pyo3(signature = (text, mode, crypto, org, workspace, column, sealed_key=None, vault_key=None))]
#[allow(clippy::type_complexity, clippy::too_many_arguments)]
pub fn privacy_protect_envelope(
    text: &str,
    mode: &str,
    crypto: PyRef<'_, PyEnvelope>,
    org: &str,
    workspace: &str,
    column: &str,
    sealed_key: Option<&str>,
    vault_key: Option<&str>,
) -> PyResult<(String, &'static str, Vec<(String, String)>, usize, bool)> {
    let m = PrivacyMode::parse(mode).ok_or_else(|| PyValueError::new_err("unknown privacy mode"))?;
    let sk = match sealed_key {
        Some(k) if !k.is_empty() => Some(key32(k)?),
        _ => None,
    };
    let vk = match vault_key {
        Some(k) if !k.is_empty() => Some(key32(k)?),
        _ => None,
    };
    let s = envelope::protect_for_mode_envelope(&crate::SCANNER, text, m, crypto.inner.as_ref(), &ctx_of(org, workspace, column), sk.as_ref(), vk.as_ref())
        .map_err(to_err)?;
    Ok((s.text, s.protection, s.pairs, s.secrets_redacted, s.restorable))
}

/// True for an envelope (`ccenc2:`) value.
#[pyfunction]
pub fn envelope_is_envelope(s: &str) -> bool {
    envelope::is_envelope(s)
}

/// The key id an envelope value names (no decryption), or None.
#[pyfunction]
pub fn envelope_key_id(s: &str) -> Option<String> {
    envelope::envelope_key_id(s)
}

/// `(code, reason)` for a provider error code, so wrappers show the Rust text.
#[pyfunction]
pub fn envelope_refusal(code: &str) -> (&'static str, &'static str) {
    let e = KeyError::from_code(code);
    (e.code(), e.reason())
}

/// Register the envelope bindings.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyEnvelope>()?;
    m.add_function(wrap_pyfunction!(privacy_protect_envelope, m)?)?;
    m.add_function(wrap_pyfunction!(envelope_is_envelope, m)?)?;
    m.add_function(wrap_pyfunction!(envelope_key_id, m)?)?;
    m.add_function(wrap_pyfunction!(envelope_refusal, m)?)?;
    Ok(())
}
