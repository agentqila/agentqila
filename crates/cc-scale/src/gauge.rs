//! Shared gauges: concurrency levels summed over live replicas (SO7) with the store-down local share (SO8).
//!
//! Each replica keeps its own current level per `(scope, key)` ([`Book::enter`] / [`Book::leave`]) and upserts it
//! every tick ([`Book::current`]; a zero level deletes the row). The read returns every replica's row with the live
//! replica list ([`Book::set_shared`]); a decision admits when
//! `others_live + own_current + 1 ≤ limit`, where `others_live` sums the rows of the **other live** replicas — the
//! same as SO7's `(shared_total − own_last_flushed) + own_current`, and a crashed replica's streams stop counting
//! as soon as it leaves the live list. When the read is older than [`crate::STALE_S`] the book decides on its own
//! level against `limit ÷ max(1, live)`; before any read it decides on its own level against the full limit.
//!
//! A [`Book::view`] of a key this replica does not hold starts watching it: the key is kept at level 0 (so the tick
//! reads its rows) until [`WATCH_S`] seconds pass without a view, so a replica that only checks a key (a quota
//! before its first stream) still sees the other replicas' levels from the next read on.
use crate::{check_name, check_replica, finite_now, local_share, mode_at, Error, Hit, Mode, View, MAX_KEYS};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::{Mutex, MutexGuard};

/// A refused gauge entry retries after this many seconds (a stream slot frees at an unknown time).
pub const RETRY_S: u32 = 1;
/// A viewed key at level 0 stays held (read by the tick) until this many seconds pass without a view.
pub const WATCH_S: f64 = 60.0;

type Name = (String, String);

/// One level of this replica, for the tick's upsert (a zero level means: delete the row).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Level {
    /// Gauge scope (`ws_streams`, `guard_subagents`).
    pub scope: String,
    /// Gauge key.
    pub key: String,
    /// This replica's current level.
    pub value: u64,
}

/// One replica's row of the shared read.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Row {
    /// Gauge scope.
    pub scope: String,
    /// Gauge key.
    pub key: String,
    /// The replica that wrote the row.
    pub replica: String,
    /// Its level at its last tick.
    pub value: u64,
}

/// The shared read handed to [`Book::set_shared`].
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Shared {
    /// This replica's id (its own rows are replaced by its current level).
    pub replica: String,
    /// The live replicas at the read (heartbeat within 5 s); rows of any other replica are not counted.
    pub live: Vec<String>,
    /// The rows of the keys this replica holds, every replica's (dead ones included; they are filtered here).
    pub rows: Vec<Row>,
}

#[derive(Default)]
struct Inner {
    /// This replica's current level per held key (zero levels stay until a read shows no own row for them).
    levels: BTreeMap<Name, u64>,
    /// The sum of the other live replicas' rows at the last read.
    others: HashMap<Name, u64>,
    /// Keys whose own row the last read showed with a non-zero value.
    own_rows: HashSet<Name>,
    read_at: Option<f64>,
    /// Live replicas at the last read (this replica included).
    live: u32,
    /// Keys a view asked about, with the time of the latest view (kept at level 0 while watched).
    watched: HashMap<Name, f64>,
}

impl Inner {
    fn view(&self, name: &Name, limit: u64, now: f64) -> View {
        let own = self.levels.get(name).copied().unwrap_or(0);
        let mode = mode_at(self.read_at, now);
        match mode {
            Mode::Local => View { count: own, limit, mode },
            Mode::Degraded => View { count: own, limit: local_share(limit, self.live), mode },
            Mode::Shared => {
                View { count: self.others.get(name).copied().unwrap_or(0).saturating_add(own), limit, mode }
            }
        }
    }
}

/// One replica's gauges. `Send + Sync` behind one `Mutex`; a poisoned lock is recovered.
#[derive(Default)]
pub struct Book {
    inner: Mutex<Inner>,
}

impl Book {
    /// An empty book, never read (local mode until the first [`Book::set_shared`]).
    pub fn new() -> Self {
        Self::default()
    }

    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Raises this replica's level of `(scope, key)` by one if it fits: with `limit` `None` always (the host only
    /// tracks the level), else when the [`View`] admits. A time that is not finite, an invalid name or a book full
    /// of keys refuses ([`RETRY_S`]).
    pub fn enter(&self, scope: &str, key: &str, limit: Option<u64>, now: f64) -> Hit {
        const NO: Hit = Hit::Refuse { retry_after: RETRY_S };
        let Some(now) = finite_now(now) else { return NO };
        if check_name(scope, key).is_err() {
            return NO;
        }
        let name = (scope.to_string(), key.to_string());
        let mut g = self.lock();
        if !g.levels.contains_key(&name) && g.levels.len() >= MAX_KEYS {
            let Inner { levels, own_rows, .. } = &mut *g;
            levels.retain(|k, v| *v > 0 || own_rows.contains(k));
            if g.levels.len() >= MAX_KEYS {
                return NO;
            }
        }
        if let Some(limit) = limit {
            if !g.view(&name, limit, now).admits() {
                return NO;
            }
        }
        let v = g.levels.entry(name).or_insert(0);
        *v = v.saturating_add(1);
        Hit::Admit
    }

