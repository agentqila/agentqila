//! Record-once across a restart (CR16): which pieces of a conversation were already sent (and recorded) in an
//! earlier request, ported from the proxy's Python `SeenHistory` with keyed piece digests.
//!
//! Claude Code resends the whole conversation on every call. Each piece is still processed in full, but a piece
//! that is byte-identical, at the same position, to one sent in an earlier request of the same conversation is not
//! recorded again. A piece is keyed by `seen_digest(key, scope_id, position, text)`, so the same short text at a new
//! position is new, and two conversations or workspaces never share a digest.
//!
//! The proxy's conversation key hashes the first message only, so one scope holds up to `max_instances` instances,
//! each remembering its seen digests and the shape of its last request. A request continues an instance when it has
//! at least as many pieces and matches that last request at its first and its last piece; it continues the longest
//! such instance, else it starts a new one (every piece recorded). Bounds: the `max_conversations` most recently used
//! scopes, `max_pieces` seen digests per instance (an instance over the cap starts over), `max_instances` per scope
//! (least recently used evicted). Every rule is the Python reference's, checked by the `seen` conformance cases.
//!
//! Persistence: a scope begun as persistent is flushed as one content-free payload per conversation (keyed digests,
//! counts; [`encode_payload`]), latest wins, and loaded back after a restart ([`SeenBook::load`]). A malformed or
//! missing payload only means the conversation is recorded again (today's behaviour), never that a piece is skipped
//! that should be recorded.

use crate::digest::{seen_digest_bytes, Digest};
use crate::key::Key;
use crate::Error;
use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::{Arc, Mutex, MutexGuard};

/// The payload encoding's version.
pub const SEEN_VERSION: u8 = 1;
/// Most instances one payload may carry.
pub const MAX_SEEN_INSTANCES: usize = 64;
/// Most seen digests one instance may carry in a payload (1 MiB of digests: one database row).
pub const MAX_SEEN_PER_INSTANCE: usize = 1 << 16;
/// The largest payload [`SeenBook::drain_dirty`] writes for one conversation: older instances that do not fit are
/// left out (they are recorded again after a restart).
pub const MAX_SEEN_PAYLOAD: usize = 2 << 20;
/// Most restored guard views (CR17) a book keeps until the guard takes them: as many as the pin book's
/// conversations (`BookConfig::max_conversations`), so a restart restores the guard's view of every conversation it
/// restores pins for, not only of the `max_conversations` (64) the record-once state keeps. Oldest dropped first.
pub const MAX_RESTORED_VIEWS: usize = 20_000;

/// Bounds of a [`SeenBook`] (the Python reference's defaults).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SeenConfig {
    /// Most recently used scopes kept.
    pub max_conversations: usize,
    /// Seen digests per instance (over the cap the instance starts over).
    pub max_pieces: usize,
    /// Instances per scope.
    pub max_instances: usize,
}

impl Default for SeenConfig {
    fn default() -> Self {
        SeenConfig {
            max_conversations: 64,
            max_pieces: 50_000,
            max_instances: 8,
        }
    }
}

/// The shape of an instance's last request: its piece count and its first and last piece digests (all the
/// matching rule reads).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Last {
    len: usize,
    first: Digest,
    last: Digest,
}

#[derive(Debug, Default)]
struct Instance {
    seen: HashSet<Digest>,
    last: Option<Last>,
}

type Shared = Arc<Mutex<Instance>>;

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

struct Conv {
    /// Least recently used first.
    instances: Vec<Shared>,
    tick: u64,
    workspace: String,
    persist: bool,
    last_used: u32,
    dirty: bool,
    /// `dirty` only because of [`SeenBook::note_meta`]: the instances equal what was last written, so a payload
    /// another replica wrote since may replace them ([`SeenBook::load_newer`]) without losing a recorded piece.
    meta_only: bool,
    /// The guard's view of the conversation's last call (saved with the payload).
    meta: Option<ConvMeta>,
}

/// The longest model id kept in [`ConvMeta`].
pub const MAX_META_MODEL: usize = 128;

/// What the guard needs to predict a restored conversation's cache (CR17): when its last call was, whether it uses
/// the 1-hour cache, and its model (an id: `[A-Za-z0-9._:/@-]`, at most [`MAX_META_MODEL`] bytes). No content.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConvMeta {
    /// The last call, in seconds.
    pub at: u32,
    /// The conversation writes the 1-hour cache.
    pub uses_1h: bool,
    /// The model id.
    pub model: String,
}

/// True for a model id a store may keep (the Postgres `model` column's CHECK).
pub fn valid_model(model: &str) -> bool {
    model.len() <= MAX_META_MODEL
        && model.bytes().all(|b| b.is_ascii_alphanumeric() || b"._:/@-".contains(&b))
}

const META_TAG: u8 = b'M';

#[derive(Default)]
struct Inner {
    convs: HashMap<Digest, Conv>,
    tick: u64,
    /// What a load restored, handed to the guard once ([`SeenBook::take_restored`]): kept apart from `convs`, so
    /// the record-once bound does not drop it (bounded by [`MAX_RESTORED_VIEWS`]). The value carries its sequence.
    restored: HashMap<Digest, (ConvMeta, u64)>,
    /// Insertion order of `restored` (scope, sequence); entries of taken or replaced views are skipped.
    order: VecDeque<(Digest, u64)>,
    seq: u64,
}

