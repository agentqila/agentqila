//! Protocol completion tracker (plan 2026-11-07, D5/D10): did a streamed reply reach its protocol's terminal event?
//!
//! Python feeds each SSE event type (and the Chat `finish_reason`, when present) to `on_event`, then calls `on_end`
//! with why the relay stopped. A stream is `complete` only when its protocol's terminal event arrived. Non-streamed
//! (JSON body) replies are not this tracker's concern: Python marks those `complete` / `failed` from the status.

/// Wire protocol of the stream.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Protocol { Anthropic, Responses, Chat }

impl Protocol {
    pub fn parse(s: &str) -> Option<Self> {
        match s { "anthropic" => Some(Self::Anthropic), "responses" => Some(Self::Responses), "chat" => Some(Self::Chat), _ => None }
    }
}

/// Completion state (D5).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Completion { Complete, Incomplete, Failed, Blocked, ClientGone }

impl Completion {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Complete => "complete", Self::Incomplete => "incomplete", Self::Failed => "failed",
            Self::Blocked => "blocked", Self::ClientGone => "client_gone",
        }
    }
}

/// Why the stream ended: a closed set; Python passes and receives these strings. `terminal_event`: the protocol's
/// terminal event arrived (a complete stream reports this). `missing_finish_reason`: Chat `[DONE]` with no prior
/// non-empty `finish_reason` (incomplete). `eof`: the upstream closed before any terminal event.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Termination { TerminalEvent, MissingFinishReason, Eof, ClientDisconnect, UpstreamError, IdleTimeout, Deadline, ProviderIncomplete, PolicyBlock, ParseError }

impl Termination {
    pub const ALL: [Termination; 10] = [Self::TerminalEvent, Self::MissingFinishReason, Self::Eof, Self::ClientDisconnect, Self::UpstreamError, Self::IdleTimeout,
        Self::Deadline, Self::ProviderIncomplete, Self::PolicyBlock, Self::ParseError];
    pub fn as_str(self) -> &'static str {
        match self {
            Self::TerminalEvent => "terminal_event", Self::MissingFinishReason => "missing_finish_reason",
            Self::Eof => "eof", Self::ClientDisconnect => "client_disconnect", Self::UpstreamError => "upstream_error",
            Self::IdleTimeout => "idle_timeout", Self::Deadline => "deadline",
            Self::ProviderIncomplete => "provider_incomplete", Self::PolicyBlock => "policy_block",
            Self::ParseError => "parse_error",
        }
    }
    pub fn parse(s: &str) -> Option<Self> { Self::ALL.into_iter().find(|t| t.as_str() == s) }
    /// False for the result-only words `terminal_event` and `missing_finish_reason`: `on_end` treats them as
    /// `parse_error`, so a caller can never produce `(incomplete, terminal_event)`.
    pub fn is_end_reason(self) -> bool { !matches!(self, Self::TerminalEvent | Self::MissingFinishReason) }
}

/// Per-stream state machine. Events after a terminal event are ignored; the first `on_end` result is final.
#[derive(Clone, Debug)]
pub struct Tracker {
    protocol: Protocol,
    terminal: Option<(Completion, Termination)>,
    saw_finish_reason: bool,
    ended: Option<(Completion, Termination)>,
}

impl Tracker {
    pub fn new(protocol: Protocol) -> Self { Self { protocol, terminal: None, saw_finish_reason: false, ended: None } }

    /// True once the protocol's terminal event (complete, provider-declared incomplete, or failure) arrived.
    pub fn terminal_seen(&self) -> bool { self.terminal.is_some() }

    pub fn on_event(&mut self, event_type: &str, finish_reason: Option<&str>) {
        if self.terminal.is_some() || self.ended.is_some() { return; }
        let t = match (self.protocol, event_type) {
            (Protocol::Anthropic, "message_stop") => Some((Completion::Complete, Termination::TerminalEvent)),
            (Protocol::Anthropic, "error") => Some((Completion::Failed, Termination::UpstreamError)),
            (Protocol::Responses, "response.completed") => Some((Completion::Complete, Termination::TerminalEvent)),
            (Protocol::Responses, "response.incomplete") => Some((Completion::Incomplete, Termination::ProviderIncomplete)),
            (Protocol::Responses, "response.failed" | "error") => Some((Completion::Failed, Termination::UpstreamError)),
            (Protocol::Chat, "[DONE]") => Some(if self.saw_finish_reason {
                (Completion::Complete, Termination::TerminalEvent)
            } else {
                (Completion::Incomplete, Termination::MissingFinishReason)
            }),
            _ => None,
        };
        if self.protocol == Protocol::Chat && finish_reason.is_some_and(|f| !f.is_empty()) {
            self.saw_finish_reason = true;
        }
        self.terminal = t;
    }

