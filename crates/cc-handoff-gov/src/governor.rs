//! The governor: seals packages for senders and decides every import for recipients, in this order:
//!
//! 1. parse (malformed / unsupported version → block);
//! 2. integrity: the MAC over the canonical package (legacy packages skip this and are `verified: false`);
//! 3. built-in checks, all mandatory and never shadowed: expiry, project, recipient listed, originals allowed,
//!    replay (one import per package and recipient while the package is live), blocked set (package id, item ids,
//!    ancestor ids, keyed content digests already blocked for this recipient);
//! 4. controls from the policy and client defaults, resolved by the precedence rule; a control nothing defines
//!    (a label no enforced rule mentions) blocks;
//! 5. protect: withhold labelled items, redact or tokenize PII and secrets (`cc-safety`);
//! 6. verify: re-scan what will be released; anything a redacting control should have removed → block.
//!
//! Only a block on content or policy grounds (`control.*`, `original_not_permitted`, `verify_failed`,
//! `previously_blocked`) adds the package and its items to the recipient's blocked set, so the same content cannot
//! come back by re-import, replay, relabelling or a derived copy. Transport and routing failures (expired, wrong
//! project or recipient, replay, malformed, unsupported, integrity, engine error) never do: a late or misrouted
//! package does not make its content permanently unreceivable, and each retry still fails its own check.
//!
//! Both sets can be persisted: [`Governor::blocked`] / [`Governor::replayed`] and their `restore_*` mirrors, or
//! [`Governor::restore_from_records`] to rebuild both from stored decision records.
use crate::canonical::Keys;
use crate::package::{parse_incoming, seal, valid_id, valid_label, Form, GovernedPackage, Incoming, Item, PackageDraft, SealError, LEGACY_LABEL, MAX_TTL_S};
use crate::policy::{Facts, HandoffPolicy};
use crate::precedence::{client_defaults, Deployment, Effect, Layers, Setting, Tier};
use crate::record::*;
use cc_rules::Mode;
use cc_safety::{protect_for_storage, scan_and_tokenize, SafetyScanner, ScanResult};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Mutex, MutexGuard};

/// The crate version, recorded in every decision.
pub const ENGINE_VERSION: &str = env!("CARGO_PKG_VERSION");

fn default_client() -> String {
    "sdk".into()
}

fn default_provider() -> String {
    "generic".into()
}

/// Host configuration for one governor (one project).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GovernorConfig {
    /// The project (`local` on a single-user install).
    pub project: String,
    /// Local or shared.
    pub deployment: Deployment,
    /// Client name for `cc-policy` defaults (`sdk` when absent).
    #[serde(default = "default_client")]
    pub client: String,
    /// Provider name for `cc-policy` defaults (`generic` when absent).
    #[serde(default = "default_provider")]
    pub provider: String,
    /// Agent id → roles (asserted by the host in M1).
    #[serde(default)]
    pub roles: BTreeMap<String, BTreeSet<String>>,
}

/// What a blocked-set entry names.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BlockedKind {
    /// A package id.
    Package,
    /// An item id (matched against items and their ancestors).
    ItemId,
    /// A keyed content digest.
    Digest,
}

/// Something that may not reach `recipient` again.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct BlockedEntry {
    /// The recipient it is blocked for.
    pub recipient: String,
    /// What `value` is.
    pub kind: BlockedKind,
    /// The id or digest.
    pub value: String,
}

/// A package `recipient` has already imported; importing it again before `expires_at` is a replay.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct ReplayEntry {
    /// The package id.
    pub package_id: String,
    /// The recipient that imported it.
    pub recipient: String,
    /// Unix seconds after which the entry is dropped (the package's expiry; `now + MAX_TTL_S` for a legacy one).
    pub expires_at: u64,
}

/// What [`Governor::restore_from_records`] rebuilt.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct RestoreSummary {
    /// Records read.
    pub records: usize,
    /// Replay entries still live at `now` (from allow and redact records).
    pub replay_entries: usize,
    /// Blocked-set entries added (from content and policy block records).
    pub blocked_entries: usize,
    /// Verified replay entries whose stored expiry was more than `MAX_TTL_S` after `now` (clock skew, or a record
    /// the database altered): kept, with the expiry clamped to `now + MAX_TTL_S`, never a reason to refuse a start.
    #[serde(default)]
    pub clamped_replay: usize,
}

/// The most replay entries one governor holds. When the set is still full after dropping expired entries, an
/// import that would add one blocks with `engine_error`; a live entry is never evicted.
pub const MAX_REPLAY_ENTRIES: usize = 100_000;
/// The most blocked-set entries one governor holds. Once full, every import blocks with `engine_error` until the
/// host restores a smaller set into a new governor or calls [`Governor::clear_blocked`]: the blocked set never
/// silently stops growing.
pub const MAX_BLOCKED_ENTRIES: usize = 1_000_000;

#[derive(Default)]
struct State {
    /// (package id, recipient) → expiry.
    consumed: BTreeMap<(String, String), u64>,
    /// The same entries ordered by expiry, so pruning costs only the entries it drops.
    by_expiry: BTreeSet<(u64, String, String)>,
    blocked: BTreeSet<BlockedEntry>,
    seq: u64,
}

impl State {
    /// Drop replay entries whose expiry is at or before `now` (amortised: each entry is removed once).
    fn prune(&mut self, now: u64) {
        while let Some((exp, pid, rcpt)) = self.by_expiry.first().cloned() {
            if exp > now {
                break;
            }
            self.by_expiry.pop_first();
            self.consumed.remove(&(pid, rcpt));
        }
    }

    /// Record a consumed package, raising (never lowering) an existing expiry. False when the set is full.
    fn consume(&mut self, package_id: &str, recipient: &str, expires_at: u64, cap: usize) -> bool {
        let key = (package_id.to_string(), recipient.to_string());
        match self.consumed.get(&key).copied() {
            Some(old) if old >= expires_at => true,
            Some(old) => {
                self.by_expiry.remove(&(old, key.0.clone(), key.1.clone()));
                self.by_expiry.insert((expires_at, key.0.clone(), key.1.clone()));
                self.consumed.insert(key, expires_at);
                true
            }
            None if self.consumed.len() >= cap => false,
            None => {
                self.by_expiry.insert((expires_at, key.0.clone(), key.1.clone()));
                self.consumed.insert(key, expires_at);
                true
            }
        }
    }
}

/// The outcome of one import: the verdict, the record, the released items and any vault pairs.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Decision {
    /// Same as `record.verdict`.
    pub verdict: Verdict,
    /// The auditable record.
    pub record: DecisionRecord,
    /// What the recipient receives (empty on block). Restrictions are unchanged; `received_via` gains this package.
    pub items: Vec<Item>,
    /// `(token, value)` for PII tokenized with the vault key. The host encrypts them into its vault; they never
    /// appear in the record.
    pub vault_entries: Vec<(String, String)>,
}

/// The policy part of a block record (empty when a built-in check blocked first).
#[derive(Default)]
struct Judged {
    controls: BTreeMap<String, Effect>,
    shadow: Vec<ShadowFiring>,
    findings: Vec<Finding>,
}

/// A content or policy block code. `control.unverified` is not one: a missing MAC is a property of the transport,
/// not a judgement on the content, so a properly sealed copy may still arrive.
fn content_block(code: &str) -> bool {
    (code.starts_with("control.") && code != "control.unverified")
        || matches!(code, "original_not_permitted" | "verify_failed" | "previously_blocked")
}

/// A routing or transport failure: the package was not meant for this import, so it may judge no content.
fn transport_failure(code: &str) -> bool {
    matches!(code, "expired" | "recipient_not_listed" | "wrong_project" | "replayed")
}

/// The one derivation of blocked-set entries from a decision record, live or stored. Only a verified, correctly
/// routed package with a content or policy block contributes: an unverified one's ids and contents are whatever the
/// sender chose (it could name content it wants refused), and a misrouted or late one was never judged on its
/// content. The package id, the item ids and every item's keyed content digest become blocked for the recipient.
fn blocked_entries(r: &DecisionRecord) -> Vec<BlockedEntry> {
    let counts = r.verdict == Verdict::Block
        && r.verified
        && !r.recipient.is_empty()
        && r.reasons.iter().any(|x| content_block(&x.code))
        && !r.reasons.iter().any(|x| transport_failure(&x.code));
    if !counts {
        return Vec::new();
    }
    let entry = |kind: BlockedKind, value: &str| BlockedEntry { recipient: r.recipient.clone(), kind, value: value.to_string() };
    std::iter::once(entry(BlockedKind::Package, &r.package_id))
        .chain(r.items.iter().map(|i| entry(BlockedKind::ItemId, &i.id)))
        .chain(r.items.iter().map(|i| entry(BlockedKind::Digest, &i.digest_in)))
        .collect()
}

fn valid_blocked(e: &BlockedEntry) -> bool {
    valid_id(&e.recipient)
        && match e.kind {
            BlockedKind::Package | BlockedKind::ItemId => valid_id(&e.value),
            BlockedKind::Digest => is_digest(&e.value),
        }
}

/// The internal secrets floor: secrets are redacted at least, whatever the policy or client default says.
fn secrets_floor() -> Setting {
    Setting { effect: Effect::Redact, rule_id: "builtin.secrets_never_travel".into(), rule_version: BUILTIN_VERSION, tier: Tier::Org }
}

