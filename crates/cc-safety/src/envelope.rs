//! Envelope encryption for content at rest (key management / BYOK).
//!
//! A customer master key (CMK) lives in a key service (a `KeyProvider`) and never leaves it. Each record, or each
//! batch, is sealed with its own random 256-bit data key (DEK) under AES-256-GCM; the DEK is stored next to the data
//! only in wrapped form (encrypted by the CMK). Reading unwraps the DEK through the provider.
//!
//! Stored form: `ccenc2:` + base64(key_id) + `:` + key version + `:` + base64(wrapped DEK) + `:` +
//! base64(nonce || ciphertext+tag). The AAD of both the data seal and the wrap is the `EncContext` (org, workspace,
//! table.column): a ciphertext moved to another org, workspace or column does not open.
//!
//! * Rotation re-wraps DEKs (`rewrap`): the data ciphertext and nonce are not touched.
//! * Crypto-shredding: a provider whose key is disabled or destroyed answers `KeyError::Disabled` / `Destroyed`;
//!   the data cannot be read and the refusal says why. Cached DEKs are dropped by `invalidate` and expire after the TTL
//!   (the TTL bounds how long a revoked key still opens recently read data in this process).
//! * Every provider call and every unwrap (cache hit or not) emits an `AuditEvent`; it carries ids and outcome codes,
//!   never a key, a DEK or text.
//! * Legacy `ccenc1:` values (the installation key, `privacy::encrypt_at_rest`) still read, through `legacy_key`.
//!
//! Honest limit: the process holds plaintext (and cached DEKs) in memory while it works. A KMS gives protection at rest
//! and revocation, not protection from memory inspection of a running process.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Instant;

use aes_gcm::aead::{Aead, Payload};
use aes_gcm::{Aes256Gcm, KeyInit, Nonce};
use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use rand::rngs::OsRng;
use rand::RngCore;
use zeroize::Zeroizing;

use crate::privacy::{decrypt_at_rest, is_encrypted, CryptError, ModeStored, PrivacyMode};
use crate::scanner::SafetyScanner;
use crate::storage::protect_for_storage;

/// Prefix of an envelope-encrypted value.
pub const ENV_PREFIX: &str = "ccenc2:";
/// Key id of the built-in local provider.
pub const LOCAL_KEY_ID: &str = "local";

/// Where a value lives: the AAD that binds a ciphertext to its place.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EncContext {
    /// Owning organization.
    pub org: String,
    /// Owning workspace.
    pub workspace: String,
    /// `table.column` the value is stored in.
    pub column: String,
}

impl EncContext {
    /// Build a context.
    pub fn new(org: &str, workspace: &str, column: &str) -> Self {
        EncContext { org: org.into(), workspace: workspace.into(), column: column.into() }
    }
    /// Unambiguous bytes: each field length-prefixed, so ("a","bc") and ("ab","c") differ.
    pub fn aad(&self) -> Vec<u8> {
        let mut v = b"ccenc2\0".to_vec();
        for f in [&self.org, &self.workspace, &self.column] {
            v.extend_from_slice(&(f.len() as u32).to_be_bytes());
            v.extend_from_slice(f.as_bytes());
        }
        v
    }
    /// A readable label (for key services that take a text context); the AAD is still `aad()`.
    pub fn label(&self) -> String {
        format!("org={}|workspace={}|column={}", self.org, self.workspace, self.column)
    }
}

/// Why a key operation failed. Fixed codes; never carries key material or input.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyError {
    /// The key is disabled: data under it is unreadable until it is enabled again.
    Disabled,
    /// The key is destroyed (or scheduled for destruction): the data is permanently unreadable.
    Destroyed,
    /// No such key or key version.
    NotFound,
    /// The key service refused this identity.
    Denied,
    /// The key service could not be reached or answered badly. Nothing was stored in the clear.
    Unavailable,
    /// Not a value this module wrote.
    Malformed,
    /// Wrong context, wrong key or altered data (indistinguishable by design).
    Failed,
    /// No usable local key.
    BadKey,
}

impl KeyError {
    /// Machine-readable code.
    pub fn code(&self) -> &'static str {
        match self {
            KeyError::Disabled => "key_disabled",
            KeyError::Destroyed => "key_destroyed",
            KeyError::NotFound => "key_not_found",
            KeyError::Denied => "key_denied",
            KeyError::Unavailable => "key_unavailable",
            KeyError::Malformed => "malformed",
            KeyError::Failed => "decrypt_failed",
            KeyError::BadKey => "bad_key",
        }
    }
    /// A clear reason that is safe to show.
    pub fn reason(&self) -> &'static str {
        match self {
            KeyError::Disabled => "The key protecting this data is disabled, so the data is unreadable (crypto-shredded) until the key is enabled again.",
            KeyError::Destroyed => "The key protecting this data is destroyed or scheduled for destruction, so the data is permanently unreadable.",
            KeyError::NotFound => "The key or key version that protects this data was not found.",
            KeyError::Denied => "The key service refused access to the key that protects this data.",
            KeyError::Unavailable => "The key service could not be reached; nothing was stored in the clear.",
            KeyError::Malformed => "Not an encrypted value written by AgentQila.",
            KeyError::Failed => "Could not decrypt: wrong key or context, or the data was altered.",
            KeyError::BadKey => "No usable local encryption key is configured.",
        }
    }
    /// The inverse of `code` for the codes a provider may report; anything else is `Unavailable`.
    pub fn from_code(code: &str) -> KeyError {
        match code {
            "key_disabled" => KeyError::Disabled,
            "key_destroyed" => KeyError::Destroyed,
            "key_not_found" => KeyError::NotFound,
            "key_denied" => KeyError::Denied,
            "decrypt_failed" => KeyError::Failed,
            "malformed" => KeyError::Malformed,
            _ => KeyError::Unavailable,
        }
    }
}

