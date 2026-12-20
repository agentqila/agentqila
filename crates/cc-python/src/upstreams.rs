//! Python binding of the upstream allow-list and route rule (`cc_policy::upstreams`): glue only. Validation and the
//! route decision are Rust; these functions carry JSON text.
use pyo3::prelude::*;

/// Offers a table (JSON or YAML text); the content-free audit as JSON. Refused: every route answers
/// `upstreams_file_invalid` until a valid table loads.
#[pyfunction]
pub fn upstreams_load(py: Python<'_>, text: &str, sandbox: bool) -> String {
    py.detach(|| cc_policy::upstreams::load(text, sandbox).to_json())
}

/// [`upstreams_load`] from a file path.
#[pyfunction]
pub fn upstreams_load_file(py: Python<'_>, path: &str, sandbox: bool) -> String {
    py.detach(|| cc_policy::upstreams::load_file(path, sandbox).to_json())
}

/// The route of a request from its path and User-Agent only, as JSON `{"upstream","family","client","auth","refusal"}`.
#[pyfunction]
#[pyo3(signature = (path, user_agent, explicit_client=None))]
pub fn upstreams_route(path: &str, user_agent: &str, explicit_client: Option<&str>) -> String {
    cc_policy::upstreams::route_json_for_client(path, user_agent, explicit_client)
}

/// The table in force as JSON (`null` when none was offered).
#[pyfunction]
pub fn upstreams_effective() -> String {
    cc_policy::upstreams::effective_json()
}

/// The request path's own family (`anthropic`, `openai_responses`, `openai_chat`) or `None`.
#[pyfunction]
pub fn upstreams_path_family(path: &str) -> Option<&'static str> {
    cc_policy::upstreams::path_family(path)
}

/// True when a client credential value is shaped for another provider than path family `family` (never forwarded).
#[pyfunction]
pub fn upstreams_credential_mismatch(family: &str, value: &str) -> bool {
    cc_policy::upstreams::credential_mismatch(family, value)
}

/// True when the client header `header: value` must not be forwarded to a request routed to row `upstream_id` as
/// `family` (core rule, plan 2026-11-08 S8: account-backend credentials stay on that row, other providers' off it).
#[pyfunction]
pub fn upstreams_credential_refused(upstream_id: &str, family: &str, header: &str, value: &str) -> bool {
    cc_policy::upstreams::client_credential_refused(upstream_id, family, header, value)
}

/// The request target sent to row `id` for the client's path (the core rule; `None`: no such row in force).
#[pyfunction]
pub fn upstreams_target(id: &str, path: &str) -> Option<String> {
    cc_policy::upstreams::target_of(id, path)
}

/// The state-key prefix for a request routed to `upstream_id` as `family` ("" keeps the pre-table keys).
#[pyfunction]
pub fn upstreams_state_scope(family: &str, upstream_id: &str, host: &str) -> String {
    cc_policy::upstreams::state_scope(family, upstream_id, host)
}

/// The bundled price of `model` for wire API `wire` as JSON `{"input","output","cached_input","cache_write"?}`, or
/// `None`: unpriced (never the default price). `wire` None: the family-blind lookup.
#[pyfunction]
#[pyo3(signature = (wire, model))]
pub fn price_lookup_wire(wire: Option<&str>, model: &str) -> Option<String> {
    use std::sync::OnceLock;
    static PRICES: OnceLock<Option<cc_rules::cost::Prices>> = OnceLock::new();
    let prices = PRICES.get_or_init(|| cc_rules::cost::Prices::from_json(cc_rules::cost::BUNDLED_PRICES).ok()).as_ref()?;
    let (p, _) = match wire {
        Some(_) => prices.lookup_wire(wire, model)?,
        None => prices.lookup_bounded(model)?,  // the legacy price_known: the same boundary rule, no family
    };
    let mut v = serde_json::json!({"input": p.input, "output": p.output, "cached_input": p.cached_input});
    if let Some(w) = p.cache_write {
        v["cache_write"] = serde_json::json!(w);
    }
    Some(v.to_string())
}

/// The provider a price-table key belongs to (`anthropic`, `openai`, `gemini`) or `None`.
#[pyfunction]
pub fn price_key_provider(key: &str) -> Option<&'static str> {
    cc_rules::cost::key_provider(key)
}

/// A per-upstream circuit breaker (`cc_proxy_core::circuit`); the caller passes the clock.
#[pyclass(name = "CircuitBreaker")]
pub struct PyCircuitBreaker {
    inner: std::sync::Mutex<cc_proxy_core::circuit::Breaker>,
}

#[pymethods]
impl PyCircuitBreaker {
    #[new]
    fn new(threshold: u32, open_s: f64) -> Self {
        PyCircuitBreaker { inner: std::sync::Mutex::new(cc_proxy_core::circuit::Breaker::new(threshold, open_s)) }
    }

    /// `("yes", 0.0)`, `("probe", token)` (pass the token to `release`) or `("no", retry_after_s)`.
    fn admit(&self, now: f64) -> (&'static str, f64) {
        use cc_proxy_core::circuit::Admit;
        let mut b = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        match b.admit(now) {
            Admit::Yes => ("yes", 0.0),
            Admit::Probe => ("probe", b.probe_token() as f64),
            Admit::No(r) => ("no", r),
        }
    }

    fn success(&self, now: f64) {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).success(now);
    }

    #[pyo3(signature = (now, token=None))]
    fn release(&self, now: f64, token: Option<f64>) {
        let mut b = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let t = token.map(|t| t as u64).unwrap_or_else(|| b.probe_token());
        b.release(now, t);
    }

    fn failure(&self, now: f64) {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).failure(now);
    }

    /// `closed`, `open` or `half_open`.
    fn state(&self, now: f64) -> &'static str {
        self.inner.lock().unwrap_or_else(|e| e.into_inner()).state(now)
    }
}

/// No table (tests).
#[pyfunction]
pub fn upstreams_reset() {
    cc_policy::upstreams::reset();
}

/// Adds the functions to the module.
/// The closed value lists and suggestions of an upstream row (`upstreams::field_options`), JSON text.
#[pyfunction]
pub fn upstreams_options() -> String {
    cc_policy::upstreams::field_options().to_string()
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(upstreams_options, m)?)?;
    m.add_function(wrap_pyfunction!(upstreams_load, m)?)?;
    m.add_function(wrap_pyfunction!(upstreams_load_file, m)?)?;
    m.add_function(wrap_pyfunction!(upstreams_route, m)?)?;
    m.add_function(wrap_pyfunction!(upstreams_effective, m)?)?;
    m.add_function(wrap_pyfunction!(upstreams_path_family, m)?)?;
    m.add_function(wrap_pyfunction!(upstreams_credential_mismatch, m)?)?;
    m.add_function(wrap_pyfunction!(upstreams_credential_refused, m)?)?;
    m.add_function(wrap_pyfunction!(upstreams_target, m)?)?;
    m.add_function(wrap_pyfunction!(upstreams_state_scope, m)?)?;
    m.add_function(wrap_pyfunction!(price_lookup_wire, m)?)?;
    m.add_function(wrap_pyfunction!(price_key_provider, m)?)?;
    m.add_class::<PyCircuitBreaker>()?;
    m.add_function(wrap_pyfunction!(upstreams_reset, m)?)?;
    Ok(())
}
