//! Workspace access tokens: the format, minting, the constant-time check and the failure limiter.
//!
//! - **Format.** `ccwt_` + 16 lowercase hex (the token id) + `_` + 43 base64url characters (32 bytes from the OS
//!   RNG, no padding): exactly [`TOKEN_LEN`] characters.
//! - **Hash.** SHA-256 over the whole token string, stored as lowercase hex. The secret carries 256 random bits, so a
//!   slow password hash would add latency and no safety.
//! - **Check.** The host reads the facts of the token id ([`TokenFacts`]) and passes them in; the digests are compared
//!   in constant time, then `token_revoked`, `token_expired`, `principal_disabled`, `workspace_archived`,
//!   `not_member` in that order; otherwise `allowed`. An unknown id is compared with a fixed dummy digest, so unknown
//!   and wrong secret do the same work and answer the same `invalid_credential`.
//! - **Failure limiter.** [`FailureLimiter`]: 20 failures per minute per client address, then
//!   `too_many_auth_failures` for 60 s; successes never refill it.
//!
//! Nothing here returns, logs or formats the token: errors are fixed codes and only the token id leaves a check.
use crate::principal::Membership;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine as _;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, VecDeque};
use subtle::{Choice, ConstantTimeEq};

/// What every workspace access token starts with.
pub const TOKEN_PREFIX: &str = "ccwt_";
/// The length of the token id (lowercase hex).
pub const TOKEN_ID_LEN: usize = 16;
/// The length of the secret part (base64url, no padding, of 32 bytes).
pub const SECRET_LEN: usize = 43;
/// The length of a whole token.
pub const TOKEN_LEN: usize = TOKEN_PREFIX.len() + TOKEN_ID_LEN + 1 + SECRET_LEN;

/// The code of every malformed, unknown or wrong-secret token.
pub const INVALID_CREDENTIAL: &str = "invalid_credential";

/// The digest an unknown token id is compared with (SHA-256 of nothing a token can be), so unknown ids do the same
/// work as wrong secrets.
const DUMMY_DIGEST: [u8; 32] = [
    0x5c, 0x3a, 0x91, 0x0e, 0x7d, 0x42, 0xb8, 0x16, 0xa9, 0x04, 0xef, 0x63, 0x2b, 0xd1, 0x88, 0x57,
    0x0f, 0xc6, 0x3d, 0x9a, 0x71, 0xe4, 0x25, 0xb0, 0x4e, 0x9f, 0x13, 0x6c, 0xd7, 0x80, 0x3b, 0xa2,
];

fn is_lower_hex(b: u8) -> bool {
    b.is_ascii_digit() || (b'a'..=b'f').contains(&b)
}

fn is_base64url(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'-' || b == b'_'
}

/// The token id of a well-formed token. Every other input is `invalid_credential`; the input is never echoed.
pub fn token_parse(s: &str) -> Result<String, &'static str> {
    let b = s.as_bytes();
    if b.len() != TOKEN_LEN || !s.starts_with(TOKEN_PREFIX) {
        return Err(INVALID_CREDENTIAL);
    }
    let id_end = TOKEN_PREFIX.len() + TOKEN_ID_LEN;
    let id = &b[TOKEN_PREFIX.len()..id_end];
    let ok = id.iter().all(|&c| is_lower_hex(c))
        && b[id_end] == b'_'
        && b[id_end + 1..].iter().all(|&c| is_base64url(c));
    if ok {
        Ok(s[TOKEN_PREFIX.len()..id_end].to_string())
    } else {
        Err(INVALID_CREDENTIAL)
    }
}

/// A freshly minted token. The host stores `prefix` and `hash`, shows `token` once and never stores it.
#[derive(Clone, PartialEq, Eq)]
pub struct Minted {
    /// The whole token, shown once.
    pub token: String,
    /// The token id (16 lowercase hex).
    pub token_id: String,
    /// `ccwt_<token_id>`, for display.
    pub prefix: String,
    /// SHA-256 hex of the whole token.
    pub hash: String,
}

/// Never prints the token.
impl std::fmt::Debug for Minted {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Minted")
            .field("token_id", &self.token_id)
            .field("prefix", &self.prefix)
            .field("hash", &self.hash)
            .finish_non_exhaustive()
    }
}