/// The reason for a control nothing defines: it fails closed.
fn unknown_control(control: &str) -> Reason {
    Reason {
        code: format!("control.{control}"),
        effect: ReasonEffect::Block,
        control: Some(control.to_string()),
        rule_id: "builtin.unknown_control".into(),
        rule_version: BUILTIN_VERSION,
        tier: "builtin".into(),
    }
}

fn is_digest(s: &str) -> bool {
    s.len() == 32 && s.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// One project's handoff governor. Thread-safe; state (replay and blocked sets) is in memory, with
/// [`Governor::blocked`] / [`Governor::replayed`] and their restore mirrors for hosts that persist it.
pub struct Governor {
    cfg: GovernorConfig,
    keys: Keys,
    vault_key: Option<[u8; 32]>,
    policy: HandoffPolicy,
    scanner: SafetyScanner,
    defaults: BTreeMap<String, Effect>,
    /// Controls something defines: an enforced rule or a client default.
    known: BTreeSet<String>,
    /// [`MAX_REPLAY_ENTRIES`] (smaller in tests).
    max_replay: usize,
    /// [`MAX_BLOCKED_ENTRIES`] (smaller in tests).
    max_blocked: usize,
    /// Host-supplied per-instance bytes mixed into every decision id (see [`Governor::new`]).
    nonce: [u8; 16],
    state: Mutex<State>,
}

impl Governor {
    /// A governor for `cfg.project`, keyed by `project_key` (32 bytes the host keeps). `vault_key`: tokenize PII
    /// instead of one-way redaction. `instance_nonce`: 16 bytes the host draws fresh for each governor instance
    /// (the crate has no randomness of its own); it keeps decision ids unique across instances and processes that
    /// share a project, even when their sequence numbers coincide.
    pub fn new(cfg: GovernorConfig, project_key: &[u8; 32], vault_key: Option<[u8; 32]>, policy: HandoffPolicy, instance_nonce: [u8; 16]) -> Result<Self, String> {
        if !valid_id(&cfg.project) {
            return Err("project must be 1-128 characters of [A-Za-z0-9._:~@+-]".into());
        }
        for (agent, roles) in &cfg.roles {
            if !valid_id(agent) || !roles.iter().all(|r| valid_label(r)) {
                return Err("roles: agent ids must be valid ids and roles 1-64 of [a-z0-9_.-]".into());
            }
        }
        let defaults = client_defaults(&cfg.provider, &cfg.client, cfg.deployment);
        let known = policy
            .file
            .rules
            .iter()
            .filter(|r| r.mode == Mode::Enforce)
            .map(|r| r.control.clone())
            .chain(defaults.keys().cloned())
            .collect();
        Ok(Self {
            cfg,
            keys: Keys::new(project_key),
            vault_key,
            policy,
            scanner: SafetyScanner::new(),
            defaults,
            known,
            max_replay: MAX_REPLAY_ENTRIES,
            max_blocked: MAX_BLOCKED_ENTRIES,
            nonce: instance_nonce,
            state: Mutex::new(State::default()),
        })
    }

    /// The same governor with small caps, so tests can fill the sets.
    #[cfg(test)]
    fn with_caps(mut self, max_replay: usize, max_blocked: usize) -> Self {
        self.max_replay = max_replay;
        self.max_blocked = max_blocked;
        self
    }

    /// The policy in force.
    pub fn policy(&self) -> &HandoffPolicy {
        &self.policy
    }

    /// Seal a draft at `now` for this project under the current policy.
    pub fn seal(&self, draft: PackageDraft, now: u64) -> Result<GovernedPackage, SealError> {
        seal(draft, &self.keys, &self.cfg.project, &self.policy.digest, now)
    }

    /// The blocked set, for a host that persists it.
    pub fn blocked(&self) -> Vec<BlockedEntry> {
        self.lock().blocked.iter().cloned().collect()
    }

    /// Low level: add persisted blocked-set entries back. Hosts use [`Governor::restore_from_records`], which
    /// derives the entries itself. Every entry is checked first (recipient and package or item ids valid ids,
    /// digests 32 lowercase hex); an invalid entry, or a result over [`MAX_BLOCKED_ENTRIES`], is an error and
    /// restores nothing. Entries only ever accumulate.
    pub fn restore_blocked(&self, entries: Vec<BlockedEntry>) -> Result<(), String> {
        if let Some(n) = entries.iter().position(|e| !valid_blocked(e)) {
            return Err(format!("blocked entry {n}: invalid recipient, id or digest"));
        }
        let mut st = self.lock();
        let new: Vec<BlockedEntry> = entries.into_iter().filter(|e| !st.blocked.contains(e)).collect::<BTreeSet<_>>().into_iter().collect();
        if st.blocked.len().saturating_add(new.len()) > self.max_blocked {
            return Err(format!("the blocked set would exceed {} entries", self.max_blocked));
        }
        st.blocked.extend(new);
        Ok(())
    }

    /// Empty the blocked set. This removes the guarantee that blocked content never comes back: only for a host
    /// that has decided so (for example after the set filled and an operator reviewed it).
    pub fn clear_blocked(&self) {
        self.lock().blocked.clear();
    }

    /// The replay set (packages consumed per recipient, with their expiry), for a host that persists it.
    pub fn replayed(&self) -> Vec<ReplayEntry> {
        self.lock()
            .consumed
            .iter()
            .map(|((package_id, recipient), exp)| ReplayEntry { package_id: package_id.clone(), recipient: recipient.clone(), expires_at: *exp })
            .collect()
    }

    /// Low level: add persisted replay entries back. Hosts use [`Governor::restore_from_records`]. Entries already
    /// expired at `now` are ignored; an existing entry's expiry is never lowered. An entry with an invalid id or an
    /// expiry more than `MAX_TTL_S` after `now` (no package lives that long), or a result over
    /// [`MAX_REPLAY_ENTRIES`], is an error and restores nothing.
    pub fn restore_replayed(&self, entries: Vec<ReplayEntry>, now: u64) -> Result<(), String> {
        let mut st = self.lock();
        self.add_replayed(&mut st, entries, now)
    }

    fn add_replayed(&self, st: &mut State, entries: Vec<ReplayEntry>, now: u64) -> Result<(), String> {
        let latest = now.saturating_add(MAX_TTL_S);
        if let Some(n) = entries.iter().position(|e| !valid_id(&e.package_id) || !valid_id(&e.recipient) || e.expires_at > latest) {
            return Err(format!("replay entry {n}: invalid id or expiry"));
        }
        st.prune(now);
        let live: BTreeSet<(String, String)> =
            entries.iter().filter(|e| e.expires_at > now).map(|e| (e.package_id.clone(), e.recipient.clone())).collect();
        let added = live.iter().filter(|k| !st.consumed.contains_key(*k)).count();
        if st.consumed.len().saturating_add(added) > self.max_replay {
            return Err(format!("the replay set would exceed {} entries", self.max_replay));
        }
        for e in entries.into_iter().filter(|e| e.expires_at > now) {
            st.consume(&e.package_id, &e.recipient, e.expires_at, usize::MAX);
        }
        Ok(())
    }

    /// Rebuild the replay and blocked sets from stored decision records (a JSON array of [`DecisionRecord`]):
    /// verified allow and redact records feed the replay set (entries live at `now`); block records feed the blocked
    /// set through the same derivation a live block uses (only verified, correctly routed content or policy
    /// blocks). The whole input is checked first: malformed JSON, a record of another schema or project, an invalid
    /// id or digest, an expiry no package can have, or a result over either cap is an error and restores nothing.
    ///
    /// A verified replay entry whose expiry is beyond `now + MAX_TTL_S` is clamped to it and counted in
    /// [`RestoreSummary::clamped_replay`]; it never fails the restore.
    ///
    /// Decision ids are keyed digests over (package, recipient, second, sequence number, instance nonce); the nonce
    /// keeps two instances apart, and the sequence number still rises past `seq_floor` so one instance never repeats. On success the sequence number rises to at least the larger of
    /// `seq_floor` and the number of records given. **The host must pass as `seq_floor` the total number of decisions
    /// it has ever stored for this project** (not only the ones it restores); otherwise a decision for the same
    /// package, recipient and second as a stored one, right after a restart, can repeat that decision's id.
    pub fn restore_from_records(&self, records_json: &str, now: u64, seq_floor: u64) -> Result<RestoreSummary, String> {
        let records: Vec<DecisionRecord> = serde_json::from_str(records_json).map_err(|e| format!("records are not valid (line {}, column {})", e.line(), e.column()))?;
        let mut replay = Vec::new();
        let mut blocked = BTreeSet::new();
        let mut clamped = 0usize;
        for (n, r) in records.iter().enumerate() {
            if r.schema != RECORD_SCHEMA {
                return Err(format!("record {n}: schema is not {RECORD_SCHEMA}"));
            }
            if r.project != self.cfg.project {
                return Err(format!("record {n}: another project"));
            }
            match r.verdict {
                Verdict::Allow | Verdict::Redact => {
                    if !valid_id(&r.package_id) || !valid_id(&r.recipient) {
                        return Err(format!("record {n}: invalid package or recipient id"));
                    }
                    if r.verified && r.expires_at > now {
                        let latest = now.saturating_add(MAX_TTL_S);
                        if r.expires_at > latest {
                            clamped += 1;
                        }
                        replay.push(ReplayEntry { package_id: r.package_id.clone(), recipient: r.recipient.clone(), expires_at: r.expires_at.min(latest) });
                    }
                }
                Verdict::Block => {
                    let entries = blocked_entries(r);
                    if !entries.iter().all(valid_blocked) {
                        return Err(format!("record {n}: invalid recipient, id or digest"));
                    }
                    blocked.extend(entries);
                }
            }
        }
        let mut st = self.lock();
        let new_blocked: Vec<BlockedEntry> = blocked.into_iter().filter(|e| !st.blocked.contains(e)).collect();
        if st.blocked.len().saturating_add(new_blocked.len()) > self.max_blocked {
            return Err(format!("the blocked set would exceed {} entries", self.max_blocked));
        }
        let replay_entries = replay.len();
        self.add_replayed(&mut st, replay, now)?;
        let blocked_entries = new_blocked.len();
        st.blocked.extend(new_blocked);
        let restored = u64::try_from(records.len()).unwrap_or(u64::MAX);
        st.seq = st.seq.max(seq_floor).max(restored);
        Ok(RestoreSummary { records: records.len(), replay_entries, blocked_entries, clamped_replay: clamped })
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The state for one import at `now`, with replay entries expired by then dropped (bounds the set; a package
    /// at or after its expiry is refused as `expired` anyway).
    fn lock_at(&self, now: u64) -> MutexGuard<'_, State> {
        let mut st = self.lock();
        st.prune(now);
        st
    }

    /// A block decision for a binding that caught a panic (`engine_error`). Its id uses the same sequence number as
    /// every other decision (so `seq_floor` covers it too). It never adds to the blocked set.
    pub fn failure(&self, code: &str, recipient: &str, now: u64) -> Decision {
        let mut st = self.lock();
        let decision_id = self.next_id(&mut st, None, recipient, now);
        drop(st);
        self.block_decision(decision_id, None, &[], false, recipient, now, vec![Reason::builtin(code)], Judged::default())
    }

    #[allow(clippy::too_many_arguments)]
    fn record(&self, decision_id: String, pkg: Option<&GovernedPackage>, verified: bool, recipient: &str, now: u64, verdict: Verdict, reasons: Vec<Reason>) -> DecisionRecord {
        DecisionRecord {
            schema: RECORD_SCHEMA.into(),
            decision_id,
            at: now,
            expires_at: pkg.map_or(0, |p| Self::replay_expiry(p, verified, now)),
            engine_version: ENGINE_VERSION.into(),
            project: self.cfg.project.clone(),
            deployment: self.cfg.deployment,
            package_id: pkg.map(|p| p.package_id.clone()).unwrap_or_default(),
            package_digest: pkg.map(|p| self.keys.digest(p.canonical().as_bytes())).unwrap_or_default(),
            sender: pkg.map(|p| p.sender.clone()).unwrap_or_default(),
            recipient: if valid_id(recipient) { recipient.to_string() } else { String::new() },
            verified,
            verdict,
            reasons,
            controls: BTreeMap::new(),
            shadow: Vec::new(),
            findings: Vec::new(),
            items: Vec::new(),
            policy: self.policy.reference(),
        }
    }

    /// The record's `expires_at`: the package's own expiry when verified, else `now + MAX_TTL_S` (a legacy package
    /// has no expiry, and an unverified one's is untrusted). Only verified packages enter the replay set.
    fn replay_expiry(pkg: &GovernedPackage, verified: bool, now: u64) -> u64 {
        if verified {
            pkg.expires_at
        } else {
            now.saturating_add(MAX_TTL_S)
        }
    }

    /// Every block `Decision` is built here: reasons, policy part and per-item outcomes assigned once.
    #[allow(clippy::too_many_arguments)]
    fn block_decision(&self, id: String, pkg: Option<&GovernedPackage>, digests: &[String], verified: bool, recipient: &str, now: u64, reasons: Vec<Reason>, judged: Judged) -> Decision {
        let mut record = self.record(id, pkg, verified, recipient, now, Verdict::Block, reasons);
        record.controls = judged.controls;
        record.shadow = judged.shadow;
        record.findings = judged.findings;
        record.items = pkg.map(|p| Self::outcomes(p, digests, ItemAction::Blocked)).unwrap_or_default();
        Decision { verdict: Verdict::Block, record, items: Vec::new(), vault_entries: Vec::new() }
    }

    /// [`Self::block_decision`] plus the blocked set, for blocks decided while holding the state. Entries stop at the
    /// cap; a full set then refuses every import (see [`MAX_BLOCKED_ENTRIES`]), so nothing blocked can come back.
    #[allow(clippy::too_many_arguments)]
    fn block(&self, st: &mut State, id: String, pkg: Option<&GovernedPackage>, digests: &[String], verified: bool, recipient: &str, now: u64, reasons: Vec<Reason>, judged: Judged) -> Decision {
        let d = self.block_decision(id, pkg, digests, verified, recipient, now, reasons, judged);
        for e in blocked_entries(&d.record) {
            if st.blocked.len() >= self.max_blocked {
                break;
            }
            st.blocked.insert(e);
        }
        d
    }

    fn refuse(&self, code: &str, pkg: Option<&GovernedPackage>, recipient: &str, now: u64) -> Decision {
        let mut st = self.lock_at(now);
        let id = self.next_id(&mut st, pkg, recipient, now);
        self.block(&mut st, id, pkg, &[], false, recipient, now, vec![Reason::builtin(code)], Judged::default())
    }

    fn next_id(&self, st: &mut State, pkg: Option<&GovernedPackage>, recipient: &str, now: u64) -> String {
        st.seq = st.seq.saturating_add(1);
        let pid = pkg.map(|p| p.package_id.as_str()).unwrap_or("");
        let mut msg = format!("decision\0{pid}\0{recipient}\0{now}\0{}\0", st.seq).into_bytes();
        msg.extend_from_slice(&self.nonce);
        self.keys.digest(&msg)
    }

    fn is_blocked(st: &State, pkg: &GovernedPackage, digests: &[String], recipient: &str) -> bool {
        let hit = |kind: BlockedKind, value: &str| {
            st.blocked.contains(&BlockedEntry { recipient: recipient.to_string(), kind, value: value.to_string() })
        };
        hit(BlockedKind::Package, &pkg.package_id)
            || pkg.items.iter().any(|i| hit(BlockedKind::ItemId, &i.id) || i.parent_ids.iter().any(|p| hit(BlockedKind::ItemId, p)))
            || digests.iter().any(|d| hit(BlockedKind::Digest, d))
    }

    fn outcomes(pkg: &GovernedPackage, digests: &[String], action: ItemAction) -> Vec<ItemOutcome> {
        pkg.items
            .iter()
            .zip(digests)
            .map(|(i, d)| ItemOutcome {
                id: i.id.clone(),
                digest_in: d.clone(),
                digest_out: None,
                action,
                labels: i.restrictions.labels.iter().cloned().collect(),
                parent_ids: i.parent_ids.clone(),
            })
            .collect()
    }

    /// The effect of a control: its resolved setting; `allow` for a control the policy or a client default defines
    /// whose rules did not fire; `block` for a control nothing defines (never [`Layers::effect`] on an empty layer).
    fn effect_of(&self, control: &str, layers: &Layers) -> Effect {
        match layers.resolve() {
            Some(s) => s.effect,
            None if self.known.contains(control) => Effect::Allow,
            None => Effect::Block,
        }
    }

    /// Decide one import of `package_json` by `recipient` at `now` (unix seconds). Never panics on any input.
    pub fn import(&self, package_json: &str, recipient: &str, now: u64) -> Decision {
        if self.lock().blocked.len() >= self.max_blocked {
            return self.refuse("engine_error", None, recipient, now);
        }
        if !valid_id(recipient) {
            return self.refuse("malformed_package", None, recipient, now);
        }
        let (pkg, verified) = match parse_incoming(package_json) {
            Incoming::Malformed => return self.refuse("malformed_package", None, recipient, now),
            Incoming::Unsupported => return self.refuse("unsupported_version", None, recipient, now),
            Incoming::Governed(p) => (p, true),
            Incoming::Legacy(p) => (p, false),
        };
        if verified && !pkg.verify(&self.keys) {
            return self.refuse("integrity_failed", Some(&pkg), recipient, now);
        }
        let digests: Vec<String> = pkg.items.iter().map(|i| self.keys.digest(i.content.as_bytes())).collect();

        let mut hard: Vec<&'static str> = Vec::new();
        if verified {
            if now >= pkg.expires_at {
                hard.push("expired");
            }
            if pkg.project != self.cfg.project {
                hard.push("wrong_project");
            }
            if !pkg.recipients.iter().any(|r| r == recipient) {
                hard.push("recipient_not_listed");
            }
            if pkg.items.iter().any(|i| i.form == Form::Original && !i.restrictions.original_content) {
                hard.push("original_not_permitted");
            }
        }
        let mut st = self.lock_at(now);
        if st.consumed.contains_key(&(pkg.package_id.clone(), recipient.to_string())) {
            hard.push("replayed");
        }
        if Self::is_blocked(&st, &pkg, &digests, recipient) {
            hard.push("previously_blocked");
        }
        let id = self.next_id(&mut st, Some(&pkg), recipient, now);
        if !hard.is_empty() {
            let reasons = hard.iter().map(|c| Reason::builtin(c)).collect();
            return self.block(&mut st, id, Some(&pkg), &digests, verified, recipient, now, reasons, Judged::default());
        }

        // Controls.
        let labels: BTreeSet<String> = pkg.items.iter().flat_map(|i| i.restrictions.labels.iter().cloned()).collect();
        let roles = self.cfg.roles.get(recipient).cloned().unwrap_or_default();
        let scans: Vec<ScanResult> = pkg.items.iter().map(|i| self.scanner.scan(&i.content)).collect();
        let pii: usize = scans.iter().map(|s| s.pii.len()).sum();
        let secrets: usize = scans.iter().map(|s| s.secrets.len()).sum();
        let mut findings = Vec::new();
        for (item, scan) in pkg.items.iter().zip(&scans) {
            let mut counts: BTreeMap<String, usize> = BTreeMap::new();
            for m in &scan.pii {
                *counts.entry(format!("pii.{}", m.pii_type)).or_default() += 1;
            }
            for m in &scan.secrets {
                *counts.entry(format!("secret.{}", m.secret_type)).or_default() += 1;
            }
            findings.extend(counts.into_iter().map(|(kind, count)| Finding { kind, count, item_id: item.id.clone() }));
        }
        let facts = Facts {
            verified,
            deployment: self.cfg.deployment.as_str(),
            client: &self.cfg.client,
            sender: &pkg.sender,
            recipient,
            pii,
            secrets,
            items: pkg.items.len(),
            labels: &labels,
            roles: &roles,
        };
        let mut layers: BTreeMap<String, Layers> = BTreeMap::new();
        let mut shadow = Vec::new();
        for rule in &self.policy.file.rules {
            if !cc_rules::eval(&rule.when, &facts) {
                continue;
            }
            match rule.mode {
                Mode::Shadow => shadow.push(ShadowFiring { rule_id: rule.id.clone(), rule_version: rule.version, control: rule.control.clone(), would: rule.then }),
                Mode::Enforce => layers.entry(rule.control.clone()).or_default().set(Setting {
                    effect: rule.then,
                    rule_id: rule.id.clone(),
                    rule_version: rule.version,
                    tier: rule.tier,
                }),
            }
        }
        for (control, effect) in &self.defaults {
            let l = layers.entry(control.clone()).or_default();
            if l.client.is_none() {
                l.set(Setting { effect: *effect, rule_id: format!("client_default.{control}"), rule_version: BUILTIN_VERSION, tier: Tier::Client });
            }
        }
        // Secrets never travel: an org floor no policy or client default can remove. A policy's own org rule at the
        // same strength, set first, stays the recorded reason.
        layers.entry("secrets".to_string()).or_default().set(secrets_floor());
        // The legacy label is governed by the `unverified` control, not a label control of its own.
        for l in labels.iter().filter(|l| l.as_str() != LEGACY_LABEL) {
            layers.entry(format!("label.{l}")).or_default();
        }
        let controls: BTreeMap<String, Effect> = layers.iter().map(|(k, l)| (k.clone(), self.effect_of(k, l))).collect();
        let relevant = |c: &str| match c {
            "pii" => pii > 0,
            "secrets" => secrets > 0,
            "unverified" => !verified,
            _ => c.strip_prefix("label.").is_some_and(|l| labels.contains(l)),
        };
        let mut reasons: Vec<Reason> = Vec::new();
        let blocking: Vec<&String> = controls.iter().filter(|(c, e)| **e == Effect::Block && relevant(c)).map(|(c, _)| c).collect();
        if !blocking.is_empty() {
            for c in blocking {
                reasons.push(match layers.get(c).and_then(|l| l.resolve()) {
                    Some(s) => Reason::control(c, s, ReasonEffect::Block),
                    None => unknown_control(c),
                });
            }
            return self.block(&mut st, id, Some(&pkg), &digests, verified, recipient, now, reasons, Judged { controls, shadow, findings });
        }
        if !verified {
            if let Some(s) = layers.get("unverified").and_then(|l| l.resolve()) {
                reasons.push(Reason::control("unverified", s, ReasonEffect::Warn));
            }
        }

        // Protect.
        let redact_pii = controls.get("pii") == Some(&Effect::Redact);
        let redact_secrets = controls.get("secrets") == Some(&Effect::Redact);
        let mut released = Vec::with_capacity(pkg.items.len());
        let mut outcomes = Vec::with_capacity(pkg.items.len());
        let mut vault_entries = Vec::new();
        let mut acted: BTreeSet<String> = BTreeSet::new();
        for ((item, scan), digest) in pkg.items.iter().zip(&scans).zip(&digests) {
            let mut out = item.clone();
            let mut action = ItemAction::Kept;
            let withhold = item.restrictions.labels.iter().find(|l| controls.get(&format!("label.{l}")) == Some(&Effect::Redact));
            if let Some(l) = withhold {
                out.content = format!("[WITHHELD label={l}]");
                out.transformations.push(format!("withhold:label.{l}"));
                acted.insert(format!("label.{l}"));
                action = ItemAction::Withheld;
            } else {
                let do_secrets = redact_secrets && !scan.secrets.is_empty();
                let do_pii = redact_pii && !scan.pii.is_empty();
                if do_secrets && do_pii {
                    let stored = protect_for_storage(&self.scanner, &item.content, self.vault_key.as_ref());
                    out.content = stored.text;
                    vault_entries.extend(stored.pairs);
                } else if do_secrets {
                    out.content = self.scanner.scan_and_redact_secrets(&item.content).0;
                } else if do_pii {
                    out.content = match &self.vault_key {
                        Some(k) => {
                            let (text, pairs) = scan_and_tokenize(&self.scanner, &item.content, k, false);
                            vault_entries.extend(pairs);
                            text
                        }
                        None => self.scanner.scan_and_redact_pii(&item.content).0,
                    };
                }
                if do_secrets {
                    out.transformations.push("redact:secrets".into());
                    acted.insert("secrets".into());
                }
                if do_pii {
                    out.transformations.push(if self.vault_key.is_some() { "tokenize:pii" } else { "redact:pii" }.into());
                    acted.insert("pii".into());
                }
                if do_secrets || do_pii {
                    action = ItemAction::Redacted;
                }
            }
            if action != ItemAction::Kept {
                out.form = Form::Derived;
            }
            out.received_via.push(pkg.package_id.clone());
            outcomes.push(ItemOutcome {
                id: item.id.clone(),
                digest_in: digest.clone(),
                digest_out: Some(self.keys.digest(out.content.as_bytes())),
                action,
                labels: item.restrictions.labels.iter().cloned().collect(),
                parent_ids: item.parent_ids.clone(),
            });
            released.push(out);
        }

        // Verify: nothing a redacting control covers may remain in what is released.
        let leak = released.iter().any(|r| {
            let s = self.scanner.scan(&r.content);
            (redact_secrets && !s.secrets.is_empty()) || (redact_pii && !s.pii.is_empty())
        });
        if leak {
            let reasons = vec![Reason::builtin("verify_failed")];
            return self.block(&mut st, id, Some(&pkg), &digests, verified, recipient, now, reasons, Judged { controls, shadow, findings });
        }

        for c in &acted {
            if let Some(s) = layers.get(c).and_then(|l| l.resolve()) {
                reasons.push(Reason::control(c, s, ReasonEffect::Redact));
            }
        }
        // Only a verified package takes a replay slot: an unverified one's id is the sender's choice, and a forged
        // legacy package must not burn the slot of the sealed package with that id. A full set refuses, never evicts.
        if verified && !st.consume(&pkg.package_id, recipient, pkg.expires_at, self.max_replay) {
            let reasons = vec![Reason::builtin("engine_error")];
            return self.block(&mut st, id, Some(&pkg), &digests, verified, recipient, now, reasons, Judged { controls, shadow, findings });
        }
        let verdict = if acted.is_empty() { Verdict::Allow } else { Verdict::Redact };
        let mut record = self.record(id, Some(&pkg), verified, recipient, now, verdict, reasons);
        record.controls = controls;
        record.shadow = shadow;
        record.findings = findings;
        record.items = outcomes;
        Decision { verdict, record, items: released, vault_entries }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::package::Restrictions;
    use serde_json::json;

    const KEY: [u8; 32] = [3u8; 32];
    const NONCE: [u8; 16] = [9u8; 16];
    const EMAIL: &str = "alice.smith@acme-corp.example";

    fn gov_with(deployment: Deployment, client: &str, policy: HandoffPolicy) -> Governor {
        let cfg = GovernorConfig {
            project: "local".into(),
            deployment,
            client: client.into(),
            provider: if client == "claude_code" { "anthropic".into() } else { "generic".into() },
            roles: BTreeMap::from([("agent-fin".to_string(), BTreeSet::from(["finance".to_string()]))]),
        };
        Governor::new(cfg, &KEY, None, policy, NONCE).unwrap()
    }

    fn gov() -> Governor {
        gov_with(Deployment::Local, "sdk", HandoffPolicy::default_policy())
    }

    fn item(id: &str, content: &str, labels: &[&str]) -> Item {
        Item {
            id: id.into(),
            source_type: "tool".into(),
            source_name: "fetch".into(),
            form: Form::Original,
            content: content.into(),
            restrictions: Restrictions { labels: labels.iter().map(|s| s.to_string()).collect(), ..Restrictions::default() },
            parent_ids: vec![],
            transformations: vec![],
            received_via: vec![],
        }
    }

    fn sealed(g: &Governor, pid: &str, to: &str, items: Vec<Item>, now: u64) -> String {
        let d = PackageDraft { package_id: pid.into(), sender: "agent-a".into(), recipients: vec![to.into()], ttl_s: 600, items };
        serde_json::to_string(&g.seal(d, now).unwrap()).unwrap()
    }

    fn codes(d: &Decision) -> Vec<String> {
        d.record.reasons.iter().map(|r| r.code.clone()).collect()
    }

    #[test]
    fn a_clean_package_is_allowed_with_a_record_that_holds_no_content() {
        let g = gov();
        let d = g.import(&sealed(&g, "p1", "agent-b", vec![item("i1", "The build passed on all targets.", &[])], 100), "agent-b", 110);
        assert_eq!(d.verdict, Verdict::Allow);
        assert!(codes(&d).is_empty());
        assert_eq!(d.items[0].content, "The build passed on all targets.");
        assert_eq!(d.items[0].received_via, vec!["p1".to_string()]);
        let rec = serde_json::to_string(&d.record).unwrap();
        assert!(!rec.contains("build passed"));
        assert_eq!((d.record.schema.as_str(), d.record.verified, d.record.decision_id.len()), (RECORD_SCHEMA, true, 32));
        assert_eq!(d.record.policy, g.policy().reference());
    }

    #[test]
    fn pii_is_redacted_and_restricted_items_withheld_on_the_way() {
        let g = gov();
        let items = vec![item("i1", &format!("Contact {EMAIL} about the invoice."), &[]), item("i2", "Board minutes", &["restricted"])];
        let d = g.import(&sealed(&g, "p1", "agent-b", items, 100), "agent-b", 110);
        assert_eq!(d.verdict, Verdict::Redact);
        assert_eq!(codes(&d), vec!["control.label.restricted", "control.pii"]);
        assert!(!d.items[0].content.contains(EMAIL));
        assert!(d.items[0].content.contains("[EMAIL_1]"));
        assert_eq!(d.items[1].content, "[WITHHELD label=restricted]");
        assert_eq!(d.items[1].restrictions.labels.iter().next().unwrap(), "restricted", "labels travel with the placeholder");
        assert_eq!((d.items[0].form, d.items[1].form), (Form::Derived, Form::Derived));
        let pii = d.record.reasons.iter().find(|r| r.code == "control.pii").unwrap();
        assert_eq!((pii.rule_id.as_str(), pii.tier.as_str(), pii.rule_version), ("client_default.pii", "client", BUILTIN_VERSION));
        let rec = serde_json::to_string(&d.record).unwrap();
        assert!(!rec.contains(EMAIL) && !rec.contains("Board minutes") && !rec.contains("invoice"));
        assert!(d.record.findings.iter().any(|f| f.kind == "pii.email" && f.count == 1));
    }

    #[test]
    fn unauthorized_expired_and_tampered_packages_are_blocked() {
        let g = gov();
        let p = sealed(&g, "p1", "agent-b", vec![item("i1", "hello", &[])], 100);
        assert_eq!(codes(&g.import(&p, "agent-c", 110)), vec!["recipient_not_listed"]);
        let p2 = sealed(&g, "p2", "agent-b", vec![item("i1", "hello", &[])], 100);
        assert_eq!(codes(&g.import(&p2, "agent-b", 700)), vec!["expired"]);
        let mut v: serde_json::Value = serde_json::from_str(&sealed(&g, "p3", "agent-b", vec![item("i1", "hello", &[])], 100)).unwrap();
        v["items"][0]["content"] = json!("hello, changed");
        let d = g.import(&v.to_string(), "agent-b", 110);
        assert_eq!(codes(&d), vec!["integrity_failed"]);
        assert!(!d.record.verified && d.items.is_empty());
        let other = Governor::new(GovernorConfig { project: "local".into(), deployment: Deployment::Local, client: "sdk".into(), provider: "generic".into(), roles: BTreeMap::new() }, &[4u8; 32], None, HandoffPolicy::default_policy(), NONCE).unwrap();
        assert_eq!(codes(&other.import(&sealed(&g, "p4", "agent-b", vec![item("i1", "x", &[])], 100), "agent-b", 110)), vec!["integrity_failed"], "another project's key");
    }

    #[test]
    fn finance_needs_the_role() {
        let g = gov();
        let d = g.import(&sealed(&g, "p1", "agent-b", vec![item("f1", "Q3 forecast", &["finance"])], 100), "agent-b", 110);
        assert_eq!(codes(&d), vec!["control.label.finance"]);
        assert_eq!(d.record.reasons[0].rule_id, "org.finance_needs_role");
        let ok = g.import(&sealed(&g, "p2", "agent-fin", vec![item("f1", "Q3 forecast", &["finance"])], 100), "agent-fin", 110);
        assert_eq!(ok.verdict, Verdict::Allow);
    }

    #[test]
    fn secrets_never_travel_even_when_the_client_default_allows_them() {
        let g = gov_with(Deployment::Local, "claude_code", HandoffPolicy::default_policy());
        let secret = format!("key sk-ant-api03-{}", "A".repeat(40));
        let d = g.import(&sealed(&g, "p1", "agent-b", vec![item("i1", &secret, &[])], 100), "agent-b", 110);
        assert_eq!(d.verdict, Verdict::Redact);
        assert!(d.items[0].content.contains("[REDACTED_SECRET_1]"));
        let r = &d.record.reasons[0];
        assert_eq!((r.code.as_str(), r.rule_id.as_str(), r.tier.as_str()), ("control.secrets", "org.secrets_never_travel", "org"));
    }

    #[test]
    fn an_org_mandatory_pii_rule_beats_the_claude_code_client_default() {
        let mut v: serde_json::Value = serde_json::from_str(crate::policy::DEFAULT_POLICY_JSON).unwrap();
        v["rules"].as_array_mut().unwrap().push(json!({"id": "org.pii_always", "version": 3, "tier": "org", "control": "pii",
                                                         "when": {"all": []}, "then": "redact"}));
        let g = gov_with(Deployment::Local, "claude_code", HandoffPolicy::load(&v.to_string()).unwrap());
        let d = g.import(&sealed(&g, "p1", "agent-b", vec![item("i1", EMAIL, &[])], 100), "agent-b", 110);
        assert_eq!(d.verdict, Verdict::Redact);
        assert_eq!(d.record.controls["pii"], Effect::Redact);
        let r = &d.record.reasons[0];
        assert_eq!((r.rule_id.as_str(), r.rule_version), ("org.pii_always", 3));
        let plain = gov_with(Deployment::Local, "claude_code", HandoffPolicy::default_policy());
        assert_eq!(plain.import(&sealed(&plain, "p1", "agent-b", vec![item("i1", EMAIL, &[])], 100), "agent-b", 110).verdict, Verdict::Allow, "without the org rule the client default stands");
    }

    #[test]
    fn shadow_rules_are_recorded_and_never_applied() {
        let mut v: serde_json::Value = serde_json::from_str(crate::policy::DEFAULT_POLICY_JSON).unwrap();
        v["rules"].as_array_mut().unwrap().push(json!({"id": "project.trial_block", "version": 1, "tier": "project", "mode": "shadow",
                                                         "control": "pii", "when": {"metric": "pii.count", "op": ">", "value": 0}, "then": "block"}));
        let g = gov_with(Deployment::Local, "sdk", HandoffPolicy::load(&v.to_string()).unwrap());
        let d = g.import(&sealed(&g, "p1", "agent-b", vec![item("i1", EMAIL, &[])], 100), "agent-b", 110);
        assert_eq!(d.verdict, Verdict::Redact);
        assert_eq!(d.record.shadow, vec![ShadowFiring { rule_id: "project.trial_block".into(), rule_version: 1, control: "pii".into(), would: Effect::Block }]);
    }

    #[test]
    fn legacy_packages_warn_locally_and_block_when_shared() {
        let old = json!({"package_id": "old1", "source_agent_id": "default", "span_id": "", "created_at": 1.0,
                         "entries": [{"packet_id": "k1", "source_type": "tool", "source_name": "x", "compressed_text": "hello", "tokens": 1}],
                         "total_tokens": 1, "compression_summary": {}}).to_string();
        let local = gov().import(&old, "agent-b", 10);
        assert_eq!(local.verdict, Verdict::Allow);
        assert_eq!(local.record.reasons[0].code, "control.unverified");
        assert_eq!(local.record.reasons[0].effect, ReasonEffect::Warn);
        assert!(!local.record.verified);
        assert!(local.items[0].restrictions.labels.contains("unverified"));
        let shared = gov_with(Deployment::Shared, "sdk", HandoffPolicy::default_policy()).import(&old, "agent-b", 10);
        assert_eq!(shared.verdict, Verdict::Block);
        assert_eq!((shared.record.reasons[0].code.as_str(), shared.record.reasons[0].rule_id.as_str()), ("control.unverified", "client_default.unverified"));
    }

    #[test]
    fn malformed_input_never_panics_and_blocks() {
        let g = gov();
        for bad in ["", "null", "{", r#"{"version":2}"#, r#"{"version":"2"}"#, r#"{"entries": 5}"#] {
            let d = g.import(bad, "agent-b", 1);
            assert_eq!(d.verdict, Verdict::Block, "{bad}");
        }
        assert_eq!(codes(&g.import("{}", "bad id with spaces", 1)), vec!["malformed_package"]);
        assert_eq!(g.import("{}", "bad id with spaces", 1).record.recipient, "");
        assert_eq!(codes(&g.failure("engine_error", "agent-b", 1)), vec!["engine_error"]);
    }

    #[test]
    fn each_listed_recipient_may_import_once() {
        let g = gov();
        let d = PackageDraft { package_id: "p1".into(), sender: "agent-a".into(), recipients: vec!["agent-b".into(), "agent-c".into()], ttl_s: 600, items: vec![item("i1", "hello", &[])] };
        let p = serde_json::to_string(&g.seal(d, 100).unwrap()).unwrap();
        assert_eq!(g.import(&p, "agent-b", 101).verdict, Verdict::Allow);
        assert_eq!(g.import(&p, "agent-c", 102).verdict, Verdict::Allow, "not a replay: another recipient");
        assert_eq!(codes(&g.import(&p, "agent-c", 103)), vec!["replayed"]);
    }

    #[test]
    fn expiry_is_exclusive_of_the_last_second() {
        let g = gov();
        let p = sealed(&g, "p1", "agent-b", vec![item("i1", "hello", &[])], 100);
        assert_eq!(g.import(&p, "agent-b", 699).verdict, Verdict::Allow);
        let q = sealed(&g, "p2", "agent-b", vec![item("i1", "hello", &[])], 100);
        assert_eq!(codes(&g.import(&q, "agent-b", 700)), vec!["expired"]);
    }

    #[test]
    fn a_blocking_label_beats_a_withholding_one_and_releases_nothing() {
        let g = gov();
        let items = vec![item("i1", "Board minutes", &["restricted"]), item("i2", "Q3 forecast", &["finance"])];
        let d = g.import(&sealed(&g, "p1", "agent-b", items, 100), "agent-b", 110);
        assert_eq!(d.verdict, Verdict::Block);
        assert_eq!(codes(&d), vec!["control.label.finance"]);
        assert!(d.items.is_empty());
        assert!(d.record.items.iter().all(|o| o.action == ItemAction::Blocked && o.digest_out.is_none()));
    }

    #[test]
    fn decision_ids_are_unique() {
        let g = gov();
        let a = g.import("{}", "agent-b", 1).record.decision_id;
        let b = g.import("{}", "agent-b", 1).record.decision_id;
        assert_ne!(a, b);
    }

    fn records_json(ds: &[&Decision]) -> String {
        serde_json::to_string(&ds.iter().map(|d| d.record.clone()).collect::<Vec<_>>()).unwrap()
    }

    fn legacy_json() -> String {
        json!({"package_id": "old1", "source_agent_id": "default", "entries": [{"packet_id": "k1", "compressed_text": "hello"}]}).to_string()
    }

    #[test]
    fn replay_state_survives_a_restart() {
        let g = gov();
        let d = PackageDraft { package_id: "p1".into(), sender: "agent-a".into(), recipients: vec!["agent-b".into(), "agent-c".into()], ttl_s: 600, items: vec![item("i1", "hello", &[])] };
        let p = serde_json::to_string(&g.seal(d, 100).unwrap()).unwrap();
        let first = g.import(&p, "agent-b", 110);
        assert_eq!(first.verdict, Verdict::Allow);
        assert_eq!(first.record.expires_at, 700);
        let entries = g.replayed();
        assert_eq!(entries, vec![ReplayEntry { package_id: "p1".into(), recipient: "agent-b".into(), expires_at: 700 }]);
        let g2 = gov();
        g2.restore_replayed(entries, 120).unwrap();
        assert_eq!(codes(&g2.import(&p, "agent-b", 121)), vec!["replayed"]);
        assert_eq!(g2.import(&p, "agent-c", 122).verdict, Verdict::Allow, "another listed recipient is not a replay");
    }

    #[test]
    fn restore_drops_entries_already_expired() {
        let g = gov();
        let e = |exp: u64| ReplayEntry { package_id: "p1".into(), recipient: "agent-b".into(), expires_at: exp };
        g.restore_replayed(vec![e(700)], 700).unwrap();
        assert!(g.replayed().is_empty());
        g.restore_replayed(vec![e(900)], 100).unwrap();
        g.restore_replayed(vec![e(800)], 100).unwrap();
        assert_eq!(g.replayed()[0].expires_at, 900, "a restore never lowers an expiry");
    }

    fn legacy_with(pid: &str, texts: &[&str]) -> String {
        let entries: Vec<serde_json::Value> =
            texts.iter().enumerate().map(|(n, t)| json!({"packet_id": format!("k{n}"), "compressed_text": t})).collect();
        json!({"package_id": pid, "source_agent_id": "default", "entries": entries}).to_string()
    }

    #[test]
    fn a_legacy_import_never_burns_a_sealed_packages_replay_slot() {
        let g = gov();
        let forged = g.import(&legacy_with("p1", &["hello"]), "agent-b", 10);
        assert_eq!(forged.verdict, Verdict::Allow);
        assert_eq!(forged.record.expires_at, 10 + MAX_TTL_S, "the record still says how long it would last");
        assert!(g.replayed().is_empty(), "unverified imports never enter the replay set");
        let real = g.import(&sealed(&g, "p1", "agent-b", vec![item("i1", "the real one", &[])], 10), "agent-b", 11);
        assert_eq!(real.verdict, Verdict::Allow);
        let g2 = gov();
        assert_eq!(g2.restore_from_records(&records_json(&[&forged]), 12, 0).unwrap().replay_entries, 0);
        assert!(g2.replayed().is_empty(), "restoring the legacy record adds no replay entry");
    }

    #[test]
    fn an_unverified_package_never_poisons_the_blocked_set() {
        let g = gov();
        assert_eq!(codes(&g.import(&sealed(&g, "p1", "agent-b", vec![item("f1", "Q3 forecast", &["finance"])], 100), "agent-b", 110)), vec!["control.label.finance"]);
        let before = g.blocked();
        let poison = g.import(&legacy_with("old9", &["Q3 forecast", "hello"]), "agent-b", 111);
        assert_eq!(codes(&poison), vec!["previously_blocked"], "it still gets its own block");
        assert_eq!(g.blocked(), before, "an unverified package adds nothing");
        let x = g.import(&sealed(&g, "p2", "agent-b", vec![item("x1", "hello", &[])], 100), "agent-b", 112);
        assert_eq!(x.verdict, Verdict::Allow);
        let g2 = gov();
        assert_eq!(g2.restore_from_records(&records_json(&[&poison]), 113, 0).unwrap().blocked_entries, 0);
    }

    #[test]
    fn a_misrouted_package_never_adds_to_the_blocked_set() {
        let g = gov();
        g.import(&sealed(&g, "p1", "agent-b", vec![item("f1", "Q3 forecast", &["finance"])], 100), "agent-b", 110);
        let before = g.blocked();
        let to_c = sealed(&g, "p2", "agent-c", vec![item("a1", "Q3 forecast", &[]), item("a2", "hello", &[])], 100);
        let d = g.import(&to_c, "agent-b", 111);
        assert_eq!(codes(&d), vec!["recipient_not_listed", "previously_blocked"]);
        let late = sealed(&g, "p3", "agent-b", vec![item("a3", "Q3 forecast", &[]), item("a4", "hello", &[])], 100);
        assert_eq!(codes(&g.import(&late, "agent-b", 700)), vec!["expired", "previously_blocked"]);
        assert_eq!(g.blocked(), before);
        assert_eq!(g.import(&sealed(&g, "p4", "agent-b", vec![item("a5", "hello", &[])], 700), "agent-b", 701).verdict, Verdict::Allow);
    }

    #[test]
    fn a_full_replay_set_refuses_and_never_evicts_a_live_entry() {
        let g = gov().with_caps(1, MAX_BLOCKED_ENTRIES);
        assert_eq!(g.import(&sealed(&g, "p1", "agent-b", vec![item("i1", "hello", &[])], 100), "agent-b", 110).verdict, Verdict::Allow);
        let p2 = sealed(&g, "p2", "agent-b", vec![item("i1", "hello", &[])], 100);
        let full = g.import(&p2, "agent-b", 111);
        assert_eq!((full.verdict, codes(&full)), (Verdict::Block, vec!["engine_error".to_string()]));
        assert!(full.items.is_empty());
        assert_eq!(g.replayed()[0].package_id, "p1", "the live entry stays");
        assert!(g.blocked().is_empty(), "engine_error adds nothing");
        assert_eq!(g.import(&sealed(&g, "p3", "agent-b", vec![item("i1", "hello", &[])], 700), "agent-b", 701).verdict, Verdict::Allow, "room after p1 expires");
        let e = |pid: &str| ReplayEntry { package_id: pid.into(), recipient: "agent-b".into(), expires_at: 1000 };
        assert!(g.restore_replayed(vec![e("p8")], 702).is_err(), "a restore over the cap restores nothing");
        assert_eq!(g.replayed().len(), 1);
    }

    #[test]
    fn a_full_blocked_set_refuses_every_import_until_cleared() {
        let g = gov().with_caps(MAX_REPLAY_ENTRIES, 3);
        let fin = g.import(&sealed(&g, "p1", "agent-b", vec![item("f1", "Q3 forecast", &["finance"])], 100), "agent-b", 110);
        assert_eq!(g.blocked().len(), 3, "package, item id and digest");
        let clean = g.import(&sealed(&g, "p2", "agent-c", vec![item("i1", "hello", &[])], 100), "agent-c", 111);
        assert_eq!((clean.verdict, codes(&clean)), (Verdict::Block, vec!["engine_error".to_string()]), "fail closed, even for another recipient");
        assert_eq!(codes(&g.import("{}", "agent-b", 111)), vec!["engine_error"]);
        let fresh = gov().with_caps(MAX_REPLAY_ENTRIES, 2);
        assert!(fresh.restore_from_records(&records_json(&[&fin]), 120, 0).is_err(), "a restore over the cap is an error");
        assert!(fresh.blocked().is_empty());
        g.clear_blocked();
        assert_eq!(g.import(&sealed(&g, "p3", "agent-c", vec![item("i1", "hello", &[])], 100), "agent-c", 112).verdict, Verdict::Allow);
    }

    #[test]
    fn replay_pruning_is_ordered_by_expiry() {
        let g = gov();
        for (n, ttl) in [(1u64, 50u64), (2, 10), (3, 30)] {
            let d = PackageDraft { package_id: format!("p{n}"), sender: "agent-a".into(), recipients: vec!["agent-b".into()], ttl_s: ttl, items: vec![item("i1", "hello", &[])] };
            g.import(&serde_json::to_string(&g.seal(d, 100).unwrap()).unwrap(), "agent-b", 101);
        }
        g.import("{}", "agent-b", 130);
        let left: Vec<String> = g.replayed().into_iter().map(|e| e.package_id).collect();
        assert_eq!(left, vec!["p1"], "p2 (110) and p3 (130) dropped, p1 (150) kept");
    }

    #[test]
    fn two_instances_with_the_same_floor_issue_different_ids() {
        let mk = |nonce: [u8; 16]| {
            let cfg = GovernorConfig { project: "local".into(), deployment: Deployment::Local, client: "sdk".into(), provider: "generic".into(), roles: BTreeMap::new() };
            let g = Governor::new(cfg, &KEY, None, HandoffPolicy::default_policy(), nonce).unwrap();
            g.restore_from_records("[]", 6, 3).unwrap();
            g.failure("engine_error", "agent-b", 5).record.decision_id
        };
        assert_ne!(mk([1u8; 16]), mk([2u8; 16]), "same floor, same decision, different instance nonce");
        assert_eq!(mk([1u8; 16]), mk([1u8; 16]), "the id is a pure function of its inputs");
    }

    #[test]
    fn a_verified_replay_entry_beyond_the_max_ttl_is_clamped_not_refused() {
        let g = gov();
        let d = PackageDraft { package_id: "p1".into(), sender: "agent-a".into(), recipients: vec!["agent-b".into()], ttl_s: 60, items: vec![item("i1", "hello", &[])] };
        let allowed = g.import(&serde_json::to_string(&g.seal(d, 100).unwrap()).unwrap(), "agent-b", 101);
        assert_eq!(allowed.verdict, Verdict::Allow);
        let mut rec = allowed.record.clone();
        rec.expires_at = 120 + MAX_TTL_S + 5000;
        let g2 = gov();
        let s = g2.restore_from_records(&records_json(&[&Decision { record: rec, ..allowed.clone() }]), 120, 0).unwrap();
        assert_eq!((s.replay_entries, s.clamped_replay), (1, 1));
        assert_eq!(g2.replayed()[0].expires_at, 120 + MAX_TTL_S);
    }

    #[test]
    fn failure_ids_never_repeat_after_a_restore() {
        let g = gov();
        let old: BTreeSet<String> = (0..3).map(|_| g.failure("engine_error", "agent-b", 5).record.decision_id).collect();
        assert_eq!(old.len(), 3);
        let g2 = gov();
        g2.restore_from_records("[]", 6, 3).unwrap();
        for _ in 0..3 {
            assert!(!old.contains(&g2.failure("engine_error", "agent-b", 5).record.decision_id));
        }
    }

    #[test]
    fn the_low_level_restores_validate_their_entries() {
        let g = gov();
        let b = |recipient: &str, kind: BlockedKind, value: &str| BlockedEntry { recipient: recipient.into(), kind, value: value.into() };
        let digest = "0123456789abcdef0123456789abcdef";
        for bad in [
            b("bad id", BlockedKind::Package, "p1"),
            b("agent-b", BlockedKind::ItemId, "has space"),
            b("agent-b", BlockedKind::Digest, "0123456789ABCDEF0123456789ABCDEF"),
            b("agent-b", BlockedKind::Digest, "abc"),
        ] {
            assert!(g.restore_blocked(vec![b("agent-b", BlockedKind::Package, "ok"), bad.clone()]).is_err(), "{bad:?}");
        }
        assert!(g.blocked().is_empty(), "nothing restored from a bad batch");
        g.restore_blocked(vec![b("agent-b", BlockedKind::Digest, digest), b("agent-b", BlockedKind::ItemId, "i1")]).unwrap();
        assert_eq!(g.blocked().len(), 2);
        let r = |pid: &str, exp: u64| ReplayEntry { package_id: pid.into(), recipient: "agent-b".into(), expires_at: exp };
        assert!(g.restore_replayed(vec![r("bad id", 200)], 100).is_err());
        assert!(g.restore_replayed(vec![r("p1", 100 + MAX_TTL_S + 1)], 100).is_err(), "no package lives that long");
        assert!(g.restore_replayed(vec![r("p1", u64::MAX)], 100).is_err());
        assert!(g.replayed().is_empty());
        g.restore_replayed(vec![r("p1", 100 + MAX_TTL_S)], 100).unwrap();
        assert_eq!(g.replayed().len(), 1);
    }

    #[test]
    fn secrets_are_redacted_even_without_the_org_rule() {
        let mut v: serde_json::Value = serde_json::from_str(crate::policy::DEFAULT_POLICY_JSON).unwrap();
        v["rules"].as_array_mut().unwrap().retain(|r| r["id"] != "org.secrets_never_travel");
        v["rules"].as_array_mut().unwrap().push(json!({"id": "project.secrets_ok", "version": 1, "tier": "project", "control": "secrets",
                                                         "when": {"all": []}, "then": "allow"}));
        let g = gov_with(Deployment::Local, "claude_code", HandoffPolicy::load(&v.to_string()).unwrap());
        let secret = format!("key sk-ant-api03-{}", "A".repeat(40));
        let d = g.import(&sealed(&g, "p1", "agent-b", vec![item("i1", &secret, &[])], 100), "agent-b", 110);
        assert_eq!(d.verdict, Verdict::Redact);
        assert!(d.items[0].content.contains("[REDACTED_SECRET_1]") && !d.items[0].content.contains("sk-ant-api03"));
        let r = &d.record.reasons[0];
        assert_eq!((r.code.as_str(), r.rule_id.as_str(), r.tier.as_str()), ("control.secrets", "builtin.secrets_never_travel", "org"));
    }

    #[test]
    fn consumed_entries_are_pruned_after_expiry() {
        let g = gov();
        let p = sealed(&g, "p1", "agent-b", vec![item("i1", "hello", &[])], 100);
        g.import(&p, "agent-b", 110);
        assert_eq!(g.replayed().len(), 1);
        g.import("{}", "agent-b", 700);
        assert!(g.replayed().is_empty(), "pruned on the next import");
        assert_eq!(codes(&g.import(&p, "agent-b", 701)), vec!["expired"]);
    }

    #[test]
    fn a_restart_restored_from_records_refuses_the_replay() {
        let g = gov();
        let p = sealed(&g, "p1", "agent-b", vec![item("i1", "hello", &[])], 100);
        let allowed = g.import(&p, "agent-b", 110);
        let g2 = gov();
        let s = g2.restore_from_records(&records_json(&[&allowed]), 120, 0).unwrap();
        assert_eq!((s.records, s.replay_entries, s.blocked_entries), (1, 1, 0));
        assert_eq!(g2.replayed(), g.replayed());
        assert_eq!(codes(&g2.import(&p, "agent-b", 121)), vec!["replayed"]);
    }

    #[test]
    fn a_restored_replay_entry_is_gone_after_its_expiry() {
        let g = gov();
        let p = sealed(&g, "p1", "agent-b", vec![item("i1", "hello", &[])], 100);
        let allowed = g.import(&p, "agent-b", 110);
        let late = gov();
        assert_eq!(late.restore_from_records(&records_json(&[&allowed]), 700, 0).unwrap().replay_entries, 0);
        assert!(late.replayed().is_empty());
        let early = gov();
        early.restore_from_records(&records_json(&[&allowed]), 120, 0).unwrap();
        early.import("{}", "agent-b", 700);
        assert!(early.replayed().is_empty());
    }

    #[test]
    fn a_blocked_item_stays_blocked_after_a_restore_from_records() {
        let g = gov();
        let blocked = g.import(&sealed(&g, "p1", "agent-b", vec![item("f1", "Q3 forecast", &["finance"])], 100), "agent-b", 110);
        assert_eq!(blocked.verdict, Verdict::Block);
        let g2 = gov();
        let s = g2.restore_from_records(&records_json(&[&blocked]), 120, 0).unwrap();
        assert_eq!(s.blocked_entries, g.blocked().len());
        assert_eq!(g2.blocked(), g.blocked(), "the same add_blocked path as a live block");
        let again = g2.import(&sealed(&g2, "p2", "agent-b", vec![item("other", "Q3 forecast", &[])], 120), "agent-b", 121);
        assert_eq!(codes(&again), vec!["previously_blocked"]);
    }

    #[test]
    fn a_semantically_bad_second_entry_restores_nothing() {
        let g = gov();
        let allowed = g.import(&sealed(&g, "p1", "agent-b", vec![item("i1", "hello", &[])], 100), "agent-b", 110);
        let blocked = g.import(&sealed(&g, "p2", "agent-b", vec![item("f1", "Q3 forecast", &["finance"])], 100), "agent-b", 110);
        // restore_from_records: the first record is good, the second parses but names an invalid package id.
        let mut docs: serde_json::Value = serde_json::from_str(&records_json(&[&allowed, &allowed])).unwrap();
        docs[1]["package_id"] = json!("not valid");
        let g2 = gov();
        let err = g2.restore_from_records(&docs.to_string(), 120, 0).unwrap_err();
        assert!(err.starts_with("record 1"), "{err}");
        assert!(g2.replayed().is_empty() && g2.blocked().is_empty());
        // The same with a good block record first.
        let mut docs: serde_json::Value = serde_json::from_str(&records_json(&[&blocked, &allowed])).unwrap();
        docs[1]["recipient"] = json!("bad id");
        let g3 = gov();
        assert!(g3.restore_from_records(&docs.to_string(), 120, 0).is_err());
        assert!(g3.replayed().is_empty() && g3.blocked().is_empty());
        // restore_replayed: a good entry then one with an invalid id leaves a set that already has an entry unchanged.
        let g4 = gov();
        let r = |pid: &str, exp: u64| ReplayEntry { package_id: pid.into(), recipient: "agent-b".into(), expires_at: exp };
        g4.restore_replayed(vec![r("keep", 500)], 100).unwrap();
        let (before_r, before_b) = (g4.replayed(), g4.blocked());
        assert!(g4.restore_replayed(vec![r("p9", 500), r("bad id", 500)], 100).is_err());
        assert_eq!((g4.replayed(), g4.blocked()), (before_r, before_b));
    }

    #[test]
    fn malformed_records_are_an_error_and_restore_nothing() {
        let g = gov();
        let allowed = g.import(&sealed(&g, "p1", "agent-b", vec![item("i1", "hello", &[])], 100), "agent-b", 110);
        let good: serde_json::Value = serde_json::from_str(&records_json(&[&allowed])).unwrap();
        let mut bad_id = good.clone();
        bad_id[0]["package_id"] = json!("not valid");
        let mut other_project = good.clone();
        other_project[0]["project"] = json!("elsewhere");
        let mut bad_schema = good.clone();
        bad_schema[0]["schema"] = json!("cc.handoff.decision/9");
        let mut two = good.clone();
        two.as_array_mut().unwrap().push(json!({"schema": RECORD_SCHEMA}));
        let bad_docs = ["".to_string(), "{".into(), "{}".into(), "[1]".into(), bad_id.to_string(), other_project.to_string(), bad_schema.to_string(), two.to_string()];
        for bad in &bad_docs {
            let g2 = gov();
            assert!(g2.restore_from_records(bad, 120, 0).is_err(), "{bad}");
            assert!(g2.replayed().is_empty() && g2.blocked().is_empty(), "nothing restored from {bad}");
        }
        assert!(gov().restore_from_records("[]", 1, 0).is_ok());
    }

    #[test]
    fn decision_ids_never_repeat_across_a_restart() {
        let g = gov();
        let p = sealed(&g, "p1", "agent-b", vec![item("i1", "hello", &[])], 100);
        let d1 = g.import("{}", "agent-b", 1);
        let d2 = g.import(&p, "agent-b", 110);
        let d3 = g.import("{}", "agent-b", 1);
        let old: BTreeSet<String> = [&d1, &d2, &d3].iter().map(|d| d.record.decision_id.clone()).collect();
        // All records restored, no floor: seq rises to the number of records.
        let all = gov();
        all.restore_from_records(&records_json(&[&d1, &d2, &d3]), 120, 0).unwrap();
        assert!(!old.contains(&all.import("{}", "agent-b", 1).record.decision_id), "same input and second as d1, new id");
        let again = all.import(&p, "agent-b", 110);
        assert_eq!(codes(&again), vec!["replayed"]);
        assert!(!old.contains(&again.record.decision_id), "same package, recipient and second as d2, new id");
        // A floor at the top of the range never panics.
        let top = gov();
        top.restore_from_records("[]", 1, u64::MAX).unwrap();
        assert_eq!(top.import("{}", "agent-b", 1).verdict, Verdict::Block);
        // Only the live record restored: the host's stored decision count is the floor.
        let some = gov();
        some.restore_from_records(&records_json(&[&d2]), 120, 3).unwrap();
        for d in [some.import(&p, "agent-b", 110), some.import("{}", "agent-b", 1), some.import("{}", "agent-b", 1)] {
            assert!(!old.contains(&d.record.decision_id), "seq_floor keeps ids past every stored decision");
        }
    }

    #[test]
    fn an_unverified_block_does_not_make_the_content_unreceivable() {
        let shared = gov_with(Deployment::Shared, "sdk", HandoffPolicy::default_policy());
        let legacy = shared.import(&legacy_json(), "agent-b", 10);
        assert_eq!((legacy.verdict, codes(&legacy)), (Verdict::Block, vec!["control.unverified".to_string()]));
        assert!(shared.blocked().is_empty(), "a missing MAC is a transport property, not a judgement on the content");
        let sealed_copy = shared.import(&sealed(&shared, "p1", "agent-b", vec![item("k1", "hello", &[])], 10), "agent-b", 11);
        assert_eq!(sealed_copy.verdict, Verdict::Allow);
        assert!(codes(&sealed_copy).is_empty());
        let g2 = gov_with(Deployment::Shared, "sdk", HandoffPolicy::default_policy());
        assert_eq!(g2.restore_from_records(&records_json(&[&legacy]), 12, 0).unwrap().blocked_entries, 0, "nor after a restore");
    }

    #[test]
    fn transport_failures_never_enter_the_blocked_set() {
        let g = gov();
        let p2 = sealed(&g, "p2", "agent-b", vec![item("i1", "hello", &[])], 100);
        assert_eq!(codes(&g.import(&p2, "agent-b", 700)), vec!["expired"]);
        assert_eq!(codes(&g.import(&sealed(&g, "p3", "agent-c", vec![item("i1", "hello", &[])], 100), "agent-b", 110)), vec!["recipient_not_listed"]);
        let mut v: serde_json::Value = serde_json::from_str(&sealed(&g, "p4", "agent-b", vec![item("i1", "hello", &[])], 100)).unwrap();
        v["project"] = json!("elsewhere");
        assert_eq!(codes(&g.import(&v.to_string(), "agent-b", 110)), vec!["integrity_failed"]);
        assert!(g.blocked().is_empty());
        let p5 = sealed(&g, "p5", "agent-b", vec![item("i1", "hello", &[])], 700);
        assert_eq!(g.import(&p5, "agent-b", 701).verdict, Verdict::Allow, "a late copy does not make the content unreceivable");
        assert_eq!(codes(&g.import(&p5, "agent-b", 702)), vec!["replayed"]);
        assert!(g.blocked().is_empty(), "nor does a replay");
    }

    #[test]
    fn a_finance_block_follows_the_content_into_a_fresh_package() {
        let g = gov();
        let first = g.import(&sealed(&g, "p1", "agent-b", vec![item("f1", "Q3 forecast", &["finance"])], 100), "agent-b", 110);
        assert_eq!(codes(&first), vec!["control.label.finance"]);
        let d = g.import(&sealed(&g, "p2", "agent-b", vec![item("f2", "Q3 forecast", &["finance"])], 100), "agent-b", 111);
        assert_eq!(codes(&d), vec!["previously_blocked"]);
        let unlabelled = g.import(&sealed(&g, "p3", "agent-b", vec![item("x9", "Q3 forecast", &[])], 100), "agent-b", 112);
        assert_eq!(codes(&unlabelled), vec!["previously_blocked"], "relabelling does not help");
    }

    #[test]
    fn a_label_no_rule_mentions_blocks() {
        let g = gov();
        let d = g.import(&sealed(&g, "p1", "agent-b", vec![item("h1", "Salary bands", &["hr"])], 100), "agent-b", 110);
        assert_eq!(d.verdict, Verdict::Block);
        assert_eq!(codes(&d), vec!["control.label.hr"]);
        assert_eq!((d.record.reasons[0].rule_id.as_str(), d.record.reasons[0].tier.as_str()), ("builtin.unknown_control", "builtin"));
        assert_eq!(d.record.controls["label.hr"], Effect::Block);
        let fin = g.import(&sealed(&g, "p2", "agent-fin", vec![item("f1", "Q3 forecast", &["finance"])], 100), "agent-fin", 110);
        assert_eq!((fin.verdict, fin.record.controls["label.finance"]), (Verdict::Allow, Effect::Allow), "a known control whose rule did not fire allows");
    }

    #[test]
    fn other_clients_redact_and_an_unknown_client_follows_the_deployment_for_unverified() {
        for client in ["openai", "codex", "cursor"] {
            let g = gov_with(Deployment::Local, client, HandoffPolicy::default_policy());
            let d = g.import(&sealed(&g, "p1", "agent-b", vec![item("i1", EMAIL, &[])], 100), "agent-b", 110);
            assert_eq!(d.verdict, Verdict::Redact, "{client}");
            assert_eq!(d.record.controls["pii"], Effect::Redact, "{client}");
        }
        let local = gov_with(Deployment::Local, "mystery", HandoffPolicy::default_policy()).import(&legacy_json(), "agent-b", 10);
        assert_eq!((local.verdict, local.record.reasons[0].effect), (Verdict::Allow, ReasonEffect::Warn));
        assert_eq!(local.record.reasons[0].code, "control.unverified");
        let shared = gov_with(Deployment::Shared, "mystery", HandoffPolicy::default_policy()).import(&legacy_json(), "agent-b", 10);
        assert_eq!(shared.verdict, Verdict::Block);
        assert_eq!(shared.record.reasons[0].code, "control.unverified");
    }
}
