//! Bounded process state for attachments: immutable descriptors, file-reference mappings, derived representations
//! and in-flight work, limited by entry count, bytes and TTL. No parsing and no I/O: it stores what
//! [`crate::observe`] produced, so a dashboard or exporter can read it without touching content. A restart empties
//! it: every lookup is then a safe miss (an unresolved reference, a representation to rebuild), never a weaker
//! policy.
use serde::Serialize;
use std::collections::{BTreeMap, HashMap, HashSet};

use crate::observe::{Inspection, RequestObservation, UploadObservation};

/// Limits.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct Limits {
    /// Entries across descriptors, mappings and representations.
    pub max_entries: usize,
    /// Accounted bytes across all entries (descriptor overhead plus representation sizes).
    pub max_bytes: u64,
    /// An entry not used for this long is dropped.
    pub ttl_s: u64,
    /// Concurrent cold-path jobs.
    pub max_in_flight: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Limits { max_entries: 50_000, max_bytes: 64 * 1024 * 1024, ttl_s: 24 * 3600, max_in_flight: 4 }
    }
}

/// Accounted size of a descriptor or a mapping.
pub const ENTRY_OVERHEAD: u64 = 256;

/// An attachment: what is known about one content fingerprint in one project. Immutable once created, except
/// for its counters and `last_seen`.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Attachment {
    /// Opaque id: `att_` + the first 16 hex of the fingerprint.
    pub id: String,
    /// Project scope.
    pub scope: String,
    /// Keyed content fingerprint.
    pub fingerprint: String,
    /// Declared media type.
    pub media_type: Option<String>,
    /// Sniffed media type.
    pub sniffed_type: Option<String>,
    /// Bytes.
    pub bytes: Option<u64>,
    /// Pixel dimensions.
    pub dims: Option<[u32; 2]>,
    /// Lowercase file extension, when a name was seen.
    pub extension: Option<String>,
    /// Upload events seen.
    pub uploads: u64,
    /// Inclusions in model requests.
    pub inclusions: u64,
    /// First seen, epoch s.
    pub first_seen: u64,
    /// Last used, epoch s.
    pub last_seen: u64,
}

/// The cache identity of a derived representation (stage 3+ fill it; stage 2 stores and bounds it).
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize)]
pub struct RepresentationKey {
    /// Project scope.
    pub scope: String,
    /// Content fingerprint of the parent.
    pub fingerprint: String,
    /// Parser or transform name and version (`image.resize/1`).
    pub transform: String,
    /// Digest of the transform options.
    pub options: String,
    /// Digest of the policy in force when it was made.
    pub policy: String,
    /// Model and processing settings for provider-specific variants, or "".
    pub variant: String,
}

/// A derived representation: where its content lives, never the content.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Representation {
    /// Parent attachment id.
    pub parent: String,
    /// Opaque content location the host resolves (a storage key), or None when nothing was stored.
    pub location: Option<String>,
    /// Size of the stored content, for the byte budget.
    pub bytes: u64,
    /// Restriction labels carried from the parent.
    pub labels: Vec<String>,
    /// Created, epoch s.
    pub created: u64,
}

/// How an occurrence was tied to an attachment.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Resolution {
    /// The bytes were in the request.
    Inline,
    /// A file reference resolved through an upload this process saw on the same account.
    Mapped,
    /// A reference with no mapping: content unknown here (never fetched).
    Unresolved,
    /// Text content (no fingerprint is kept for text).
    Text,
}

/// One occurrence after the registry saw it.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Resolved {
    /// Position in the request.
    pub position: String,
    /// Attachment id, when resolved.
    pub attachment: Option<String>,
    /// How.
    pub resolution: Resolution,
    /// The attachment was included in an earlier request (a repeat inclusion).
    pub repeat: bool,
    /// The same attachment appears earlier in this request.
    pub duplicate_in_request: bool,
    /// Its fingerprint (for the host's lookups; not serialized).
    #[serde(skip)]
    pub fingerprint: Option<String>,
}