fn hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut s = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        s.push(DIGITS[(b >> 4) as usize] as char);
        s.push(DIGITS[(b & 0x0f) as usize] as char);
    }
    s
}

/// Mint a token from the OS RNG. The only error is `rng_unavailable`.
pub fn token_mint() -> Result<Minted, &'static str> {
    let mut id = [0u8; TOKEN_ID_LEN / 2];
    let mut secret = [0u8; 32];
    getrandom::getrandom(&mut id).map_err(|_| "rng_unavailable")?;
    getrandom::getrandom(&mut secret).map_err(|_| "rng_unavailable")?;
    let token_id = hex(&id);
    let prefix = format!("{TOKEN_PREFIX}{token_id}");
    let token = format!("{prefix}_{}", URL_SAFE_NO_PAD.encode(secret));
    let hash = token_hash(&token);
    Ok(Minted {
        token,
        token_id,
        prefix,
        hash,
    })
}

fn digest(token: &str) -> [u8; 32] {
    Sha256::digest(token.as_bytes()).into()
}

/// SHA-256 hex (lowercase) of the whole token string.
pub fn token_hash(token: &str) -> String {
    hex(&digest(token))
}

fn unhex_digest(s: &str) -> Option<[u8; 32]> {
    let b = s.as_bytes();
    if b.len() != 64 {
        return None;
    }
    let nibble = |c: u8| match c {
        b'0'..=b'9' => Some(c - b'0'),
        b'a'..=b'f' => Some(c - b'a' + 10),
        b'A'..=b'F' => Some(c - b'A' + 10),
        _ => None,
    };
    let mut out = [0u8; 32];
    for (i, o) in out.iter_mut().enumerate() {
        *o = (nibble(b[2 * i])? << 4) | nibble(b[2 * i + 1])?;
    }
    Some(out)
}

/// What the host read for a token id: the stored hash and the state of the token, its principal and its workspace.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TokenFacts {
    /// The stored SHA-256 hex of the token.
    pub hash: String,
    /// The workspace the token acts in.
    pub workspace: String,
    /// When it expires (seconds since the epoch); a token is expired from this instant on.
    pub expires_at: i64,
    /// Whether it was revoked.
    pub revoked: bool,
    /// The principal's status (`active`; anything else is disabled).
    pub principal_status: String,
    /// The workspace's status (`active`; anything else is archived).
    pub workspace_status: String,
    /// The principal's membership rows for the token's workspace, direct and through groups.
    #[serde(default)]
    pub memberships: Vec<Membership>,
}

/// The answer of [`token_check`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct TokenCheck {
    /// Whether the token may act.
    pub allowed: bool,
    /// `allowed`, `invalid_credential`, `token_revoked`, `token_expired`, `principal_disabled`,
    /// `workspace_archived` or `not_member`.
    pub reason: &'static str,
    /// The token id when the token is well formed (the only part a host may record); `None` when malformed.
    pub token_id: Option<String>,
}

/// Check `token` against the `facts` the host read for its id (`None` when the id is unknown) at `now` (seconds since
/// the epoch). Malformed, unknown and wrong secret all answer `invalid_credential`.
pub fn token_check(token: &str, facts: Option<&TokenFacts>, now: i64) -> TokenCheck {
    let deny = |reason, token_id| TokenCheck {
        allowed: false,
        reason,
        token_id,
    };
    let Ok(token_id) = token_parse(token) else {
        return deny(INVALID_CREDENTIAL, None);
    };
    let stored = facts.and_then(|f| unhex_digest(&f.hash));
    let known = Choice::from(stored.is_some() as u8);
    let expected = stored.unwrap_or(DUMMY_DIGEST);
    let matches = digest(token).ct_eq(&expected) & known;
    let (true, Some(f)) = (bool::from(matches), facts) else {
        return deny(INVALID_CREDENTIAL, Some(token_id));
    };
    let reason = if f.revoked {
        "token_revoked"
    } else if now >= f.expires_at {
        "token_expired"
    } else if f.principal_status != "active" {
        "principal_disabled"
    } else if f.workspace_status != "active" {
        "workspace_archived"
    } else if !f.memberships.iter().any(|m| m.workspace == f.workspace) {
        "not_member"
    } else {
        "allowed"
    };
    TokenCheck {
        allowed: reason == "allowed",
        reason,
        token_id: Some(token_id),
    }
}

