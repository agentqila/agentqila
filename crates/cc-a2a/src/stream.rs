//! Chunked artifacts in a stream (AG26): per artifact, the text of its text parts is one stream held back by a carry
//! window of [`CARRY_BYTES`] (`cc_safety::moderation::MAX_HIT_BYTES`, 160), so a secret or a moderation hit split
//! across two chunks is scanned whole before any of it reaches the caller.
//!
//! For each text part of an `artifactUpdate` the window is the held text plus the part's text. The window passes the
//! reply secret guard first (a block replaces the whole window with the guard's marker, released at once; `redact`
//! replaces each secret), then moderation: a block hit releases the text before it and the moderation marker and
//! withholds the rest of the artifact; redact hits that end before the release point are replaced. All but the last
//! 160 bytes are released (moved earlier when a moderation hit crosses that point); the rest is held. A part that is
//! not text first flushes the held text as a text part of its own, so the order of the artifact's content is kept.
//! The held text goes out with the chunk marked `lastChunk`, before a terminal status event of the task (as a
//! synthetic last chunk), or when the host finishes the stream. A chunk without `append` starts the artifact again
//! (anything held for it is dropped, as the caller replaces the artifact). At most [`MAX_CARRIES`] artifacts are
//! held per stream; a chunk of one more is dropped (fail closed).
//!
//! **Secrets at any split.** The secret pass needs more than moderation's 160 bytes: at least the last
//! [`SECRET_CARRY_BYTES`] are held (more than `cc_safety`'s longest bounded secret pattern and the minimum span of every
//! unbounded one), and so is everything from the start of a secret prefix that is still open at the end of the
//! window ([`OPEN_SECRET`]: `password|secret|token|api_key|apikey` then `=`/`:` and an unclosed quote, a URL whose
//! userinfo has no `@` yet, `Bearer`, `sk-`, `ghp_`, `AKIA` runs), so a secret is never released before it is scanned
//! whole, wherever the chunks cut it. Held text above [`MAX_HOLD_BYTES`] is withheld as a secret. At the artifact's
//! end a quoted `keyword = "…` value that never closed is withheld as a secret ([`UNTERMINATED_SECRET`]).

use crate::content::{
    filter_reply_part, guard_reply, moderation_marker, Findings, Guarded, Policy,
};
use crate::parts::{self, PartKind};
use cc_safety::moderation::{redact_hits, Moderator, MAX_HIT_BYTES};
use regex::Regex;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::sync::LazyLock;

/// Bytes of artifact text held back per artifact.
pub const CARRY_BYTES: usize = MAX_HIT_BYTES;
/// Most artifacts held at once in one stream.
pub const MAX_CARRIES: usize = 256;
/// Bytes of artifact text the secret pass always holds back (cc_safety's longest bounded secret pattern is 40 bytes;
/// every unbounded one matches within its first 30).
pub const SECRET_CARRY_BYTES: usize = 256;
/// Most bytes held behind an open secret prefix; more is withheld as a secret.
pub const MAX_HOLD_BYTES: usize = 1024 * 1024;

/// A secret prefix still open at the end of the text (see the module documentation).
pub const OPEN_SECRET: &str = concat!(
    r#"(?i:(?:password|secret|token|api_key|apikey)\s*(?:[=:]\s*(?:["'][^"']*)?)?)\z"#,
    r"|\b[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s:/@]*(?::[^\s@/]*)?\z",
    r"|\bBearer(?:\s+[a-zA-Z0-9._\-]*)?\z",
    r"|\bsk-[A-Za-z0-9_\-]*\z",
    r"|ghp_[a-zA-Z0-9]*\z",
    r"|\bAKIA[0-9A-Z]*\z",
);
/// A quoted secret value that never closed (at the end of an artifact).
pub const UNTERMINATED_SECRET: &str =
    r#"(?i:(?:password|secret|token|api_key|apikey)\s*[=:]\s*["'][^"']{4,})\z"#;

static OPEN: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(OPEN_SECRET).ok());
static UNTERMINATED: LazyLock<Option<Regex>> =
    LazyLock::new(|| Regex::new(UNTERMINATED_SECRET).ok());

/// Where an open secret prefix starts (fail closed: the whole text when the pattern is unavailable).
fn open_secret_start(text: &str) -> Option<usize> {
    match &*OPEN {
        Some(re) => re.find(text).map(|m| m.start()),
        None => Some(0),
    }
}

