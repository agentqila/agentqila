//! Engine state: runs, conversations, the day, global counters and the bounded tables that hold them.
//!
//! Every table is an [`Lru`] with Python `OrderedDict` semantics as `guard.py` uses it: `put` assigns, moves the key
//! to the end and evicts the oldest entries beyond the cap; reads do not reorder unless `touch` is called.
use crate::cache::{cache_ttl, Fingerprint};
use std::borrow::Borrow;
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::hash::Hash;

/// A bounded insertion-ordered map with move-to-end and evict-oldest.
#[derive(Debug, Clone)]
pub struct Lru<K, V> {
    map: HashMap<K, (u64, V)>,
    order: BTreeMap<u64, K>,
    next: u64,
    cap: usize,
}

impl<K: Eq + Hash + Clone, V> Lru<K, V> {
    /// An empty table holding at most `cap` entries (at least 1).
    pub fn new(cap: usize) -> Self {
        Lru { map: HashMap::new(), order: BTreeMap::new(), next: 0, cap: cap.max(1) }
    }
    /// Entries held.
    pub fn len(&self) -> usize {
        self.map.len()
    }
    /// True when empty.
    pub fn is_empty(&self) -> bool {
        self.map.is_empty()
    }
    /// The value of a key (no reordering).
    pub fn get<Q: Hash + Eq + ?Sized>(&self, k: &Q) -> Option<&V>
    where
        K: Borrow<Q>,
    {
        self.map.get(k).map(|e| &e.1)
    }
    /// The value of a key, mutably (no reordering).
    pub fn get_mut<Q: Hash + Eq + ?Sized>(&mut self, k: &Q) -> Option<&mut V>
    where
        K: Borrow<Q>,
    {
        self.map.get_mut(k).map(|e| &mut e.1)
    }
    /// Whether a key is present.
    pub fn contains_key<Q: Hash + Eq + ?Sized>(&self, k: &Q) -> bool
    where
        K: Borrow<Q>,
    {
        self.map.contains_key(k)
    }
    /// Moves a present key to the end (most recent).
    pub fn touch<Q: Hash + Eq + ?Sized>(&mut self, k: &Q)
    where
        K: Borrow<Q>,
    {
        let seq = self.next;
        if let Some(e) = self.map.get_mut(k) {
            if let Some(key) = self.order.remove(&e.0) {
                self.order.insert(seq, key);
                e.0 = seq;
                self.next += 1;
            }
        }
    }
    /// Assigns, moves to the end, then evicts the oldest entries beyond the cap (`guard._put`).
    pub fn put(&mut self, k: K, v: V) {
        self.put_untrimmed(k, v);
        self.trim();
    }
    /// Assigns and moves to the end without evicting (call [`Lru::trim`] later).
    pub fn put_untrimmed(&mut self, k: K, v: V) {
        let seq = self.next;
        self.next += 1;
        if let Some(old) = self.map.insert(k.clone(), (seq, v)) {
            self.order.remove(&old.0);
        }
        self.order.insert(seq, k);
    }
    /// Evicts the oldest entries beyond the cap.
    pub fn trim(&mut self) {
        while self.map.len() > self.cap {
            match self.order.pop_first() {
                Some((_, k)) => {
                    self.map.remove(&k);
                }
                None => break,
            }
        }
    }
    /// Removes a key.
    pub fn remove<Q: Hash + Eq + ?Sized>(&mut self, k: &Q) -> Option<V>
    where
        K: Borrow<Q>,
    {
        let (seq, v) = self.map.remove(k)?;
        self.order.remove(&seq);
        Some(v)
    }
    /// Entries oldest first.
    pub fn iter(&self) -> impl Iterator<Item = (&K, &V)> {
        self.order.values().filter_map(move |k| self.map.get(k).map(|e| (k, &e.1)))
    }
    /// Removes everything.
    pub fn clear(&mut self) {
        self.map.clear();
        self.order.clear();
    }
}

/// Activity counters of one scope instance (user-rule metrics).
#[derive(Debug, Clone, Default)]
pub struct Counters {
    /// Requests checked.
    pub requests: u64,
    /// Requests that started a turn.
    pub turns: u64,
    /// Subagent runs started.
    pub subagents: u64,
    /// Requests predicted to miss the cache.
    pub cache_misses: u64,
    /// Requests that repeated the previous request of the run (same conversation and turn, no response between).
    pub retries: u64,
    /// First activity (0 = none yet).
    pub first_at: f64,
    /// Latest activity.
    pub last_at: f64,
    /// Request times of the last minute.
    pub times: VecDeque<f64>,
}