    /// Final `(completion, termination)`. A terminal event seen earlier wins over the end reason.
    pub fn on_end(&mut self, reason: Termination) -> (Completion, Termination) {
        if let Some(r) = self.ended { return r; }
        let reason = if reason.is_end_reason() { reason } else { Termination::ParseError };
        let r = self.terminal.unwrap_or(match reason {
            Termination::ClientDisconnect => (Completion::ClientGone, reason),
            Termination::PolicyBlock => (Completion::Blocked, reason),
            Termination::UpstreamError => (Completion::Failed, reason),
            _ => (Completion::Incomplete, reason),
        });
        self.ended = Some(r);
        r
    }
}

/// D10 usage confidence for a stream (`estimated` is set elsewhere): `measured` | `partial` | `missing`.
pub fn usage_basis_for(completion: Completion, saw_usage: bool) -> &'static str {
    match (completion, saw_usage) {
        (_, false) => "missing",
        (Completion::Complete, true) => "measured",
        (_, true) => "partial",
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use Completion::*;
    use Termination as T;

    fn run(p: Protocol, events: &[(&str, Option<&str>)], end: Termination) -> (Completion, Termination) {
        let mut t = Tracker::new(p);
        for (e, f) in events { t.on_event(e, *f); }
        t.on_end(end)
    }

    #[test]
    fn completion_anthropic() {
        let a = Protocol::Anthropic;
        assert_eq!(run(a, &[("message_start", None), ("message_stop", None)], T::Eof), (Complete, T::TerminalEvent));
        assert_eq!(run(a, &[("message_start", None), ("content_block_delta", None)], T::Eof), (Incomplete, T::Eof));
        assert_eq!(run(a, &[("message_start", None), ("error", None)], T::Eof), (Failed, T::UpstreamError));
        assert_eq!(run(a, &[], T::Eof), (Incomplete, T::Eof));
    }

    #[test]
    fn completion_responses() {
        let r = Protocol::Responses;
        assert_eq!(run(r, &[("response.created", None), ("response.completed", None)], T::Eof), (Complete, T::TerminalEvent));
        assert_eq!(run(r, &[("response.incomplete", None)], T::Eof), (Incomplete, T::ProviderIncomplete));
        assert_eq!(run(r, &[("response.failed", None)], T::Eof), (Failed, T::UpstreamError));
        assert_eq!(run(r, &[("response.output_text.delta", None)], T::Eof), (Incomplete, T::Eof));
    }

    #[test]
    fn completion_chat() {
        let c = Protocol::Chat;
        assert_eq!(run(c, &[("chunk", None), ("chunk", Some("stop")), ("[DONE]", None)], T::Eof), (Complete, T::TerminalEvent));
        assert_eq!(run(c, &[("chunk", None), ("[DONE]", None)], T::Eof), (Incomplete, T::MissingFinishReason));
        assert_eq!(run(c, &[("chunk", Some("")), ("[DONE]", None)], T::Eof), (Incomplete, T::MissingFinishReason));
        assert_eq!(run(c, &[("chunk", Some("stop"))], T::Eof), (Incomplete, T::Eof));
    }

    #[test]
    fn completion_end_reasons() {
        let a = Protocol::Anthropic;
        assert_eq!(run(a, &[("message_start", None)], T::ClientDisconnect), (ClientGone, T::ClientDisconnect));
        assert_eq!(run(a, &[("message_stop", None)], T::ClientDisconnect), (Complete, T::TerminalEvent));
        assert_eq!(run(a, &[("message_start", None)], T::IdleTimeout), (Incomplete, T::IdleTimeout));
        assert_eq!(run(a, &[], T::Deadline), (Incomplete, T::Deadline));
        assert_eq!(run(a, &[], T::PolicyBlock), (Blocked, T::PolicyBlock));
        assert_eq!(run(a, &[], T::ParseError), (Incomplete, T::ParseError));
        assert_eq!(run(a, &[], T::UpstreamError), (Failed, T::UpstreamError));
    }

    #[test]
    fn completion_events_after_terminal_ignored_and_on_end_idempotent() {
        let mut t = Tracker::new(Protocol::Anthropic);
        t.on_event("message_stop", None);
        t.on_event("error", None);
        assert_eq!(t.on_end(T::Eof), (Complete, T::TerminalEvent));
        assert_eq!(t.on_end(T::ClientDisconnect), (Complete, T::TerminalEvent));
        let mut u = Tracker::new(Protocol::Responses);
        assert_eq!(u.on_end(T::Deadline), (Incomplete, T::Deadline));
        u.on_event("response.completed", None);
        assert_eq!(u.on_end(T::Eof), (Incomplete, T::Deadline));
        let mut c = Tracker::new(Protocol::Chat);
        c.on_event("[DONE]", None);
        c.on_event("chunk", Some("stop"));
        c.on_event("[DONE]", None);
        assert_eq!(c.on_end(T::Eof), (Incomplete, T::MissingFinishReason));
    }

    #[test]
    fn completion_strings_round_trip() {
        for t in Termination::ALL { assert_eq!(Termination::parse(t.as_str()), Some(t)); }
        assert_eq!(Termination::parse("nope"), None);
        assert_eq!(Protocol::parse("chat"), Some(Protocol::Chat));
        assert_eq!(Protocol::parse(""), None);
        assert_eq!([Complete, Incomplete, Failed, Blocked, ClientGone].map(Completion::as_str),
                   ["complete", "incomplete", "failed", "blocked", "client_gone"]);
    }

    #[test]
    fn completion_result_only_words_are_not_end_reasons() {
        for w in ["terminal_event", "missing_finish_reason"] {
            let t = Termination::parse(w).unwrap();
            assert_eq!(t.as_str(), w);
            assert!(!t.is_end_reason());
            for p in [Protocol::Anthropic, Protocol::Responses, Protocol::Chat] {
                assert_eq!(Tracker::new(p).on_end(t), (Incomplete, T::ParseError));
            }
        }
        assert_eq!(run(Protocol::Anthropic, &[("message_stop", None)], T::TerminalEvent), (Complete, T::TerminalEvent));
        assert_eq!(run(Protocol::Chat, &[("[DONE]", None)], T::Eof), (Incomplete, T::MissingFinishReason));
    }

    #[test]
    fn completion_usage_basis_table() {
        assert_eq!(usage_basis_for(Complete, true), "measured");
        for c in [Incomplete, Failed, ClientGone, Blocked] { assert_eq!(usage_basis_for(c, true), "partial"); }
        for c in [Complete, Incomplete, Failed, Blocked, ClientGone] { assert_eq!(usage_basis_for(c, false), "missing"); }
    }

    type Run = fn(Protocol, &[(&str, Option<&str>)], Termination) -> (Completion, Termination);

    /// Independent, protocol-exact oracle: the FIRST terminal-class event decides; with none, the end reason does.
    fn oracle(p: Protocol, events: &[(&str, Option<&str>)], end: Termination) -> (Completion, Termination) {
        let mut finish = false;
        for (e, f) in events {
            let hit = match (p, *e) {
                (Protocol::Anthropic, "message_stop") | (Protocol::Responses, "response.completed") => Some((Complete, T::TerminalEvent)),
                (Protocol::Anthropic, "error") | (Protocol::Responses, "response.failed" | "error") => Some((Failed, T::UpstreamError)),
                (Protocol::Responses, "response.incomplete") => Some((Incomplete, T::ProviderIncomplete)),
                (Protocol::Chat, "[DONE]") => Some(if finish { (Complete, T::TerminalEvent) } else { (Incomplete, T::MissingFinishReason) }),
                _ => None,
            };
            if let Some(h) = hit { return h; }
            if p == Protocol::Chat && f.is_some_and(|x| !x.is_empty()) { finish = true; }
        }
        match end {
            T::TerminalEvent | T::MissingFinishReason => (Incomplete, T::ParseError),
            T::ClientDisconnect => (ClientGone, end),
            T::PolicyBlock => (Blocked, end),
            T::UpstreamError => (Failed, end),
            _ => (Incomplete, end),
        }
    }

    const EV: [&str; 25] = ["message_start", "message_stop", "message_delta", "ping", "content_block_start",
        "content_block_stop", "content_block_delta", "error", "response.created", "response.in_progress",
        "response.output_text.delta", "response.output_text.done", "response.output_item.done", "response.completed",
        "response.incomplete", "response.failed", "[DONE]", "chunk", "chat.completion.chunk", "", "\u{0}",
        "MESSAGE_STOP", "message_stop ", "[done]", "\u{e9}\u{1f4a5}"];
    const FR: [Option<&str>; 4] = [None, Some("stop"), Some(""), Some("length")];

    /// Count of random sequences on which `run` disagrees with the oracle.
    fn disagreements(run: Run) -> usize {
        let mut seed: u64 = 0x9E37_79B9_7F4A_7C15;
        let mut next = || { seed ^= seed << 13; seed ^= seed >> 7; seed ^= seed << 17; seed };
        let mut bad = 0;
        for i in 0..20_000 {
            let p = [Protocol::Anthropic, Protocol::Responses, Protocol::Chat][i % 3];
            let n = next() % 14;
            let evs: Vec<(&str, Option<&str>)> = (0..n)
                .map(|_| (EV[(next() % EV.len() as u64) as usize], FR[(next() % 4) as usize])).collect();
            let end = Termination::ALL[(next() % Termination::ALL.len() as u64) as usize];
            if run(p, &evs, end) != oracle(p, &evs, end) { bad += 1; }
        }
        bad
    }

    /// The real tracker, also asserting the terminal state never changes and a second on_end is stable.
    fn real(p: Protocol, evs: &[(&str, Option<&str>)], end: Termination) -> (Completion, Termination) {
        let mut t = Tracker::new(p);
        for (e, f) in evs {
            let before = t.terminal;
            t.on_event(e, *f);
            if before.is_some() { assert_eq!(t.terminal, before, "terminal state changed"); }
        }
        let r = t.on_end(end);
        assert_eq!(t.on_end(Termination::Eof), r);
        assert_eq!(t.on_end(Termination::ClientDisconnect), r);
        r
    }

    #[test]
    fn completion_fuzz_matches_protocol_exact_oracle() {
        assert_eq!(disagreements(real), 0);
    }

    #[test]
    fn completion_first_terminal_decides() {
        let r = Protocol::Responses;
        assert_eq!(real(r, &[("response.failed", None), ("response.completed", None)], T::Eof), (Failed, T::UpstreamError));
        assert_eq!(real(r, &[("response.completed", None), ("error", None)], T::Eof), (Complete, T::TerminalEvent));
    }

    // MUTANTS: deliberately wrong reference implementations. Each must be caught by the oracle, proving the fuzz
    // would notice that class of bug in the real tracker.
    fn mutant_message_delta_terminal(p: Protocol, evs: &[(&str, Option<&str>)], end: Termination) -> (Completion, Termination) {
        if p == Protocol::Anthropic && evs.iter().any(|(e, _)| *e == "message_delta") { return (Complete, T::TerminalEvent); }
        real(p, evs, end)
    }
    fn mutant_chat_done_always_complete(p: Protocol, evs: &[(&str, Option<&str>)], end: Termination) -> (Completion, Termination) {
        let r = real(p, evs, end);
        if r == (Incomplete, T::MissingFinishReason) { (Complete, T::TerminalEvent) } else { r }
    }
    fn mutant_last_terminal_wins(p: Protocol, evs: &[(&str, Option<&str>)], end: Termination) -> (Completion, Termination) {
        (0..evs.len()).rev().map(|i| real(p, &evs[i..], end))
            .find(|r| matches!(r.1, T::TerminalEvent | T::UpstreamError | T::ProviderIncomplete | T::MissingFinishReason))
            .unwrap_or_else(|| real(p, evs, end))
    }

    #[test]
    fn completion_mutants_are_caught_by_the_oracle() {
        assert!(disagreements(mutant_message_delta_terminal) > 0);
        assert!(disagreements(mutant_chat_done_always_complete) > 0);
        assert!(disagreements(mutant_last_terminal_wins) > 0);
    }
}
