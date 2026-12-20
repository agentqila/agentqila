//! Restoring vault tokens on the way back to the client (the response path).
//!
//! The request vault ([`RequestVault`]) replaces PII with format-preserving tokens before the model sees it and
//! remembers `token -> value` for this one request only. A [`Restorer`] puts the values back in the reply; a
//! [`StreamRestorer`] does the same for a reply that arrives in chunks, holding back a partial token at a chunk
//! boundary. Only tokens minted from this request are restored; any other token stays exactly as it is.
//!
//! Secrets never get here: they are replaced one-way (`[REDACTED_SECRET_n]`) and are never in the vault, so they can
//! never be restored (security plan S6).
use crate::scanner::SafetyScanner;
use crate::vault::scan_and_tokenize_filtered;
use regex::{Regex, RegexBuilder};
use std::collections::{HashMap, HashSet};

/// PII types the request vault tokenizes unless configured otherwise. Phone numbers and IPv4 addresses are left
/// out: in code and logs they match numeric constants, version strings and `127.0.0.1`, and a changed constant
/// misleads the model even though it is restored on the way back.
pub const DEFAULT_VAULT_TYPES: [&str; 3] = ["email", "ssn", "credit_card"];

/// Context kept from released text for the left-boundary check of the next chunk (`\uXXXX` is 6 bytes).
const CTX_BYTES: usize = 8;

/// What one restore did. Counts only, never values.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct RestoreStats {
    /// Tokens replaced by their value.
    pub restored: usize,
    /// `TYPE_<12 hex>` tokens seen that this request did not mint (left as they are).
    pub unresolved: usize,
}

impl RestoreStats {
    /// Adds another pass's counts.
    pub fn add(&mut self, o: RestoreStats) {
        self.restored += o.restored;
        self.unresolved += o.unresolved;
    }
}

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn odd_backslashes(b: &[u8]) -> bool {
    b.iter().rev().take_while(|&&x| x == b'\\').count() % 2 == 1
}

/// `value` as the inside of a JSON string.
pub fn json_escape(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for c in value.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

fn legacy_token_re() -> &'static Regex {
    static RE: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\b[A-Z][A-Z0-9_]*_[0-9a-f]{12}\b").expect("valid regex"))
}

/// Replaces this request's vault tokens with their values.
#[derive(Clone)]
pub struct Restorer {
    map: HashMap<String, String>,
    re: Option<Regex>,
    prefixes: HashSet<String>,
    max_len: usize,
    json: bool,
}

impl Restorer {
    /// A restorer for `pairs` (`token -> value`). `json`: the text is raw JSON (a tool_use input), so values are
    /// inserted JSON-escaped and a JSON escape (`\n`, `\uXXXX`) before a token counts as a boundary.
    pub fn new(pairs: &HashMap<String, String>, json: bool) -> Result<Restorer, String> {
        let mut tokens: Vec<&String> = pairs.keys().filter(|t| !t.is_empty()).collect();
        // Longest first: the regex is leftmost-first, so at one position the longer token wins.
        tokens.sort_by(|a, b| b.len().cmp(&a.len()).then(a.cmp(b)));
        let re = if tokens.is_empty() {
            None
        } else {
            let alt = tokens.iter().map(|t| regex::escape(t)).collect::<Vec<_>>().join("|");
            Some(RegexBuilder::new(&alt).size_limit(64 << 20).build().map_err(|e| format!("restore matcher: {e}"))?)
        };
        let mut prefixes = HashSet::new();
        for t in &tokens {
            for (i, c) in t.char_indices() {
                prefixes.insert(t[..i + c.len_utf8()].to_string());
            }
        }
        let max_len = tokens.first().map_or(0, |t| t.len());
        Ok(Restorer { map: pairs.clone(), re, prefixes, max_len, json })
    }

    /// True when there is nothing to restore.
    pub fn is_empty(&self) -> bool {
        self.map.is_empty()
    }

    fn left_ok(&self, s: &str, start: usize) -> bool {
        let before = &s[..start];
        let Some(c) = before.chars().next_back() else { return true };
        if !is_word(c) {
            return true;
        }
        if !self.json {
            return false;
        }
        let b = before.as_bytes();
        let n = b.len();
        if n >= 2 && matches!(b[n - 1], b'n' | b't' | b'r' | b'b' | b'f') && odd_backslashes(&b[..n - 1]) {
            return true;
        }
        n >= 6 && b[n - 5] == b'u' && b[n - 4..].iter().all(u8::is_ascii_hexdigit) && odd_backslashes(&b[..n - 5])
    }

