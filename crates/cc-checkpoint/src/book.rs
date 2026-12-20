//! The in-memory pin book: per conversation (scope id), the pins of its items.
//!
//! - **First writer wins** ([`PinBook::insert_if_absent`]); [`PinBook::replace`] is only for the caller that has just
//!   verified a pin's output digest and found a mismatch.
//! - **TTL by last use**: a conversation expires `ttl_s` after its last [`PinBook::touch`] / insert; expired
//!   conversations are dropped when next seen or by [`PinBook::sweep`].
//! - **Bounded**: at most `max_pins_per_conversation` pins and `max_bytes` (approximate) per conversation; globally
//!   `max_conversations` and `max_bytes`, enforced by evicting the least recently used conversation (reads count as
//!   use). Further pins are not recorded and are counted (`pins_capped`); nothing is ever refused loudly.
//! - **Dirty set** for write-behind flushing: [`PinBook::drain_dirty`] hands out new and replaced pins with their
//!   conversation header, oldest first per shard; [`PinBook::requeue`] gives back a batch whose flush failed. At most
//!   `max_dirty` pins wait (split evenly over the shards); beyond that the oldest are dropped (`pins_dropped`) —
//!   they stay usable in memory and only miss the store.
//! - **Loaded pins** ([`PinBook::load`]) are ignored under another compat fingerprint or when expired, never replace
//!   an entry this process already has (what was sent wins locally), and are not dirty.
//!
//! Thread-safe: conversations are spread over `shards` mutexes by scope id; no call holds two shard locks at once.
//! No call panics on any input (a poisoned lock is recovered: the book holds only caches of decisions).

use crate::compat::{validate_workspace, Compat, ScopeHeader};
use crate::digest::Digest;
use crate::pin::Pin;
use crate::Error;
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering::Relaxed};
use std::sync::{Mutex, MutexGuard};

/// The shortest accepted TTL, in seconds (CR12).
pub const MIN_TTL_S: u32 = 600;
/// The longest accepted TTL, in seconds (CR12).
pub const MAX_TTL_S: u32 = 172_800;
/// The default TTL: 2 h after a conversation's last request (CR12).
pub const DEFAULT_TTL_S: u32 = 7_200;

/// Approximate memory of one pin without a mask (digests, map slot, bookkeeping), for the byte caps.
const PIN_WEIGHT: usize = 96;
/// Approximate memory of one conversation entry besides its pins and workspace id.
const CONV_WEIGHT: usize = 160;

/// The book's limits. Out-of-range values are clamped by [`PinBook::new`]: TTL to 600..=172,800 s, shards to
/// 1..=64, every count and size to at least 1.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct BookConfig {
    /// Seconds after a conversation's last use when its pins expire.
    pub ttl_s: u32,
    /// Pins per conversation (CR12: 50,000).
    pub max_pins_per_conversation: usize,
    /// Conversations in memory.
    pub max_conversations: usize,
    /// Approximate bytes of all pins and conversation entries; also the limit of one conversation.
    pub max_bytes: usize,
    /// Dirty pins waiting for a flush (CR10: 100,000); headers are not counted.
    pub max_dirty: usize,
    /// Lock shards.
    pub shards: usize,
}

impl Default for BookConfig {
    fn default() -> Self {
        BookConfig {
            ttl_s: DEFAULT_TTL_S,
            max_pins_per_conversation: 50_000,
            max_conversations: 20_000,
            max_bytes: 64 * 1024 * 1024,
            max_dirty: 100_000,
            shards: 16,
        }
    }
}

impl BookConfig {
    fn normalized(mut self) -> Self {
        self.ttl_s = self.ttl_s.clamp(MIN_TTL_S, MAX_TTL_S);
        self.shards = self.shards.clamp(1, 64);
        self.max_pins_per_conversation = self.max_pins_per_conversation.max(1);
        self.max_conversations = self.max_conversations.max(1);
        self.max_bytes = self.max_bytes.max(1);
        self.max_dirty = self.max_dirty.max(1);
        self
    }
}

/// What [`PinBook::insert_if_absent`] did.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InsertOutcome {
    /// The pin was recorded (and is dirty).
    Inserted,
    /// The item already had a pin; it was kept (first writer wins).
    Exists,
    /// The conversation is at its pin or byte cap; nothing was recorded (counted as `pins_capped`).
    Capped,
}

impl InsertOutcome {
    /// `inserted`, `exists` or `capped`.
    pub fn code(&self) -> &'static str {
        match self {
            InsertOutcome::Inserted => "inserted",
            InsertOutcome::Exists => "exists",
            InsertOutcome::Capped => "capped",
        }
    }
}

/// What [`PinBook::load`] did with one stored conversation.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct LoadReport {
    /// Pins added.
    pub loaded: usize,
    /// Pins skipped because this process already had a pin for the item.
    pub kept_existing: usize,
    /// Pins skipped because they fail [`Pin::validate`].
    pub invalid: usize,
    /// Pins skipped at the conversation's cap.
    pub capped: usize,
    /// Why the whole conversation was ignored: `compat`, `expired` or `workspace`; `None` when it was loaded.
    pub ignored: Option<&'static str>,
}