/// Failures allowed per client address per minute.
pub const DEFAULT_FAILURES_PER_MINUTE: u32 = 20;
/// How long an address is refused once over the limit, in seconds.
pub const DEFAULT_BLOCK_S: i64 = 60;
/// The most addresses one limiter tracks; the oldest is evicted beyond.
pub const DEFAULT_CAPACITY: usize = 65_536;
const WINDOW_S: i64 = 60;

#[derive(Debug, Clone, Copy)]
struct Entry {
    window_start: i64,
    failures: u32,
    blocked_until: i64,
}

/// Authentication failures per client address: more than `per_minute` failures in a one-minute window refuse the
/// address (`too_many_auth_failures`) for `block_s` seconds. Successes never refill it. Holds at most `capacity`
/// addresses, evicting the one tracked longest. The state is per host object (per proxy replica).
#[derive(Debug, Clone)]
pub struct FailureLimiter {
    per_minute: u32,
    block_s: i64,
    capacity: usize,
    entries: HashMap<String, Entry>,
    order: VecDeque<String>,
}

impl FailureLimiter {
    /// A limiter allowing `per_minute` failures per address per minute, blocking `block_s` seconds beyond, tracking
    /// at most `capacity` addresses (at least one).
    pub fn new(per_minute: u32, block_s: i64, capacity: usize) -> Self {
        FailureLimiter {
            per_minute,
            block_s,
            capacity: capacity.max(1),
            entries: HashMap::new(),
            order: VecDeque::new(),
        }
    }

    /// Whether `addr` is refused at `now` (then the host answers `too_many_auth_failures`).
    pub fn blocked(&self, addr: &str, now: i64) -> bool {
        self.entries
            .get(addr)
            .is_some_and(|e| now < e.blocked_until)
    }

    /// Record one failure of `addr` at `now`; the failure beyond `per_minute` in a window blocks the address.
    pub fn fail(&mut self, addr: &str, now: i64) {
        if !self.entries.contains_key(addr) {
            while self.entries.len() >= self.capacity {
                let Some(old) = self.order.pop_front() else {
                    break;
                };
                self.entries.remove(&old);
            }
            self.order.push_back(addr.to_string());
            self.entries.insert(
                addr.to_string(),
                Entry {
                    window_start: now,
                    failures: 0,
                    blocked_until: i64::MIN,
                },
            );
        }
        let Some(e) = self.entries.get_mut(addr) else {
            return;
        };
        if now.saturating_sub(e.window_start) >= WINDOW_S || now < e.window_start {
            e.window_start = now;
            e.failures = 0;
        }
        e.failures = e.failures.saturating_add(1);
        if e.failures > self.per_minute {
            e.blocked_until = e.blocked_until.max(now.saturating_add(self.block_s));
        }
    }

