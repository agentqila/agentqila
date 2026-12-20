//! Python binding for governed handoffs (cc-handoff-gov): glue only. JSON strings cross the boundary and every
//! decision is made in Rust.
//!
//! Fail closed: a panic inside an import becomes a block decision with reason `engine_error` (never a release, never
//! a `PanicException`, which is a `BaseException` that passes `except Exception`). Seal, compress and the state
//! calls have no safe default, so a panic there raises `RuntimeError`. A panic anywhere poisons the governor (its
//! replay and blocked sets may be half written): every later import is the same `engine_error` block and every
//! other call raises `RuntimeError`, as in the Node binding. The GIL is released only around Rust-owned
//! data: every Python-borrowed argument is parsed or copied before `detach`.

// pyo3 0.22's #[pymethods] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use cc_handoff_gov::{compress_item, BlockedEntry, Governor, GovernorConfig, HandoffPolicy, Item, PackageDraft, ReplayEntry};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, Ordering};

/// Token for `HandoffGovernor._arm_test_panic` (tests only: a call without it cannot arm the hook by accident).
pub const TEST_PANIC_TOKEN: &str = "cc-handoff-gov: panic on the next import (tests only)";

fn key32(b: &[u8], what: &str) -> PyResult<[u8; 32]> {
    b.try_into().map_err(|_| PyValueError::new_err(format!("{what} must be exactly 32 bytes")))
}

fn parse<T: serde::de::DeserializeOwned>(json: &str, what: &str) -> PyResult<T> {
    // The serde message can quote the input; only the position is reported.
    serde_json::from_str(json).map_err(|e| PyValueError::new_err(format!("invalid: {what} does not parse (line {}, column {})", e.line(), e.column())))
}

fn panicked() -> PyErr {
    PyRuntimeError::new_err("cc-handoff-gov panic")
}

/// One project's handoff governor (`cc_handoff_gov::Governor`).
#[pyclass(name = "HandoffGovernor", module = "context_compiler._core", frozen)]
pub struct PyHandoffGovernor {
    inner: Governor,
    test_panic: AtomicBool,
    poisoned: AtomicBool,
}

impl PyHandoffGovernor {
    /// One call that has no safe default: RuntimeError when poisoned or on a panic (which poisons).
    fn call<T>(&self, f: impl FnOnce(&Governor) -> T) -> PyResult<T> {
        if self.poisoned.load(Ordering::SeqCst) {
            return Err(panicked());
        }
        catch_unwind(AssertUnwindSafe(|| f(&self.inner))).map_err(|_| {
            self.poisoned.store(true, Ordering::SeqCst);
            panicked()
        })
    }
}

/// 16 process-random bytes from std alone (each `RandomState` is seeded by the OS), for a caller that gave none.
fn fresh_nonce() -> [u8; 16] {
    use std::hash::{BuildHasher, Hasher};
    let mut out = [0u8; 16];
    for chunk in out.chunks_mut(8) {
        chunk.copy_from_slice(&std::collections::hash_map::RandomState::new().build_hasher().finish().to_le_bytes());
    }
    out
}

#[pymethods]
impl PyHandoffGovernor {
    /// `config_json`: {project, deployment, client?, provider?, roles?}; `key`: the 32-byte project key;
    /// `policy_json`: None for the shipped default; `vault_key`: 32 bytes to tokenize PII instead of redacting it;
    /// `instance_nonce`: 16 bytes unique to this instance (random bytes drawn here when omitted).
    #[new]
    #[pyo3(signature = (config_json, key, policy_json=None, vault_key=None, instance_nonce=None))]
    fn new(config_json: &str, key: &[u8], policy_json: Option<&str>, vault_key: Option<&[u8]>, instance_nonce: Option<&[u8]>) -> PyResult<Self> {
        let cfg: GovernorConfig = parse(config_json, "handoff config")?;
        let policy = match policy_json {
            Some(p) => HandoffPolicy::load(p).map_err(PyValueError::new_err)?,
            None => HandoffPolicy::default_policy(),
        };
        let key = key32(key, "handoff key")?;
        let vault = vault_key.map(|v| key32(v, "handoff vault_key")).transpose()?;
        let nonce = match instance_nonce {
            Some(n) => <[u8; 16]>::try_from(n).map_err(|_| PyValueError::new_err("instance_nonce must be exactly 16 bytes"))?,
            None => fresh_nonce(),
        };
        let inner = Governor::new(cfg, &key, vault, policy, nonce).map_err(PyValueError::new_err)?;
        Ok(Self { inner, test_panic: AtomicBool::new(false), poisoned: AtomicBool::new(false) })
    }

    /// Seal a draft (JSON) at `now` (unix seconds). Returns the package JSON. Raises ValueError whose message starts
    /// with the refusal code (`export_not_permitted: ...`).
    fn seal(&self, py: Python<'_>, draft_json: &str, now: u64) -> PyResult<String> {
        let draft: PackageDraft = parse(draft_json, "draft")?;
        py.detach(|| self.call(|g| g.seal(draft, now)))?
            .map(|p| serde_json::to_string(&p).expect("a package serializes"))
            .map_err(|e| PyValueError::new_err(e.to_string()))
    }

