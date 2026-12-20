//! Shared windowed counters: rates per fixed 60 s window (SO6) with the store-down local share (SO8).
//!
//! Each replica counts its admitted requests per `(scope, key, window)`. The host flushes the unflushed counts
//! ([`Book::take_deltas`]) into its own rows, reads the totals summed over replicas in the same transaction and hands
//! them back ([`Book::set_shared`]). A decision admits when `shared + pending + unflushed + 1 ≤ limit`, where
//! `pending` are counts taken for a flush whose read has not come back yet (so the count never dips between the
//! flush and the read). When the last read is older than [`crate::STALE_S`], the book decides on its local counts
//! against `limit ÷ max(1, live replicas at that read)`; before any read (no shared store) it counts locally against
//! the full limit, exactly as `runtime_api.RateLimiter` did.
//!
//! Bounded: at most [`crate::MAX_KEYS`] keys (windows of past minutes are dropped first; a book full of current
//! windows refuses a new key for [`WINDOW_S`] seconds, as the Python limiter did), and every per-window map forgets
//! windows older than [`RETAIN_S`]. Only admitted requests are counted (a refused request never fits later in the
//! same window, so the decisions equal counting every request).
//!
//! Members of a group ([`Book::hit_in`], e.g. the hosts of one credential) are keys `<group>|<member>` with at most
//! [`MAX_MEMBERS`] per `(scope, group)`, the least recently hit evicted with its window, so a group rotating member
//! ids only ever limits itself and never fills the book.
use crate::{check_name, finite_now, local_share, mode_at, Error, Hit, Mode, View, MAX_KEYS};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::sync::{Mutex, MutexGuard};

/// The window length in seconds; windows are aligned to the minute.
pub const WINDOW_S: i64 = 60;
/// Unflushed, pending and shared counts of windows older than this many seconds are dropped (the store's retention).
pub const RETAIN_S: i64 = 600;
/// Members kept per `(scope, group)` by [`Book::hit_in`]; the least recently hit is evicted (its window with it).
pub const MAX_MEMBERS: usize = 64;

type Name = (String, String);
type WinKey = (String, String, i64);

/// The minute index of a (finite, clamped) time.
fn minute_of(now: f64) -> i64 {
    (now / WINDOW_S as f64).floor() as i64
}

/// Seconds until the end of minute `m`, at least 1.
fn retry_after(now: f64, m: i64) -> u32 {
    let left = ((m + 1) * WINDOW_S) as f64 - now;
    (left.floor() as i64).clamp(1, WINDOW_S) as u32
}

/// One flushed or restored delta: `(scope, key, window_start)` gained `delta` admitted requests here.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Delta {
    /// Counter scope (`ws_rpm`, `rt_route`, `guard_rpm`).
    pub scope: String,
    /// Counter key.
    pub key: String,
    /// The window's start in seconds since the epoch (a multiple of [`WINDOW_S`]).
    pub window_start: i64,
    /// Requests admitted on this replica in that window since the last flush.
    pub delta: u64,
}

/// One summed total of the shared read.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Total {
    /// Counter scope.
    pub scope: String,
    /// Counter key.
    pub key: String,
    /// The window's start in seconds since the epoch (a multiple of [`WINDOW_S`]).
    pub window_start: i64,
    /// The sum over every replica's row for that window (this replica's flushed rows included).
    pub total: u64,
}

/// The shared read handed to [`Book::set_shared`].
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Shared {
    /// Live replicas at the read (heartbeat within 5 s), for the local share when the read goes stale.
    pub live: u32,
    /// The totals of the keys this replica holds; a held key with no row reads as 0.
    pub totals: Vec<Total>,
}

fn window_minute(start: i64) -> Result<i64, Error> {
    if start < 0 || start % WINDOW_S != 0 {
        return Err(Error::BadWindow);
    }
    Ok(start / WINDOW_S)
}

#[derive(Debug, Clone, Copy)]
struct Win {
    minute: i64,
    local: u64,
}

