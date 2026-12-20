//! The OpenAI chat and Responses stream observers (C3 R4 RA22-RA27: family `openai_responses`) for a host that runs its own pipeline (the proxy's `StreamObserver`, C3 R3
//! CT11-CT14): the same observer the embedded runtime runs ([`crate::runtime::Call::event`]), with the secret guard of
//! `_check_response_text`, the host's reply moderator and the request vault's restorers.
//!
//! The host cuts the SSE stream into `data:` payloads, runs its tool gate first, then gives each payload to
//! [`StreamGuard::feed`] and sends the payloads it answers (an answer equal to `[data]` means: the frame unchanged).
//! At the end of the stream it calls [`StreamGuard::finish`]; when anything fails it calls [`StreamGuard::abort`],
//! whose payloads end the stream (CT13). [`StreamGuard::stats`] carries the `response_scan` counts (content-free).
use crate::runtime::{fetched_key, reply_fetched_verdict, reply_secret_verdict};
use crate::runtime::stream::openai::{self, Guard, OpenaiChat};
use crate::runtime::stream::responses::OpenaiResponses;
use cc_safety::moderation::{Moderator, ReplyCheck, ReplyModerator};
use cc_safety::restore::{RestoreStats, Restorer, StreamRestorer};
use serde_json::{json, Value};

/// The secret guard's marker.
pub const SECRET_MARKER: &str = openai::SECRET_MARKER;

struct State {
    on_secrets: Option<String>,
    redact_pii: bool,
    moderator: &'static Moderator,
    plain: Option<Restorer>,
    json: Option<Restorer>,
    scans: usize,
    blocked: usize,
    warned: usize,
    restore: (usize, usize, usize),
    moderation_blocked: Option<String>,
    error: bool,
    /// Indirect-injection hits in streamed fetched text (RA29): rule names, one per distinct text (never the text).
    injections: Vec<String>,
    injection_seen: std::collections::HashSet<u64>,
}

/// One OpenAI chat stream held back for the secret guard, reply moderation and the vault restore.
pub struct StreamGuard {
    obs: OpenaiChat,
    /// `Some` for an `openai_responses` stream (then `obs` is unused).
    resp: Option<OpenaiResponses>,
    st: State,
}

struct Hooks<'a> {
    st: &'a mut State,
    m: Option<&'a mut ReplyModerator>,
}

impl Guard for Hooks<'_> {
    fn secret(&mut self, text: &str) -> Option<String> {
        self.st.scans += 1;
        let (marker, warned) = reply_secret_verdict(text, self.st.redact_pii, self.st.on_secrets.as_deref());
        if marker.is_some() {
            self.st.blocked += 1;
        } else if warned {
            self.st.warned += 1;
        }
        marker
    }

    fn fetched(&mut self, text: &str, source: &str) -> Option<String> {
        self.st.scans += 1;
        let (marker, warned, injection) = reply_fetched_verdict(text, source, self.st.redact_pii, self.st.on_secrets.as_deref());
        if marker.is_some() {
            self.st.blocked += 1;
        } else if warned {
            self.st.warned += 1;
        }
        if let Some(rule) = injection {
            if self.st.injection_seen.insert(fetched_key(source, text)) {
                self.st.injections.push(rule);
            }
        }
        marker
    }

    fn withhold_secret(&mut self, force: bool) -> Option<String> {
        let s = &mut *self.st;
        openai::withhold(s.on_secrets.as_deref(), force, &mut s.scans, &mut s.blocked, &mut s.warned)
    }

    fn moderate(&mut self, release: &str, lookahead: &str, behind: &str) -> Option<ReplyCheck> {
        let m = self.st.moderator;
        self.m.as_mut().map(|r| r.check(m, release, lookahead, behind))
    }

    fn moderate_input(&mut self, obj: &mut Value) -> (Option<String>, bool) {
        let m = self.st.moderator;
        match self.m.as_mut() {
            Some(r) => openai::moderate_values(obj, |t| r.check(m, t, "", "")),
            None => (None, false),
        }
    }

    fn moderate_opaque(&mut self, text: &str) -> Option<String> {
        let m = self.st.moderator;
        self.m.as_mut().and_then(|r| r.check(m, text, "", "").blocked).map(|c| c.as_str().to_string())
    }

    fn restorer(&mut self, json: bool) -> Option<StreamRestorer> {
        let r = if json { self.st.json.as_ref() } else { self.st.plain.as_ref() };
        r.map(|r| r.clone().stream())
    }

    fn restored(&mut self, s: RestoreStats) {
        self.st.restore.0 += s.restored;
        self.st.restore.1 += s.unresolved;
        if s.restored > 0 {
            self.st.restore.2 += 1;
        }
    }

    fn moderation_blocked(&mut self, category: &str) {
        self.st.moderation_blocked = Some(category.to_string());
    }
}

