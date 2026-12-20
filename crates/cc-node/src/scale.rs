//! Node.js binding of the scale-out decisions (`cc_scale`, C3 R3 SO6-SO9, SO13, SO15): glue only, for conformance
//! (no Node host uses them yet). The same surface as the Python binding (`crates/cc-python/src/scale.rs`): JSON text
//! through `cc_scale::json`, an invalid input throws the fixed `cc_scale::Error` code (never the input).
use cc_scale::{gauge, json as sj, window};
use napi::{Error, Result, Status};
use napi_derive::napi;

fn err(e: cc_scale::Error) -> Error {
    Error::new(Status::InvalidArg, e.code().to_string())
}

/// One replica's windowed counters (`cc_scale::window::Book`), exported as `ScaleWindowBook`.
#[napi(js_name = "ScaleWindowBook")]
pub struct NodeScaleWindowBook {
    inner: window::Book,
}

#[napi]
impl NodeScaleWindowBook {
    /// An empty book, never read.
    #[napi(constructor)]
    #[allow(clippy::new_without_default)]
    pub fn new() -> Self {
        NodeScaleWindowBook { inner: window::Book::new() }
    }

    /// Counts one request if it fits `limit` (negative: 0): null when admitted, else the seconds to the window end.
    #[napi]
    pub fn hit(&self, scope: String, key: String, limit: i64, now: f64) -> Option<u32> {
        self.inner.hit(&scope, &key, sj::limit_of(limit), now).retry_after()
    }

    /// Counts one request of `member` of `group` (key `<group>|<member>`, at most 64 members per group, the least
    /// recently hit evicted): null when admitted, else the seconds to the window end.
    #[napi]
    pub fn hit_in(&self, scope: String, group: String, member: String, limit: i64, now: f64) -> Option<u32> {
        self.inner.hit_in(&scope, &group, &member, sj::limit_of(limit), now).retry_after()
    }

    /// What a hit would compare, without counting: JSON `{count, limit, mode}`. Throws on an invalid input.
    #[napi]
    pub fn view(&self, scope: String, key: String, limit: i64, now: f64) -> Result<String> {
        self.inner.view(&scope, &key, sj::limit_of(limit), now).map(|v| sj::view_text(&v)).map_err(err)
    }

    /// The unflushed deltas for a flush, JSON `[{scope, key, window_start, delta}]`.
    #[napi]
    pub fn take_deltas(&self) -> String {
        sj::window_take_deltas(&self.inner)
    }

    /// Puts deltas back after a failed flush. Throws (nothing changes) on an invalid row.
    #[napi]
    pub fn restore_deltas(&self, deltas_json: String) -> Result<()> {
        sj::window_restore_deltas(&self.inner, &deltas_json).map_err(err)
    }

    /// Replaces the shared totals with the read `{live, totals: [...]}` at `read_at`. Throws on an invalid read.
    #[napi]
    pub fn set_shared(&self, shared_json: String, read_at: f64) -> Result<()> {
        sj::window_set_shared(&self.inner, &shared_json, read_at).map_err(err)
    }

    /// JSON `{mode, age_s, live, keys, unflushed}`.
    #[napi]
    pub fn status(&self, now: f64) -> String {
        self.inner.status(now).to_string()
    }
}

/// One replica's gauges (`cc_scale::gauge::Book`), exported as `ScaleGaugeBook`.
#[napi(js_name = "ScaleGaugeBook")]
pub struct NodeScaleGaugeBook {
    inner: gauge::Book,
}

#[napi]
impl NodeScaleGaugeBook {
    /// An empty book, never read.
    #[napi(constructor)]
    #[allow(clippy::new_without_default)]
    pub fn new() -> Self {
        NodeScaleGaugeBook { inner: gauge::Book::new() }
    }

    /// Raises this replica's level by one if it fits `limit` (null: always): null when admitted, else 1 (seconds).
    #[napi]
    pub fn enter(&self, scope: String, key: String, limit: Option<i64>, now: f64) -> Option<u32> {
        self.inner.enter(&scope, &key, limit.map(sj::limit_of), now).retry_after()
    }

    /// Lowers this replica's level by one; false when it was already 0 or unknown.
    #[napi]
    pub fn leave(&self, scope: String, key: String) -> bool {
        self.inner.leave(&scope, &key)
    }

    /// This replica's levels for the tick's upsert, JSON `[{scope, key, value}]`.
    #[napi]
    pub fn current(&self) -> String {
        sj::gauge_current(&self.inner)
    }

    /// What an enter would compare, without entering: JSON `{count, limit, mode}`. Throws on an invalid input.
    #[napi]
    pub fn view(&self, scope: String, key: String, limit: i64, now: f64) -> Result<String> {
        self.inner.view(&scope, &key, sj::limit_of(limit), now).map(|v| sj::view_text(&v)).map_err(err)
    }

    /// Replaces the other live replicas' totals with the read `{replica, live, rows}` at `read_at`. Throws on an
    /// invalid read.
    #[napi]
    pub fn set_shared(&self, shared_json: String, read_at: f64) -> Result<()> {
        sj::gauge_set_shared(&self.inner, &shared_json, read_at).map_err(err)
    }

    /// JSON `{mode, age_s, live, keys, level}`.
    #[napi]
    pub fn status(&self, now: f64) -> String {
        self.inner.status(now).to_string()
    }
}

/// The snapshot freshness gate: JSON inputs → JSON `{action, stale}`. Throws on an invalid input (the host denies).
#[napi]
pub fn scale_freshness(inputs_json: String) -> Result<String> {
    sj::freshness(&inputs_json).map_err(err)
}

/// The single-use outcome (`admit`, `replay`, `unavailable`) for a local hit and the shared insert's outcome.
#[napi]
pub fn scale_single_use_decide(local_hit: bool, shared: String) -> Result<String> {
    sj::single_use_decide(local_hit, &shared).map(str::to_string).map_err(err)
}

/// The stored digest (32 hex) of a single-use value of `kind` under the 64-hex single-use key.
#[napi]
pub fn scale_single_use_digest(key_hex: String, kind: String, value: String) -> Result<String> {
    sj::single_use_digest(&key_hex, &kind, &value).map_err(err)
}

/// The single-use key (64 hex) derived from the 64-hex checkpoint key.
#[napi]
pub fn scale_single_use_derive_key(checkpoint_key_hex: String) -> Result<String> {
    sj::single_use_derive_key(&checkpoint_key_hex).map_err(err)
}

/// The single-use key's 8-hex fingerprint.
#[napi]
pub fn scale_single_use_fingerprint(key_hex: String) -> Result<String> {
    sj::single_use_fingerprint(&key_hex).map_err(err)
}

/// The keyed conversation id (16 hex) a shared-mode trace row carries, by workspace (SO24), under a 64-hex key.
#[napi]
pub fn scale_conversation_digest(key_hex: String, workspace: String, conversation: String) -> Result<String> {
    sj::conversation_digest(&key_hex, &workspace, &conversation).map_err(err)
}

/// The quota facts JSON `{workspace_requests_per_min, workspace_active_streams}` (negative totals: 0).
#[napi]
pub fn scale_quota_facts(window_total: i64, gauge_total: i64) -> String {
    sj::quota_facts(window_total, gauge_total)
}

/// The quota check: facts and limits JSON → `{"decision": "allow"}` or `{"decision": "over", "quota",
/// "retry_after"}`. Throws on an invalid input.
#[napi]
pub fn scale_quota_check(facts_json: String, limits_json: String, streaming: bool, now: f64) -> Result<String> {
    sj::quota_check(&facts_json, &limits_json, streaming, now).map_err(err)
}