impl Inner {
    /// Keep `meta` as the scope's restored view (the newest), dropping the oldest views over the bound.
    fn put_restored(&mut self, scope_id: Digest, meta: ConvMeta) {
        self.seq += 1;
        let seq = self.seq;
        self.restored.insert(scope_id, (meta, seq));
        self.order.push_back((scope_id, seq));
        while self.restored.len() > MAX_RESTORED_VIEWS {
            let Some((id, s)) = self.order.pop_front() else { break };
            if self.restored.get(&id).is_some_and(|(_, cur)| *cur == s) {
                self.restored.remove(&id);
            }
        }
        if self.order.len() > 2 * MAX_RESTORED_VIEWS {
            let live = &self.restored;
            self.order.retain(|(id, s)| live.get(id).is_some_and(|(_, cur)| cur == s));
        }
    }

    fn next_tick(&mut self) -> u64 {
        self.tick += 1;
        self.tick
    }

    /// Drop least recently used scopes until at most `max` remain.
    fn evict(&mut self, max: usize) {
        while self.convs.len() > max {
            let Some(oldest) = self.convs.iter().min_by_key(|(_, c)| c.tick).map(|(id, _)| *id) else {
                return;
            };
            self.convs.remove(&oldest);
        }
    }
}

/// The bounded record-once book. Thread-safe; one lock for the scopes and one per instance, never held together.
pub struct SeenBook {
    cfg: SeenConfig,
    inner: Mutex<Inner>,
}

/// One drained conversation for a store: its scope id, workspace, last use and payload ([`encode_payload`]).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SeenDrained {
    /// The conversation's scope id.
    pub scope_id: Digest,
    /// Its workspace id.
    pub workspace: String,
    /// Its last committed request, in seconds.
    pub last_used: u32,
    /// The content-free payload (with the conversation's [`ConvMeta`] when known).
    pub payload: Vec<u8>,
    /// Only the guard's meta changed since the scope was last drained or loaded: its instances are what the store
    /// already got from this process (or older). A shared store writes the meta only, never these instances over a
    /// newer copy another replica wrote meanwhile (C3 G7: such a stale overwrite re-recorded pieces).
    pub meta_only: bool,
}

/// What [`SeenBook::load`] did.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SeenLoad {
    /// The conversation was loaded.
    Loaded,
    /// The process already has this conversation: what it saw itself wins.
    Exists,
}

impl SeenBook {
    /// An empty book (every bound at least 1).
    pub fn new(cfg: SeenConfig) -> SeenBook {
        SeenBook {
            cfg: SeenConfig {
                max_conversations: cfg.max_conversations.max(1),
                max_pieces: cfg.max_pieces.max(1),
                max_instances: cfg.max_instances.max(1),
            },
            inner: Mutex::new(Inner::default()),
        }
    }

    /// The bounds in force.
    pub fn config(&self) -> SeenConfig {
        self.cfg
    }

    /// The keyed digest of one piece ([`seen_digest_bytes`]).
    pub fn piece(key: &Key, scope_id: &Digest, position: &str, text: &[u8]) -> Digest {
        seen_digest_bytes(key, scope_id, position, text)
    }

    /// Start one request of the scope `scope_id`. `keys` is the request's ordered `(position, digest)` list. A
    /// disabled request (`enabled == false`) remembers nothing and calls every piece new. `persist` marks the scope
    /// for the store (set when the scope is created). Call `is_new` / `mark` per piece and [`SeenBook::commit`].
    pub fn begin(
        &self,
        scope_id: &Digest,
        workspace: &str,
        persist: bool,
        keys: Vec<(String, Digest)>,
        enabled: bool,
    ) -> SeenRequest {
        let order = keys.iter().map(|(_, d)| *d).collect::<Vec<_>>();
        let shape = (!order.is_empty()).then(|| Last {
            len: order.len(),
            first: order[0],
            last: order[order.len() - 1],
        });
        let mut req = SeenRequest {
            instance: None,
            scope_id: *scope_id,
            keys: keys.into_iter().collect(),
            shape,
            marked: Vec::new(),
            marked_set: HashSet::new(),
            new: 0,
            resent: 0,
            max_pieces: self.cfg.max_pieces,
        };
        if !enabled {
            return req;
        }
        let mut inner = lock(&self.inner);
        let tick = inner.next_tick();
        let created = !inner.convs.contains_key(scope_id);
        if created {
            inner.convs.insert(
                *scope_id,
                Conv {
                    instances: Vec::new(),
                    tick,
                    workspace: workspace.to_string(),
                    persist,
                    last_used: 0,
                    dirty: false,
                    meta_only: false,
                    meta: None,
                },
            );
            inner.evict(self.cfg.max_conversations);
        }
        let Some(conv) = inner.convs.get_mut(scope_id) else {
            return req;
        };
        conv.tick = tick;
        let mut best: Option<(usize, usize)> = None; // (index, last len)
        for (i, inst) in conv.instances.iter().enumerate() {
            let Some(last) = lock(inst).last else {
                continue;
            };
            if order.len() >= last.len
                && order[0] == last.first
                && order[last.len - 1] == last.last
                && best.is_none_or(|(_, n)| last.len > n)
            {
                best = Some((i, last.len));
            }
        }
        let inst = match best {
            None => {
                let inst = Shared::default();
                conv.instances.push(inst.clone());
                while conv.instances.len() > self.cfg.max_instances {
                    conv.instances.remove(0);
                }
                inst
            }
            Some((i, _)) => {
                let inst = conv.instances.remove(i);
                conv.instances.push(inst.clone());
                inst
            }
        };
        req.instance = Some(inst);
        req
    }