#[derive(Default)]
struct Inner {
    /// The current window per held key and the requests admitted here in it.
    wins: HashMap<Name, Win>,
    /// The last read's totals per window.
    shared: HashMap<WinKey, u64>,
    /// When the last read happened (`None`: never).
    read_at: Option<f64>,
    /// Live replicas at the last read.
    live: u32,
    /// Unflushed admitted counts (sorted, so a flush is deterministic).
    unflushed: BTreeMap<WinKey, u64>,
    /// Counts taken for a flush whose read has not come back yet.
    pending: HashMap<WinKey, u64>,
    /// Pending counts a read already absorbed since the last take: taken back out of the totals if the same deltas
    /// are restored (the flush transaction failed after its read), so nothing is counted twice.
    absorbed: HashMap<WinKey, u64>,
    /// The newest minute seen, to drop windows older than the retention once per minute.
    last_minute: i64,
    /// Members per `(scope, group)` of [`Book::hit_in`], least recently hit first.
    groups: HashMap<Name, VecDeque<String>>,
}

fn get(m: &HashMap<WinKey, u64>, k: &WinKey) -> u64 {
    m.get(k).copied().unwrap_or(0)
}

impl Inner {
    fn prune(&mut self, m: i64) {
        if m <= self.last_minute {
            return;
        }
        self.last_minute = m;
        let cutoff = m - RETAIN_S / WINDOW_S;
        self.unflushed.retain(|k, _| k.2 >= cutoff);
        self.pending.retain(|k, _| k.2 >= cutoff);
        self.absorbed.retain(|k, _| k.2 >= cutoff);
        self.shared.retain(|k, _| k.2 >= cutoff);
        self.wins.retain(|_, w| w.minute >= cutoff);
    }

    fn view(&self, name: &Name, m: i64, limit: u64, now: f64) -> View {
        let local = self.wins.get(name).filter(|w| w.minute == m).map_or(0, |w| w.local);
        let mode = mode_at(self.read_at, now);
        match mode {
            Mode::Local => View { count: local, limit, mode },
            Mode::Degraded => View { count: local, limit: local_share(limit, self.live), mode },
            Mode::Shared => {
                let k = (name.0.clone(), name.1.clone(), m);
                let seen = get(&self.shared, &k)
                    .saturating_add(get(&self.pending, &k))
                    .saturating_add(self.unflushed.get(&k).copied().unwrap_or(0));
                View { count: seen.max(local), limit, mode }
            }
        }
    }
}

const FULL: Hit = Hit::Refuse { retry_after: WINDOW_S as u32 };