    /// How many addresses are tracked.
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    /// Whether no address is tracked.
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

impl Default for FailureLimiter {
    /// 20 failures per minute, 60 s block, 65,536 addresses.
    fn default() -> Self {
        Self::new(
            DEFAULT_FAILURES_PER_MINUTE,
            DEFAULT_BLOCK_S,
            DEFAULT_CAPACITY,
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::principal::WsRole;

    /// A fixed, well-formed test token (not a real credential).
    const T: &str = "ccwt_0123456789abcdef_Zm9yLXRlc3RzLW9ubHktbm90LWEtcmVhbC1zZWNyZXQ";

    fn facts(token: &str) -> TokenFacts {
        TokenFacts {
            hash: token_hash(token),
            workspace: "ws_fin".into(),
            expires_at: 2_000,
            revoked: false,
            principal_status: "active".into(),
            workspace_status: "active".into(),
            memberships: vec![Membership {
                workspace: "ws_fin".into(),
                ws_role: WsRole::Operator,
                via: None,
            }],
        }
    }

    #[test]
    fn a_minted_token_has_the_format_and_parses_to_its_id() {
        let m = token_mint().unwrap();
        assert_eq!(m.token.len(), TOKEN_LEN);
        assert_eq!(TOKEN_LEN, 65);
        assert!(m.token.starts_with(&format!("{}_", m.prefix)));
        assert_eq!(m.prefix, format!("ccwt_{}", m.token_id));
        assert_eq!(token_parse(&m.token), Ok(m.token_id.clone()));
        assert_eq!(m.hash, token_hash(&m.token));
        assert_eq!(m.hash.len(), 64);
        assert!(m.hash.bytes().all(is_lower_hex));
        assert!(!format!("{m:?}").contains(&m.token[22..]));
        assert_eq!(URL_SAFE_NO_PAD.decode(&m.token[22..]).unwrap().len(), 32);
        assert!(token_check(&m.token, Some(&facts(&m.token)), 1_000).allowed);
    }

    #[test]
    fn two_mints_differ() {
        let (a, b) = (token_mint().unwrap(), token_mint().unwrap());
        assert_ne!(a.token, b.token);
        assert_ne!(a.token_id, b.token_id);
        assert_ne!(a.hash, b.hash);
    }

    #[test]
    fn parse_refuses_every_malformed_shape_without_echoing() {
        assert_eq!(token_parse(T), Ok("0123456789abcdef".into()));
        let mut bad = vec![
            String::new(),
            "ccwt_".into(),
            T.replacen("ccwt_", "ccwx_", 1),
            T.replacen("ccwt_", "CCWT_", 1),
            T[..64].to_string(),
            format!("{T}A"),
            T.replacen("0123456789abcdef", "0123456789ABCDEF", 1),
            T.replacen("0123456789abcdef", "0123456789abcdeg", 1),
            T.replacen("abcdef_", "abcdef-", 1),
            format!("{}+", &T[..64]),
            format!("{}/", &T[..64]),
            format!("{}=", &T[..64]),
            format!("{}é", &T[..63]),
            format!(" {}", &T[..64]),
            format!("{}\n", &T[..64]),
        ];
        bad.push(format!("{}\u{0}", &T[..64]));
        for s in &bad {
            let e = token_parse(s).unwrap_err();
            assert_eq!(e, INVALID_CREDENTIAL, "{s:?}");
            let c = token_check(s, Some(&facts(s)), 0);
            assert_eq!(
                (c.allowed, c.reason, c.token_id),
                (false, INVALID_CREDENTIAL, None)
            );
        }
    }

    #[test]
    fn a_proptest_like_loop_of_10_000_random_strings_never_panics() {
        let mut x: u64 = 0x9e37_79b9_7f4a_7c15;
        let mut next = || {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            x
        };
        let alphabet: Vec<char> = "ccwt_0123456789abcdefABCDEF-_=+/ é\u{0}\u{10FFFF}xyzZ"
            .chars()
            .collect();
        let f = facts(T);
        for i in 0..10_000 {
            let s: String = if i % 2 == 0 {
                let len = (next() % 80) as usize;
                (0..len)
                    .map(|_| alphabet[(next() % alphabet.len() as u64) as usize])
                    .collect()
            } else {
                let mut b: Vec<char> = T.chars().collect();
                let at = (next() % b.len() as u64) as usize;
                b[at] = alphabet[(next() % alphabet.len() as u64) as usize];
                b.into_iter().collect()
            };
            match token_parse(&s) {
                Ok(id) => {
                    assert_eq!(id.len(), 16);
                    assert!(id.bytes().all(is_lower_hex));
                }
                Err(e) => assert_eq!(e, INVALID_CREDENTIAL),
            }
            let c = token_check(&s, Some(&f), (next() % 4_000) as i64);
            assert!(!c.allowed || s == T);
            let _ = token_check(&s, None, 0);
        }
    }

    #[test]
    fn check_order_is_revoked_expired_disabled_archived_not_member() {
        let mut f = facts(T);
        assert_eq!(token_check(T, Some(&f), 1_999).reason, "allowed");
        assert!(token_check(T, Some(&f), 1_999).allowed);
        assert_eq!(
            token_check(T, Some(&f), 1_999).token_id.as_deref(),
            Some("0123456789abcdef")
        );
        f.memberships[0].workspace = "ws_sup".into();
        assert_eq!(token_check(T, Some(&f), 0).reason, "not_member");
        f.workspace_status = "archived".into();
        assert_eq!(token_check(T, Some(&f), 0).reason, "workspace_archived");
        f.principal_status = "disabled".into();
        assert_eq!(token_check(T, Some(&f), 0).reason, "principal_disabled");
        assert_eq!(token_check(T, Some(&f), 2_000).reason, "token_expired");
        f.revoked = true;
        let c = token_check(T, Some(&f), 2_000);
        assert_eq!((c.allowed, c.reason), (false, "token_revoked"));
        let mut odd = facts(T);
        odd.principal_status = "pending".into();
        assert_eq!(token_check(T, Some(&odd), 0).reason, "principal_disabled");
        let mut odd = facts(T);
        odd.workspace_status = String::new();
        assert_eq!(token_check(T, Some(&odd), 0).reason, "workspace_archived");
    }

    #[test]
    fn unknown_and_wrong_secret_both_answer_invalid_credential() {
        let other = token_mint().unwrap();
        let wrong = facts(&other.token);
        let unknown = token_check(T, None, 0);
        let mismatch = token_check(T, Some(&wrong), 0);
        assert_eq!(unknown, mismatch);
        assert_eq!(unknown.reason, INVALID_CREDENTIAL);
        assert_eq!(unknown.token_id.as_deref(), Some("0123456789abcdef"));
        let mut garbage = facts(T);
        garbage.hash = "not-a-hash".into();
        assert_eq!(token_check(T, Some(&garbage), 0), unknown);
        let mut upper = facts(T);
        upper.hash = upper.hash.to_uppercase();
        assert!(token_check(T, Some(&upper), 0).allowed);
        let dummy_hex = hex(&DUMMY_DIGEST);
        let mut dummy = facts(T);
        dummy.hash = dummy_hex;
        assert_eq!(token_check(T, Some(&dummy), 0), unknown);
    }

    #[test]
    fn a_group_membership_makes_a_member() {
        let mut f = facts(T);
        f.memberships = vec![Membership {
            workspace: "ws_fin".into(),
            ws_role: WsRole::Admin,
            via: Some("grp_0123456789abcdef".into()),
        }];
        assert!(token_check(T, Some(&f), 0).allowed);
        f.memberships.clear();
        assert_eq!(token_check(T, Some(&f), 0).reason, "not_member");
    }

    #[test]
    fn limiter_blocks_the_21st_failure_for_60_s_and_successes_do_not_refill() {
        let mut l = FailureLimiter::default();
        for i in 0..20 {
            l.fail("10.0.0.1", 100 + i);
            assert!(!l.blocked("10.0.0.1", 100 + i), "failure {}", i + 1);
        }
        // A success at 125 (nothing recorded) does not give the address another try.
        l.fail("10.0.0.1", 125);
        assert!(l.blocked("10.0.0.1", 125));
        assert!(l.blocked("10.0.0.1", 184));
        assert!(!l.blocked("10.0.0.1", 185));
        assert!(!l.blocked("10.0.0.2", 125));
        // A fresh window after the block.
        l.fail("10.0.0.1", 185);
        assert!(!l.blocked("10.0.0.1", 185));
        // Failures spread over windows never block.
        let mut l = FailureLimiter::new(20, 60, 16);
        for i in 0..200 {
            l.fail("a", i * 4);
            assert!(!l.blocked("a", i * 4));
        }
        // Time going backwards does not panic or block.
        l.fail("a", i64::MIN);
        l.fail("a", i64::MAX);
        assert!(!l.blocked("a", i64::MAX));
    }

    #[test]
    fn limiter_capacity_is_bounded() {
        let mut l = FailureLimiter::new(1, 60, 3);
        for a in ["a", "b", "c"] {
            l.fail(a, 0);
            l.fail(a, 0);
            assert!(l.blocked(a, 0));
        }
        assert_eq!(l.len(), 3);
        l.fail("d", 1);
        assert_eq!(l.len(), 3);
        assert!(!l.blocked("a", 1), "the oldest address is evicted");
        assert!(l.blocked("b", 1) && l.blocked("c", 1));
        let mut big = FailureLimiter::new(20, 60, 1_000);
        for i in 0..5_000 {
            big.fail(&format!("addr{i}"), i);
        }
        assert_eq!(big.len(), 1_000);
        let mut zero = FailureLimiter::new(20, 60, 0);
        zero.fail("x", 0);
        assert_eq!(zero.len(), 1);
        assert!(FailureLimiter::default().is_empty());
    }
}