    /// Lowers this replica's level of `(scope, key)` by one; `false` (no change) when it is already 0, unknown or
    /// the name is invalid. The key stays (at 0) until a read shows its own row gone, so the tick deletes the row.
    pub fn leave(&self, scope: &str, key: &str) -> bool {
        if check_name(scope, key).is_err() {
            return false;
        }
        let mut g = self.lock();
        match g.levels.get_mut(&(scope.to_string(), key.to_string())) {
            Some(v) if *v > 0 => {
                *v -= 1;
                true
            }
            _ => false,
        }
    }

    /// This replica's levels for the tick's upsert, sorted by `(scope, key)`, zero levels included (delete the row).
    pub fn current(&self) -> Vec<Level> {
        self.lock()
            .levels
            .iter()
            .map(|((scope, key), v)| Level { scope: scope.clone(), key: key.clone(), value: *v })
            .collect()
    }

    /// What an [`Book::enter`] of `(scope, key)` at `now` would compare against `limit`, without entering. The key
    /// is watched from now on (held at level 0 for [`WATCH_S`] seconds after the latest view; not when the book is
    /// full of keys).
    pub fn view(&self, scope: &str, key: &str, limit: u64, now: f64) -> Result<View, Error> {
        let now = finite_now(now).ok_or(Error::BadTime)?;
        check_name(scope, key)?;
        let name = (scope.to_string(), key.to_string());
        let mut g = self.lock();
        if g.levels.contains_key(&name) || g.levels.len() < MAX_KEYS {
            g.levels.entry(name.clone()).or_insert(0);
            g.watched.insert(name.clone(), now);
        }
        Ok(g.view(&name, limit, now))
    }

    /// Replaces the other live replicas' totals with a read at `read_at`; rows of replicas not in `live` and of keys
    /// this book does not hold are not counted, and zero-level keys whose own row is gone are forgotten. An invalid
    /// row, id or time rejects the whole read (the previous one stays and ages into the local share).
    pub fn set_shared(&self, shared: &Shared, read_at: f64) -> Result<(), Error> {
        let read_at = finite_now(read_at).ok_or(Error::BadTime)?;
        check_replica(&shared.replica)?;
        let mut live: HashSet<&str> = HashSet::with_capacity(shared.live.len() + 1);
        for id in &shared.live {
            check_replica(id)?;
            live.insert(id);
        }
        for r in &shared.rows {
            check_name(&r.scope, &r.key)?;
            check_replica(&r.replica)?;
        }
        live.insert(&shared.replica);
        let mut g = self.lock();
        let mut others: HashMap<Name, u64> = HashMap::new();
        let mut own_rows = HashSet::new();
        for r in &shared.rows {
            let name = (r.scope.clone(), r.key.clone());
            if !g.levels.contains_key(&name) {
                continue;
            }
            if r.replica == shared.replica {
                if r.value > 0 {
                    own_rows.insert(name);
                }
            } else if live.contains(r.replica.as_str()) {
                let e = others.entry(name).or_insert(0);
                *e = e.saturating_add(r.value);
            }
        }
        let Inner { levels, watched, .. } = &mut *g;
        watched.retain(|_, t| read_at - *t <= WATCH_S);
        levels.retain(|k, v| *v > 0 || own_rows.contains(k) || watched.contains_key(k));
        g.others = others;
        g.own_rows = own_rows;
        g.read_at = Some(read_at);
        g.live = u32::try_from(live.len()).unwrap_or(u32::MAX);
        Ok(())
    }

    /// The book's state at `now`: `{mode, age_s, live, keys, level}` (`level`: the sum of this replica's levels).
    pub fn status(&self, now: f64) -> serde_json::Value {
        let g = self.lock();
        let (mode, age) = match finite_now(now) {
            Some(now) => (mode_at(g.read_at, now), g.read_at.map(|t| (now - t).max(0.0))),
            None => (if g.read_at.is_some() { Mode::Degraded } else { Mode::Local }, None),
        };
        let level = g.levels.values().fold(0u64, |a, v| a.saturating_add(*v));
        json!({"mode": mode, "age_s": age, "live": g.live, "keys": g.levels.len(), "level": level})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invalid_inputs_refuse_without_panicking() {
        let b = Book::new();
        assert_eq!(b.enter("s", "k", Some(5), f64::NAN), Hit::Refuse { retry_after: 1 });
        assert_eq!(b.enter("", "k", None, 0.0), Hit::Refuse { retry_after: 1 });
        assert!(!b.leave("s", "k"));
        assert_eq!(b.enter("s", "k", Some(0), 0.0), Hit::Refuse { retry_after: 1 });
        assert_eq!(b.enter("s", "k", None, 0.0), Hit::Admit);
        assert!(b.leave("s", "k"));
        assert!(!b.leave("s", "k"));
    }
}