/// One replica's windowed counters. `Send + Sync` behind one `Mutex`; a poisoned lock is recovered (every update
/// leaves the maps consistent).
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

    /// Counts one request of `(scope, key)` at `now` (seconds since the epoch) if it fits `limit` in the current
    /// window: [`Hit::Admit`] (counted) or [`Hit::Refuse`] with the seconds to the window's end. A time that is not
    /// finite, an invalid name, or a book full of current windows refuses for [`WINDOW_S`] seconds.
    pub fn hit(&self, scope: &str, key: &str, limit: u64, now: f64) -> Hit {
        let Some(now) = finite_now(now) else { return FULL };
        if check_name(scope, key).is_err() {
            return FULL;
        }
        let m = minute_of(now);
        let mut g = self.lock();
        g.prune(m);
        Self::hit_locked(&mut g, (scope.to_string(), key.to_string()), limit, now, m)
    }

    /// Counts one request of member `member` of `group` (key `<group>|<member>`) like [`Book::hit`], keeping at
    /// most [`MAX_MEMBERS`] members per `(scope, group)`: a new member past that evicts the least recently hit one
    /// and its window. At most [`crate::MAX_KEYS`] groups (groups without a current window are dropped first; a
    /// book full of active groups refuses a new one for [`WINDOW_S`] seconds). Invalid names refuse the same way.
    pub fn hit_in(&self, scope: &str, group: &str, member: &str, limit: u64, now: f64) -> Hit {
        let Some(now) = finite_now(now) else { return FULL };
        let key = format!("{group}|{member}");
        if check_name(scope, group).is_err() || check_name(scope, &key).is_err() {
            return FULL;
        }
        let m = minute_of(now);
        let mut g = self.lock();
        g.prune(m);
        let gname = (scope.to_string(), group.to_string());
        if !g.groups.contains_key(&gname) && g.groups.len() >= MAX_KEYS {
            let Inner { groups, wins, .. } = &mut *g;
            groups.retain(|(s, grp), ms| {
                ms.iter().any(|x| wins.get(&(s.clone(), format!("{grp}|{x}"))).is_some_and(|w| w.minute == m))
            });
            if g.groups.len() >= MAX_KEYS {
                return FULL;
            }
        }
        let members = g.groups.entry(gname).or_default();
        if let Some(i) = members.iter().position(|x| x == member) {
            members.remove(i);
        }
        members.push_back(member.to_string());
        let mut evicted = Vec::new();
        while members.len() > MAX_MEMBERS {
            if let Some(x) = members.pop_front() {
                evicted.push(x);
            }
        }
        for x in evicted {
            g.wins.remove(&(scope.to_string(), format!("{group}|{x}")));
        }
        Self::hit_locked(&mut g, (scope.to_string(), key), limit, now, m)
    }

    fn hit_locked(g: &mut Inner, name: Name, limit: u64, now: f64, m: i64) -> Hit {
        if !g.wins.contains_key(&name) && g.wins.len() >= MAX_KEYS {
            g.wins.retain(|_, w| w.minute == m);
            if g.wins.len() >= MAX_KEYS {
                return FULL;
            }
        }
        let w = g.wins.entry(name.clone()).or_insert(Win { minute: m, local: 0 });
        if w.minute != m {
            *w = Win { minute: m, local: 0 };
        }
        if !g.view(&name, m, limit, now).admits() {
            return Hit::Refuse { retry_after: retry_after(now, m) };
        }
        if let Some(w) = g.wins.get_mut(&name) {
            w.local = w.local.saturating_add(1);
        }
        let d = g.unflushed.entry((name.0, name.1, m)).or_insert(0);
        *d = d.saturating_add(1);
        Hit::Admit
    }

    /// What a [`Book::hit`] of `(scope, key)` at `now` would compare, without counting (the quota facts).
    pub fn view(&self, scope: &str, key: &str, limit: u64, now: f64) -> Result<View, Error> {
        let now = finite_now(now).ok_or(Error::BadTime)?;
        check_name(scope, key)?;
        let m = minute_of(now);
        Ok(self.lock().view(&(scope.to_string(), key.to_string()), m, limit, now))
    }

    /// Empties the unflushed counts for a flush, sorted by `(scope, key, window_start)`. They stay counted until
    /// [`Book::set_shared`] (the read after the flush includes them) or [`Book::restore_deltas`] (the flush failed).
    pub fn take_deltas(&self) -> Vec<Delta> {
        let mut g = self.lock();
        let taken = std::mem::take(&mut g.unflushed);
        g.absorbed.clear();
        let mut out = Vec::with_capacity(taken.len());
        for (k, d) in taken {
            let p = g.pending.entry(k.clone()).or_insert(0);
            *p = p.saturating_add(d);
            out.push(Delta { scope: k.0, key: k.1, window_start: k.2 * WINDOW_S, delta: d });
        }
        out
    }

    /// Puts deltas back after a failed flush: forgets what was pending, takes absorbed counts back out of the shared
    /// totals, and adds the deltas to the unflushed counts. Any invalid row rejects the whole call (nothing changes).
    pub fn restore_deltas(&self, deltas: &[Delta]) -> Result<(), Error> {
        let mut rows = Vec::with_capacity(deltas.len());
        for d in deltas {
            check_name(&d.scope, &d.key)?;
            rows.push(((d.scope.clone(), d.key.clone(), window_minute(d.window_start)?), d.delta));
        }
        let mut g = self.lock();
        g.pending.clear();
        for (k, d) in rows {
            if let Some(a) = g.absorbed.get_mut(&k) {
                let back = d.min(*a);
                *a -= back;
                if let Some(s) = g.shared.get_mut(&k) {
                    *s = s.saturating_sub(back);
                }
            }
            let u = g.unflushed.entry(k).or_insert(0);
            *u = u.saturating_add(d);
        }
        Ok(())
    }

    /// Replaces the shared totals with a read (the one that follows the flush in the same transaction) and stamps
    /// its time `read_at`. Totals of keys this book does not hold are ignored. An invalid row or time rejects the
    /// whole read (the previous totals and their time stay, so they age into the local share).
    pub fn set_shared(&self, shared: &Shared, read_at: f64) -> Result<(), Error> {
        let read_at = finite_now(read_at).ok_or(Error::BadTime)?;
        let mut rows = Vec::with_capacity(shared.totals.len());
        for t in &shared.totals {
            check_name(&t.scope, &t.key)?;
            rows.push(((t.scope.clone(), t.key.clone(), window_minute(t.window_start)?), t.total));
        }
        let mut g = self.lock();
        let mut totals = HashMap::with_capacity(rows.len());
        for (k, t) in rows {
            if g.wins.contains_key(&(k.0.clone(), k.1.clone())) {
                let e = totals.entry(k).or_insert(0u64);
                *e = e.saturating_add(t);
            }
        }
        g.shared = totals;
        g.read_at = Some(read_at);
        g.live = shared.live;
        let pending = std::mem::take(&mut g.pending);
        for (k, p) in pending {
            let a = g.absorbed.entry(k).or_insert(0);
            *a = a.saturating_add(p);
        }
        Ok(())
    }

    /// The book's state at `now`: `{mode, age_s, live, keys, unflushed}` (`age_s` null before the first read; a
    /// time that is not finite reads as degraded once a read happened).
    pub fn status(&self, now: f64) -> serde_json::Value {
        let g = self.lock();
        let (mode, age) = match finite_now(now) {
            Some(now) => (mode_at(g.read_at, now), g.read_at.map(|t| (now - t).max(0.0))),
            None => (if g.read_at.is_some() { Mode::Degraded } else { Mode::Local }, None),
        };
        let unflushed = g
            .unflushed
            .values()
            .chain(g.pending.values())
            .fold(0u64, |a, v| a.saturating_add(*v));
        json!({"mode": mode, "age_s": age, "live": g.live, "keys": g.wins.len(), "unflushed": unflushed})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local_mode_counts_like_the_python_limiter() {
        let b = Book::new();
        assert_eq!(b.hit("rt_route", "k", 2, 60.0), Hit::Admit);
        assert_eq!(b.hit("rt_route", "k", 2, 61.0), Hit::Admit);
        assert_eq!(b.hit("rt_route", "k", 2, 70.5), Hit::Refuse { retry_after: 49 });
        assert_eq!(b.hit("rt_route", "k", 2, 120.0), Hit::Admit);
    }

    #[test]
    fn invalid_inputs_refuse_without_panicking() {
        let b = Book::new();
        for now in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            assert_eq!(b.hit("s", "k", 10, now), Hit::Refuse { retry_after: 60 });
        }
        assert_eq!(b.hit("", "k", 10, 0.0), Hit::Refuse { retry_after: 60 });
        assert_eq!(b.hit("s", "a\nb", 10, 0.0), Hit::Refuse { retry_after: 60 });
        assert_eq!(b.hit("s", "k", 0, 0.0), Hit::Refuse { retry_after: 60 });
        assert_eq!(b.hit("s", "k", u64::MAX, 1e300), Hit::Admit);
    }

    #[test]
    fn a_full_book_of_current_windows_refuses_a_new_key() {
        let b = Book::new();
        for i in 0..MAX_KEYS {
            assert_eq!(b.hit("s", &i.to_string(), 5, 0.0), Hit::Admit);
        }
        assert_eq!(b.hit("s", "new", 5, 1.0), Hit::Refuse { retry_after: 60 });
        assert_eq!(b.hit("s", "0", 5, 1.0), Hit::Admit);
        // the next minute: the past windows are dropped to make room
        assert_eq!(b.hit("s", "new", 5, 60.0), Hit::Admit);
    }
}