/// Counts for `/__cc_status.checkpoint` (no content, no digests).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct BookStats {
    /// Conversations in memory.
    pub conversations: usize,
    /// Pins in memory.
    pub pins: usize,
    /// Approximate bytes in use.
    pub bytes: usize,
    /// Dirty entries waiting for a flush (pins and headers).
    pub dirty: usize,
    /// Pins not recorded at a conversation's cap.
    pub pins_capped: u64,
    /// Dirty pins dropped at the dirty cap (not flushed).
    pub pins_dropped: u64,
    /// Pins replaced after a verified mismatch.
    pub pins_replaced: u64,
    /// Conversations evicted at a global cap.
    pub conversations_evicted: u64,
    /// Conversations dropped after their TTL.
    pub conversations_expired: u64,
    /// Loaded conversations ignored for another compat fingerprint.
    pub loads_ignored_compat: u64,
    /// Loaded conversations ignored as expired.
    pub loads_ignored_expired: u64,
    /// Loaded conversations ignored for a bad or mismatched workspace.
    pub loads_ignored_workspace: u64,
    /// Loaded pins skipped as invalid.
    pub pins_invalid: u64,
}

#[derive(Default)]
struct Counters {
    pins_capped: AtomicU64,
    pins_dropped: AtomicU64,
    pins_replaced: AtomicU64,
    conversations_evicted: AtomicU64,
    conversations_expired: AtomicU64,
    loads_ignored_compat: AtomicU64,
    loads_ignored_expired: AtomicU64,
    loads_ignored_workspace: AtomicU64,
    pins_invalid: AtomicU64,
}

struct Conv {
    workspace: String,
    last_used: u32,
    tick: u64,
    pins: HashMap<Digest, Pin>,
    bytes: usize,
}

/// A dirty entry: the conversation and the item (`None`: the header only).
type DirtyKey = (Digest, Option<Digest>);

#[derive(Default)]
struct Shard {
    convs: HashMap<Digest, Conv>,
    dirty: VecDeque<DirtyKey>,
    dirty_set: HashSet<DirtyKey>,
    /// Pin entries in `dirty` (headers are not capped: they are bounded by the conversation count).
    dirty_pins: usize,
    /// For dirty pins that replaced another (after a verified mismatch): the out digest of the value they replaced
    /// that a store may still hold (the first one replaced since the last successful drain).
    replaced: HashMap<(Digest, Digest), Digest>,
}

/// A drained pin and, when it replaced another after a verified mismatch, the out digest of the value it replaced
/// (a first-writer-wins store overwrites exactly that value, see [`PinBook::drain_dirty_marked`]).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DrainedPin {
    /// The current pin.
    pub pin: Pin,
    /// The out digest of the replaced value, or `None` for a new pin.
    pub replaces: Option<Digest>,
}

/// The bounded, thread-safe in-memory pin book (module docs).
pub struct PinBook {
    compat: Compat,
    cfg: BookConfig,
    dirty_cap: usize,
    shards: Vec<Mutex<Shard>>,
    tick: AtomicU64,
    bytes: AtomicUsize,
    convs: AtomicUsize,
    pins: AtomicUsize,
    dirty: AtomicUsize,
    c: Counters,
}

impl std::fmt::Debug for PinBook {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("PinBook")
            .field("compat", &self.compat.to_hex())
            .field("stats", &self.stats())
            .finish()
    }
}

fn pin_weight(p: &Pin) -> usize {
    PIN_WEIGHT + 4 * p.mask.as_ref().map_or(0, |m| m.len())
}

impl PinBook {
    /// An empty book for pins made under `compat`.
    pub fn new(compat: Compat, config: BookConfig) -> PinBook {
        let cfg = config.normalized();
        let dirty_cap = cfg.max_dirty.div_ceil(cfg.shards);
        let shards = (0..cfg.shards)
            .map(|_| Mutex::new(Shard::default()))
            .collect();
        PinBook {
            compat,
            cfg,
            dirty_cap,
            shards,
            tick: AtomicU64::new(0),
            bytes: AtomicUsize::new(0),
            convs: AtomicUsize::new(0),
            pins: AtomicUsize::new(0),
            dirty: AtomicUsize::new(0),
            c: Counters::default(),
        }
    }

    /// The compat fingerprint this book accepts.
    pub fn compat(&self) -> Compat {
        self.compat
    }

    /// The effective (clamped) configuration.
    pub fn config(&self) -> &BookConfig {
        &self.cfg
    }

    fn shard_of(&self, id: &Digest) -> usize {
        usize::from(u16::from_le_bytes([id[0], id[1]])) % self.shards.len()
    }