impl From<CryptError> for KeyError {
    fn from(e: CryptError) -> Self {
        match e {
            CryptError::BadKey => KeyError::BadKey,
            CryptError::Malformed => KeyError::Malformed,
            CryptError::Failed => KeyError::Failed,
        }
    }
}

/// State of a key as the provider reports it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyState {
    /// Usable.
    Active,
    /// Disabled (reversible).
    Disabled,
    /// Destroyed or pending destruction.
    Destroyed,
    /// The provider did not say.
    Unknown,
}

impl KeyState {
    /// Name shown and stored.
    pub fn as_str(&self) -> &'static str {
        match self {
            KeyState::Active => "active",
            KeyState::Disabled => "disabled",
            KeyState::Destroyed => "destroyed",
            KeyState::Unknown => "unknown",
        }
    }
    /// Parse a state name; unknown names are `Unknown`.
    pub fn parse(s: &str) -> KeyState {
        match s {
            "active" => KeyState::Active,
            "disabled" => KeyState::Disabled,
            "destroyed" => KeyState::Destroyed,
            _ => KeyState::Unknown,
        }
    }
}

/// What a provider says about its key (an id, never material).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct KeyInfo {
    /// `local`, `aws`, `azure`, `gcp`, ...
    pub provider: String,
    /// The CMK's id / ARN / URL.
    pub key_id: String,
    /// The version new wraps use.
    pub key_version: u32,
    /// Its state.
    pub state: KeyState,
}

/// A DEK encrypted by the CMK.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WrappedDek {
    /// The CMK that wrapped it.
    pub key_id: String,
    /// The CMK version that wrapped it.
    pub key_version: u32,
    /// The provider's opaque ciphertext.
    pub blob: Vec<u8>,
}

/// The contract every key service adapter implements. The CMK never leaves the service; only DEKs cross it.
pub trait KeyProvider: Send + Sync {
    /// Provider, key id, version and state (may call the service).
    fn describe(&self) -> Result<KeyInfo, KeyError>;
    /// Encrypt a DEK under the CMK, bound to `ctx`.
    fn wrap_dek(&self, dek: &[u8; 32], ctx: &EncContext) -> Result<WrappedDek, KeyError>;
    /// Decrypt a wrapped DEK. A disabled or destroyed key answers `Disabled` / `Destroyed`.
    fn unwrap_dek(&self, w: &WrappedDek, ctx: &EncContext) -> Result<Zeroizing<[u8; 32]>, KeyError>;
}

fn cipher(key: &[u8; 32]) -> Result<Aes256Gcm, KeyError> {
    Aes256Gcm::new_from_slice(key).map_err(|_| KeyError::BadKey)
}

fn seal(key: &[u8; 32], pt: &[u8], aad: &[u8]) -> Result<Vec<u8>, KeyError> {
    let mut nonce = [0u8; 12];
    OsRng.fill_bytes(&mut nonce);
    let ct = cipher(key)?.encrypt(Nonce::from_slice(&nonce), Payload { msg: pt, aad }).map_err(|_| KeyError::Failed)?;
    let mut out = Vec::with_capacity(12 + ct.len());
    out.extend_from_slice(&nonce);
    out.extend_from_slice(&ct);
    Ok(out)
}

fn open(key: &[u8; 32], nonce_ct: &[u8], aad: &[u8]) -> Result<Vec<u8>, KeyError> {
    if nonce_ct.len() < 12 + 16 {
        return Err(KeyError::Malformed);
    }
    let (n, ct) = nonce_ct.split_at(12);
    cipher(key)?.decrypt(Nonce::from_slice(n), Payload { msg: ct, aad }).map_err(|_| KeyError::Failed)
}

/// The built-in provider: the installation key (CC_ENCRYPTION_KEY) wraps DEKs locally. Key id `local`.
pub struct LocalProvider {
    key: Zeroizing<[u8; 32]>,
}

impl LocalProvider {
    /// Wrap DEKs under `key`.
    pub fn new(key: [u8; 32]) -> Self {
        LocalProvider { key: Zeroizing::new(key) }
    }
}