    /// Token matches in `s[from..]`: (start, end, boundaries ok). `after` is the character following `s` (None: the
    /// end of the text).
    fn matches(&self, s: &str, from: usize, after: Option<char>) -> Vec<(usize, usize, bool)> {
        let mut out = Vec::new();
        let Some(re) = &self.re else { return out };
        let mut at = from;
        while at < s.len() {
            let Some(m) = re.find_at(s, at) else { break };
            let right = match s[m.end()..].chars().next() {
                Some(c) => !is_word(c),
                None => after.is_none_or(|c| !is_word(c)),
            };
            let ok = right && self.left_ok(s, m.start());
            out.push((m.start(), m.end(), ok));
            at = if ok { m.end() } else { m.start() + s[m.start()..].chars().next().map_or(1, char::len_utf8) };
        }
        out
    }

    /// `text` with every token restored. `ctx` is the raw text just before `text` (boundary check only).
    fn restore_in(&self, ctx: &str, text: &str, after: Option<char>) -> (String, RestoreStats) {
        let mut stats = RestoreStats::default();
        let s = format!("{ctx}{text}");
        let base = ctx.len();
        let mut out = String::with_capacity(text.len());
        let mut pos = base;
        for (start, end, ok) in self.matches(&s, base, after) {
            if !ok || start < pos {
                continue;
            }
            out.push_str(&s[pos..start]);
            let value = &self.map[&s[start..end]];
            if self.json {
                out.push_str(&json_escape(value));
            } else {
                out.push_str(value);
            }
            stats.restored += 1;
            pos = end;
        }
        out.push_str(&s[pos..]);
        stats.unresolved =
            legacy_token_re().find_iter(text).filter(|m| !self.map.contains_key(m.as_str())).count();
        (out, stats)
    }

    /// `text` with every token restored.
    pub fn restore(&self, text: &str) -> (String, RestoreStats) {
        if self.map.is_empty() {
            let unresolved = legacy_token_re().find_iter(text).count();
            return (text.to_string(), RestoreStats { restored: 0, unresolved });
        }
        self.restore_in("", text, None)
    }

    /// A streaming restorer over this restorer's tokens.
    pub fn stream(self) -> StreamRestorer {
        StreamRestorer { r: self, buf: String::new(), ctx: String::new(), stats: RestoreStats::default() }
    }
}

/// Restores tokens in text that arrives in chunks. A suffix that could still become a token (or a token whose next
/// character is not known yet) is held back until the next chunk or [`StreamRestorer::finish`]. Pushing a text in
/// any number of chunks gives the same output as [`Restorer::restore`] on the whole text.
pub struct StreamRestorer {
    r: Restorer,
    buf: String,
    ctx: String,
    stats: RestoreStats,
}

impl StreamRestorer {
    /// Where the held-back part of the buffer starts.
    fn cut(&self) -> usize {
        let b = &self.buf;
        let lo = b.len().saturating_sub(self.r.max_len);
        let mut cut = b.len();
        for (i, _) in b.char_indices() {
            if i >= lo && self.r.prefixes.contains(&b[i..]) {
                cut = i;
                break;
            }
        }
        // A match that starts before the cut and ends after it is held whole.
        let s = format!("{}{}", self.ctx, b);
        let base = self.ctx.len();
        for (start, end, _) in self.r.matches(&s, base, None) {
            if start - base < cut && end - base > cut {
                cut = start - base;
                break;
            }
        }
        cut
    }

    fn release(&mut self, cut: usize, after: Option<char>) -> String {
        let ready: String = self.buf[..cut].to_string();
        self.buf.drain(..cut);
        let (out, st) = self.r.restore_in(&self.ctx, &ready, after);
        self.stats.add(st);
        let mut ctx = format!("{}{}", self.ctx, ready);
        let mut keep = ctx.len().saturating_sub(CTX_BYTES);
        while !ctx.is_char_boundary(keep) {
            keep -= 1;
        }
        ctx.drain(..keep);
        self.ctx = ctx;
        out
    }