    /// Remember the request's marked pieces and its shape for later requests (and mark the scope for the store).
    pub fn commit(&self, req: &mut SeenRequest, now: u32) {
        let Some(inst) = req.instance.clone() else {
            return;
        };
        {
            let mut i = lock(&inst);
            if i.seen.len() + req.marked.len() > req.max_pieces {
                i.seen.clear();
            }
            let from = req.marked.len().saturating_sub(req.max_pieces);
            i.seen.extend(req.marked[from..].iter().copied());
            if let Some(shape) = req.shape {
                i.last = Some(shape);
            }
        }
        req.marked.clear();
        req.marked_set.clear();
        let mut inner = lock(&self.inner);
        if let Some(conv) = inner.convs.get_mut(&req.scope_id) {
            if conv.instances.iter().any(|x| Arc::ptr_eq(x, &inst)) {
                conv.last_used = conv.last_used.max(now);
                conv.dirty = conv.persist;
                conv.meta_only = false;
            }
        }
    }

    /// Seen digests over every instance of the scope.
    pub fn size(&self, scope_id: &Digest) -> usize {
        let inner = lock(&self.inner);
        inner
            .convs
            .get(scope_id)
            .map_or(0, |c| c.instances.iter().map(|i| lock(i).seen.len()).sum())
    }

    /// Scopes held.
    pub fn conversations(&self) -> usize {
        lock(&self.inner).convs.len()
    }

    /// Persistent scopes changed since they were last drained.
    pub fn dirty(&self) -> usize {
        lock(&self.inner).convs.values().filter(|c| c.dirty).count()
    }

    /// Take up to `max` changed persistent scopes (least recently used first) as payloads; they are clean until
    /// their next commit. A failed write gives them back with [`SeenBook::requeue`].
    pub fn drain_dirty(&self, max: usize) -> Vec<SeenDrained> {
        let mut inner = lock(&self.inner);
        let mut ids: Vec<(u64, Digest)> = inner
            .convs
            .iter()
            .filter(|(_, c)| c.dirty && c.persist)
            .map(|(id, c)| (c.tick, *id))
            .collect();
        ids.sort_unstable();
        ids.truncate(max);
        let mut out = Vec::with_capacity(ids.len());
        for (_, id) in ids {
            let Some(conv) = inner.convs.get_mut(&id) else {
                continue;
            };
            let meta_only = conv.meta_only;
            conv.dirty = false;
            conv.meta_only = false;
            out.push(SeenDrained {
                scope_id: id,
                workspace: conv.workspace.clone(),
                last_used: conv.last_used,
                payload: with_meta(encode_instances(&conv.instances), conv.meta.as_ref()),
                meta_only,
            });
        }
        out
    }

    /// Take one changed persistent scope as a payload (it is clean until its next commit), `None` when it is not
    /// changed or not held. For the write-through of one request (C3 R3 SO16, SO18); a failed write gives it back
    /// with [`SeenBook::requeue`].
    pub fn drain_scope(&self, scope_id: &Digest) -> Option<SeenDrained> {
        let mut inner = lock(&self.inner);
        let conv = inner.convs.get_mut(scope_id).filter(|c| c.dirty && c.persist)?;
        let meta_only = conv.meta_only;
        conv.dirty = false;
        conv.meta_only = false;
        Some(SeenDrained {
            scope_id: *scope_id,
            workspace: conv.workspace.clone(),
            last_used: conv.last_used,
            payload: with_meta(encode_instances(&conv.instances), conv.meta.as_ref()),
            meta_only,
        })
    }

    /// Mark drained scopes changed again (their write failed); scopes evicted since are skipped.
    pub fn requeue(&self, scope_ids: &[Digest]) {
        let mut inner = lock(&self.inner);
        for id in scope_ids {
            if let Some(c) = inner.convs.get_mut(id) {
                c.dirty = c.persist;
                c.meta_only = false;
            }
        }
    }

    /// Load a stored conversation (a payload from [`encode_payload`]) as the most recently used scope, unless the
    /// process already has it. Instances beyond `max_instances` (the oldest) are left out, and an instance over
    /// `max_pieces` starts over, as a commit would. A malformed payload loads nothing ([`Error::BadSeen`]).
    pub fn load(
        &self,
        scope_id: &Digest,
        workspace: &str,
        last_used: u32,
        payload: &[u8],
    ) -> Result<SeenLoad, Error> {
        self.load_with(scope_id, workspace, last_used, payload, false)
    }

    /// [`SeenBook::load`] of a payload another replica stored after this process's copy of the scope (C3 R3 SO18,
    /// read-through): it replaces the scope's instances, unless the scope has uncommitted changes of this process
    /// (`dirty`: what it saw itself wins until written) or belongs to another workspace ([`SeenLoad::Exists`]). The
    /// restored guard view is not handed out again for a scope already held. A malformed payload changes nothing.
    pub fn load_newer(
        &self,
        scope_id: &Digest,
        workspace: &str,
        last_used: u32,
        payload: &[u8],
    ) -> Result<SeenLoad, Error> {
        self.load_with(scope_id, workspace, last_used, payload, true)
    }

    fn load_with(
        &self,
        scope_id: &Digest,
        workspace: &str,
        last_used: u32,
        payload: &[u8],
        newer: bool,
    ) -> Result<SeenLoad, Error> {
        let (decoded, meta) = decode_full(payload)?;
        let mut inner = lock(&self.inner);
        let held = inner.convs.contains_key(scope_id);
        if held {
            let replace = newer
                && inner
                    .convs
                    .get(scope_id)
                    .is_some_and(|c| (!c.dirty || c.meta_only) && c.persist && c.workspace == workspace);
            if !replace {
                return Ok(SeenLoad::Exists);
            }
        }
        let skip = decoded.len().saturating_sub(self.cfg.max_instances);
        let instances = decoded
            .into_iter()
            .skip(skip)
            .map(|mut i| {
                if i.seen.len() > self.cfg.max_pieces {
                    i.seen.clear();
                }
                Arc::new(Mutex::new(i))
            })
            .collect();
        let tick = inner.next_tick();
        // A replaced scope that was dirty only for its meta keeps that (newer) meta and stays queued for the flusher.
        let keep_dirty = inner.convs.get(scope_id).is_some_and(|c| c.dirty && c.meta_only);
        let (last_used, meta_kept) = match inner.convs.get(scope_id) {
            Some(c) if keep_dirty => (c.last_used.max(last_used), c.meta.clone().or_else(|| meta.clone())),
            Some(c) => (c.last_used.max(last_used), meta.clone().or_else(|| c.meta.clone())),
            None => (last_used, meta.clone()),
        };
        inner.convs.insert(
            *scope_id,
            Conv {
                instances,
                tick,
                workspace: workspace.to_string(),
                persist: true,
                last_used,
                dirty: keep_dirty,
                meta_only: keep_dirty,
                meta: meta_kept,
            },
        );
        if let Some(m) = meta.filter(|_| !held) {
            inner.put_restored(*scope_id, m);
        }
        inner.evict(self.cfg.max_conversations);
        Ok(SeenLoad::Loaded)
    }