/// One upload after the registry saw it.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct UploadEvent {
    /// Attachment id, when the file part was read.
    pub attachment: Option<String>,
    /// The same content was uploaded before (a repeat upload).
    pub repeat: bool,
    /// The provider's file id was mapped to the content.
    pub mapped: bool,
}

/// Counters since start.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize)]
pub struct Stats {
    /// Upload events.
    pub uploads: u64,
    /// Uploads of content uploaded before.
    pub repeat_uploads: u64,
    /// Attachment occurrences in model requests.
    pub inclusions: u64,
    /// Inclusions of an attachment included in an earlier request.
    pub repeat_inclusions: u64,
    /// References resolved through a mapping.
    pub mapped: u64,
    /// References with no mapping.
    pub unresolved: u64,
    /// Distinct attachments created.
    pub unique: u64,
    /// Representation lookups that hit.
    pub representation_hits: u64,
    /// Representation lookups that missed.
    pub representation_misses: u64,
    /// Entries dropped by TTL or the count/byte budget.
    pub evictions: u64,
    /// Current entries.
    pub entries: u64,
    /// Current accounted bytes.
    pub bytes: u64,
}

/// A cold-path job slot.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Flight {
    /// The caller does the work and must call [`Registry::finish`].
    Leader,
    /// Another caller is doing the same work: use the original representation for this request.
    InProgress,
    /// Too many jobs: use the original representation for this request.
    Busy,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
enum Key {
    Attachment(String, String),
    Mapping(String, String),
    Representation(RepresentationKey),
}

#[derive(Debug)]
struct Meta {
    last_used: u64,
    bytes: u64,
    /// Position in `Registry::order` together with `last_used`.
    seq: u64,
}

/// The registry.
#[derive(Debug)]
pub struct Registry {
    limits: Limits,
    attachments: HashMap<(String, String), Attachment>,
    mappings: HashMap<(String, String), (String, String)>,
    representations: HashMap<RepresentationKey, Representation>,
    meta: HashMap<Key, Meta>,
    /// Entries ordered by (last_used, seq): the oldest is first, so eviction costs O(evicted * log n), not O(n).
    order: BTreeMap<(u64, u64), Key>,
    seq: u64,
    in_flight: HashSet<RepresentationKey>,
    bytes: u64,
    stats: Stats,
}

fn att_id(fp: &str) -> String {
    format!("att_{}", &fp[..fp.len().min(16)])
}

impl Registry {
    /// An empty registry.
    pub fn new(limits: Limits) -> Registry {
        Registry { limits, attachments: HashMap::new(), mappings: HashMap::new(), representations: HashMap::new(),
                   meta: HashMap::new(), order: BTreeMap::new(), seq: 0, in_flight: HashSet::new(), bytes: 0, stats: Stats::default() }
    }

    /// The limits.
    pub fn limits(&self) -> Limits {
        self.limits
    }

    fn touch(&mut self, k: Key, bytes: u64, now: u64) {
        self.seq += 1;
        let seq = self.seq;
        match self.meta.get_mut(&k) {
            Some(m) => {
                self.order.remove(&(m.last_used, m.seq));
                m.last_used = now;
                m.seq = seq;
            }
            None => {
                self.bytes += bytes;
                self.meta.insert(k.clone(), Meta { last_used: now, bytes, seq });
            }
        }
        self.order.insert((now, seq), k);
    }

    fn remove(&mut self, k: &Key) {
        if let Some(m) = self.meta.remove(k) {
            self.order.remove(&(m.last_used, m.seq));
            self.bytes = self.bytes.saturating_sub(m.bytes);
            self.stats.evictions += 1;
        }
        match k {
            Key::Attachment(s, f) => {
                self.attachments.remove(&(s.clone(), f.clone()));
            }
            Key::Mapping(a, r) => {
                self.mappings.remove(&(a.clone(), r.clone()));
            }
            Key::Representation(rk) => {
                self.representations.remove(rk);
            }
        }
    }