/// Most request times kept per rate window.
const MAX_TIMES: usize = 10_000;

impl Counters {
    /// Records activity at `now`.
    pub fn touch(&mut self, now: f64) {
        if self.first_at == 0.0 {
            self.first_at = now;
        }
        if now > self.last_at {
            self.last_at = now;
        }
    }
    /// Records a checked request.
    pub fn request(&mut self, now: f64, starts_turn: bool, retry: bool, miss: bool) {
        self.touch(now);
        self.requests += 1;
        self.turns += u64::from(starts_turn);
        self.retries += u64::from(retry);
        self.cache_misses += u64::from(miss);
        self.times.push_back(now);
        while self.times.front().is_some_and(|t| *t <= now - 60.0) || self.times.len() > MAX_TIMES {
            self.times.pop_front();
        }
    }
    /// Requests in the minute before `now`.
    pub fn per_min(&self, now: f64) -> usize {
        self.times.iter().filter(|t| **t > now - 60.0 && **t <= now).count()
    }
}

/// One run (`guard._Run`) plus the counters user rules read.
#[derive(Debug, Clone)]
pub struct Run {
    /// Root run id.
    pub root: String,
    /// Live spend of this run.
    pub cost: f64,
    /// Live input-side spend.
    pub in_cost: f64,
    /// Live input-side tokens.
    pub in_tokens: i64,
    /// Live spend of the run's family (roots only).
    pub family: f64,
    /// Highest turn number seen (roots: of the whole family; subagents: their own).
    pub turn: i64,
    /// Roots: highest turn number of the root's own requests (the turn a subagent request belongs to; `repeat`).
    pub own_turn: i64,
    /// (tool name, input hash) of the latest tool calls.
    pub calls: VecDeque<(String, String)>,
    /// Issued tool_use ids awaiting their result: (tool name, issued at).
    pub pending: Lru<String, (String, f64)>,
    /// Failed tool results in a row.
    pub errors: i64,
    /// Id of the current failure streak.
    pub streak: i64,
    /// (name, hash) -> times it fully left the loop window.
    pub loop_occ: Lru<(String, String), i64>,
    /// Spend recorded before this process started.
    pub base_cost: f64,
    /// Family spend recorded before this process started (roots).
    pub base_family: f64,
    /// Highest turn stored before this process (a floor).
    pub base_turns: i64,
    /// Roots: child run id -> pre-boot cost.
    pub base_runs: HashMap<String, f64>,
    /// Bases applied.
    pub based: bool,
    /// Subagents: the result went back to the parent.
    pub done: bool,
    /// This run's own activity.
    pub own: Counters,
    /// Roots: the family's activity.
    pub fam: Counters,
    /// The latest request's (conversation, turn) with no response since (retry detection).
    pub last_check: Option<(String, i64)>,
    /// Latest client name.
    pub client: String,
    /// Latest model.
    pub model: String,
    /// Subagent type, when the host knows it.
    pub subagent_type: String,
    /// Indirect-injection hits withheld from this run's replies (C3 R4 RA29).
    pub injections: u64,
}

impl Run {
    /// A new run of `root`.
    pub fn new(root: &str) -> Run {
        Run {
            root: root.to_string(),
            cost: 0.0,
            in_cost: 0.0,
            in_tokens: 0,
            family: 0.0,
            turn: 0,
            own_turn: 0,
            calls: VecDeque::with_capacity(crate::builtin::LOOP_WINDOW),
            pending: Lru::new(crate::builtin::MAX_PENDING),
            errors: 0,
            streak: 0,
            loop_occ: Lru::new(crate::builtin::MAX_PENDING),
            base_cost: 0.0,
            base_family: 0.0,
            base_turns: 0,
            base_runs: HashMap::new(),
            based: false,
            done: false,
            own: Counters::default(),
            fam: Counters::default(),
            last_check: None,
            client: String::new(),
            model: String::new(),
            subagent_type: String::new(),
            injections: 0,
        }
    }