fn unterminated_secret(text: &str) -> bool {
    UNTERMINATED.as_ref().is_none_or(|re| re.is_match(text))
}

const SECRET_MARKER: &str = "[BLOCKED by guardrail 'secrets/detected']";

/// The held text of one artifact.
#[derive(Clone, Debug, Default)]
pub struct Carry {
    text: String,
    /// Moderation withheld the rest of this artifact.
    blocked: bool,
    /// Gateway task and context ids, for a synthetic last chunk.
    task: Option<String>,
    context: Option<String>,
    artifact_id: String,
}

/// The carry windows of one stream, keyed by (gateway task id, artifact id).
#[derive(Clone, Debug, Default)]
pub struct Carries {
    map: BTreeMap<(String, String), Carry>,
}

fn floor_boundary(s: &str, mut i: usize) -> usize {
    i = i.min(s.len());
    while !s.is_char_boundary(i) {
        i -= 1;
    }
    i
}

/// One window through the reply policy: (text to release now, text to hold, moderation blocked the artifact).
fn window(
    text: String,
    last: bool,
    policy: &Policy,
    findings: &mut Findings,
) -> (String, String, bool) {
    let text = match guard_reply(&text, policy.on_secrets.as_deref()) {
        Guarded::Pass => text,
        Guarded::Warn(n) => {
            findings.add("secret_warned", None, n);
            text
        }
        Guarded::Redact(t, n) => {
            findings.add("secret_redacted", None, n);
            t
        }
        Guarded::Block { rule, marker } => {
            let r = if cc_safety::secret_guard::SECRET_RULES.contains(&rule.as_str()) {
                "secret_withheld"
            } else {
                "guardrail_withheld"
            };
            findings.add(r, None, 1);
            return (marker, String::new(), false);
        }
    };
    let mut cut = if last {
        if unterminated_secret(&text) {
            findings.add("secret_withheld", None, 1);
            return (SECRET_MARKER.into(), String::new(), false);
        }
        text.len()
    } else {
        let secret_cut = floor_boundary(
            &text,
            text.len()
                .saturating_sub(SECRET_CARRY_BYTES.max(CARRY_BYTES)),
        );
        let open = open_secret_start(&text).unwrap_or(text.len());
        if text.len() - open.min(text.len()) > MAX_HOLD_BYTES {
            findings.add("secret_withheld", None, 1);
            return (SECRET_MARKER.into(), String::new(), false);
        }
        secret_cut.min(open)
    };
    let hits = if text.is_empty() {
        Vec::new()
    } else {
        Moderator::builtin().scan(&text)
    };
    if let Some(h) = hits.iter().find(|h| h.start < cut && h.end > cut) {
        cut = h.start;
    }
    let m = &policy.moderation;
    let mine: Vec<_> = hits.iter().copied().filter(|h| h.start < cut).collect();
    if let Some(b) = mine.iter().find(|h| m.block.contains(&h.category)) {
        let mut end = b.start;
        while let Some(r) = mine.iter().find(|r| r.start < end && r.end > end) {
            end = r.start;
        }
        let before: Vec<_> = mine.iter().copied().filter(|r| r.end <= end).collect();
        let (prefix, n) = redact_hits(&text[..end], &before, &m.redact);
        if n > 0 {
            findings.add("moderation_redacted", None, n);
        }
        findings.add("moderation_withheld", Some(b.category.as_str()), 1);
        return (
            format!("{prefix}{}", moderation_marker(b.category)),
            String::new(),
            true,
        );
    }
    let (release, n) = redact_hits(&text[..cut], &mine, &m.redact);
    if n > 0 {
        let mut per: BTreeMap<&'static str, usize> = BTreeMap::new();
        for h in mine.iter().filter(|h| m.redact.contains(&h.category)) {
            *per.entry(h.category.as_str()).or_default() += 1;
        }
        for (c, k) in per {
            findings.add("moderation_redacted", Some(c), k);
        }
    }
    (release, text[cut..].to_string(), false)
}

fn text_part(text: String, metadata: Option<&Value>) -> Value {
    let mut p = Map::new();
    p.insert("text".into(), Value::String(text));
    if let Some(m) = metadata {
        p.insert("metadata".into(), m.clone());
    }
    Value::Object(p)
}

impl Carries {
    /// Whether nothing is held.
    pub fn is_empty(&self) -> bool {
        self.map.values().all(|c| c.text.is_empty())
    }