    /// Drops expired entries, then the least recently used until within the count and byte budget. Walks the
    /// recency index from the oldest end, so a call that evicts nothing costs O(1) whatever the registry size.
    pub fn evict(&mut self, now: u64) {
        let ttl = self.limits.ttl_s;
        while let Some((&(t, _), k)) = self.order.iter().next() {
            if now.saturating_sub(t) <= ttl {
                break;
            }
            let k = k.clone();
            self.remove(&k);
        }
        while self.meta.len() > self.limits.max_entries || self.bytes > self.limits.max_bytes {
            let Some(k) = self.order.values().next().cloned() else { break };
            self.remove(&k);
        }
    }

    /// Drops the file-reference mapping (account scope, reference digest), e.g. after the provider deleted the
    /// file. Returns whether a mapping existed. The attachment's descriptor stays: it holds no reference.
    pub fn forget_reference(&mut self, account: &str, reference: &str) -> bool {
        let k = Key::Mapping(account.into(), reference.into());
        let had = self.mappings.contains_key(&(account.to_string(), reference.to_string()));
        if self.meta.contains_key(&k) || had {
            self.remove(&k);
        }
        had
    }

    fn attachment_mut(&mut self, scope: &str, fp: &str, now: u64) -> (&mut Attachment, bool) {
        let key = (scope.to_string(), fp.to_string());
        let new = !self.attachments.contains_key(&key);
        if new {
            self.stats.unique += 1;
            self.attachments.insert(key.clone(), Attachment {
                id: att_id(fp), scope: scope.into(), fingerprint: fp.into(), media_type: None, sniffed_type: None,
                bytes: None, dims: None, extension: None, uploads: 0, inclusions: 0, first_seen: now, last_seen: now });
        }
        self.touch(Key::Attachment(key.0.clone(), key.1.clone()), ENTRY_OVERHEAD, now);
        let a = self.attachments.get_mut(&key).expect("just inserted");
        a.last_seen = now;
        (a, new)
    }

    /// Records an upload: an attachment for its content and, when the provider answered with a file id, the
    /// mapping (account scope, file id digest) -> content. `account` is the keyed account scope.
    pub fn record_upload(&mut self, scope: &str, account: &str, u: &UploadObservation, now: u64) -> UploadEvent {
        self.stats.uploads += 1;
        let Some(fp) = u.fingerprint.clone() else {
            self.evict(now);
            return UploadEvent { attachment: None, repeat: false, mapped: false };
        };
        let (a, _) = self.attachment_mut(scope, &fp, now);
        let repeat = a.uploads > 0;
        a.uploads += 1;
        if a.media_type.is_none() {
            a.media_type = u.media_type.clone();
            a.sniffed_type = u.sniffed_type.clone();
            a.bytes = Some(u.bytes);
            a.dims = u.dims;
            a.extension = u.extension.clone();
        }
        let id = a.id.clone();
        if repeat {
            self.stats.repeat_uploads += 1;
        }
        let mapped = if let Some(r) = &u.reference {
            self.mappings.insert((account.into(), r.clone()), (scope.into(), fp.clone()));
            self.touch(Key::Mapping(account.into(), r.clone()), ENTRY_OVERHEAD, now);
            true
        } else {
            false
        };
        self.evict(now);
        UploadEvent { attachment: Some(id), repeat, mapped }
    }