    /// Note the guard's view of the scope's last call (a persistent scope only; marks it for the store). An invalid
    /// model id is not kept.
    pub fn note_meta(&self, scope_id: &Digest, model: &str, uses_1h: bool, at: u32) {
        let mut inner = lock(&self.inner);
        if let Some(c) = inner.convs.get_mut(scope_id) {
            if c.persist && valid_model(model) {
                let m = ConvMeta { at, uses_1h, model: model.to_string() };
                if c.meta.as_ref() != Some(&m) {
                    c.meta = Some(m);
                    c.meta_only = c.meta_only || !c.dirty;
                    c.dirty = true;
                }
            }
        }
    }

    /// What a load restored for the scope, once (then `None`): the host registers it with the guard.
    pub fn take_restored(&self, scope_id: &Digest) -> Option<ConvMeta> {
        lock(&self.inner).restored.remove(scope_id).map(|(m, _)| m)
    }

    /// Forget everything.
    pub fn clear(&self) {
        let mut inner = lock(&self.inner);
        inner.convs.clear();
        inner.restored.clear();
        inner.order.clear();
    }
}

/// One request's view of a [`SeenBook`]: decides, per piece, whether to record it.
pub struct SeenRequest {
    instance: Option<Shared>,
    scope_id: Digest,
    keys: HashMap<String, Digest>,
    shape: Option<Last>,
    /// In marking order, duplicates kept (the cap counts them, as the reference does).
    marked: Vec<Digest>,
    marked_set: HashSet<Digest>,
    /// Pieces counted new.
    pub new: u64,
    /// Pieces counted resent.
    pub resent: u64,
    max_pieces: usize,
}

impl SeenRequest {
    fn seen(&self, position: &str) -> bool {
        match (self.keys.get(position), &self.instance) {
            (Some(k), Some(inst)) => lock(inst).seen.contains(k),
            _ => false,
        }
    }

    /// True when the piece at `position` is new to this conversation (record it); false when it was sent unchanged
    /// in an earlier request (counted resent). Unknown positions are new.
    pub fn is_new(&mut self, position: &str) -> bool {
        if self.seen(position) {
            self.resent += 1;
            return false;
        }
        true
    }

    /// True when the piece at `position` was sent unchanged in an earlier request; counts nothing.
    pub fn seen_before(&self, position: &str) -> bool {
        self.seen(position)
    }

    /// Keep the piece at `position` for later requests without counting it.
    pub fn remember(&mut self, position: &str) {
        if self.instance.is_none() {
            return;
        }
        if let Some(k) = self.keys.get(position).copied() {
            if self.marked_set.insert(k) {
                self.marked.push(k);
            }
        }
    }

    /// The piece at `position` was processed (and recorded, when new).
    pub fn mark(&mut self, position: &str) {
        if self.seen(position) {
            return;
        }
        self.new += 1;
        if let Some(k) = self.keys.get(position).copied() {
            self.marked_set.insert(k);
            self.marked.push(k);
        }
    }
}

// ---- payload ----

/// One database row of a payload: `(instance, last_order, seen)` ([`payload_to_rows`]).
pub type SeenRow = (u16, Vec<u8>, Vec<u8>);

fn encode_instance(out: &mut Vec<u8>, inst: &Instance) {
    match inst.last {
        Some(l) => {
            out.extend_from_slice(&(l.len as u32).to_le_bytes());
            out.extend_from_slice(&l.first);
            out.extend_from_slice(&l.last);
        }
        None => out.extend_from_slice(&0u32.to_le_bytes()),
    }
    let mut seen: Vec<&Digest> = inst.seen.iter().collect();
    seen.sort_unstable();
    out.extend_from_slice(&(seen.len() as u32).to_le_bytes());
    for d in seen {
        out.extend_from_slice(d);
    }
}

fn instance_size(inst: &Instance) -> usize {
    4 + inst.last.map_or(0, |_| 32) + 4 + 16 * inst.seen.len()
}

/// The payload of a scope's instances (oldest first): the most recent instances that fit [`MAX_SEEN_PAYLOAD`], each
/// with at most [`MAX_SEEN_PER_INSTANCE`] digests (a larger one is left out).
fn encode_instances(instances: &[Shared]) -> Vec<u8> {
    let guards: Vec<MutexGuard<'_, Instance>> = instances.iter().map(|i| lock(i)).collect();
    let mut keep = Vec::new();
    let mut size = 2;
    for g in guards.iter().rev() {
        let n = instance_size(g);
        if g.seen.len() > MAX_SEEN_PER_INSTANCE || keep.len() == MAX_SEEN_INSTANCES {
            continue;
        }
        if size + n > MAX_SEEN_PAYLOAD {
            break;
        }
        size += n;
        keep.push(&**g);
    }
    keep.reverse();
    let mut out = Vec::with_capacity(size);
    out.push(SEEN_VERSION);
    out.push(keep.len() as u8);
    for inst in keep {
        encode_instance(&mut out, inst);
    }
    out
}