    /// `Counter(run.calls).most_common(1)`: the most repeated call (ties: first seen) and its count.
    pub fn top_call(&self) -> Option<(&(String, String), usize)> {
        let mut best: Option<(&(String, String), usize)> = None;
        for (i, c) in self.calls.iter().enumerate() {
            if self.calls.iter().take(i).any(|x| x == c) {
                continue; // counted at its first occurrence
            }
            let n = self.calls.iter().filter(|x| *x == c).count();
            if best.is_none_or(|(_, m)| n > m) {
                best = Some((c, n));
            }
        }
        best
    }
}

/// TTL evidence of a conversation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Ttl {
    /// None yet.
    #[default]
    Unknown,
    /// 5-minute writes, no 1-hour evidence.
    FiveMin,
    /// 1-hour writes, or a cache hit after > 5 min idle.
    OneHour,
}

/// One conversation's cache state (`guard._Conv`).
#[derive(Debug, Clone, Default)]
pub struct Conv {
    /// Root run id.
    pub root: String,
    /// The run's workspace ("" in local mode).
    pub workspace: String,
    /// Model of the latest response.
    pub model: String,
    /// Fingerprint of the latest request that got a response.
    pub fp: Option<Fingerprint>,
    /// When that response arrived.
    pub at: f64,
    /// Tokens the latest response left in the cache.
    pub prefix: i64,
    /// TTL evidence.
    pub ttl: Ttl,
    /// Claude Code client.
    pub claude_code: bool,
    /// Input-side tokens of the latest response.
    pub in_tokens: i64,
    /// Bytes of the latest request.
    pub body_bytes: i64,
    /// The latest request's predicted miss, awaiting its usage (reconciled in `after_response`).
    pub pending: Option<PendingMiss>,
}

/// A predicted cache miss awaiting the response's usage.
#[derive(Debug, Clone, Default)]
pub struct PendingMiss {
    /// The request.
    pub request_id: String,
    /// Predicted re-cache USD.
    pub usd: f64,
    /// The previous cached prefix (tokens).
    pub prefix: i64,
    /// Tokens predicted to be written again.
    pub tokens: i64,
    /// Whether the prediction was warned about.
    pub warned: bool,
}

impl Conv {
    /// Whether the conversation uses the 1-hour cache.
    pub fn uses_1h(&self) -> bool {
        self.ttl == Ttl::OneHour || (self.ttl == Ttl::Unknown && self.claude_code)
    }
    /// When its cache expires.
    pub fn expires_at(&self) -> f64 {
        self.at + cache_ttl(self.uses_1h()) as f64
    }
}

/// The current day.
#[derive(Debug, Clone, Default)]
pub struct Day {
    /// `YYYY-MM-DD` (empty before the first event).
    pub key: String,
    /// Its first instant (epoch seconds).
    pub start: f64,
    /// Live spend today.
    pub live: f64,
    /// Spend today before this process started.
    pub base: f64,
    /// Base applied.
    pub based: bool,
    /// Activity today.
    pub counters: Counters,
}

/// Days since 1970-01-01 -> (year, month, day) (proleptic Gregorian).
pub fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

/// (day key, day start) of `now` in a zone `offset_s` east of UTC.
pub fn day_of(now: f64, offset_s: i64) -> (String, f64) {
    let local = (now.floor() as i64) + offset_s;
    let days = local.div_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    (format!("{y:04}-{m:02}-{d:02}"), (days * 86_400 - offset_s) as f64)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lru_orders_and_evicts_like_ordered_dict() {
        let mut l: Lru<String, i32> = Lru::new(2);
        l.put("a".into(), 1);
        l.put("b".into(), 2);
        l.touch("a");
        l.put("c".into(), 3);
        assert!(l.get("b").is_none());
        assert_eq!(l.iter().map(|(k, _)| k.as_str()).collect::<Vec<_>>(), ["a", "c"]);
        l.put("a".into(), 9);
        assert_eq!(l.iter().map(|(k, v)| (k.as_str(), *v)).collect::<Vec<_>>(), [("c", 3), ("a", 9)]);
    }

    #[test]
    fn day_keys() {
        assert_eq!(day_of(1_791_779_400.0, 19_800), ("2026-10-12".to_string(), 1_791_743_400.0));
        assert_eq!(day_of(0.0, 0).0, "1970-01-01");
        assert_eq!(day_of(951_782_400.0, 0).0, "2000-02-29");
    }
}