    fn lock_at(&self, i: usize) -> MutexGuard<'_, Shard> {
        self.shards[i].lock().unwrap_or_else(|e| e.into_inner())
    }

    fn lock(&self, id: &Digest) -> MutexGuard<'_, Shard> {
        self.lock_at(self.shard_of(id))
    }

    fn next_tick(&self) -> u64 {
        self.tick.fetch_add(1, Relaxed) + 1
    }

    fn is_expired(&self, c: &Conv, now: u32) -> bool {
        now >= c.last_used.saturating_add(self.cfg.ttl_s)
    }

    fn header(&self, id: &Digest, c: &Conv) -> ScopeHeader {
        ScopeHeader {
            scope_id: *id,
            workspace: c.workspace.clone(),
            compat: self.compat,
            last_used: c.last_used,
            expires: c.last_used.saturating_add(self.cfg.ttl_s),
        }
    }

    fn remove_conv(&self, s: &mut Shard, id: &Digest) -> bool {
        let Some(c) = s.convs.remove(id) else {
            return false;
        };
        self.bytes.fetch_sub(c.bytes, Relaxed);
        self.convs.fetch_sub(1, Relaxed);
        self.pins.fetch_sub(c.pins.len(), Relaxed);
        let before = s.dirty.len();
        s.dirty.retain(|k| k.0 != *id);
        s.dirty_set.retain(|k| k.0 != *id);
        s.dirty_pins = s.dirty.iter().filter(|k| k.1.is_some()).count();
        s.replaced.retain(|k, _| k.0 != *id);
        self.dirty.fetch_sub(before - s.dirty.len(), Relaxed);
        true
    }

    fn drop_if_expired(&self, s: &mut Shard, id: &Digest, now: u32) {
        if s.convs.get(id).is_some_and(|c| self.is_expired(c, now)) && self.remove_conv(s, id) {
            self.c.conversations_expired.fetch_add(1, Relaxed);
        }
    }

    /// Make sure the conversation exists (live, same workspace); `Ok(true)` when it was created.
    fn ensure(&self, s: &mut Shard, id: &Digest, ws: &str, now: u32) -> Result<bool, Error> {
        self.drop_if_expired(s, id, now);
        if let Some(c) = s.convs.get(id) {
            return if c.workspace == ws {
                Ok(false)
            } else {
                Err(Error::BadWorkspace)
            };
        }
        let bytes = CONV_WEIGHT + ws.len();
        s.convs.insert(
            *id,
            Conv {
                workspace: ws.to_owned(),
                last_used: now,
                tick: 0,
                pins: HashMap::new(),
                bytes,
            },
        );
        self.bytes.fetch_add(bytes, Relaxed);
        self.convs.fetch_add(1, Relaxed);
        Ok(true)
    }

    fn push_dirty(&self, s: &mut Shard, key: DirtyKey) {
        if !s.dirty_set.insert(key) {
            return;
        }
        s.dirty.push_back(key);
        self.dirty.fetch_add(1, Relaxed);
        if key.1.is_none() {
            return;
        }
        s.dirty_pins += 1;
        while s.dirty_pins > self.dirty_cap {
            let Some(pos) = s.dirty.iter().position(|k| k.1.is_some()) else {
                break;
            };
            let Some(old) = s.dirty.remove(pos) else {
                break;
            };
            s.dirty_set.remove(&old);
            if let Some(item) = old.1 {
                s.replaced.remove(&(old.0, item));
            }
            s.dirty_pins -= 1;
            self.dirty.fetch_sub(1, Relaxed);
            self.c.pins_dropped.fetch_add(1, Relaxed);
        }
    }

    /// Record a request of the conversation `scope_id` (in `workspace`) at `now`: refreshes its TTL and recency and
    /// marks its header dirty. `Ok(true)` when the conversation was not in memory (a host with a lazy store loads it
    /// then). [`Error::BadWorkspace`] for an invalid workspace id or one that differs from the conversation's.
    pub fn touch(&self, scope_id: &Digest, workspace: &str, now: u32) -> Result<bool, Error> {
        validate_workspace(workspace)?;
        let created = {
            let mut s = self.lock(scope_id);
            let created = self.ensure(&mut s, scope_id, workspace, now)?;
            let tick = self.next_tick();
            if let Some(c) = s.convs.get_mut(scope_id) {
                c.last_used = c.last_used.max(now);
                c.tick = tick;
            }
            self.push_dirty(&mut s, (*scope_id, None));
            created
        };
        self.enforce_caps(scope_id);
        Ok(created)
    }

    /// The pin for `item` in the live conversation `scope_id`, if any. Counts as use for LRU eviction.
    pub fn get(&self, scope_id: &Digest, item: &Digest, now: u32) -> Option<Pin> {
        let mut s = self.lock(scope_id);
        self.drop_if_expired(&mut s, scope_id, now);
        let tick = self.next_tick();
        let c = s.convs.get_mut(scope_id)?;
        c.tick = tick;
        c.pins.get(item).cloned()
    }

    /// Record `pin` unless the item already has one (first writer wins) or the conversation is at its cap. Creates the
    /// conversation if needed (as [`PinBook::touch`]). Refuses an invalid pin or workspace with its error code.
    pub fn insert_if_absent(
        &self,
        scope_id: &Digest,
        workspace: &str,
        pin: Pin,
        now: u32,
    ) -> Result<InsertOutcome, Error> {
        pin.validate()?;
        validate_workspace(workspace)?;
        let outcome = {
            let mut s = self.lock(scope_id);
            self.ensure(&mut s, scope_id, workspace, now)?;
            let tick = self.next_tick();
            let item = pin.item;
            let Some(c) = s.convs.get_mut(scope_id) else {
                return Ok(InsertOutcome::Capped);
            };
            c.last_used = c.last_used.max(now);
            c.tick = tick;
            let w = pin_weight(&pin);
            let outcome = if c.pins.contains_key(&item) {
                InsertOutcome::Exists
            } else if c.pins.len() >= self.cfg.max_pins_per_conversation
                || c.bytes.saturating_add(w) > self.cfg.max_bytes
            {
                self.c.pins_capped.fetch_add(1, Relaxed);
                InsertOutcome::Capped
            } else {
                c.pins.insert(item, pin);
                c.bytes += w;
                self.bytes.fetch_add(w, Relaxed);
                self.pins.fetch_add(1, Relaxed);
                InsertOutcome::Inserted
            };
            self.push_dirty(&mut s, (*scope_id, None));
            if outcome == InsertOutcome::Inserted {
                self.push_dirty(&mut s, (*scope_id, Some(item)));
            }
            outcome
        };
        self.enforce_caps(scope_id);
        Ok(outcome)
    }

    /// Overwrite the pin of `pin.item` in the live conversation `scope_id`. Only for a caller that recompiled with the
    /// stored pin, found the output digest different, and recompiled at the current parameters (CR3). `Ok(false)`
    /// when there is no pin to replace (use [`PinBook::insert_if_absent`]) or the new pin would exceed the byte cap.
    pub fn replace(&self, scope_id: &Digest, pin: Pin, now: u32) -> Result<bool, Error> {
        pin.validate()?;
        let replaced = {
            let mut s = self.lock(scope_id);
            self.drop_if_expired(&mut s, scope_id, now);
            let tick = self.next_tick();
            let item = pin.item;
            let Some(c) = s.convs.get_mut(scope_id) else {
                return Ok(false);
            };
            let Some((old_w, old_out)) = c.pins.get(&item).map(|p| (pin_weight(p), p.out)) else {
                return Ok(false);
            };
            let new_w = pin_weight(&pin);
            if (c.bytes - old_w).saturating_add(new_w) > self.cfg.max_bytes {
                self.c.pins_capped.fetch_add(1, Relaxed);
                return Ok(false);
            }
            c.pins.insert(item, pin);
            c.bytes = c.bytes - old_w + new_w;
            self.bytes.fetch_sub(old_w, Relaxed);
            self.bytes.fetch_add(new_w, Relaxed);
            c.last_used = c.last_used.max(now);
            c.tick = tick;
            self.c.pins_replaced.fetch_add(1, Relaxed);
            s.replaced.entry((*scope_id, item)).or_insert(old_out);
            self.push_dirty(&mut s, (*scope_id, None));
            self.push_dirty(&mut s, (*scope_id, Some(item)));
            true
        };
        self.enforce_caps(scope_id);
        Ok(replaced)
    }

    /// Add a stored conversation's pins. The whole conversation is ignored when its header names another compat
    /// fingerprint, has expired (by its `expires` or by this book's TTL from its `last_used`, which is clamped to
    /// `now`), or carries an invalid workspace or one that differs from the conversation already in memory. Invalid
    /// pins are skipped; a pin for an item this process already has is ignored. Loaded pins are not dirty.
    pub fn load(&self, header: &ScopeHeader, pins: Vec<Pin>, now: u32) -> LoadReport {
        let mut r = LoadReport::default();
        if header.compat != self.compat {
            self.c.loads_ignored_compat.fetch_add(1, Relaxed);
            r.ignored = Some("compat");
            return r;
        }
        let last_used = header.last_used.min(now);
        if header.expires <= now || last_used.saturating_add(self.cfg.ttl_s) <= now {
            self.c.loads_ignored_expired.fetch_add(1, Relaxed);
            r.ignored = Some("expired");
            return r;
        }
        if validate_workspace(&header.workspace).is_err() {
            self.c.loads_ignored_workspace.fetch_add(1, Relaxed);
            r.ignored = Some("workspace");
            return r;
        }
        let id = header.scope_id;
        {
            let mut s = self.lock(&id);
            let created = match self.ensure(&mut s, &id, &header.workspace, now) {
                Ok(c) => c,
                Err(_) => {
                    self.c.loads_ignored_workspace.fetch_add(1, Relaxed);
                    r.ignored = Some("workspace");
                    return r;
                }
            };
            let tick = self.next_tick();
            let Some(c) = s.convs.get_mut(&id) else {
                return r;
            };
            c.last_used = if created {
                last_used
            } else {
                c.last_used.max(last_used)
            };
            c.tick = tick;
            let mut added = 0usize;
            let mut bytes = 0usize;
            for p in pins {
                if p.validate().is_err() {
                    r.invalid += 1;
                    continue;
                }
                if c.pins.contains_key(&p.item) {
                    r.kept_existing += 1;
                    continue;
                }
                let w = pin_weight(&p);
                if c.pins.len() >= self.cfg.max_pins_per_conversation
                    || c.bytes.saturating_add(w) > self.cfg.max_bytes
                {
                    r.capped += 1;
                    continue;
                }
                c.bytes += w;
                bytes += w;
                added += 1;
                c.pins.insert(p.item, p);
            }
            r.loaded = added;
            self.bytes.fetch_add(bytes, Relaxed);
            self.pins.fetch_add(added, Relaxed);
            self.c.pins_invalid.fetch_add(r.invalid as u64, Relaxed);
            self.c.pins_capped.fetch_add(r.capped as u64, Relaxed);
        }
        self.enforce_caps(&id);
        r
    }

    /// Take up to `max` dirty pins, grouped with their conversation's current header, oldest first within each shard.
    /// Conversations whose header alone is dirty come with an empty pin list (headers do not count toward `max`;
    /// the drain stops at the first entry after `max` pins, so `max == 0` drains only the headers ahead of any pin).
    pub fn drain_dirty(&self, max: usize) -> Vec<(ScopeHeader, Vec<Pin>)> {
        self.drain_dirty_marked(max)
            .into_iter()
            .map(|(h, pins)| (h, pins.into_iter().map(|d| d.pin).collect()))
            .collect()
    }

    /// [`PinBook::drain_dirty`] with each pin's replacement mark: a pin that replaced another after a verified
    /// mismatch carries the out digest of the value it replaced, so a first-writer-wins store can overwrite exactly
    /// that value (and keep a different one another writer stored meanwhile). New pins carry `None`.
    pub fn drain_dirty_marked(&self, max: usize) -> Vec<(ScopeHeader, Vec<DrainedPin>)> {
        let mut out: Vec<(ScopeHeader, Vec<DrainedPin>)> = Vec::new();
        let mut index: HashMap<Digest, usize> = HashMap::new();
        let mut taken = 0usize;
        'shards: for i in 0..self.shards.len() {
            let mut s = self.lock_at(i);
            while let Some(&key) = s.dirty.front() {
                if taken >= max && (key.1.is_some() || taken > 0) {
                    break 'shards;
                }
                s.dirty.pop_front();
                s.dirty_set.remove(&key);
                self.dirty.fetch_sub(1, Relaxed);
                let replaces = match key.1 {
                    Some(item) => {
                        s.dirty_pins -= 1;
                        s.replaced.remove(&(key.0, item))
                    }
                    None => None,
                };
                let Some(c) = s.convs.get(&key.0) else {
                    continue;
                };
                let slot = *index.entry(key.0).or_insert_with(|| {
                    out.push((self.header(&key.0, c), Vec::new()));
                    out.len() - 1
                });
                if let Some(p) = key.1.and_then(|item| c.pins.get(&item)) {
                    out[slot].1.push(DrainedPin {
                        pin: p.clone(),
                        replaces,
                    });
                    taken += 1;
                }
            }
        }
        out
    }

    /// The items of `items` the live conversation `scope_id` has no pin for, in their order without repeats (every
    /// item when the conversation is not in memory or has expired). A read only: no use, no TTL refresh, nothing
    /// dirty. A replica asks this before compiling a request to know which pins to read from the shared store
    /// (C3 R3 SO16, read-through).
    pub fn missing(&self, scope_id: &Digest, items: &[Digest], now: u32) -> Vec<Digest> {
        let s = self.lock(scope_id);
        let pins = s.convs.get(scope_id).filter(|c| !self.is_expired(c, now)).map(|c| &c.pins);
        let mut seen = HashSet::new();
        items
            .iter()
            .filter(|i| seen.insert(**i) && pins.is_none_or(|p| !p.contains_key(*i)))
            .copied()
            .collect()
    }

    /// Take the dirty entries of one conversation only: its current header and its dirty pins with their
    /// replacement marks ([`PinBook::drain_dirty_marked`]), `None` when nothing of it is dirty (or it is not in
    /// memory). Other conversations' dirty entries stay queued. A failed write gives the result back with
    /// [`PinBook::requeue_marked`]. For the write-through of one request (C3 R3 SO16).
    pub fn drain_scope(&self, scope_id: &Digest) -> Option<(ScopeHeader, Vec<DrainedPin>)> {
        let mut s = self.lock(scope_id);
        if !s.dirty_set.iter().any(|k| k.0 == *scope_id) {
            return None;
        }
        let mut keys = Vec::new();
        let before = s.dirty.len();
        s.dirty.retain(|k| {
            if k.0 == *scope_id {
                keys.push(*k);
                false
            } else {
                true
            }
        });
        self.dirty.fetch_sub(before - s.dirty.len(), Relaxed);
        let mut pins = Vec::new();
        for key in &keys {
            s.dirty_set.remove(key);
            let Some(item) = key.1 else { continue };
            s.dirty_pins -= 1;
            let replaces = s.replaced.remove(&(key.0, item));
            if let Some(p) = s.convs.get(&key.0).and_then(|c| c.pins.get(&item)) {
                pins.push(DrainedPin { pin: p.clone(), replaces });
            }
        }
        let c = s.convs.get(scope_id)?;
        Some((self.header(scope_id, c), pins))
    }

    /// Mark a drained batch dirty again (its flush failed). Pins that changed or left the book since are skipped.
    /// The entries go to the back of the queue, still subject to the dirty cap.
    pub fn requeue(&self, batch: Vec<(ScopeHeader, Vec<Pin>)>) {
        let batch = batch
            .into_iter()
            .map(|(h, pins)| {
                let pins = pins
                    .into_iter()
                    .map(|pin| DrainedPin {
                        pin,
                        replaces: None,
                    })
                    .collect();
                (h, pins)
            })
            .collect();
        self.requeue_marked(batch)
    }

    /// [`PinBook::requeue`] for a batch from [`PinBook::drain_dirty_marked`]: the replacement marks come back too (a
    /// requeued mark wins over one made since, because the store still holds the older value).
    pub fn requeue_marked(&self, batch: Vec<(ScopeHeader, Vec<DrainedPin>)>) {
        for (h, pins) in batch {
            let mut s = self.lock(&h.scope_id);
            let mut marks: Vec<((Digest, Digest), Digest)> = Vec::new();
            let keys: Vec<DirtyKey> = match s.convs.get(&h.scope_id) {
                Some(c) if c.workspace == h.workspace => {
                    let mut keys = vec![(h.scope_id, None)];
                    for d in &pins {
                        let Some(cur) = c.pins.get(&d.pin.item) else {
                            continue;
                        };
                        if let Some(old) = d.replaces {
                            marks.push(((h.scope_id, d.pin.item), old));
                        }
                        if *cur == d.pin {
                            keys.push((h.scope_id, Some(d.pin.item)));
                        }
                    }
                    keys
                }
                _ => continue,
            };
            for (k, old) in marks {
                s.replaced.insert(k, old);
            }
            for k in keys {
                self.push_dirty(&mut s, k);
            }
        }
    }

    /// Drop every conversation expired at `now`; returns how many.
    pub fn sweep(&self, now: u32) -> usize {
        let mut n = 0;
        for i in 0..self.shards.len() {
            let mut s = self.lock_at(i);
            let ids: Vec<Digest> = s
                .convs
                .iter()
                .filter(|(_, c)| self.is_expired(c, now))
                .map(|(id, _)| *id)
                .collect();
            for id in ids {
                if self.remove_conv(&mut s, &id) {
                    n += 1;
                }
            }
        }
        self.c.conversations_expired.fetch_add(n as u64, Relaxed);
        n
    }

    /// Drop everything (for `checkpoint clear`); counters are kept.
    pub fn clear(&self) {
        for i in 0..self.shards.len() {
            let mut s = self.lock_at(i);
            let ids: Vec<Digest> = s.convs.keys().copied().collect();
            for id in ids {
                self.remove_conv(&mut s, &id);
            }
            let left = s.dirty.len();
            s.dirty.clear();
            s.dirty_set.clear();
            s.dirty_pins = 0;
            s.replaced.clear();
            self.dirty.fetch_sub(left, Relaxed);
        }
    }

    fn over_cap(&self) -> bool {
        self.bytes.load(Relaxed) > self.cfg.max_bytes
            || self.convs.load(Relaxed) > self.cfg.max_conversations
    }

    /// Evict least recently used conversations (never `keep`) until within the global caps.
    fn enforce_caps(&self, keep: &Digest) {
        let mut budget = self.convs.load(Relaxed) + 4 * self.shards.len() + 4;
        while budget > 0 && self.over_cap() {
            budget -= 1;
            let mut victim: Option<(u64, usize, Digest)> = None;
            for i in 0..self.shards.len() {
                let s = self.lock_at(i);
                for (id, c) in &s.convs {
                    if id != keep && victim.is_none_or(|v| c.tick < v.0) {
                        victim = Some((c.tick, i, *id));
                    }
                }
            }
            let Some((tick, i, id)) = victim else { return };
            let mut s = self.lock_at(i);
            if s.convs.get(&id).is_some_and(|c| c.tick == tick) && self.remove_conv(&mut s, &id) {
                self.c.conversations_evicted.fetch_add(1, Relaxed);
            }
        }
    }

    /// Counts for status.
    pub fn stats(&self) -> BookStats {
        let c = &self.c;
        BookStats {
            conversations: self.convs.load(Relaxed),
            pins: self.pins.load(Relaxed),
            bytes: self.bytes.load(Relaxed),
            dirty: self.dirty.load(Relaxed),
            pins_capped: c.pins_capped.load(Relaxed),
            pins_dropped: c.pins_dropped.load(Relaxed),
            pins_replaced: c.pins_replaced.load(Relaxed),
            conversations_evicted: c.conversations_evicted.load(Relaxed),
            conversations_expired: c.conversations_expired.load(Relaxed),
            loads_ignored_compat: c.loads_ignored_compat.load(Relaxed),
            loads_ignored_expired: c.loads_ignored_expired.load(Relaxed),
            loads_ignored_workspace: c.loads_ignored_workspace.load(Relaxed),
            pins_invalid: c.pins_invalid.load(Relaxed),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    const T0: u32 = 1_000_000;

    fn compat() -> Compat {
        Compat::from_parts(&[b"test"])
    }

    fn id(n: u8) -> Digest {
        [n; 16]
    }

    fn pin(item: u8, level: u8) -> Pin {
        Pin {
            item: [item; 16],
            level,
            mask: None,
            out: [item ^ 0xff; 16],
            at: T0,
        }
    }

    fn book(cfg: BookConfig) -> PinBook {
        PinBook::new(compat(), cfg)
    }

    fn header(scope: u8, last_used: u32) -> ScopeHeader {
        ScopeHeader {
            scope_id: id(scope),
            workspace: String::new(),
            compat: compat(),
            last_used,
            expires: last_used.saturating_add(DEFAULT_TTL_S),
        }
    }

    #[test]
    fn first_writer_wins_and_replace_overwrites() {
        let b = book(BookConfig::default());
        assert_eq!(
            b.insert_if_absent(&id(1), "", pin(1, 0), T0),
            Ok(InsertOutcome::Inserted)
        );
        assert_eq!(
            b.insert_if_absent(&id(1), "", pin(1, 2), T0),
            Ok(InsertOutcome::Exists)
        );
        assert_eq!(b.get(&id(1), &[1; 16], T0).unwrap().level, 0);
        assert_eq!(b.replace(&id(1), pin(1, 3), T0), Ok(true));
        assert_eq!(b.get(&id(1), &[1; 16], T0).unwrap().level, 3);
        assert_eq!(b.replace(&id(1), pin(9, 3), T0), Ok(false));
        assert_eq!(b.get(&id(2), &[1; 16], T0), None);
        assert_eq!(b.stats().pins_replaced, 1);
    }

    #[test]
    fn missing_names_the_items_without_a_pin_and_reads_only() {
        let b = book(BookConfig { ttl_s: 600, ..Default::default() });
        let items = [[1; 16], [2; 16], [1; 16], [3; 16]];
        assert_eq!(b.missing(&id(1), &items, T0), vec![[1; 16], [2; 16], [3; 16]], "not in memory: all, once each");
        b.insert_if_absent(&id(1), "", pin(2, 0), T0).unwrap();
        let dirty = b.stats().dirty;
        assert_eq!(b.missing(&id(1), &items, T0), vec![[1; 16], [3; 16]]);
        assert_eq!(b.stats().dirty, dirty, "nothing marked dirty");
        assert_eq!(b.missing(&id(2), &items[1..2], T0), vec![[2; 16]], "another scope's pin does not count");
        assert_eq!(b.missing(&id(1), &items, T0 + 600), vec![[1; 16], [2; 16], [3; 16]], "expired: all");
    }

    #[test]
    fn drain_scope_takes_one_conversation_and_requeues() {
        let b = book(BookConfig::default());
        b.insert_if_absent(&id(1), "", pin(1, 0), T0).unwrap();
        b.insert_if_absent(&id(2), "", pin(2, 0), T0).unwrap();
        b.insert_if_absent(&id(1), "", pin(3, 1), T0).unwrap();
        b.replace(&id(1), pin(1, 2), T0).unwrap();
        let (h, pins) = b.drain_scope(&id(1)).expect("dirty");
        assert_eq!(h.scope_id, id(1));
        let mut got: Vec<(u8, u8, bool)> = pins.iter().map(|d| (d.pin.item[0], d.pin.level, d.replaces.is_some())).collect();
        got.sort();
        assert_eq!(got, vec![(1, 2, true), (3, 1, false)]);
        assert_eq!(b.drain_scope(&id(1)), None, "nothing left of it");
        assert_eq!(b.stats().dirty, 2, "the other conversation's header and pin stay queued");
        b.requeue_marked(vec![(h, pins)]);
        let again = b.drain_dirty_marked(10);
        let one = again.iter().find(|(h, _)| h.scope_id == id(1)).expect("requeued");
        assert_eq!(one.1.len(), 2);
        assert!(one.1.iter().any(|d| d.pin.item == [1; 16] && d.replaces == Some([1 ^ 0xff; 16])));
        assert_eq!(b.drain_scope(&id(9)), None);
        assert_eq!(b.stats().dirty, 0);
    }

    #[test]
    fn invalid_pins_and_workspaces_are_refused_with_codes() {
        let b = book(BookConfig::default());
        assert_eq!(
            b.insert_if_absent(&id(1), "", pin(1, 4), T0),
            Err(Error::BadLevel)
        );
        assert_eq!(
            b.insert_if_absent(&id(1), "a\u{0}", pin(1, 0), T0),
            Err(Error::BadWorkspace)
        );
        b.touch(&id(1), "ws1", T0).unwrap();
        assert_eq!(b.touch(&id(1), "ws2", T0), Err(Error::BadWorkspace));
        assert_eq!(
            b.insert_if_absent(&id(1), "ws2", pin(1, 0), T0),
            Err(Error::BadWorkspace)
        );
    }

    #[test]
    fn ttl_counts_from_last_use() {
        let cfg = BookConfig {
            ttl_s: 600,
            ..Default::default()
        };
        let b = book(cfg);
        assert_eq!(b.touch(&id(1), "", T0), Ok(true));
        b.insert_if_absent(&id(1), "", pin(1, 0), T0 + 500).unwrap();
        assert!(b.get(&id(1), &[1; 16], T0 + 1099).is_some());
        assert_eq!(b.get(&id(1), &[1; 16], T0 + 1100), None);
        assert_eq!(b.stats().conversations_expired, 1);
        assert_eq!(b.touch(&id(1), "", T0 + 1100), Ok(true));
    }

    #[test]
    fn per_conversation_cap() {
        let b = book(BookConfig {
            max_pins_per_conversation: 2,
            ..Default::default()
        });
        for i in 0..2 {
            assert_eq!(
                b.insert_if_absent(&id(1), "", pin(i, 0), T0),
                Ok(InsertOutcome::Inserted)
            );
        }
        assert_eq!(
            b.insert_if_absent(&id(1), "", pin(7, 0), T0),
            Ok(InsertOutcome::Capped)
        );
        assert_eq!(b.stats().pins_capped, 1);
    }

    #[test]
    fn global_cap_evicts_the_least_recently_used_conversation() {
        let b = book(BookConfig {
            max_conversations: 2,
            ..Default::default()
        });
        b.touch(&id(1), "", T0).unwrap();
        b.touch(&id(2), "", T0).unwrap();
        b.get(&id(1), &[0; 16], T0); // 1 is now more recent than 2
        b.touch(&id(3), "", T0).unwrap();
        assert_eq!(b.touch(&id(2), "", T0), Ok(true), "2 was evicted");
        assert_eq!(b.stats().conversations_evicted, 2);
    }

    #[test]
    fn byte_cap_evicts_and_bounds_one_conversation() {
        let b = book(BookConfig {
            max_bytes: 2_000,
            ..Default::default()
        });
        for i in 0..100u8 {
            let _ = b.insert_if_absent(&id(i % 5), "", pin(i, 0), T0);
        }
        assert!(b.stats().bytes <= 2_000, "{:?}", b.stats());
        let big = Pin {
            mask: Some((0..1_000).collect()),
            ..pin(200, 1)
        };
        assert_eq!(
            b.insert_if_absent(&id(9), "", big, T0),
            Ok(InsertOutcome::Capped)
        );
    }

    #[test]
    fn load_respects_compat_expiry_existing_and_invalid() {
        let b = book(BookConfig::default());
        let mut other = header(1, T0);
        other.compat = Compat::from_parts(&[b"other"]);
        assert_eq!(b.load(&other, vec![pin(1, 0)], T0).ignored, Some("compat"));
        assert_eq!(
            b.load(&header(1, T0 - DEFAULT_TTL_S), vec![pin(1, 0)], T0)
                .ignored,
            Some("expired")
        );
        b.insert_if_absent(&id(1), "", pin(1, 2), T0).unwrap();
        let r = b.load(&header(1, T0), vec![pin(1, 0), pin(2, 0), pin(3, 9)], T0);
        assert_eq!(
            (r.loaded, r.kept_existing, r.invalid, r.ignored),
            (1, 1, 1, None)
        );
        assert_eq!(
            b.get(&id(1), &[1; 16], T0).unwrap().level,
            2,
            "what was sent wins locally"
        );
        // Loaded pins are not dirty: only the inserted pin and the header are.
        let d = b.drain_dirty(100);
        assert_eq!(d.len(), 1);
        assert_eq!(d[0].1, vec![pin(1, 2)]);
    }

    #[test]
    fn a_future_last_used_cannot_extend_the_ttl() {
        let b = book(BookConfig {
            ttl_s: 600,
            ..Default::default()
        });
        let mut h = header(1, u32::MAX - 10);
        h.expires = u32::MAX;
        assert_eq!(b.load(&h, vec![pin(1, 0)], T0).loaded, 1);
        assert!(b.get(&id(1), &[1; 16], T0 + 599).is_some());
        assert!(b.get(&id(1), &[1; 16], T0 + 600).is_none());
    }

    #[test]
    fn drained_replacements_carry_the_out_digest_they_replace() {
        let b = book(BookConfig {
            shards: 1,
            ..Default::default()
        });
        // A loaded pin (what a store holds) and a new one.
        b.load(&header(1, T0), vec![pin(1, 0)], T0);
        b.insert_if_absent(&id(1), "", pin(2, 0), T0).unwrap();
        let mut p1 = pin(1, 3);
        p1.out = [0x11; 16];
        assert_eq!(b.replace(&id(1), p1.clone(), T0), Ok(true));
        // Replaced twice before a flush: the store still holds the first value.
        let mut p1b = pin(1, 2);
        p1b.out = [0x22; 16];
        assert_eq!(b.replace(&id(1), p1b.clone(), T0), Ok(true));
        let d = b.drain_dirty_marked(100);
        assert_eq!(d.len(), 1);
        let got: Vec<(u8, Option<Digest>)> =
            d[0].1.iter().map(|x| (x.pin.item[0], x.replaces)).collect();
        assert_eq!(got, vec![(2, None), (1, Some(pin(1, 0).out))]);
        assert_eq!(d[0].1[1].pin, p1b);
        // A failed write gives the batch back with its marks.
        b.requeue_marked(d);
        let again = b.drain_dirty_marked(100);
        let got: Vec<(u8, Option<Digest>)> = again[0]
            .1
            .iter()
            .map(|x| (x.pin.item[0], x.replaces))
            .collect();
        assert_eq!(got, vec![(2, None), (1, Some(pin(1, 0).out))]);
        // Once written, a later drain has no mark left.
        assert!(b.drain_dirty_marked(100).is_empty());
        let mut p1c = pin(1, 1);
        p1c.out = [0x33; 16];
        b.replace(&id(1), p1c, T0).unwrap();
        let d = b.drain_dirty_marked(100);
        assert_eq!(d[0].1[0].replaces, Some([0x22; 16]));
        // The plain drain strips the marks; clearing forgets them.
        b.replace(&id(1), pin(1, 0), T0).unwrap();
        b.clear();
        assert!(b.drain_dirty_marked(100).is_empty());
    }

    #[test]
    fn drain_respects_max_and_requeue_restores() {
        let b = book(BookConfig {
            shards: 1,
            ..Default::default()
        });
        for i in 0..5 {
            b.insert_if_absent(&id(1), "", pin(i, 0), T0).unwrap();
        }
        let first = b.drain_dirty(3);
        assert_eq!(first.len(), 1);
        assert_eq!(
            first[0].1.iter().map(|p| p.item[0]).collect::<Vec<_>>(),
            vec![0, 1, 2]
        );
        b.requeue(first);
        let rest = b.drain_dirty(100);
        assert_eq!(
            rest[0].1.iter().map(|p| p.item[0]).collect::<Vec<_>>(),
            vec![3, 4, 0, 1, 2]
        );
        assert!(b.drain_dirty(100).is_empty());
        assert_eq!(b.stats().dirty, 0);
    }

    #[test]
    fn dirty_cap_drops_the_oldest() {
        let b = book(BookConfig {
            shards: 1,
            max_dirty: 3,
            ..Default::default()
        });
        for i in 0..4 {
            b.insert_if_absent(&id(1), "", pin(i, 0), T0).unwrap();
        }
        // Queue: header, p0, p1, p2, p3 → capped at 3: p1, p2, p3 survive.
        let d = b.drain_dirty(100);
        assert_eq!(
            d[0].1.iter().map(|p| p.item[0]).collect::<Vec<_>>(),
            vec![1, 2, 3]
        );
        assert_eq!(b.stats().pins_dropped, 1);
        assert_eq!(b.stats().pins, 4, "dropped pins stay usable in memory");
    }

    #[test]
    fn evicted_conversations_leave_no_dirty_entries() {
        let b = book(BookConfig {
            max_conversations: 1,
            ..Default::default()
        });
        b.insert_if_absent(&id(1), "", pin(1, 0), T0).unwrap();
        b.insert_if_absent(&id(2), "", pin(2, 0), T0).unwrap();
        let d = b.drain_dirty(100);
        assert_eq!(d.len(), 1);
        assert_eq!(d[0].0.scope_id, id(2));
        assert_eq!(b.stats().dirty, 0);
    }

    #[test]
    fn concurrent_use_keeps_counts_consistent() {
        let b = Arc::new(book(BookConfig {
            max_conversations: 50,
            ..Default::default()
        }));
        let hs: Vec<_> = (0..8u8)
            .map(|t| {
                let b = Arc::clone(&b);
                std::thread::spawn(move || {
                    for i in 0..2_000u32 {
                        let scope = [(i % 97) as u8, t, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0];
                        let p = Pin {
                            item: [(i % 251) as u8; 16],
                            ..pin(0, 1)
                        };
                        let _ = b.insert_if_absent(&scope, "", p, T0);
                        let _ = b.get(&scope, &[1; 16], T0);
                        if i % 100 == 0 {
                            b.drain_dirty(50);
                        }
                    }
                })
            })
            .collect();
        for h in hs {
            h.join().unwrap();
        }
        let st = b.stats();
        assert!(st.conversations <= 50, "{st:?}");
        b.clear();
        let st = b.stats();
        assert_eq!(
            (st.conversations, st.pins, st.bytes, st.dirty),
            (0, 0, 0, 0)
        );
    }
}