impl KeyProvider for LocalProvider {
    fn describe(&self) -> Result<KeyInfo, KeyError> {
        Ok(KeyInfo { provider: "local".into(), key_id: LOCAL_KEY_ID.into(), key_version: 1, state: KeyState::Active })
    }
    fn wrap_dek(&self, dek: &[u8; 32], ctx: &EncContext) -> Result<WrappedDek, KeyError> {
        Ok(WrappedDek { key_id: LOCAL_KEY_ID.into(), key_version: 1, blob: seal(&self.key, dek, &ctx.aad())? })
    }
    fn unwrap_dek(&self, w: &WrappedDek, ctx: &EncContext) -> Result<Zeroizing<[u8; 32]>, KeyError> {
        if w.key_id != LOCAL_KEY_ID {
            return Err(KeyError::NotFound);
        }
        let pt = Zeroizing::new(open(&self.key, &w.blob, &ctx.aad())?);
        let arr: [u8; 32] = pt.as_slice().try_into().map_err(|_| KeyError::Malformed)?;
        Ok(Zeroizing::new(arr))
    }
}

/// What happened, for the audit trail. No secrets: ids, codes and labels only.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AuditEvent {
    /// `wrap`, `unwrap` or `rewrap`.
    pub op: &'static str,
    /// The CMK id involved.
    pub key_id: String,
    /// The CMK version involved.
    pub key_version: u32,
    /// `ok` or an error code.
    pub outcome: &'static str,
    /// True when an unwrap was answered from the DEK cache (no provider call).
    pub cache_hit: bool,
    /// Org, workspace and column of the value.
    pub context: String,
}

/// Receives audit events. Called outside any internal lock.
pub type AuditSink = Arc<dyn Fn(&AuditEvent) + Send + Sync>;
/// A clock in milliseconds.
pub type Clock = Arc<dyn Fn() -> u64 + Send + Sync>;

struct Entry {
    dek: Zeroizing<[u8; 32]>,
    key_id: String,
    at_ms: u64,
}

/// Settings for the in-memory DEK cache.
#[derive(Debug, Clone, Copy)]
pub struct CacheConfig {
    /// How long an unwrapped DEK is kept, in milliseconds (0 = no cache). Also the revocation latency in this process.
    pub ttl_ms: u64,
    /// Most DEKs kept; the oldest is dropped (and zeroized) beyond it.
    pub max_entries: usize,
}

impl Default for CacheConfig {
    fn default() -> Self {
        CacheConfig { ttl_ms: 30_000, max_entries: 1024 }
    }
}

/// Seals and opens values through a `KeyProvider`.
pub struct EnvelopeCrypto {
    provider: Arc<dyn KeyProvider>,
    legacy_key: Option<Zeroizing<[u8; 32]>>,
    cfg: CacheConfig,
    cache: Mutex<HashMap<[u8; 32], Entry>>,
    clock: Clock,
    audit: Option<AuditSink>,
}

struct Parsed {
    wrapped: WrappedDek,
    nonce_ct: Vec<u8>,
}

fn format_value(w: &WrappedDek, nonce_ct: &[u8]) -> String {
    format!("{ENV_PREFIX}{}:{}:{}:{}", STANDARD.encode(w.key_id.as_bytes()), w.key_version, STANDARD.encode(&w.blob), STANDARD.encode(nonce_ct))
}

fn parse_value(stored: &str) -> Result<Parsed, KeyError> {
    let body = stored.strip_prefix(ENV_PREFIX).ok_or(KeyError::Malformed)?;
    let parts: Vec<&str> = body.split(':').collect();
    if parts.len() != 4 {
        return Err(KeyError::Malformed);
    }
    let key_id = String::from_utf8(STANDARD.decode(parts[0]).map_err(|_| KeyError::Malformed)?).map_err(|_| KeyError::Malformed)?;
    let key_version: u32 = parts[1].parse().map_err(|_| KeyError::Malformed)?;
    let blob = STANDARD.decode(parts[2]).map_err(|_| KeyError::Malformed)?;
    let nonce_ct = STANDARD.decode(parts[3]).map_err(|_| KeyError::Malformed)?;
    if key_id.is_empty() || nonce_ct.len() < 12 + 16 {
        return Err(KeyError::Malformed);
    }
    Ok(Parsed { wrapped: WrappedDek { key_id, key_version, blob }, nonce_ct })
}

/// True when `s` is an envelope value.
pub fn is_envelope(s: &str) -> bool {
    s.starts_with(ENV_PREFIX)
}

/// The key id an envelope value names, without opening it (for "which keys does this data depend on").
pub fn envelope_key_id(s: &str) -> Option<String> {
    parse_value(s).ok().map(|p| p.wrapped.key_id)
}

fn cache_key(w: &WrappedDek, aad: &[u8]) -> [u8; 32] {
    let mut h = blake3::Hasher::new();
    for part in [w.key_id.as_bytes(), &w.key_version.to_be_bytes(), &w.blob, aad] {
        h.update(&(part.len() as u64).to_be_bytes());
        h.update(part);
    }
    *h.finalize().as_bytes()
}