    /// Adds a chunk; returns the text that is ready to send (possibly empty).
    pub fn push(&mut self, chunk: &str) -> String {
        if self.r.is_empty() {
            return chunk.to_string();
        }
        self.buf.push_str(chunk);
        let cut = self.cut();
        let after = self.buf[cut..].chars().next();
        self.release(cut, after)
    }

    /// The end of the text: everything still held, restored.
    pub fn finish(&mut self) -> String {
        let n = self.buf.len();
        self.release(n, None)
    }

    /// Counts so far.
    pub fn stats(&self) -> RestoreStats {
        self.stats
    }

    /// The raw text still held back (not yet released), for a caller that must fall back to passing text through.
    pub fn held(&self) -> &str {
        &self.buf
    }
}

/// The vault of one request: tokenizes PII on the way to the model and restores it on the way back. It lives only
/// as long as the request; the values it holds are the ones the client sent in this request.
pub struct RequestVault {
    key: [u8; 32],
    types: HashSet<String>,
    pairs: HashMap<String, String>,
    /// Tokens minted for two different values (a 48-bit-per-field collision): never restored.
    ambiguous: HashSet<String>,
}

impl RequestVault {
    /// A vault that tokenizes the PII types in `types` with `key`.
    pub fn new(key: [u8; 32], types: &[&str]) -> RequestVault {
        RequestVault {
            key,
            types: types.iter().map(|t| t.to_string()).collect(),
            pairs: HashMap::new(),
            ambiguous: HashSet::new(),
        }
    }

    /// `text` with its PII replaced by format-preserving tokens (secrets and PII inside a secret are left for the
    /// secret guard).
    pub fn tokenize(&mut self, scanner: &SafetyScanner, text: &str) -> String {
        let types = &self.types;
        let (out, pairs) = scan_and_tokenize_filtered(scanner, text, &self.key, true, &|t| types.contains(t));
        for (token, value) in pairs {
            if self.ambiguous.contains(&token) {
                continue;
            }
            match self.pairs.get(&token) {
                Some(v) if *v != value => {
                    self.pairs.remove(&token);
                    self.ambiguous.insert(token);
                }
                Some(_) => {}
                None => {
                    self.pairs.insert(token, value);
                }
            }
        }
        out
    }

    /// Distinct tokens minted so far.
    pub fn minted(&self) -> usize {
        self.pairs.len()
    }