    /// Records one request's occurrences: each is tied to an attachment (inline bytes, or a reference mapped by an
    /// upload on the same `account`), and counted as an inclusion.
    pub fn record_request(&mut self, scope: &str, account: &str, o: &RequestObservation, now: u64) -> Vec<Resolved> {
        let mut seen: HashSet<String> = HashSet::new();
        let mut out = Vec::with_capacity(o.occurrences.len());
        for occ in &o.occurrences {
            self.stats.inclusions += 1;
            let (fp, resolution) = match (&occ.fingerprint, occ.inspection, &occ.reference) {
                (Some(fp), _, _) => (Some(fp.clone()), Resolution::Inline),
                (None, Some(Inspection::ReferenceOnly), Some(r)) => {
                    match self.mappings.get(&(account.to_string(), r.clone())).cloned() {
                        Some((s, fp)) if s == scope => {
                            self.touch(Key::Mapping(account.into(), r.clone()), ENTRY_OVERHEAD, now);
                            self.stats.mapped += 1;
                            (Some(fp), Resolution::Mapped)
                        }
                        _ => {
                            self.stats.unresolved += 1;
                            (None, Resolution::Unresolved)
                        }
                    }
                }
                (None, Some(Inspection::Text), _) => (None, Resolution::Text),
                _ => {
                    self.stats.unresolved += 1;
                    (None, Resolution::Unresolved)
                }
            };
            let Some(fp) = fp else {
                out.push(Resolved { position: occ.position.clone(), attachment: None, resolution, repeat: false,
                                    duplicate_in_request: false, fingerprint: None });
                continue;
            };
            let duplicate = !seen.insert(fp.clone());
            let (a, _) = self.attachment_mut(scope, &fp, now);
            let repeat = a.inclusions > 0 && !duplicate;
            a.inclusions += 1;
            if a.media_type.is_none() && a.sniffed_type.is_none() {
                a.media_type = occ.media_type.clone();
                a.sniffed_type = occ.sniffed_type.clone();
                a.bytes = occ.bytes;
                a.dims = occ.dims;
                a.extension = occ.extension.clone();
            }
            let id = a.id.clone();
            if repeat {
                self.stats.repeat_inclusions += 1;
            }
            out.push(Resolved { position: occ.position.clone(), attachment: Some(id), resolution, repeat,
                                duplicate_in_request: duplicate, fingerprint: Some(fp) });
        }
        self.evict(now);
        out
    }

    /// The attachment with this fingerprint in this scope.
    pub fn attachment(&self, scope: &str, fingerprint: &str) -> Option<&Attachment> {
        self.attachments.get(&(scope.to_string(), fingerprint.to_string()))
    }

    /// Stores a representation (replacing one with the same key).
    pub fn put_representation(&mut self, key: RepresentationKey, rep: Representation, now: u64) {
        let k = Key::Representation(key.clone());
        if self.meta.contains_key(&k) {
            self.remove(&k);
            self.stats.evictions -= 1;
        }
        self.touch(k, ENTRY_OVERHEAD + rep.bytes, now);
        self.representations.insert(key, rep);
        self.evict(now);
    }

    /// The representation for `key`, when present and its labels are all in `allowed` (the caller's current
    /// authorization, re-checked on every reuse). A label outside `allowed` is a miss, never a weaker policy.
    pub fn representation(&mut self, key: &RepresentationKey, allowed: &[&str], now: u64) -> Option<Representation> {
        let hit = self.representations.get(key).filter(|r| r.labels.iter().all(|l| allowed.contains(&l.as_str())))
            .cloned();
        match &hit {
            Some(_) => {
                self.stats.representation_hits += 1;
                self.touch(Key::Representation(key.clone()), 0, now);
            }
            None => self.stats.representation_misses += 1,
        }
        hit
    }

    /// Claims the cold-path job for `key` (single flight, bounded).
    pub fn begin(&mut self, key: &RepresentationKey) -> Flight {
        if self.in_flight.contains(key) {
            Flight::InProgress
        } else if self.in_flight.len() >= self.limits.max_in_flight {
            Flight::Busy
        } else {
            self.in_flight.insert(key.clone());
            Flight::Leader
        }
    }

    /// Releases the job for `key` (published or failed).
    pub fn finish(&mut self, key: &RepresentationKey) {
        self.in_flight.remove(key);
    }