impl EnvelopeCrypto {
    /// New instance over `provider`. `legacy_key` lets `ccenc1:` values (the installation key) still read.
    pub fn new(provider: Arc<dyn KeyProvider>, legacy_key: Option<[u8; 32]>, cfg: CacheConfig, audit: Option<AuditSink>) -> Self {
        let start = Instant::now();
        let clock: Clock = Arc::new(move || start.elapsed().as_millis() as u64);
        Self::with_clock(provider, legacy_key, cfg, audit, clock)
    }

    /// As `new`, with a clock in milliseconds (tests drive time with it).
    pub fn with_clock(provider: Arc<dyn KeyProvider>, legacy_key: Option<[u8; 32]>, cfg: CacheConfig, audit: Option<AuditSink>, clock: Clock) -> Self {
        EnvelopeCrypto { provider, legacy_key: legacy_key.map(Zeroizing::new), cfg, cache: Mutex::new(HashMap::new()), clock, audit }
    }

    /// What the provider says about its key.
    pub fn describe(&self) -> Result<KeyInfo, KeyError> {
        self.provider.describe()
    }

    fn emit(&self, op: &'static str, key_id: &str, key_version: u32, outcome: &'static str, cache_hit: bool, ctx: &EncContext) {
        if let Some(a) = &self.audit {
            a(&AuditEvent { op, key_id: key_id.into(), key_version, outcome, cache_hit, context: ctx.label() });
        }
    }

    fn new_dek() -> Zeroizing<[u8; 32]> {
        let mut d = Zeroizing::new([0u8; 32]);
        OsRng.fill_bytes(&mut *d);
        d
    }

    fn wrap(&self, dek: &[u8; 32], ctx: &EncContext) -> Result<WrappedDek, KeyError> {
        match self.provider.wrap_dek(dek, ctx) {
            Ok(w) => {
                self.emit("wrap", &w.key_id, w.key_version, "ok", false, ctx);
                Ok(w)
            }
            Err(e) => {
                let id = self.provider.describe().map(|i| i.key_id).unwrap_or_default();
                self.emit("wrap", &id, 0, e.code(), false, ctx);
                Err(e)
            }
        }
    }

    /// Seal one value under a fresh DEK (one wrap per record).
    pub fn encrypt(&self, plaintext: &str, ctx: &EncContext) -> Result<String, KeyError> {
        let dek = Self::new_dek();
        let w = self.wrap(&dek, ctx)?;
        let sealed = seal(&dek, plaintext.as_bytes(), &ctx.aad())?;
        Ok(format_value(&w, &sealed))
    }

    /// Seal several values under ONE DEK and one wrap (one key-service call for the batch). Each value has its own
    /// random nonce. The DEK is not kept.
    pub fn encrypt_batch(&self, plaintexts: &[&str], ctx: &EncContext) -> Result<Vec<String>, KeyError> {
        if plaintexts.is_empty() {
            return Ok(Vec::new());
        }
        let dek = Self::new_dek();
        let w = self.wrap(&dek, ctx)?;
        plaintexts.iter().map(|p| Ok(format_value(&w, &seal(&dek, p.as_bytes(), &ctx.aad())?))).collect()
    }

    fn unwrap_cached(&self, w: &WrappedDek, ctx: &EncContext) -> Result<Zeroizing<[u8; 32]>, KeyError> {
        let aad = ctx.aad();
        let ck = cache_key(w, &aad);
        let now = (self.clock)();
        if self.cfg.ttl_ms > 0 {
            let mut c = self.cache.lock().unwrap_or_else(|p| p.into_inner());
            if let Some(e) = c.get(&ck) {
                if now.saturating_sub(e.at_ms) < self.cfg.ttl_ms {
                    let d = Zeroizing::new(*e.dek);
                    drop(c);
                    self.emit("unwrap", &w.key_id, w.key_version, "ok", true, ctx);
                    return Ok(d);
                }
                c.remove(&ck); // expired: dropped and zeroized
            }
        }
        match self.provider.unwrap_dek(w, ctx) {
            Ok(dek) => {
                self.emit("unwrap", &w.key_id, w.key_version, "ok", false, ctx);
                if self.cfg.ttl_ms > 0 && self.cfg.max_entries > 0 {
                    let mut c = self.cache.lock().unwrap_or_else(|p| p.into_inner());
                    if c.len() >= self.cfg.max_entries {
                        let ttl = self.cfg.ttl_ms;
                        c.retain(|_, e| now.saturating_sub(e.at_ms) < ttl);
                        while c.len() >= self.cfg.max_entries {
                            let oldest = c.iter().min_by_key(|(_, e)| e.at_ms).map(|(k, _)| *k);
                            match oldest {
                                Some(k) => {
                                    c.remove(&k);
                                }
                                None => break,
                            }
                        }
                    }
                    c.insert(ck, Entry { dek: Zeroizing::new(*dek), key_id: w.key_id.clone(), at_ms: now });
                }
                Ok(dek)
            }
            Err(e) => {
                self.emit("unwrap", &w.key_id, w.key_version, e.code(), false, ctx);
                Err(e)
            }
        }
    }