    /// A restorer for plain text (`json = false`) or raw JSON text (`json = true`).
    pub fn restorer(&self, json: bool) -> Result<Restorer, String> {
        Restorer::new(&self.pairs, json)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pairs(list: &[(&str, &str)]) -> HashMap<String, String> {
        list.iter().map(|(t, v)| (t.to_string(), v.to_string())).collect()
    }

    #[test]
    fn restores_known_tokens_and_leaves_others() {
        let r = Restorer::new(&pairs(&[("qkzrt@hbmw.ezl", "alice@example.com")]), false).unwrap();
        let (out, st) = r.restore("mail qkzrt@hbmw.ezl and EMAIL_0123456789ab, not xqkzrt@hbmw.ezl");
        assert_eq!(out, "mail alice@example.com and EMAIL_0123456789ab, not xqkzrt@hbmw.ezl");
        assert_eq!(st, RestoreStats { restored: 1, unresolved: 1 });
    }

    #[test]
    fn longer_token_wins_at_one_position() {
        let r = Restorer::new(&pairs(&[("ab@cd.ef", "short@x.io"), ("ab@cd.efgh", "long@x.io")]), false).unwrap();
        assert_eq!(r.restore("to ab@cd.efgh.").0, "to long@x.io.");
    }

    #[test]
    fn redacted_secret_placeholders_are_never_restored() {
        let r = Restorer::new(&pairs(&[("qkzrt@hbmw.ezl", "alice@example.com")]), false).unwrap();
        let (out, st) = r.restore("key [REDACTED_SECRET_1] stays");
        assert_eq!(out, "key [REDACTED_SECRET_1] stays");
        assert_eq!(st.restored, 0);
    }

    #[test]
    fn json_mode_escapes_values_and_accepts_escape_boundaries() {
        let r = Restorer::new(&pairs(&[("qkzrt@hbmw.ezl", "a\"b@example.com")]), true).unwrap();
        let (out, st) = r.restore(r#"{"content":"line\nqkzrt@hbmw.ezl"}"#);
        assert_eq!(out, r#"{"content":"line\na\"b@example.com"}"#);
        assert_eq!(st.restored, 1);
        // A unicode escape (backslash, u, 4 hex) right before the token is a boundary too; built with format! so
        // the escape stays literal text.
        let esc = format!("{{\"c\":\"x{}u00e9qkzrt@hbmw.ezl\"}}", '\\');
        assert_eq!(r.restore(&esc).1.restored, 1);
        assert_eq!(r.restore(r#"{"c":"qkzrt@hbmw.ezlé"}"#).1.restored, 0, "a token glued to a letter stays");
        let plain = Restorer::new(&pairs(&[("qkzrt@hbmw.ezl", "v@x.io")]), false).unwrap();
        assert_eq!(plain.restore(r"line\nqkzrt@hbmw.ezl").1.restored, 0, "plain text: 'n' is a word character");
    }

    #[test]
    fn every_two_chunk_split_matches_the_whole_restore() {
        let p = pairs(&[("qkzrt@hbmw.ezl", "alice@example.com"), ("821-07-4410", "123-45-6789"), ("ab@cd.ef", "s@x.io"), ("ab@cd.efgh", "l@x.io")]);
        let text = "a qkzrt@hbmw.ezl, b 821-07-4410; ab@cd.efgh ab@cd.ef xqkzrt@hbmw.ezl end";
        let whole = Restorer::new(&p, false).unwrap().restore(text).0;
        for i in 0..=text.len() {
            let mut s = Restorer::new(&p, false).unwrap().stream();
            let out = format!("{}{}{}", s.push(&text[..i]), s.push(&text[i..]), s.finish());
            assert_eq!(out, whole, "split at {i}");
        }
    }

    #[test]
    fn char_by_char_stream_matches_the_whole_restore() {
        let p = pairs(&[("qkzrt@hbmw.ezl", "alice@example.com")]);
        let text = "é qkzrt@hbmw.ezl ü";
        let whole = Restorer::new(&p, false).unwrap().restore(text).0;
        let mut s = Restorer::new(&p, false).unwrap().stream();
        let mut out = String::new();
        for c in text.chars() {
            out.push_str(&s.push(&c.to_string()));
        }
        out.push_str(&s.finish());
        assert_eq!(out, whole);
        assert_eq!(s.stats().restored, 1);
    }

    #[test]
    fn stream_holds_back_at_most_a_token_length() {
        let p = pairs(&[("qkzrt@hbmw.ezl", "alice@example.com")]);
        let mut s = Restorer::new(&p, false).unwrap().stream();
        assert_eq!(s.push("hello qkzrt@hb"), "hello ");
        assert_eq!(s.push("mw.ezl"), "");
        assert_eq!(s.push(" bye"), "alice@example.com bye");
    }

    #[test]
    fn empty_vault_passes_text_through() {
        let mut s = Restorer::new(&HashMap::new(), false).unwrap().stream();
        assert_eq!(s.push("abc"), "abc");
        assert_eq!(s.finish(), "");
    }

    #[test]
    fn request_vault_round_trips_and_leaves_secrets() {
        let scanner = SafetyScanner::new();
        let mut v = RequestVault::new([4u8; 32], &DEFAULT_VAULT_TYPES);
        let sent = v.tokenize(&scanner, "mail alice@example.com, card 4111 1111 1111 1111");
        assert!(!sent.contains("alice@example.com") && !sent.contains("4111 1111 1111 1111"));
        assert_eq!(v.minted(), 2);
        let (back, st) = v.restorer(false).unwrap().restore(&sent);
        assert_eq!(back, "mail alice@example.com, card 4111 1111 1111 1111");
        assert_eq!(st.restored, 2);
        let url = "postgres://admin:hunter2@db.example.com:5432/app";
        assert_eq!(v.tokenize(&scanner, url), url, "PII inside a secret is left for the secret guard");
    }

    #[test]
    fn request_vault_skips_types_it_was_not_asked_for() {
        let scanner = SafetyScanner::new();
        let mut v = RequestVault::new([4u8; 32], &DEFAULT_VAULT_TYPES);
        assert_eq!(v.tokenize(&scanner, "listen on 127.0.0.1"), "listen on 127.0.0.1");
        assert_eq!(v.minted(), 0);
    }
}
