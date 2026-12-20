//! Node.js binding of governed handoffs (`cc-handoff-gov`): glue only. JSON text crosses the boundary and every
//! decision is made in Rust; `sdk/nodejs/handoff.js` turns the text into objects.
//!
//! Fail closed: every call runs under catch_unwind. A panic inside an import answers a block decision with reason
//! `engine_error` (never a release); a panic anywhere poisons the governor (its replay and blocked sets may be half
//! written), so every later import answers the same `engine_error` block and every other call throws `engine_error`.
//! Seal, compress and the state calls have no safe default, so they throw: the message starts with the refusal code
//! (`export_not_permitted: ...`). No call ever returns, logs or formats a key.
use cc_handoff_gov::{compress_item, BlockedEntry, Governor, GovernorConfig, HandoffPolicy, Item, PackageDraft, ReplayEntry};
use napi::bindgen_prelude::Buffer;
use napi::{Error, Result, Status};
use napi_derive::napi;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, Ordering};

/// Token for `HandoffGovernor.armTestPanic` (tests only: a call without it cannot arm the hook by accident).
const TEST_PANIC_TOKEN: &str = "cc-handoff-gov: panic on the next import (tests only)";

fn code_error(msg: impl Into<String>) -> Error {
    Error::new(Status::InvalidArg, msg.into())
}

fn engine_error() -> Error {
    Error::new(Status::GenericFailure, "engine_error".to_string())
}

fn parse<T: serde::de::DeserializeOwned>(json: &str, what: &str) -> Result<T> {
    // The serde message can quote the input; only the position is reported.
    serde_json::from_str(json)
        .map_err(|e| code_error(format!("invalid: {what} does not parse (line {}, column {})", e.line(), e.column())))
}

fn key32(b: &[u8], what: &str) -> Result<[u8; 32]> {
    b.try_into().map_err(|_| code_error(format!("invalid: {what} must be exactly 32 bytes")))
}