/// The canonical payload of instances given as `(last_len, first, last, seen)` (oldest first; `last_len == 0` for
/// an instance with no request yet). For tests and fixtures; the book writes its own state.
pub fn encode_payload(instances: &[(u32, Digest, Digest, Vec<Digest>)]) -> Vec<u8> {
    let shared: Vec<Shared> = instances
        .iter()
        .map(|(len, first, last, seen)| {
            Arc::new(Mutex::new(Instance {
                seen: seen.iter().copied().collect(),
                last: (*len > 0).then_some(Last {
                    len: *len as usize,
                    first: *first,
                    last: *last,
                }),
            }))
        })
        .collect();
    encode_instances(&shared)
}

struct Reader<'a> {
    b: &'a [u8],
    at: usize,
}

impl<'a> Reader<'a> {
    fn take(&mut self, n: usize) -> Result<&'a [u8], Error> {
        let end = self.at.checked_add(n).ok_or(Error::BadSeen)?;
        let s = self.b.get(self.at..end).ok_or(Error::BadSeen)?;
        self.at = end;
        Ok(s)
    }
    fn u32(&mut self) -> Result<u32, Error> {
        let s = self.take(4)?;
        Ok(u32::from_le_bytes([s[0], s[1], s[2], s[3]]))
    }
    fn digest(&mut self) -> Result<Digest, Error> {
        let mut d = [0u8; 16];
        d.copy_from_slice(self.take(16)?);
        Ok(d)
    }
}

fn read_instance(r: &mut Reader<'_>) -> Result<Instance, Error> {
    let len = r.u32()?;
    let last = if len == 0 {
        None
    } else {
        Some(Last {
            len: len as usize,
            first: r.digest()?,
            last: r.digest()?,
        })
    };
    let n = r.u32()? as usize;
    // Bounded before allocating: the count must fit the cap and the bytes left.
    if n > MAX_SEEN_PER_INSTANCE || n.saturating_mul(16) > r.b.len() - r.at {
        return Err(Error::BadSeen);
    }
    let mut seen = HashSet::with_capacity(n);
    let mut prev: Option<Digest> = None;
    for _ in 0..n {
        let d = r.digest()?;
        if prev.is_some_and(|p| p >= d) {
            return Err(Error::BadSeen); // canonical: strictly increasing
        }
        prev = Some(d);
        seen.insert(d);
    }
    Ok(Instance { seen, last })
}

fn decode_payload(payload: &[u8]) -> Result<Vec<Instance>, Error> {
    decode_full(payload).map(|(i, _)| i)
}

/// `payload` with the meta trailer `M | uses_1h u8 | at u32 | model_len u8 | model` appended (when given).
pub fn with_meta(mut payload: Vec<u8>, meta: Option<&ConvMeta>) -> Vec<u8> {
    if let Some(m) = meta.filter(|m| valid_model(&m.model)) {
        payload.push(META_TAG);
        payload.push(u8::from(m.uses_1h));
        payload.extend_from_slice(&m.at.to_le_bytes());
        payload.push(m.model.len() as u8);
        payload.extend_from_slice(m.model.as_bytes());
    }
    payload
}

/// The meta trailer of a payload, if any (malformed: [`Error::BadSeen`]).
pub fn payload_meta(payload: &[u8]) -> Result<Option<ConvMeta>, Error> {
    decode_full(payload).map(|(_, m)| m)
}

fn decode_full(payload: &[u8]) -> Result<(Vec<Instance>, Option<ConvMeta>), Error> {
    if payload.len() > MAX_SEEN_PAYLOAD + 1024 {
        return Err(Error::BadSeen);
    }
    let mut r = Reader { b: payload, at: 0 };
    let head = r.take(2)?;
    if head[0] != SEEN_VERSION || usize::from(head[1]) > MAX_SEEN_INSTANCES {
        return Err(Error::BadSeen);
    }
    let mut out = Vec::with_capacity(usize::from(head[1]));
    for _ in 0..head[1] {
        out.push(read_instance(&mut r)?);
    }
    let mut meta = None;
    if r.at < payload.len() {
        if r.take(1)?[0] != META_TAG {
            return Err(Error::BadSeen);
        }
        let flag = r.take(1)?[0];
        let at = r.u32()?;
        let n = usize::from(r.take(1)?[0]);
        let model = std::str::from_utf8(r.take(n)?).map_err(|_| Error::BadSeen)?;
        if flag > 1 || !valid_model(model) {
            return Err(Error::BadSeen);
        }
        meta = Some(ConvMeta { at, uses_1h: flag == 1, model: model.to_string() });
    }
    if r.at != payload.len() {
        return Err(Error::BadSeen);
    }
    Ok((out, meta))
}

/// Check a payload without loading it (`Ok(instances)` or [`Error::BadSeen`]).
pub fn validate_payload(payload: &[u8]) -> Result<usize, Error> {
    decode_payload(payload).map(|v| v.len())
}

/// A payload as database rows, one per instance: `(instance, last_order, seen)` where `last_order` is
/// `version | last_len u32 | [first | last]` and `seen` the sorted digests. Every row is at most 1 MiB.
pub fn payload_to_rows(payload: &[u8]) -> Result<Vec<SeenRow>, Error> {
    let instances = decode_payload(payload)?; // the meta trailer goes to the conversation row's columns
    Ok(instances
        .iter()
        .enumerate()
        .map(|(i, inst)| {
            let mut buf = Vec::new();
            encode_instance(&mut buf, inst);
            let split = 4 + inst.last.map_or(0, |_| 32);
            let mut last_order = vec![SEEN_VERSION];
            last_order.extend_from_slice(&buf[..split]);
            (i as u16, last_order, buf[split + 4..].to_vec())
        })
        .collect())
}