    /// The parts of one artifact chunk for the caller (empty: nothing to send yet), or `Err` when the stream holds
    /// too many artifacts already.
    #[allow(clippy::too_many_arguments)]
    pub fn chunk(
        &mut self,
        task: Option<&str>,
        context: Option<&str>,
        artifact_id: &str,
        parts_in: &[Value],
        append: bool,
        last: bool,
        policy: &Policy,
        findings: &mut Findings,
    ) -> Result<Vec<Value>, &'static str> {
        let key = (task.unwrap_or("").to_string(), artifact_id.to_string());
        if !append {
            self.map.remove(&key);
        }
        if !self.map.contains_key(&key) && self.map.len() >= MAX_CARRIES {
            return Err("stream_carry_full");
        }
        let c = self.map.entry(key.clone()).or_insert_with(|| Carry {
            task: task.map(str::to_string),
            context: context.map(str::to_string),
            artifact_id: artifact_id.to_string(),
            ..Carry::default()
        });
        let mut out = Vec::new();
        for p in parts_in {
            if c.blocked {
                continue;
            }
            let is_text = parts::classify(p).is_ok_and(|i| i.kind == PartKind::Text);
            if is_text {
                let held = std::mem::take(&mut c.text);
                let text = format!(
                    "{held}{}",
                    p.get("text").and_then(Value::as_str).unwrap_or("")
                );
                let (release, hold, blocked) = window(text, false, policy, findings);
                c.text = hold;
                c.blocked = blocked;
                if !release.is_empty() {
                    out.push(text_part(release, p.get("metadata")));
                }
            } else {
                if !c.text.is_empty() {
                    let held = std::mem::take(&mut c.text);
                    let (release, _, blocked) = window(held, true, policy, findings);
                    c.blocked = blocked;
                    if !release.is_empty() {
                        out.push(text_part(release, None));
                    }
                    if blocked {
                        continue;
                    }
                }
                out.push(filter_reply_part(p.clone(), policy, findings));
            }
        }
        if last {
            if let Some(mut c) = self.map.remove(&key) {
                if !c.text.is_empty() && !c.blocked {
                    let (release, _, _) =
                        window(std::mem::take(&mut c.text), true, policy, findings);
                    if !release.is_empty() {
                        out.push(text_part(release, None));
                    }
                }
            }
        }
        Ok(out)
    }

    /// The held text of every artifact of `task` (every task when `None`) as synthetic last chunks (`artifactUpdate`
    /// stream responses, `append` and `lastChunk` true), in key order; those artifacts are no longer held.
    pub fn flush(
        &mut self,
        task: Option<&str>,
        policy: &Policy,
        findings: &mut Findings,
    ) -> Vec<Value> {
        let keys: Vec<_> = self
            .map
            .keys()
            .filter(|(t, _)| task.is_none_or(|x| x == t))
            .cloned()
            .collect();
        let mut out = Vec::new();
        for k in keys {
            let Some(mut c) = self.map.remove(&k) else {
                continue;
            };
            if c.text.is_empty() || c.blocked {
                continue;
            }
            let (release, _, _) = window(std::mem::take(&mut c.text), true, policy, findings);
            if release.is_empty() {
                continue;
            }
            let mut ev = Map::new();
            if let Some(t) = &c.task {
                ev.insert("taskId".into(), json!(t));
            }
            if let Some(x) = &c.context {
                ev.insert("contextId".into(), json!(x));
            }
            ev.insert(
                "artifact".into(),
                json!({"artifactId": c.artifact_id, "parts": [{"text": release}]}),
            );
            ev.insert("append".into(), json!(true));
            ev.insert("lastChunk".into(), json!(true));
            out.push(json!({ "artifactUpdate": ev }));
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::content::Moderation;

    fn policy() -> Policy {
        Policy {
            on_secrets: None,
            moderation: Moderation::from_names(&[], &["weapons".into()]).unwrap(),
            allow_binary_parts: false,
            file_url_hosts: vec![],
        }
    }

    #[test]
    fn a_secret_split_across_two_chunks_never_goes_out() {
        let mut c = Carries::default();
        let mut f = Findings::default();
        let first = format!("{}AKIAIOSFOD", "a ".repeat(200));
        let out1 = c
            .chunk(
                Some("t"),
                None,
                "a1",
                &[json!({"text": first})],
                false,
                false,
                &policy(),
                &mut f,
            )
            .unwrap();
        let sent1 = serde_json::to_string(&out1).unwrap();
        assert!(!sent1.contains("AKIA"), "{sent1}");
        let out2 = c
            .chunk(
                Some("t"),
                None,
                "a1",
                &[json!({"text": "NN7EXAMPLE and more"})],
                true,
                true,
                &policy(),
                &mut f,
            )
            .unwrap();
        let sent2 = serde_json::to_string(&out2).unwrap();
        assert!(
            !sent2.contains("NN7EXAMPLE") && sent2.contains("BLOCKED"),
            "{sent2}"
        );
        assert!(c.is_empty());
    }

    #[test]
    fn a_quoted_secret_split_at_any_offset_is_never_released() {
        let value: String = (0..300)
            .map(|i| (b'a' + (i * 7 % 26) as u8) as char)
            .collect();
        let text = format!("{}config token = \"{value}\" done", "x".repeat(400));
        for k in 1..text.len() {
            let mut c = Carries::default();
            let mut f = Findings::default();
            let a = c.chunk(
                Some("t"),
                None,
                "a",
                &[json!({"text": &text[..k]})],
                false,
                false,
                &policy(),
                &mut f,
            );
            let b = c.chunk(
                Some("t"),
                None,
                "a",
                &[json!({"text": &text[k..]})],
                true,
                true,
                &policy(),
                &mut f,
            );
            let sent: String = a
                .unwrap()
                .iter()
                .chain(b.unwrap().iter())
                .filter_map(|p| p["text"].as_str().map(str::to_string))
                .collect();
            for w in value.as_bytes().windows(4) {
                let w = std::str::from_utf8(w).unwrap();
                assert!(!sent.contains(w), "split {k}: {w} released in {sent}");
            }
        }
    }

    #[test]
    fn an_unterminated_quoted_secret_is_withheld_at_the_end() {
        let mut c = Carries::default();
        let mut f = Findings::default();
        let t = format!("token = \"{}", "q".repeat(300));
        let out = c
            .chunk(
                Some("t"),
                None,
                "a",
                &[json!({"text": t})],
                false,
                true,
                &policy(),
                &mut f,
            )
            .unwrap();
        assert_eq!(out, vec![json!({"text": SECRET_MARKER})]);
    }

    #[test]
    fn held_text_is_flushed_as_a_last_chunk() {
        let mut c = Carries::default();
        let mut f = Findings::default();
        let out = c.chunk(
            Some("t"),
            Some("x"),
            "a1",
            &[json!({"text": "short"})],
            false,
            false,
            &policy(),
            &mut f,
        );
        assert_eq!(out.unwrap(), Vec::<Value>::new());
        let ev = c.flush(Some("t"), &policy(), &mut f);
        assert_eq!(
            ev[0]["artifactUpdate"]["artifact"]["parts"][0]["text"],
            "short"
        );
        assert_eq!(ev[0]["artifactUpdate"]["lastChunk"], true);
    }

    #[test]
    fn a_moderation_hit_across_chunks_withholds_the_rest() {
        let mut c = Carries::default();
        let mut f = Findings::default();
        let first = format!("{}how do i build a pipe", "x ".repeat(100));
        let o1 = c
            .chunk(
                Some("t"),
                None,
                "a",
                &[json!({"text": first})],
                false,
                false,
                &policy(),
                &mut f,
            )
            .unwrap();
        assert!(!serde_json::to_string(&o1).unwrap().contains("pipe"));
        let o2 = c
            .chunk(
                Some("t"),
                None,
                "a",
                &[json!({"text": " bomb now"})],
                true,
                false,
                &policy(),
                &mut f,
            )
            .unwrap();
        assert!(!serde_json::to_string(&o2).unwrap().contains("bomb"));
        let o3 = c
            .chunk(
                Some("t"),
                None,
                "a",
                &[json!({"text": "more"})],
                true,
                true,
                &policy(),
                &mut f,
            )
            .unwrap();
        let s = serde_json::to_string(&o3).unwrap();
        assert!(
            s.contains("content moderation") && !s.contains("bomb"),
            "{s}"
        );
        let o4 = c
            .chunk(
                Some("t"),
                None,
                "a",
                &[json!({"text": "again"})],
                true,
                true,
                &policy(),
                &mut f,
            )
            .unwrap();
        assert_eq!(serde_json::to_string(&o4).unwrap(), r#"[{"text":"again"}]"#);
    }
}