    /// Open a stored value: `ccenc2:` through the provider, `ccenc1:` with the legacy installation key.
    pub fn decrypt(&self, stored: &str, ctx: &EncContext) -> Result<String, KeyError> {
        if is_encrypted(stored) {
            let key = self.legacy_key.as_ref().ok_or(KeyError::BadKey)?;
            return decrypt_at_rest(stored, key).map_err(KeyError::from);
        }
        let p = parse_value(stored)?;
        let dek = self.unwrap_cached(&p.wrapped, ctx)?;
        let pt = open(&dek, &p.nonce_ct, &ctx.aad())?;
        String::from_utf8(pt).map_err(|_| KeyError::Malformed)
    }

    /// Drop every cached DEK (`key_id` None) or those of one key. Call when a key is disabled or rotated.
    pub fn invalidate(&self, key_id: Option<&str>) {
        let mut c = self.cache.lock().unwrap_or_else(|p| p.into_inner());
        match key_id {
            None => c.clear(),
            Some(k) => c.retain(|_, e| e.key_id != k),
        }
    }

    /// How many DEKs are cached now.
    pub fn cache_len(&self) -> usize {
        self.cache.lock().unwrap_or_else(|p| p.into_inner()).len()
    }
}

/// Rotation: unwrap the DEK of `stored` through `from` and wrap it again through `to` (the current key). The data
/// ciphertext and nonce are copied byte for byte: nothing is re-encrypted. `from` and `to` may be the same instance.
/// A `ccenc1:` or malformed value is refused (`Malformed`).
pub fn rewrap(from: &EnvelopeCrypto, to: &EnvelopeCrypto, stored: &str, ctx: &EncContext) -> Result<String, KeyError> {
    let p = parse_value(stored)?;
    let dek = from.unwrap_cached(&p.wrapped, ctx)?;
    let w = match to.provider.wrap_dek(&dek, ctx) {
        Ok(w) => w,
        Err(e) => {
            to.emit("rewrap", &p.wrapped.key_id, p.wrapped.key_version, e.code(), false, ctx);
            return Err(e);
        }
    };
    to.emit("rewrap", &w.key_id, w.key_version, "ok", false, ctx);
    Ok(format_value(&w, &p.nonce_ct))
}