impl StreamGuard {
    /// A guard for one stream. `family` must be `openai_chat` or `openai_responses` (Anthropic streams keep the host's
    /// own observer); a Responses guard answers each event re-serialised and renumbered (RA23);
    /// `on_secrets` is the request's secrets action (`None`: block); `redact_pii` what the reply rules read;
    /// `restorers` the request vault's (plain, JSON) restorers, `None` when it minted nothing. Errors: `bad_family`.
    pub fn new(
        family: &str,
        on_secrets: Option<&str>,
        redact_pii: bool,
        moderator: &'static Moderator,
        restorers: Option<(Restorer, Restorer)>,
    ) -> Result<Self, &'static str> {
        if family != "openai_chat" && family != "openai_responses" {
            return Err("bad_family");
        }
        let (plain, json) = restorers.map_or((None, None), |(p, j)| (Some(p), Some(j)));
        Ok(Self {
            obs: OpenaiChat::default(),
            resp: (family == "openai_responses").then(OpenaiResponses::default),
            st: State {
                on_secrets: on_secrets.map(str::to_string),
                redact_pii,
                moderator,
                plain,
                json,
                scans: 0,
                blocked: 0,
                warned: 0,
                restore: (0, 0, 0),
                moderation_blocked: None,
                error: false,
                injections: Vec::new(),
                injection_seen: std::collections::HashSet::new(),
            },
        })
    }

    /// One `data:` payload (after the host's tool gate): the payloads to send instead, in order. `moderator`: the
    /// host's reply moderator for this stream (`None`: moderation off).
    pub fn feed(&mut self, data: &str, moderator: Option<&mut ReplyModerator>) -> Vec<String> {
        if self.aborted() {
            return vec![];
        }
        let payload = data.trim();
        let mut g = Hooks { st: &mut self.st, m: moderator };
        if let Some(r) = self.resp.as_mut() {
            if payload == "[DONE]" {
                let mut out = r.end(&mut g);
                out.push(data.to_string());
                return out;
            }
            // not a JSON object: it cannot be held, so it is dropped
            return match serde_json::from_str::<Value>(payload) {
                Ok(obj) if obj.is_object() => r.feed(&obj, &mut g),
                _ => vec![],
            };
        }
        if payload == "[DONE]" {
            let mut out = self.obs.end(&mut g);
            out.push(data.to_string());
            return out;
        }
        match serde_json::from_str::<Value>(payload) {
            Ok(obj) if obj.get("choices").is_some() => self.obs.feed(data, &obj, &mut g),
            Ok(obj) if obj.is_object() => vec![data.to_string()],
            // not a JSON object: it cannot be held, so it is dropped (fix round 1, I-3b)
            _ => vec![],
        }
    }

    /// The end of the stream (complete or not): every choice still open, flushed.
    pub fn finish(&mut self, moderator: Option<&mut ReplyModerator>) -> Vec<String> {
        let mut g = Hooks { st: &mut self.st, m: moderator };
        match self.resp.as_mut() {
            Some(r) => r.end(&mut g),
            None => self.obs.end(&mut g),
        }
    }

    fn aborted(&self) -> bool {
        self.resp.as_ref().map_or(self.obs.aborted(), OpenaiResponses::aborted)
    }

    /// CT13: the stream ends here (the host could not run the guard): the marker for every open choice,
    /// `finish_reason: "stop"`, `[DONE]`; every later [`Self::feed`] answers nothing. Counted as an error.
    pub fn abort(&mut self) -> Vec<String> {
        if self.aborted() {
            return vec![];
        }
        self.st.error = true;
        match self.resp.as_mut() {
            Some(r) => r.abort(), // RA27: the marker for every open part, then `response.incomplete`
            None => self.obs.abort(),
        }
    }

    /// `{scans, blocked, warned, error, moderation_blocked, restored, unresolved, blocks}` (counts only; `error`:
    /// [`Self::abort`] ended the stream). A Responses guard adds `stream_text_mismatch` and `stream_unknown_event`, and
    /// `indirect_injection: {count, rules}` when streamed fetched text was withheld for an injection (RA29).
    pub fn stats(&self) -> Value {
        let s = &self.st;
        let mut v = json!({"scans": s.scans, "blocked": s.blocked, "warned": s.warned, "error": s.error,
               "moderation_blocked": s.moderation_blocked, "restored": s.restore.0, "unresolved": s.restore.1,
               "blocks": s.restore.2});
        if let Some(r) = &self.resp {
            v["stream_text_mismatch"] = json!(r.mismatch);
            v["stream_unknown_event"] = json!(r.unknown);
            if !s.injections.is_empty() {
                let mut rules = s.injections.clone();
                rules.sort();
                rules.dedup();
                v["indirect_injection"] = json!({"count": s.injections.len(), "rules": rules});
            }
        }
        v
    }
}