    /// Counters and current size.
    pub fn stats(&self) -> Stats {
        Stats { entries: self.meta.len() as u64, bytes: self.bytes, ..self.stats }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::observe::Occurrence;

    fn inline(pos: &str, fp: &str) -> Occurrence {
        Occurrence { position: pos.into(), block: "image".into(), source: "base64".into(),
                     fingerprint: Some(fp.into()), inspection: Some(Inspection::Bytes), bytes: Some(10),
                     sniffed_type: Some("image/png".into()), dims: Some([4, 4]), ..Default::default() }
    }

    fn by_ref(pos: &str, r: &str) -> Occurrence {
        Occurrence { position: pos.into(), block: "document".into(), source: "file".into(), reference: Some(r.into()),
                     inspection: Some(Inspection::ReferenceOnly), ..Default::default() }
    }

    fn req(occ: Vec<Occurrence>) -> RequestObservation {
        RequestObservation { api: "anthropic".into(), occurrences: occ, ..Default::default() }
    }

    fn upload(fp: &str, r: &str) -> UploadObservation {
        UploadObservation { found: true, bytes: 100, fingerprint: Some(fp.into()), reference: Some(r.into()),
                            media_type: Some("application/pdf".into()), ..Default::default() }
    }

    #[test]
    fn one_upload_referenced_in_twenty_requests_is_one_upload_and_twenty_inclusions() {
        let mut r = Registry::new(Limits::default());
        let ev = r.record_upload("p", "acct", &upload("f".repeat(32).as_str(), "ref1"), 100);
        assert!(ev.mapped && !ev.repeat);
        for i in 0..20 {
            let res = r.record_request("p", "acct", &req(vec![by_ref("m0.0", "ref1")]), 101 + i);
            assert_eq!(res[0].resolution, Resolution::Mapped);
            assert_eq!(res[0].repeat, i > 0);
        }
        let s = r.stats();
        assert_eq!((s.uploads, s.inclusions, s.repeat_inclusions, s.unique, s.mapped), (1, 20, 19, 1, 20));
        let a = r.attachment("p", &"f".repeat(32)).unwrap();
        assert_eq!((a.uploads, a.inclusions, a.id.as_str()), (1, 20, "att_ffffffffffffffff"));
    }

    #[test]
    fn a_reference_from_another_account_or_project_stays_unresolved() {
        let mut r = Registry::new(Limits::default());
        r.record_upload("p", "acct", &upload("a1", "ref1"), 1);
        assert_eq!(r.record_request("p", "other", &req(vec![by_ref("m0.0", "ref1")]), 2)[0].resolution,
                   Resolution::Unresolved);
        assert_eq!(r.record_request("q", "acct", &req(vec![by_ref("m0.0", "ref1")]), 2)[0].resolution,
                   Resolution::Unresolved);
        assert_eq!(r.record_request("p", "acct", &req(vec![by_ref("m0.0", "nope")]), 2)[0].resolution,
                   Resolution::Unresolved);
        assert_eq!(r.stats().unresolved, 3);
    }

    #[test]
    fn a_forgotten_file_reference_reads_as_unresolved() {
        let mut r = Registry::new(Limits::default());
        r.record_upload("p", "acct", &upload("a1", "ref1"), 1);
        assert_eq!(r.record_request("p", "acct", &req(vec![by_ref("m0.0", "ref1")]), 2)[0].resolution, Resolution::Mapped);
        assert!(!r.forget_reference("other", "ref1"), "another account's delete does not touch it");
        assert!(r.forget_reference("acct", "ref1"));
        assert!(!r.forget_reference("acct", "ref1"));
        assert_eq!(r.record_request("p", "acct", &req(vec![by_ref("m0.0", "ref1")]), 3)[0].resolution,
                   Resolution::Unresolved);
        assert_eq!(r.stats().entries, 1, "only the attachment descriptor remains");
    }

    #[test]
    fn repeats_within_and_across_requests_are_told_apart() {
        let mut r = Registry::new(Limits::default());
        let a = r.record_request("p", "", &req(vec![inline("m0.0", "fp1"), inline("m0.1", "fp1")]), 1);
        assert_eq!((a[0].repeat, a[1].duplicate_in_request, a[1].repeat), (false, true, false));
        let b = r.record_request("p", "", &req(vec![inline("m0.0", "fp1")]), 2);
        assert!(b[0].repeat && !b[0].duplicate_in_request);
        assert_eq!(r.stats().repeat_inclusions, 1);
        r.record_upload("p", "", &upload("fp1", "r"), 3);
        assert!(r.record_upload("p", "", &upload("fp1", "r2"), 4).repeat);
        assert_eq!(r.stats().repeat_uploads, 1);
    }

    #[test]
    fn entries_are_bounded_by_count_bytes_and_ttl() {
        let mut r = Registry::new(Limits { max_entries: 10, max_bytes: u64::MAX, ttl_s: 100, max_in_flight: 1 });
        for i in 0..50u64 {
            r.record_request("p", "", &req(vec![inline("m0.0", &format!("fp{i}"))]), i);
        }
        assert_eq!(r.stats().entries, 10);
        assert!(r.attachment("p", "fp49").is_some() && r.attachment("p", "fp0").is_none());
        r.evict(1000);
        assert_eq!(r.stats().entries, 0);
        assert_eq!(r.stats().bytes, 0);
        let mut r = Registry::new(Limits { max_entries: 1000, max_bytes: 3 * ENTRY_OVERHEAD, ttl_s: 100, max_in_flight: 1 });
        for i in 0..10u64 {
            r.record_request("p", "", &req(vec![inline("m0.0", &format!("fp{i}"))]), i);
        }
        assert_eq!(r.stats().entries, 3);
        assert!(r.stats().bytes <= 3 * ENTRY_OVERHEAD);
    }

    #[test]
    fn request_cost_does_not_grow_with_registry_size() {
        fn per_request(cap: usize) -> f64 {
            let mut r = Registry::new(Limits { max_entries: cap, max_bytes: u64::MAX, ttl_s: u64::MAX / 2, max_in_flight: 1 });
            for i in 0..cap as u64 {
                r.record_request("p", "", &req(vec![inline("m0.0", &format!("fill{i}"))]), i);
            }
            assert_eq!(r.stats().entries, cap as u64);
            let start = std::time::Instant::now();
            for i in 0..3000u64 {
                r.record_request("p", "", &req(vec![inline("m0.0", &format!("new{i}"))]), cap as u64 + i);
            }
            assert_eq!(r.stats().entries, cap as u64);
            start.elapsed().as_secs_f64() / 3000.0
        }
        let small = per_request(1_000);
        let large = per_request(50_000);
        // A full scan and sort per request would make 50k entries ~50x slower than 1k.
        assert!(large < small * 8.0 + 2e-6, "1k: {small:e}s, 50k: {large:e}s per request");
    }

    fn rk(policy: &str) -> RepresentationKey {
        RepresentationKey { scope: "p".into(), fingerprint: "fp".into(), transform: "image.resize/1".into(),
                            options: "o".into(), policy: policy.into(), variant: "".into() }
    }

    #[test]
    fn representations_recheck_labels_and_count_against_the_byte_budget() {
        let mut r = Registry::new(Limits { max_entries: 100, max_bytes: 10_000, ttl_s: 100, max_in_flight: 1 });
        let rep = Representation { parent: "att_x".into(), location: Some("k1".into()), bytes: 1000,
                                   labels: vec!["finance".into()], created: 1 };
        r.put_representation(rk("pol1"), rep.clone(), 1);
        assert_eq!(r.representation(&rk("pol1"), &["finance"], 2), Some(rep.clone()));
        assert_eq!(r.representation(&rk("pol1"), &[], 2), None, "authorization is rechecked on reuse");
        assert_eq!(r.representation(&rk("pol2"), &["finance"], 2), None, "another policy is another key");
        assert_eq!((r.stats().representation_hits, r.stats().representation_misses), (1, 2));
        r.put_representation(rk("big"), Representation { bytes: 20_000, ..rep }, 3);
        assert!(r.stats().bytes <= 10_000);
    }

    #[test]
    fn cold_work_is_single_flight_and_bounded() {
        let mut r = Registry::new(Limits { max_in_flight: 1, ..Limits::default() });
        assert_eq!(r.begin(&rk("a")), Flight::Leader);
        assert_eq!(r.begin(&rk("a")), Flight::InProgress);
        assert_eq!(r.begin(&rk("b")), Flight::Busy);
        r.finish(&rk("a"));
        assert_eq!(r.begin(&rk("b")), Flight::Leader);
    }

    #[test]
    fn a_fresh_registry_after_a_restart_is_a_safe_miss() {
        let mut r = Registry::new(Limits::default());
        let res = r.record_request("p", "acct", &req(vec![by_ref("m0.0", "ref1")]), 1);
        assert_eq!((res[0].resolution, res[0].attachment.clone()), (Resolution::Unresolved, None));
        assert_eq!(r.representation(&rk("x"), &[], 1), None);
    }
}