fn secs(now: i64) -> Result<u64> {
    u64::try_from(now).map_err(|_| code_error("invalid: now must not be negative"))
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

/// One project's handoff governor (`cc_handoff_gov::Governor`).
#[napi(js_name = "HandoffGovernor")]
pub struct NodeHandoffGovernor {
    inner: Governor,
    test_panic: AtomicBool,
    poisoned: AtomicBool,
}

impl NodeHandoffGovernor {
    /// One call that has no safe default: `engine_error` when poisoned or on a panic (which poisons).
    fn call<T>(&self, f: impl FnOnce(&Governor) -> Result<T>) -> Result<T> {
        if self.poisoned.load(Ordering::SeqCst) {
            return Err(engine_error());
        }
        catch_unwind(AssertUnwindSafe(|| f(&self.inner))).unwrap_or_else(|_| {
            self.poisoned.store(true, Ordering::SeqCst);
            Err(engine_error())
        })
    }

    fn json<T: serde::Serialize>(v: &T) -> Result<String> {
        serde_json::to_string(v).map_err(|_| engine_error())
    }
}

#[napi]
impl NodeHandoffGovernor {
    /// `new HandoffGovernor(configJson, key, policyJson?, vaultKey?, instanceNonce?)`: `configJson` is
    /// `{project, deployment, client?, provider?, roles?}`, `key` the 32-byte project key, `policyJson` null for the
    /// shipped default, `vaultKey` 32 bytes to tokenize PII instead of redacting it, `instanceNonce` 16 bytes unique
    /// to this instance (random bytes drawn here when omitted). Throws `invalid: ...` (never echoing a key).
    #[napi(constructor)]
    pub fn new(
        config_json: String,
        key: Buffer,
        policy_json: Option<String>,
        vault_key: Option<Buffer>,
        instance_nonce: Option<Buffer>,
    ) -> Result<Self> {
        let cfg: GovernorConfig = parse(&config_json, "handoff config")?;
        let policy = match policy_json {
            Some(p) => HandoffPolicy::load(&p).map_err(code_error)?,
            None => HandoffPolicy::default_policy(),
        };
        let key = key32(&key, "handoff key")?;
        let vault = vault_key.map(|v| key32(&v, "handoff vaultKey")).transpose()?;
        let nonce = match instance_nonce {
            Some(n) => <[u8; 16]>::try_from(&n[..]).map_err(|_| code_error("invalid: instanceNonce must be exactly 16 bytes"))?,
            None => fresh_nonce(),
        };
        let inner = catch_unwind(AssertUnwindSafe(|| Governor::new(cfg, &key, vault, policy, nonce)))
            .map_err(|_| engine_error())?
            .map_err(code_error)?;
        Ok(Self { inner, test_panic: AtomicBool::new(false), poisoned: AtomicBool::new(false) })
    }

    /// Seal a draft (JSON) at `now` (unix seconds): the package JSON. Throws with the refusal code first
    /// (`export_not_permitted: ...`).
    #[napi]
    pub fn seal(&self, draft_json: String, now: i64) -> Result<String> {
        let draft: PackageDraft = parse(&draft_json, "draft")?;
        let now = secs(now)?;
        self.call(|g| g.seal(draft, now).map_err(|e| code_error(e.to_string())).and_then(|p| Self::json(&p)))
    }

    /// Decide one import of `packageJson` by `recipient` at `now`: the decision JSON
    /// `{verdict, record, items, vault_entries}`. Never throws for a bad package (it is blocked and recorded); a
    /// panic, or a poisoned governor, answers a block decision with reason `engine_error`. Throws `engine_error` only
    /// when that fallback itself fails (nothing released either way).
    #[napi]
    pub fn import_package(&self, package_json: String, recipient: String, now: i64) -> Result<String> {
        let now = u64::try_from(now).unwrap_or(0);
        catch_unwind(AssertUnwindSafe(|| {
            let decision = if self.poisoned.load(Ordering::SeqCst) {
                self.inner.failure("engine_error", &recipient, now)
            } else {
                catch_unwind(AssertUnwindSafe(|| {
                    if self.test_panic.swap(false, Ordering::SeqCst) {
                        panic!("cc-handoff-gov: armed test panic");
                    }
                    self.inner.import(&package_json, &recipient, now)
                }))
                .unwrap_or_else(|_| {
                    self.poisoned.store(true, Ordering::SeqCst);
                    self.inner.failure("engine_error", &recipient, now)
                })
            };
            serde_json::to_string(&decision).ok()
        }))
        .ok()
        .flatten()
        .ok_or_else(|| {
            self.poisoned.store(true, Ordering::SeqCst);
            engine_error()
        })
    }

    /// Compress an item (JSON) at `level` (O0-O3, Os); the copy inherits every restriction. The item JSON; throws
    /// the code (`unknown_level`, `content_blocked`, ...).
    #[napi]
    pub fn compress_item(&self, item_json: String, level: String) -> Result<String> {
        let item: Item = parse(&item_json, "item")?;
        self.call(|_| compress_item(&item, &level).map_err(|e| code_error(e.code())).and_then(|c| Self::json(&c)))
    }

    /// `{"id", "version", "digest"}` of the policy in force (JSON).
    #[napi]
    pub fn policy_ref(&self) -> Result<String> {
        self.call(|g| Self::json(&g.policy().reference()))
    }

    /// The blocked set as JSON (ids and keyed digests only), for a host that persists it.
    #[napi]
    pub fn blocked(&self) -> Result<String> {
        self.call(|g| Self::json(&g.blocked()))
    }

    /// Low level: add a persisted blocked set back (hosts use `restoreFromRecords`). Throws for malformed JSON, an
    /// invalid entry or a set over the cap; nothing is restored then.
    #[napi]
    pub fn restore_blocked(&self, entries_json: String) -> Result<()> {
        let entries: Vec<BlockedEntry> = parse(&entries_json, "blocked entries")?;
        self.call(|g| g.restore_blocked(entries).map_err(code_error))
    }

    /// Empty the blocked set: an audited operator action (the host audits it).
    #[napi]
    pub fn clear_blocked(&self) -> Result<()> {
        self.call(|g| {
            g.clear_blocked();
            Ok(())
        })
    }

    /// The replay set as JSON (`[{package_id, recipient, expires_at}]`), for a host that persists it.
    #[napi]
    pub fn replayed(&self) -> Result<String> {
        self.call(|g| Self::json(&g.replayed()))
    }

    /// Low level: add persisted replay entries back; entries expired at `now` are ignored. Throws for malformed
    /// JSON, an invalid entry or a set over the cap.
    #[napi]
    pub fn restore_replayed(&self, entries_json: String, now: i64) -> Result<()> {
        let entries: Vec<ReplayEntry> = parse(&entries_json, "replay entries")?;
        let now = secs(now)?;
        self.call(|g| g.restore_replayed(entries, now).map_err(code_error))
    }

    /// Rebuild the replay and blocked sets from stored decision records (a JSON array); `seqFloor` is the total
    /// number of decisions the host ever stored for this project. The summary JSON
    /// `{records, replay_entries, blocked_entries, clamped_replay}`. Throws if anything is invalid; nothing is
    /// restored then.
    #[napi]
    pub fn restore_from_records(&self, records_json: String, now: i64, seq_floor: i64) -> Result<String> {
        let now = secs(now)?;
        let floor = u64::try_from(seq_floor).map_err(|_| code_error("invalid: seqFloor must not be negative"))?;
        self.call(|g| g.restore_from_records(&records_json, now, floor).map_err(code_error).and_then(|s| Self::json(&s)))
    }

    /// Tests only (needs env `CC_HANDOFF_TEST_HOOKS=1` and the exact token): the next `importPackage` panics inside
    /// its shield.
    #[napi]
    pub fn arm_test_panic(&self, token: String) -> Result<()> {
        if std::env::var("CC_HANDOFF_TEST_HOOKS").as_deref() != Ok("1") {
            return Err(code_error("test hooks are disabled (set CC_HANDOFF_TEST_HOOKS=1)"));
        }
        if token != TEST_PANIC_TOKEN {
            return Err(code_error("not a test"));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }
}

/// The token `armTestPanic` needs (tests only).
#[napi]
pub fn handoff_test_panic_token() -> String {
    TEST_PANIC_TOKEN.to_string()
}