/// Make `content` storable under `mode`, with envelope encryption in Encrypted mode. As `privacy::protect_for_mode`:
/// secrets are replaced one-way first, no vault token is minted, Encrypted fails closed (a key-service failure returns
/// the error and nothing is stored). `sealed_key` keys the Sealed view's hash (optional).
pub fn protect_for_mode_envelope(
    scanner: &SafetyScanner,
    content: &str,
    mode: PrivacyMode,
    crypto: &EnvelopeCrypto,
    ctx: &EncContext,
    sealed_key: Option<&[u8; 32]>,
    vault_key: Option<&[u8; 32]>,
) -> Result<ModeStored, KeyError> {
    match mode {
        PrivacyMode::Encrypted => {
            let s = protect_for_storage(scanner, content, None);
            Ok(ModeStored { text: crypto.encrypt(&s.text, ctx)?, protection: "encrypted", pairs: Vec::new(), secrets_redacted: s.secrets_redacted, restorable: false })
        }
        m => crate::privacy::protect_for_mode(scanner, content, m, sealed_key, vault_key).map_err(KeyError::from),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};

    const CANARY: &str = "ZEBRA-CANARY-7731 quarterly plan for the Falcon account";

    /// A software key service: versioned master keys, rotate, disable, destroy; counts unwrap calls.
    struct SoftKms {
        keys: Mutex<Vec<[u8; 32]>>, // index = version - 1
        state: Mutex<KeyState>,
        unwraps: AtomicUsize,
    }
    impl SoftKms {
        fn new() -> Arc<Self> {
            let mut k = [0u8; 32];
            OsRng.fill_bytes(&mut k);
            Arc::new(SoftKms { keys: Mutex::new(vec![k]), state: Mutex::new(KeyState::Active), unwraps: AtomicUsize::new(0) })
        }
        fn rotate(&self) {
            let mut k = [0u8; 32];
            OsRng.fill_bytes(&mut k);
            self.keys.lock().unwrap().push(k);
        }
        fn set(&self, s: KeyState) {
            *self.state.lock().unwrap() = s;
        }
        fn check(&self) -> Result<(), KeyError> {
            match *self.state.lock().unwrap() {
                KeyState::Disabled => Err(KeyError::Disabled),
                KeyState::Destroyed => Err(KeyError::Destroyed),
                _ => Ok(()),
            }
        }
    }
    impl KeyProvider for SoftKms {
        fn describe(&self) -> Result<KeyInfo, KeyError> {
            Ok(KeyInfo { provider: "soft".into(), key_id: "kms/key-1".into(), key_version: self.keys.lock().unwrap().len() as u32, state: *self.state.lock().unwrap() })
        }
        fn wrap_dek(&self, dek: &[u8; 32], ctx: &EncContext) -> Result<WrappedDek, KeyError> {
            self.check()?;
            let keys = self.keys.lock().unwrap();
            let v = keys.len();
            Ok(WrappedDek { key_id: "kms/key-1".into(), key_version: v as u32, blob: seal(&keys[v - 1], dek, &ctx.aad())? })
        }
        fn unwrap_dek(&self, w: &WrappedDek, ctx: &EncContext) -> Result<Zeroizing<[u8; 32]>, KeyError> {
            self.unwraps.fetch_add(1, Ordering::SeqCst);
            self.check()?;
            let keys = self.keys.lock().unwrap();
            let k = keys.get((w.key_version as usize).wrapping_sub(1)).ok_or(KeyError::NotFound)?;
            let pt = Zeroizing::new(open(k, &w.blob, &ctx.aad())?);
            Ok(Zeroizing::new(pt.as_slice().try_into().map_err(|_| KeyError::Malformed)?))
        }
    }

    fn ctx() -> EncContext {
        EncContext::new("org_a", "ws_1", "cc_content.original_text")
    }
    fn crypto(kms: &Arc<SoftKms>) -> EnvelopeCrypto {
        EnvelopeCrypto::new(kms.clone(), None, CacheConfig::default(), None)
    }
    fn sink() -> (Arc<Mutex<Vec<AuditEvent>>>, AuditSink) {
        let events = Arc::new(Mutex::new(Vec::<AuditEvent>::new()));
        let ev = events.clone();
        (events, Arc::new(move |e: &AuditEvent| ev.lock().unwrap().push(e.clone())))
    }

    #[test]
    fn round_trips_and_hides_the_text() {
        let c = crypto(&SoftKms::new());
        let ct = c.encrypt(CANARY, &ctx()).unwrap();
        assert!(ct.starts_with(ENV_PREFIX) && !ct.contains("CANARY") && is_envelope(&ct) && !is_encrypted(&ct));
        assert_eq!(c.decrypt(&ct, &ctx()).unwrap(), CANARY);
        assert_eq!(envelope_key_id(&ct).as_deref(), Some("kms/key-1"));
        assert_ne!(ct, c.encrypt(CANARY, &ctx()).unwrap(), "fresh DEK and nonce per record");
    }

    #[test]
    fn random_texts_round_trip() {
        let c = crypto(&SoftKms::new());
        for i in 0..200 {
            let mut buf = vec![0u8; (i * 7) % 300];
            OsRng.fill_bytes(&mut buf);
            let s: String = buf.iter().map(|b| char::from_u32(0x20 + (*b as u32 % 0x2000)).unwrap_or('x')).collect();
            let ct = c.encrypt(&s, &ctx()).unwrap();
            assert_eq!(c.decrypt(&ct, &ctx()).unwrap(), s);
        }
    }

    #[test]
    fn another_org_workspace_or_column_is_refused() {
        let c = crypto(&SoftKms::new());
        let ct = c.encrypt(CANARY, &ctx()).unwrap();
        for bad in [
            EncContext::new("org_b", "ws_1", "cc_content.original_text"),
            EncContext::new("org_a", "ws_2", "cc_content.original_text"),
            EncContext::new("org_a", "ws_1", "cc_content.compressed_text"),
            EncContext::new("org_a", "ws_", "1cc_content.original_text"),
        ] {
            assert_eq!(c.decrypt(&ct, &bad), Err(KeyError::Failed), "{bad:?}");
        }
    }

    #[test]
    fn tampering_and_garbage_are_refused() {
        let c = crypto(&SoftKms::new());
        let ct = c.encrypt("hello", &ctx()).unwrap();
        let p = parse_value(&ct).unwrap();
        let mut data = p.nonce_ct.clone();
        let last = data.len() - 1;
        data[last] ^= 1;
        assert_eq!(c.decrypt(&format_value(&p.wrapped, &data), &ctx()), Err(KeyError::Failed));
        let mut w = p.wrapped.clone();
        w.blob[20] ^= 1;
        assert_eq!(c.decrypt(&format_value(&w, &p.nonce_ct), &ctx()), Err(KeyError::Failed));
        let short = format!("{ENV_PREFIX}AAAA:1:AAAA:AAAA");
        for junk in ["plain text", "ccenc2:", "ccenc2:a:b:c", "ccenc2:AAAA:x:AAAA:AAAA", short.as_str()] {
            assert_eq!(c.decrypt(junk, &ctx()), Err(KeyError::Malformed), "{junk}");
        }
    }

    #[test]
    fn batch_uses_one_wrap_and_distinct_nonces() {
        let (events, sk) = sink();
        let c = EnvelopeCrypto::new(SoftKms::new(), None, CacheConfig::default(), Some(sk));
        let out = c.encrypt_batch(&["a", "a", "b"], &ctx()).unwrap();
        assert_eq!(events.lock().unwrap().iter().filter(|e| e.op == "wrap").count(), 1);
        assert_eq!(parse_value(&out[0]).unwrap().wrapped, parse_value(&out[2]).unwrap().wrapped);
        assert_ne!(out[0], out[1]);
        assert_eq!(c.decrypt(&out[2], &ctx()).unwrap(), "b");
        assert!(c.encrypt_batch(&[], &ctx()).unwrap().is_empty());
    }

    #[test]
    fn rotation_rewraps_without_touching_the_data() {
        let kms = SoftKms::new();
        let c = crypto(&kms);
        let ct = c.encrypt(CANARY, &ctx()).unwrap();
        assert_eq!(parse_value(&ct).unwrap().wrapped.key_version, 1);
        kms.rotate();
        let re = rewrap(&c, &c, &ct, &ctx()).unwrap();
        let (a, b) = (parse_value(&ct).unwrap(), parse_value(&re).unwrap());
        assert_eq!(b.wrapped.key_version, 2);
        assert_ne!(a.wrapped.blob, b.wrapped.blob);
        assert_eq!(a.nonce_ct, b.nonce_ct, "data ciphertext and nonce unchanged");
        assert_eq!(c.decrypt(&re, &ctx()).unwrap(), CANARY);
        assert_eq!(c.decrypt(&ct, &ctx()).unwrap(), CANARY, "the old version still reads until it is retired");
        assert_eq!(rewrap(&c, &c, &re, &EncContext::new("org_b", "ws_1", "x")), Err(KeyError::Failed));
        assert_eq!(rewrap(&c, &c, "plain", &ctx()), Err(KeyError::Malformed));
    }

    #[test]
    fn rewrap_moves_data_to_another_key_service() {
        let (old, new) = (SoftKms::new(), SoftKms::new());
        let (co, cn) = (crypto(&old), crypto(&new));
        let ct = co.encrypt(CANARY, &ctx()).unwrap();
        let moved = rewrap(&co, &cn, &ct, &ctx()).unwrap();
        old.set(KeyState::Destroyed);
        co.invalidate(None);
        assert_eq!(co.decrypt(&ct, &ctx()), Err(KeyError::Destroyed));
        assert_eq!(cn.decrypt(&moved, &ctx()).unwrap(), CANARY);
    }

    #[test]
    fn disabling_or_destroying_the_key_shreds_the_data() {
        let kms = SoftKms::new();
        let c = crypto(&kms);
        let ct = c.encrypt(CANARY, &ctx()).unwrap();
        kms.set(KeyState::Disabled);
        c.invalidate(None);
        let e = c.decrypt(&ct, &ctx()).unwrap_err();
        assert_eq!((e, e.code()), (KeyError::Disabled, "key_disabled"));
        assert!(e.reason().contains("unreadable"));
        assert_eq!(c.encrypt("new", &ctx()), Err(KeyError::Disabled), "nothing new is written under a disabled key");
        kms.set(KeyState::Active);
        assert_eq!(c.decrypt(&ct, &ctx()).unwrap(), CANARY, "disable is reversible");
        kms.set(KeyState::Destroyed);
        c.invalidate(Some("kms/key-1"));
        assert_eq!(c.decrypt(&ct, &ctx()), Err(KeyError::Destroyed));
    }

    #[test]
    fn cache_serves_repeat_reads_and_expires() {
        let kms = SoftKms::new();
        let now = Arc::new(AtomicU64::new(0));
        let n2 = now.clone();
        let c = EnvelopeCrypto::with_clock(kms.clone(), None, CacheConfig { ttl_ms: 1000, max_entries: 8 }, None, Arc::new(move || n2.load(Ordering::SeqCst)));
        let ct = c.encrypt(CANARY, &ctx()).unwrap();
        c.decrypt(&ct, &ctx()).unwrap();
        c.decrypt(&ct, &ctx()).unwrap();
        assert_eq!(kms.unwraps.load(Ordering::SeqCst), 1);
        assert_eq!(c.cache_len(), 1);
        now.store(999, Ordering::SeqCst);
        c.decrypt(&ct, &ctx()).unwrap();
        assert_eq!(kms.unwraps.load(Ordering::SeqCst), 1);
        now.store(1000, Ordering::SeqCst);
        c.decrypt(&ct, &ctx()).unwrap();
        assert_eq!(kms.unwraps.load(Ordering::SeqCst), 2, "expired: the provider is asked again");
        // a disabled key still opens data inside the TTL of the last unwrap, then refuses: the TTL bounds the latency
        kms.set(KeyState::Disabled);
        now.store(1500, Ordering::SeqCst);
        assert!(c.decrypt(&ct, &ctx()).is_ok());
        now.store(2000, Ordering::SeqCst);
        assert_eq!(c.decrypt(&ct, &ctx()), Err(KeyError::Disabled));
        assert_eq!(c.cache_len(), 0);
    }

    #[test]
    fn cache_is_bounded_and_can_be_dropped() {
        let now = Arc::new(AtomicU64::new(0));
        let n2 = now.clone();
        let c = EnvelopeCrypto::with_clock(SoftKms::new(), None, CacheConfig { ttl_ms: 10_000, max_entries: 3 }, None, Arc::new(move || n2.load(Ordering::SeqCst)));
        for i in 0..10u64 {
            now.store(i, Ordering::SeqCst);
            let ct = c.encrypt("x", &ctx()).unwrap();
            c.decrypt(&ct, &ctx()).unwrap();
            assert!(c.cache_len() <= 3);
        }
        c.invalidate(Some("other"));
        assert_eq!(c.cache_len(), 3);
        c.invalidate(Some("kms/key-1"));
        assert_eq!(c.cache_len(), 0);
        let off = EnvelopeCrypto::new(SoftKms::new(), None, CacheConfig { ttl_ms: 0, max_entries: 8 }, None);
        let ct = off.encrypt("x", &ctx()).unwrap();
        off.decrypt(&ct, &ctx()).unwrap();
        assert_eq!(off.cache_len(), 0);
    }

    #[test]
    fn every_unwrap_is_audited_without_secrets() {
        let kms = SoftKms::new();
        let (events, sk) = sink();
        let c = EnvelopeCrypto::new(kms.clone(), None, CacheConfig::default(), Some(sk));
        let ct = c.encrypt(CANARY, &ctx()).unwrap();
        c.decrypt(&ct, &ctx()).unwrap();
        c.decrypt(&ct, &ctx()).unwrap();
        kms.set(KeyState::Disabled);
        c.invalidate(None);
        let _ = c.decrypt(&ct, &ctx());
        let ev = events.lock().unwrap();
        let unwraps: Vec<_> = ev.iter().filter(|e| e.op == "unwrap").map(|e| (e.outcome, e.cache_hit)).collect();
        assert_eq!(unwraps, vec![("ok", false), ("ok", true), ("key_disabled", false)]);
        let dump = format!("{ev:?}");
        assert!(!dump.contains("CANARY") && !dump.contains("Falcon"));
        assert!(ev[0].context.contains("org_a") && ev[0].context.contains("cc_content.original_text"));
    }

    #[test]
    fn legacy_ccenc1_values_still_read() {
        let key = [9u8; 32];
        let legacy = crate::privacy::encrypt_at_rest(CANARY, &key).unwrap();
        let c = EnvelopeCrypto::new(Arc::new(LocalProvider::new(key)), Some(key), CacheConfig::default(), None);
        assert_eq!(c.decrypt(&legacy, &ctx()).unwrap(), CANARY);
        let without = crypto(&SoftKms::new());
        assert_eq!(without.decrypt(&legacy, &ctx()), Err(KeyError::BadKey));
        let wrong = EnvelopeCrypto::new(Arc::new(LocalProvider::new(key)), Some([1u8; 32]), CacheConfig::default(), None);
        assert_eq!(wrong.decrypt(&legacy, &ctx()), Err(KeyError::Failed));
    }

    #[test]
    fn local_provider_works_as_an_envelope_provider() {
        let c = EnvelopeCrypto::new(Arc::new(LocalProvider::new([5u8; 32])), None, CacheConfig::default(), None);
        let ct = c.encrypt(CANARY, &ctx()).unwrap();
        assert_eq!(c.decrypt(&ct, &ctx()).unwrap(), CANARY);
        let other = EnvelopeCrypto::new(Arc::new(LocalProvider::new([6u8; 32])), None, CacheConfig::default(), None);
        assert_eq!(other.decrypt(&ct, &ctx()), Err(KeyError::Failed));
        assert_eq!(c.describe().unwrap().key_id, LOCAL_KEY_ID);
    }

    #[test]
    fn protect_for_mode_envelope_per_mode() {
        let sc = SafetyScanner::new();
        let c = crypto(&SoftKms::new());
        let e = protect_for_mode_envelope(&sc, CANARY, PrivacyMode::Encrypted, &c, &ctx(), None, None).unwrap();
        assert_eq!(e.protection, "encrypted");
        assert!(e.text.starts_with(ENV_PREFIX) && e.pairs.is_empty() && !e.restorable);
        assert_eq!(c.decrypt(&e.text, &ctx()).unwrap(), CANARY);
        let z = protect_for_mode_envelope(&sc, CANARY, PrivacyMode::Sealed, &c, &ctx(), None, None).unwrap();
        assert_eq!(z.protection, "sealed");
        assert!(!z.text.contains("CANARY"));
        let s = protect_for_mode_envelope(&sc, CANARY, PrivacyMode::Standard, &c, &ctx(), None, None).unwrap();
        assert_eq!(s.text, CANARY);
        let secret = "key sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH";
        let e = protect_for_mode_envelope(&sc, secret, PrivacyMode::Encrypted, &c, &ctx(), None, None).unwrap();
        assert!(!c.decrypt(&e.text, &ctx()).unwrap().contains("abcdefghijkl"), "a secret is not kept even encrypted");
    }

    #[test]
    fn a_failing_key_service_stores_nothing() {
        let kms = SoftKms::new();
        kms.set(KeyState::Disabled);
        let sc = SafetyScanner::new();
        let c = crypto(&kms);
        assert_eq!(protect_for_mode_envelope(&sc, CANARY, PrivacyMode::Encrypted, &c, &ctx(), None, None).unwrap_err(), KeyError::Disabled);
    }
}
