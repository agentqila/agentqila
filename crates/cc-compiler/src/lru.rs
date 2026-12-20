//! A bounded least-recently-used map with an entry cap and a byte budget.
//!
//! Eviction is by recency only: a lookup or an insert makes an entry the newest, and the oldest entries go first
//! when either limit is exceeded. Entries from a conversation that ended are never used again, so they age out
//! however often they were hit before (a hit-count policy kept them forever and evicted every new entry instead).

use std::collections::{BTreeMap, HashMap};
use std::hash::Hash;

/// Counters for one [`Lru`].
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LruStats {
    /// Lookups that found an entry.
    pub hits: u64,
    /// Lookups that found nothing.
    pub misses: u64,
    /// Entries removed to stay within the limits.
    pub evictions: u64,
    /// Entries held now.
    pub entries: usize,
    /// Approximate bytes held now (the weights given to [`Lru::put`]).
    pub bytes: usize,
}

struct Slot<V> {
    value: V,
    tick: u64,
    bytes: usize,
}

/// Least-recently-used map bounded by `max_entries` and `max_bytes`.
pub struct Lru<K, V> {
    map: HashMap<K, Slot<V>>,
    order: BTreeMap<u64, K>,
    tick: u64,
    bytes: usize,
    max_entries: usize,
    max_bytes: usize,
    hits: u64,
    misses: u64,
    evictions: u64,
}

impl<K: Hash + Eq + Clone, V: Clone> Lru<K, V> {
    /// An empty map. A zero limit disables storing.
    pub fn new(max_entries: usize, max_bytes: usize) -> Self {
        Self {
            map: HashMap::new(),
            order: BTreeMap::new(),
            tick: 0,
            bytes: 0,
            max_entries,
            max_bytes,
            hits: 0,
            misses: 0,
            evictions: 0,
        }
    }

    fn next_tick(&mut self) -> u64 {
        self.tick += 1;
        self.tick
    }

    /// The value for `key`, made the newest entry.
    pub fn get(&mut self, key: &K) -> Option<V> {
        let tick = self.next_tick();
        match self.map.get_mut(key) {
            Some(slot) => {
                self.order.remove(&slot.tick);
                slot.tick = tick;
                self.order.insert(tick, key.clone());
                self.hits += 1;
                Some(slot.value.clone())
            }
            None => {
                self.misses += 1;
                None
            }
        }
    }

    /// True when `key` is held; a read only (no recency change, not counted as a hit or miss).
    pub fn contains(&self, key: &K) -> bool {
        self.map.contains_key(key)
    }

    /// Store `value` under `key` with an approximate size of `bytes`, evicting the oldest entries to fit.
    /// A value larger than the whole byte budget is not stored.
    pub fn put(&mut self, key: K, value: V, bytes: usize) {
        if self.max_entries == 0 || bytes > self.max_bytes {
            return;
        }
        if let Some(old) = self.map.remove(&key) {
            self.order.remove(&old.tick);
            self.bytes -= old.bytes;
        }
        while !self.map.is_empty() && (self.map.len() >= self.max_entries || self.bytes + bytes > self.max_bytes) {
            let Some((_, oldest)) = self.order.pop_first() else { break };
            if let Some(slot) = self.map.remove(&oldest) {
                self.bytes -= slot.bytes;
                self.evictions += 1;
            }
        }
        let tick = self.next_tick();
        self.order.insert(tick, key.clone());
        self.map.insert(key, Slot { value, tick, bytes });
        self.bytes += bytes;
    }

    /// Current counters.
    pub fn stats(&self) -> LruStats {
        LruStats {
            hits: self.hits,
            misses: self.misses,
            evictions: self.evictions,
            entries: self.map.len(),
            bytes: self.bytes,
        }
    }

    /// Number of entries.
    pub fn len(&self) -> usize {
        self.map.len()
    }

    /// Whether the map is empty.
    pub fn is_empty(&self) -> bool {
        self.map.is_empty()
    }

    /// Drop every entry (counters are kept).
    pub fn clear(&mut self) {
        self.map.clear();
        self.order.clear();
        self.bytes = 0;
    }

    /// The configured limits: (max entries, max bytes).
    pub fn limits(&self) -> (usize, usize) {
        (self.max_entries, self.max_bytes)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn evicts_the_least_recently_used_not_the_least_hit() {
        let mut lru = Lru::new(3, usize::MAX);
        lru.put("a", 1, 1);
        lru.put("b", 2, 1);
        for _ in 0..5 {
            assert_eq!(lru.get(&"a"), Some(1)); // "a" is hit often but then never again
        }
        lru.put("c", 3, 1);
        assert_eq!(lru.get(&"b"), Some(2)); // b is now newer than a
        assert_eq!(lru.get(&"c"), Some(3));
        lru.put("d", 4, 1); // evicts "a", the least recently used
        assert_eq!(lru.get(&"a"), None);
        assert_eq!(lru.get(&"b"), Some(2));
        assert_eq!(lru.stats().evictions, 1);
    }

    #[test]
    fn byte_budget_bounds_the_size() {
        let mut lru = Lru::new(1_000, 100);
        for i in 0..50 {
            lru.put(i, i, 10);
        }
        let s = lru.stats();
        assert!(s.bytes <= 100, "{s:?}");
        assert_eq!(s.entries, 10);
        assert_eq!(s.evictions, 40);
        assert_eq!(lru.get(&49), Some(49));
        assert_eq!(lru.get(&0), None);
    }

    #[test]
    fn a_value_larger_than_the_budget_is_not_stored() {
        let mut lru = Lru::new(10, 100);
        lru.put(1, 1, 10);
        lru.put(2, 2, 101);
        assert_eq!(lru.get(&2), None);
        assert_eq!(lru.get(&1), Some(1));
    }

    #[test]
    fn replacing_a_key_keeps_the_byte_count_right() {
        let mut lru = Lru::new(10, 100);
        lru.put(1, 1, 60);
        lru.put(1, 2, 30);
        assert_eq!(lru.stats().bytes, 30);
        assert_eq!(lru.get(&1), Some(2));
    }

    #[test]
    fn zero_entries_stores_nothing() {
        let mut lru = Lru::new(0, 100);
        lru.put(1, 1, 1);
        assert!(lru.is_empty());
    }
}