/// The payload of database rows from [`payload_to_rows`] (instances numbered `0..n`, in order). A missing, extra
/// or malformed row refuses the whole conversation ([`Error::BadSeen`]): it is then recorded again.
pub fn payload_from_rows(rows: &[SeenRow]) -> Result<Vec<u8>, Error> {
    if rows.len() > MAX_SEEN_INSTANCES {
        return Err(Error::BadSeen);
    }
    let mut out = vec![SEEN_VERSION, rows.len() as u8];
    for (i, (n, last_order, seen)) in rows.iter().enumerate() {
        if usize::from(*n) != i || last_order.first() != Some(&SEEN_VERSION) || seen.len() % 16 != 0 {
            return Err(Error::BadSeen);
        }
        let shape = &last_order[1..];
        if shape.len() != 4 && shape.len() != 36 {
            return Err(Error::BadSeen);
        }
        let len = u32::from_le_bytes([shape[0], shape[1], shape[2], shape[3]]);
        if (len == 0) != (shape.len() == 4) {
            return Err(Error::BadSeen);
        }
        out.extend_from_slice(shape);
        out.extend_from_slice(&((seen.len() / 16) as u32).to_le_bytes());
        out.extend_from_slice(seen);
    }
    decode_payload(&out)?;
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn d(b: u8) -> Digest {
        [b; 16]
    }

    fn keys(ds: &[(&str, u8)]) -> Vec<(String, Digest)> {
        ds.iter().map(|(p, b)| (p.to_string(), d(*b))).collect()
    }

    fn run(book: &SeenBook, sid: u8, ds: &[(&str, u8)]) -> Vec<bool> {
        let mut r = book.begin(&d(sid), "", true, keys(ds), true);
        let out = ds
            .iter()
            .map(|(p, _)| {
                let n = r.is_new(p);
                r.mark(p);
                n
            })
            .collect();
        book.commit(&mut r, 100);
        out
    }

    #[test]
    fn seen_resent_pieces_are_not_new() {
        let b = SeenBook::new(SeenConfig::default());
        assert_eq!(run(&b, 1, &[("s", 1), ("m0", 2)]), [true, true]);
        assert_eq!(run(&b, 1, &[("s", 1), ("m0", 2), ("m1", 3)]), [false, false, true]);
        assert_eq!(run(&b, 2, &[("s", 1), ("m0", 2)]), [true, true]);
    }

    #[test]
    fn seen_payload_round_trips_and_restores_decisions() {
        let a = SeenBook::new(SeenConfig::default());
        run(&a, 1, &[("s", 1), ("m0", 2)]);
        run(&a, 1, &[("s", 1), ("m0", 2), ("m1", 3)]);
        let drained = a.drain_dirty(10);
        assert_eq!(drained.len(), 1);
        assert_eq!(a.dirty(), 0);
        let b = SeenBook::new(SeenConfig::default());
        assert_eq!(b.load(&d(1), "", 100, &drained[0].payload), Ok(SeenLoad::Loaded));
        assert_eq!(b.load(&d(1), "", 100, &drained[0].payload), Ok(SeenLoad::Exists));
        assert_eq!(run(&b, 1, &[("s", 1), ("m0", 2), ("m1", 3), ("m2", 4)]), [false, false, false, true]);
        let rows = payload_to_rows(&drained[0].payload).unwrap();
        assert!(rows.iter().all(|(_, l, s)| l.len() <= 1 << 20 && s.len() <= 1 << 20));
        assert_eq!(payload_from_rows(&rows).unwrap(), drained[0].payload);
    }

    #[test]
    fn seen_alternating_replicas_record_once_with_drain_scope_and_load_newer() {
        // Replica A and B share one store; each request is written through (drain_scope) and the next replica reads
        // the newer payload (load_newer) before it begins: every piece is new exactly once, as on one replica.
        let (a, b) = (SeenBook::new(SeenConfig::default()), SeenBook::new(SeenConfig::default()));
        run(&a, 7, &[("x", 9)]); // another scope of A stays queued
        let mut store: Option<Vec<u8>> = None;
        let turns: [&[(&str, u8)]; 4] = [
            &[("s", 1), ("m0", 2)],
            &[("s", 1), ("m0", 2), ("m1", 3)],
            &[("s", 1), ("m0", 2), ("m1", 3), ("m2", 4)],
            &[("s", 1), ("m0", 2), ("m1", 3), ("m2", 4), ("m3", 5)],
        ];
        let mut news = Vec::new();
        for (n, turn) in turns.iter().enumerate() {
            let book = if n % 2 == 0 { &a } else { &b };
            if let Some(p) = &store {
                let r = if book.size(&d(1)) == 0 { book.load(&d(1), "", 100, p) } else { book.load_newer(&d(1), "", 100, p) };
                assert_eq!(r, Ok(SeenLoad::Loaded));
            }
            news.push(run(book, 1, turn).iter().filter(|x| **x).count());
            store = Some(book.drain_scope(&d(1)).expect("changed").payload);
            assert!(book.drain_scope(&d(1)).is_none(), "clean until the next commit");
        }
        assert_eq!(news, [2, 1, 1, 1]);
        assert_eq!(a.dirty(), 1, "scope 7 is still queued for the flusher");
    }

    #[test]
    fn seen_load_newer_never_overrides_uncommitted_or_foreign_state() {
        let a = SeenBook::new(SeenConfig::default());
        run(&a, 1, &[("s", 1)]);
        let other = SeenBook::new(SeenConfig::default());
        run(&other, 1, &[("s", 1), ("m0", 2)]);
        let p = other.drain_scope(&d(1)).unwrap().payload;
        assert_eq!(a.load_newer(&d(1), "", 100, &p), Ok(SeenLoad::Exists), "dirty: own state wins until written");
        a.drain_scope(&d(1)).unwrap();
        assert_eq!(a.load_newer(&d(1), "ws_b", 100, &p), Ok(SeenLoad::Exists), "another workspace");
        assert_eq!(a.load_newer(&d(1), "", 100, b"\x09"), Err(Error::BadSeen));
        assert_eq!(a.load_newer(&d(1), "", 100, &p), Ok(SeenLoad::Loaded));
        assert_eq!(run(&a, 1, &[("s", 1), ("m0", 2)]), [false, false]);
    }

    #[test]
    fn seen_load_newer_replaces_a_scope_dirty_only_for_its_meta() {
        // The guard's note_meta after a response dirties the scope; a request on another replica a moment later
        // must still see this replica's pieces replaced by the newer payload (else its pieces are recorded twice).
        let a = SeenBook::new(SeenConfig::default());
        run(&a, 1, &[("s", 1)]);
        a.drain_scope(&d(1)).unwrap();
        a.note_meta(&d(1), "claude-sonnet-4-5", true, 50);
        assert_eq!(a.dirty(), 1);
        let other = SeenBook::new(SeenConfig::default());
        run(&other, 1, &[("s", 1), ("m0", 2)]);
        let p = other.drain_scope(&d(1)).unwrap().payload;
        assert_eq!(a.load_newer(&d(1), "", 100, &p), Ok(SeenLoad::Loaded), "meta-only dirty: replaced");
        assert_eq!(a.dirty(), 1, "the newer meta is still queued for the flusher");
        assert_eq!(run(&a, 1, &[("s", 1), ("m0", 2)]), [false, false]);
        // a scope dirty for pieces keeps its own state
        let b = SeenBook::new(SeenConfig::default());
        run(&b, 1, &[("s", 1)]);
        b.note_meta(&d(1), "claude-sonnet-4-5", true, 50);
        assert_eq!(b.load_newer(&d(1), "", 100, &p), Ok(SeenLoad::Exists));
    }

    #[test]
    fn seen_drain_flags_a_scope_dirty_only_for_its_meta() {
        // G7: after a response the guard's note_meta dirties the scope; its flush must not write the (possibly
        // stale) instances over the newer ones another replica stored for the next request.
        let a = SeenBook::new(SeenConfig::default());
        run(&a, 1, &[("s", 1)]);
        assert!(!a.drain_scope(&d(1)).unwrap().meta_only, "a commit: pieces changed");
        a.note_meta(&d(1), "claude-sonnet-4-5", true, 50);
        let x = a.drain_dirty(10);
        assert_eq!(x.len(), 1);
        assert!(x[0].meta_only, "only the meta changed since the last drain");
        a.note_meta(&d(1), "claude-opus-4-1", false, 60);
        assert!(a.drain_scope(&d(1)).unwrap().meta_only);
        // meta noted, then a commit: the pieces changed too
        a.note_meta(&d(1), "claude-sonnet-4-5", true, 70);
        run(&a, 1, &[("s", 1), ("m0", 2)]);
        assert!(!a.drain_dirty(10)[0].meta_only);
        // a requeued drain is written whole again
        a.note_meta(&d(1), "claude-opus-4-1", true, 80);
        let x = a.drain_dirty(10);
        a.requeue(&[x[0].scope_id]);
        assert!(!a.drain_dirty(10)[0].meta_only);
    }

    #[test]
    fn seen_non_persistent_scopes_are_never_drained() {
        let b = SeenBook::new(SeenConfig::default());
        let mut r = b.begin(&d(9), "", false, keys(&[("s", 1)]), true);
        r.mark("s");
        b.commit(&mut r, 1);
        assert!(b.drain_dirty(10).is_empty());
    }

    #[test]
    fn seen_requeue_marks_dirty_again() {
        let b = SeenBook::new(SeenConfig::default());
        run(&b, 1, &[("s", 1)]);
        let x = b.drain_dirty(10);
        b.requeue(&[x[0].scope_id]);
        assert_eq!(b.dirty(), 1);
    }

    #[test]
    fn seen_malformed_payloads_load_nothing() {
        let good = encode_payload(&[(2, d(1), d(2), vec![d(1), d(2)])]);
        assert!(validate_payload(&good).is_ok());
        let b = SeenBook::new(SeenConfig::default());
        for cut in 0..good.len() {
            assert_eq!(b.load(&d(1), "", 1, &good[..cut]), Err(Error::BadSeen));
        }
        let mut extra = good.clone();
        extra.push(0);
        assert_eq!(validate_payload(&extra), Err(Error::BadSeen));
        let mut ver = good.clone();
        ver[0] = 2;
        assert_eq!(validate_payload(&ver), Err(Error::BadSeen));
        // unsorted / duplicate digests are not canonical
        let mut dup = vec![SEEN_VERSION, 1, 0, 0, 0, 0, 2, 0, 0, 0];
        dup.extend_from_slice(&d(3));
        dup.extend_from_slice(&d(3));
        assert_eq!(validate_payload(&dup), Err(Error::BadSeen));
        // a count larger than the bytes left is refused before allocating
        let huge = [SEEN_VERSION, 1, 0, 0, 0, 0, 0xff, 0xff, 0, 0];
        assert_eq!(validate_payload(&huge), Err(Error::BadSeen));
        assert_eq!(b.conversations(), 0);
        // rows: a gap in the instance numbers refuses the conversation
        let rows = payload_to_rows(&encode_payload(&[(1, d(1), d(1), vec![]), (1, d(2), d(2), vec![])])).unwrap();
        assert_eq!(payload_from_rows(&rows[1..]), Err(Error::BadSeen));
    }

    #[test]
    fn seen_payload_is_bounded() {
        let big: Vec<Digest> = (0..60_000u32)
            .map(|i| {
                let mut x = [0u8; 16];
                x[..4].copy_from_slice(&i.to_be_bytes());
                x
            })
            .collect();
        let instances: Vec<_> = (0..8u8).map(|i| (1, d(i), d(i), big.clone())).collect();
        let p = encode_payload(&instances);
        assert!(p.len() <= MAX_SEEN_PAYLOAD);
        let n = validate_payload(&p).unwrap();
        assert!((1..8).contains(&n), "{n}");
        // the most recent instance is the one kept
        let rows = payload_to_rows(&p).unwrap();
        assert_eq!(&rows.last().unwrap().1[5..21], &d(7));
    }

    #[test]
    fn seen_meta_rides_with_the_payload_and_is_restored_once() {
        let a = SeenBook::new(SeenConfig::default());
        run(&a, 1, &[("s", 1)]);
        a.drain_dirty(10);
        a.note_meta(&d(1), "claude-sonnet-4-5", true, 77);
        a.note_meta(&d(1), "bad model; DROP", true, 78); // not an id: ignored
        let x = a.drain_dirty(10);
        assert_eq!(x.len(), 1);
        let meta = ConvMeta { at: 77, uses_1h: true, model: "claude-sonnet-4-5".into() };
        assert_eq!(payload_meta(&x[0].payload), Ok(Some(meta.clone())));
        let b = SeenBook::new(SeenConfig::default());
        b.load(&d(1), "", 77, &x[0].payload).unwrap();
        assert_eq!(b.take_restored(&d(1)), Some(meta));
        assert_eq!(b.take_restored(&d(1)), None);
        let mut bad = x[0].payload.clone();
        let n = bad.len();
        bad[n - 1] = b' ';
        assert_eq!(validate_payload(&bad), Err(Error::BadSeen));
        let rows = payload_to_rows(&x[0].payload).unwrap();
        assert_eq!(payload_meta(&payload_from_rows(&rows).unwrap()), Ok(None));
    }

    #[test]
    fn the_restored_guard_view_outlives_the_record_once_bound() {
        // A restart loads more conversations than the record-once book keeps (64): every one still hands the guard
        // its restored view, once; the record-once state itself stays bounded.
        let a = SeenBook::new(SeenConfig::default());
        let n = 150u8;
        for i in 1..=n {
            run(&a, i, &[("s", 1)]);
            a.note_meta(&d(i), "claude-sonnet-4-5", i % 2 == 0, 1000 + u32::from(i));
        }
        // the writer saw at most 64 at a time; drain what it holds, then load everything back as a store would
        let drained = a.drain_dirty(10);
        assert!(drained.len() <= 64);
        let b = SeenBook::new(SeenConfig::default());
        let mut payloads = vec![];
        for i in 1..=n {
            let c = SeenBook::new(SeenConfig::default());
            run(&c, i, &[("s", 1)]);
            c.note_meta(&d(i), "claude-sonnet-4-5", i % 2 == 0, 1000 + u32::from(i));
            payloads.push((i, c.drain_dirty(10).remove(0).payload));
        }
        for (i, p) in &payloads {
            b.load(&d(*i), "", 1000 + u32::from(*i), p).unwrap();
        }
        assert_eq!(lock(&b.inner).convs.len(), 64);
        for i in 1..=n {
            let got = b.take_restored(&d(i)).unwrap_or_else(|| panic!("conversation {i} lost its restored view"));
            assert_eq!(got, ConvMeta { at: 1000 + u32::from(i), uses_1h: i % 2 == 0, model: "claude-sonnet-4-5".into() });
            assert_eq!(b.take_restored(&d(i)), None);
        }
        b.clear();
        assert!(lock(&b.inner).restored.is_empty());
    }

    #[test]
    fn the_restored_guard_views_are_bounded_like_the_pin_book_oldest_dropped() {
        assert_eq!(MAX_RESTORED_VIEWS, crate::book::BookConfig::default().max_conversations);
        let mut inner = Inner::default();
        let meta = |at| ConvMeta { at, uses_1h: false, model: String::new() };
        let id = |i: u32| {
            let mut x = [0u8; 16];
            x[..4].copy_from_slice(&i.to_le_bytes());
            x
        };
        for i in 0..(MAX_RESTORED_VIEWS as u32 + 10) {
            inner.put_restored(id(i), meta(i));
        }
        assert_eq!(inner.restored.len(), MAX_RESTORED_VIEWS);
        assert!(!inner.restored.contains_key(&id(9)) && inner.restored.contains_key(&id(10)));
        // a taken view does not count; a re-put one is the newest
        inner.restored.remove(&id(10));
        inner.put_restored(id(10), meta(1));
        for i in 0..5u32 {
            inner.put_restored(id(1_000_000 + i), meta(i));
        }
        assert!(inner.restored.contains_key(&id(10)));
        assert!(inner.order.len() <= 2 * MAX_RESTORED_VIEWS + 1);
    }

    #[test]
    fn seen_load_respects_instance_and_piece_caps() {
        let p = encode_payload(&[
            (1, d(1), d(1), vec![d(1)]),
            (1, d(2), d(2), vec![d(2), d(3), d(4)]),
        ]);
        let b = SeenBook::new(SeenConfig {
            max_instances: 1,
            max_pieces: 2,
            ..SeenConfig::default()
        });
        b.load(&d(5), "", 1, &p).unwrap();
        assert_eq!(b.size(&d(5)), 0); // the kept (latest) instance was over max_pieces: starts over
    }
}