    /// Decide one import of `package_json` by `recipient` at `now`. Returns the decision JSON
    /// `{verdict, record, items, vault_entries}`. A panic in the import, or a poisoned governor, answers a block
    /// decision; only a panic of that fallback itself raises RuntimeError.
    fn import_package(&self, py: Python<'_>, package_json: &str, recipient: &str, now: u64) -> PyResult<String> {
        // The failure decision and the serialization are inside the shield too. Only a panic of the failure path
        // itself reaches the RuntimeError below, which is still fail closed: no decision, nothing released.
        py.detach(|| {
            catch_unwind(AssertUnwindSafe(|| {
                let decision = if self.poisoned.load(Ordering::SeqCst) {
                    self.inner.failure("engine_error", recipient, now)
                } else {
                    catch_unwind(AssertUnwindSafe(|| {
                        if self.test_panic.swap(false, Ordering::SeqCst) {
                            panic!("cc-handoff-gov: armed test panic");
                        }
                        self.inner.import(package_json, recipient, now)
                    }))
                    .unwrap_or_else(|_| {
                        self.poisoned.store(true, Ordering::SeqCst);
                        self.inner.failure("engine_error", recipient, now)
                    })
                };
                serde_json::to_string(&decision).expect("a decision serializes")
            }))
        })
        .map_err(|_| {
            self.poisoned.store(true, Ordering::SeqCst);
            panicked()
        })
    }

    /// Compress an item (JSON) at `level` (O0-O3, Os). The copy inherits every restriction. Returns the item JSON.
    fn compress_item(&self, py: Python<'_>, item_json: &str, level: &str) -> PyResult<String> {
        let item: Item = parse(item_json, "item")?;
        py.detach(|| self.call(|_| compress_item(&item, level)))?
            .map(|c| serde_json::to_string(&c).expect("an item serializes"))
            .map_err(|e| PyValueError::new_err(e.code()))
    }

    /// `{"id", "version", "digest"}` of the policy in force.
    fn policy_ref(&self) -> PyResult<String> {
        self.call(|g| serde_json::to_string(&g.policy().reference()).expect("a policy ref serializes"))
    }

    /// The blocked set as JSON (ids and keyed digests only), for a host that persists it.
    fn blocked(&self) -> PyResult<String> {
        self.call(|g| serde_json::to_string(&g.blocked()).expect("entries serialize"))
    }

    /// Low level: add a persisted blocked set back. Hosts use `restore_from_records`. Raises ValueError for
    /// malformed JSON, an invalid entry or a set over the cap; nothing is restored then.
    fn restore_blocked(&self, entries_json: &str) -> PyResult<()> {
        let entries: Vec<BlockedEntry> = parse(entries_json, "blocked entries")?;
        self.call(|g| g.restore_blocked(entries))?.map_err(PyValueError::new_err)
    }

    /// Empty the blocked set. This removes the guarantee that blocked content never comes back. It is an operator
    /// action (for example after the set filled and someone reviewed it), and the host must audit it.
    fn clear_blocked(&self) -> PyResult<()> {
        self.call(|g| g.clear_blocked())
    }

    /// The replay set as JSON (`[{package_id, recipient, expires_at}]`), for a host that persists it.
    fn replayed(&self) -> PyResult<String> {
        self.call(|g| serde_json::to_string(&g.replayed()).expect("entries serialize"))
    }

    /// Low level: add persisted replay entries back; entries expired at `now` are ignored. Hosts use
    /// `restore_from_records`. Raises ValueError for malformed JSON, an invalid entry or a set over the cap.
    fn restore_replayed(&self, entries_json: &str, now: u64) -> PyResult<()> {
        let entries: Vec<ReplayEntry> = parse(entries_json, "replay entries")?;
        self.call(|g| g.restore_replayed(entries, now))?.map_err(PyValueError::new_err)
    }

    /// Rebuild the replay and blocked sets from stored decision records (a JSON array). `seq_floor` must be the
    /// total number of decisions the host ever stored for this project. Returns the summary JSON
    /// `{records, replay_entries, blocked_entries, clamped_replay}`. Raises ValueError if anything is invalid; nothing is restored then.
    fn restore_from_records(&self, records_json: &str, now: u64, seq_floor: u64) -> PyResult<String> {
        let summary = self.call(|g| g.restore_from_records(records_json, now, seq_floor))?
            .map_err(PyValueError::new_err)?;
        Ok(serde_json::to_string(&summary).expect("a summary serializes"))
    }

    /// Tests only (needs env `CC_HANDOFF_TEST_HOOKS=1`): the next `import_package` panics inside its shield.
    fn _arm_test_panic(&self, token: &str) -> PyResult<()> {
        if std::env::var("CC_HANDOFF_TEST_HOOKS").as_deref() != Ok("1") {
            return Err(PyRuntimeError::new_err("test hooks are disabled (set CC_HANDOFF_TEST_HOOKS=1)"));
        }
        if token != TEST_PANIC_TOKEN {
            return Err(PyValueError::new_err("wrong token"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }
}

/// Add the class and the test token to `_core`.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyHandoffGovernor>()?;
    m.add("HANDOFF_TEST_PANIC_TOKEN", TEST_PANIC_TOKEN)?;
    Ok(())
}
