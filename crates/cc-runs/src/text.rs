//! Text helpers: reminder stripping, prompt keys, titles and agent labels.

use crate::redact::redact_secrets;
use sha2::{Digest, Sha256};

const OPEN: &str = "<system-reminder>";
const CLOSE: &str = "</system-reminder>";
/// Maximum characters of a run title.
pub const TITLE_LEN: usize = 400;
/// Maximum characters of an agent name.
pub const AGENT_NAME_LEN: usize = 200;
/// Maximum characters of an agent type.
pub const AGENT_TYPE_LEN: usize = 64;
/// Characters of an agent description handed to the redactor: wide enough that a secret crossing the final
/// 200-char cut is still seen whole, narrow enough to keep the (linear but not free) redaction cheap.
pub const AGENT_NAME_WINDOW: usize = 4 * AGENT_NAME_LEN;

/// Python's `str.isspace` for one char (Rust's White_Space lacks U+001C..U+001F).
pub fn is_py_space(c: char) -> bool {
    c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)
}

/// Python's `str.strip()`.
pub fn py_strip(s: &str) -> &str {
    s.trim_matches(is_py_space)
}

/// Python's `" ".join(s.split())`: whitespace runs collapsed to one space, ends trimmed.
pub fn collapse_ws(s: &str) -> String {
    s.split(is_py_space).filter(|p| !p.is_empty()).collect::<Vec<_>>().join(" ")
}

/// First `n` characters (Python's `s[:n]`).
pub fn take_chars(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

/// Remove `<system-reminder>...</system-reminder>` blocks and trim. An opening tag with no
/// closing tag after it ends the stripping (the rest is kept).
pub fn strip_reminders(text: &str) -> String {
    if !text.contains(OPEN) {
        return py_strip(text).to_string();
    }
    let mut out = String::new();
    let mut i = 0;
    while let Some(s) = text[i..].find(OPEN).map(|p| p + i) {
        let Some(e) = text[s + OPEN.len()..].find(CLOSE).map(|p| p + s + OPEN.len()) else { break };
        out.push_str(&text[i..s]);
        i = e + CLOSE.len();
    }
    out.push_str(&text[i..]);
    py_strip(&out).to_string()
}

/// True when `text` has no content outside reminders (empty after stripping).
pub fn is_reminder_free_text(text: &str) -> bool {
    strip_reminders(text).is_empty()
}

#[cfg(test)]
thread_local! {
    /// Test-only: `prompt_key` calls made by this thread (each test runs on its own thread).
    pub(crate) static PROMPT_KEY_CALLS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// sha256 hex (first 32 chars) of the reminder-stripped text.
pub fn prompt_key(text: &str) -> String {
    #[cfg(test)]
    PROMPT_KEY_CALLS.with(|c| c.set(c.get() + 1));
    let mut s = hex(&Sha256::digest(strip_reminders(text).as_bytes()));
    s.truncate(32);
    s
}

/// Wrapper blocks Claude Code puts in user messages that are not the user's words: dropped with their content.
const DROP_TAGS: &[&str] = &[
    "local-command-caveat",
    "local-command-stdout",
    "local-command-stderr",
    "command-name",
    "command-message",
    "ide_opened_file",
    "ide_selection",
    "ide_diagnostics",
    "task-notification",
];
/// A continued session starts with this summary text; it is not a prompt.
const CONTINUED: &str = "This session is being continued from a previous conversation";
const CROSS_TAG: &str = "cross-session-message";
/// Prefix Claude Code puts before a cross-session message.
const CROSS_PREFIX: &str = "Another Claude session sent a message:";
/// Characters of a cross-session body kept in a title.
const CROSS_BODY_CHARS: usize = 80;
/// Title of a run whose only user text is a continued-session summary.
pub const CONTINUED_TITLE: &str = "Continued session";

/// Byte range (start, end) of the first COMPLETE `<tag ...>...</tag>` block at or after `from`.
fn find_block(text: &str, tag: &str, from: usize) -> Option<(usize, usize)> {
    let (open, close) = (format!("<{tag}"), format!("</{tag}>"));
    let mut i = from;
    while let Some(s) = text[i..].find(&open).map(|p| p + i) {
        // `<tag` must end the tag name (`<command-name>`, `<command-name attr>`), not extend it.
        let next = text[s + open.len()..].chars().next();
        if matches!(next, Some('>' | ' ' | '\n' | '/')) {
            if let Some(e) = text[s..].find(&close) {
                return Some((s, s + e + close.len()));
            }
            return None; // unclosed: it is prose, nothing after it is a block either
        }
        i = s + open.len();
    }
    None
}

/// True when `text` holds a complete block of `tag`.
fn has_block(text: &str, tag: &str) -> bool {
    find_block(text, tag, 0).is_some()
}

/// Remove every complete `<tag ...>...</tag>` block. An unclosed tag stays in the text, with everything after it.
fn drop_block(text: &str, tag: &str) -> String {
    let mut out = String::new();
    let mut i = 0;
    while let Some((s, e)) = find_block(text, tag, i) {
        out.push_str(&text[i..s]);
        i = e;
    }
    out.push_str(&text[i..]);
    out
}

/// Inner text of the first `<tag>...</tag>` block ("" when absent).
fn extract_block(text: &str, tag: &str) -> String {
    let (open, close) = (format!("<{tag}>"), format!("</{tag}>"));
    let Some(s) = text.find(&open) else { return String::new() };
    let from = s + open.len();
    text[from..].find(&close).map(|e| text[from..from + e].to_string()).unwrap_or_default()
}

/// Control and format characters (bidi overrides, zero-width marks) and angle brackets: never shown from a body.
fn is_unsafe_char(c: char) -> bool {
    c.is_control()
        || matches!(c, '<' | '>' | '\u{200b}'..='\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2060}'..='\u{2064}' | '\u{2066}'..='\u{2069}' | '\u{feff}')
}

/// A sender name safe to show and store: only `[A-Za-z0-9 ._-]` survive (so no control or format characters,
/// bidi overrides or markup), whitespace collapsed, secrets redacted, at most 64 characters.
pub fn sanitize_sender(raw: &str) -> String {
    let kept: String = raw.chars().filter(|c| c.is_ascii_alphanumeric() || matches!(c, ' ' | '.' | '_' | '-')).collect();
    take_chars(&redact_secrets(&collapse_ws(&take_chars(&kept, 256))), 64)
}

/// (body, `from` attribute, the text around the block without the "Another Claude session sent a message:"
/// prefix) of the first `<cross-session-message ...>` block.
fn take_cross(text: &str) -> Option<(String, String, String)> {
    let s = text.find(&format!("<{CROSS_TAG}"))?;
    let head_end = text[s..].find('>')? + s;
    let head = &text[s..head_end];
    let from = head
        .find("from=")
        .map(|p| {
            let v = &head[p + 5..];
            match v.chars().next() {
                Some(q @ ('"' | '\'')) => v[1..].split(q).next().unwrap_or("").to_string(),
                _ => v.split(|c: char| c.is_whitespace() || c == '>').next().unwrap_or("").to_string(),
            }
        })
        .map(|f| sanitize_sender(&f))
        .unwrap_or_default();
    let close = format!("</{CROSS_TAG}>");
    let (body, after) = match text[head_end + 1..].find(&close) {
        Some(e) => (&text[head_end + 1..head_end + 1 + e], &text[head_end + 1 + e + close.len()..]),
        None => (&text[head_end + 1..], ""),
    };
    let before = text[..s].replace(CROSS_PREFIX, "");
    Some((body.to_string(), from, format!("{before} {after}")))
}

/// The human words of one text piece: wrapper blocks, continued-session summaries and cross-session envelopes
/// are removed; a cross-session message becomes "Message from <from>: <first words of its body>".
fn human_piece(piece: &str) -> String {
    let mut rest = piece.to_string();
    let mut cross = String::new();
    if let Some((body, from, others)) = take_cross(&rest) {
        let body: String = take_chars(&body, AGENT_NAME_WINDOW).chars().filter(|c| !is_unsafe_char(*c)).collect();
        let body = take_chars(&redact_secrets(&collapse_ws(&body)), CROSS_BODY_CHARS);
        let who = collapse_ws(&from);
        cross = match (who.is_empty(), body.is_empty()) {
            (true, true) => String::new(),
            (true, false) => format!("Message from another session: {body}"),
            (false, true) => format!("Message from {who}"),
            (false, false) => format!("Message from {who}: {body}"),
        };
        rest = others;
    }
    for tag in DROP_TAGS {
        rest = drop_block(&rest, tag);
    }
    // Command arguments are what the user typed after the slash command.
    let args = extract_block(&rest, "command-args");
    let rest = collapse_ws(&drop_block(&rest, "command-args"));
    let rest = if rest.starts_with(CONTINUED) { String::new() } else { rest };
    [cross, args, rest].iter().map(|p| collapse_ws(p)).filter(|p| !p.is_empty()).collect::<Vec<_>>().join(" ")
}

/// True when `text` (a stored title or message) holds no human words: only wrappers or a continued summary.
pub fn is_wrapper_text(text: &str) -> bool {
    let t = py_strip(text);
    !t.is_empty() && human_piece(&strip_reminders(t)).is_empty()
}

/// True when the text starts with a continued-session summary.
pub fn is_continued_summary(text: &str) -> bool {
    strip_reminders(text).trim_start().starts_with(CONTINUED)
}

/// Title of text pieces: wrapper blocks removed, the rest joined with " ", whitespace collapsed, secrets
/// redacted (before truncation, so a cut-off secret cannot slip through), PII redacted in a window of four title
/// lengths, at most 400 chars. Empty when the pieces hold no human words.
pub fn title(texts: &[String]) -> String {
    let human: Vec<String> = texts.iter().map(|t| human_piece(t)).filter(|t| !t.is_empty()).collect();
    let s = redact_secrets(&collapse_ws(&human.join(" ")));
    take_chars(&redact_pii(&take_chars(&s, 4 * TITLE_LEN)), TITLE_LEN)
}

fn client_label(client: &str) -> String {
    let c = client.trim().to_lowercase().replace(['-', '_'], " ");
    match c.as_str() {
        "" | "unknown" => String::new(),
        "claude code" | "claudecode" | "claude" => "Claude Code".to_string(),
        other => other
            .split(' ')
            .filter(|w| !w.is_empty())
            .map(|w| {
                let mut ch = w.chars();
                ch.next().map(|f| f.to_uppercase().collect::<String>() + ch.as_str()).unwrap_or_default()
            })
            .collect::<Vec<_>>()
            .join(" "),
    }
}

/// (month 1-12, day, hour, minute) of a Unix time in UTC.
fn civil(secs: i64) -> (usize, i64, i64, i64) {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let z = days + 719_468;
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (m as usize, d, rem / 3600, rem % 3600 / 60)
}

/// Title for a run with no human text: "<client> session · Oct 14 10:30" (UTC, with the suffix; the UI shows an untitled run in local time).
pub fn fallback_title(client: &str, started_epoch_s: i64) -> String {
    const MONTHS: [&str; 12] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    let (m, d, h, mi) = civil(started_epoch_s);
    let label = client_label(client);
    let who = if label.is_empty() { "Session".to_string() } else { format!("{label} session") };
    format!("{who} \u{b7} {} {d} {h:02}:{mi:02} UTC", MONTHS[m - 1])
}

/// The title a stored run title should have: `None` when it is already good (a real title is never touched),
/// else the replacement. Empty or wrapper-only stored text becomes "Continued session" (a continued-session
/// summary) or the fallback; a stored raw cross-session title becomes "Message from ...". Idempotent.
pub fn repair_title(stored: &str, client: &str, started_epoch_s: i64) -> Option<String> {
    let t = collapse_ws(stored);
    let raw_cross = t.contains(&format!("<{CROSS_TAG}")) || t.starts_with(CROSS_PREFIX);
    if !t.is_empty() && !raw_cross && !is_wrapper_text(&t) {
        return None;
    }
    if raw_cross {
        let again = title(std::slice::from_ref(&t));
        if !again.is_empty() {
            return Some(again);
        }
    }
    Some(if is_continued_summary(&t) { CONTINUED_TITLE.to_string() } else { fallback_title(client, started_epoch_s) })
}

/// Who wrote a prompt: `human` (typed), or machine-made: `agent_message` (another session), `continued` (a
/// continued-session summary), `notification` (system / task notification), `command_output` (local command
/// output), `hook` (hook output), `nudge` ("user hasn't heard from you"); `unknown` when there is no text.
pub const MACHINE_KINDS: &[&str] =
    &["agent_message", "continued", "notification", "command_output", "hook", "nudge"];

/// Known wording of the automated "no news" nudge: the WHOLE piece must be one of these.
const NUDGES: &[&str] = &[
    "the user hasn't heard from you",
    "the user hasn't heard from you in a while",
    "the user has not heard from you",
    "the user has not heard from you in a while",
];

fn piece_kind(piece: &str) -> &'static str {
    if has_block(piece, "user-prompt-submit-hook") {
        return "hook";
    }
    if has_block(piece, "task-notification") || has_block(piece, "system-notification") {
        return "notification";
    }
    if ["local-command-caveat", "local-command-stdout", "local-command-stderr"].iter().any(|t| has_block(piece, t)) {
        return "command_output";
    }
    let whole = collapse_ws(piece).to_lowercase();
    if NUDGES.contains(&whole.trim_end_matches(['.', '!']).trim()) {
        return "nudge";
    }
    if piece.trim_start().starts_with(CONTINUED) {
        return "continued";
    }
    "unknown"
}

/// (kind, sender) of a user message from its text pieces (reminders already stripped). The sender is the
/// `from` name of a cross-session message ("" otherwise); no message text is returned. A message with any human
/// words is `human`, even if wrappers surround them (a typed slash command counts as typed).
pub fn classify_prompt(texts: &[String]) -> (&'static str, String) {
    let mut machine: Option<(&'static str, String)> = None;
    for raw in texts {
        let piece = strip_reminders(raw);
        if piece.is_empty() {
            continue;
        }
        let (cross_from, rest) = match take_cross(&piece) {
            Some((_, from, others)) => (Some(collapse_ws(&from)), others),
            None => (None, piece.clone()),
        };
        if has_block(&piece, "command-name") {
            return ("human", String::new());
        }
        if !human_piece(&rest).is_empty() && !is_machine_text(&rest) {
            return ("human", String::new());
        }
        if let Some(from) = cross_from {
            machine.get_or_insert(("agent_message", sanitize_sender(&from)));
        } else {
            let k = piece_kind(&piece);
            if k != "unknown" {
                machine.get_or_insert((k, String::new()));
            } else if is_machine_text(&rest) {
                machine.get_or_insert(("notification", String::new()));
            }
        }
    }
    machine.unwrap_or(("unknown", String::new()))
}

/// A kind that starts a conversation turn: a prompt from a person (`human`) or from another agent session
/// (`agent_message`). Machine prompts (`notification`, `command_output`, `hook`, `nudge`, `continued`, `unknown`)
/// do not start a turn: they are recorded on their request via `prompt_kind` only.
pub fn is_turn_kind(kind: &str) -> bool {
    matches!(kind, "human" | "agent_message")
}

/// The human turn of a request: `(index, text)` of the last user message with text and no tool_result whose
/// [`classify_prompt`] kind is `human`, where `text` is its reminder-stripped text pieces joined with a newline.
/// `agent_message` (a cross-session message from another agent) is NOT a human turn; it starts a conversation turn
/// of its own (see [`is_turn_kind`]). Machine prompts after the human prompt are skipped, so during a tool loop or
/// after a background-task notification this is still the prompt the person typed. `None` when no message in the
/// history is a human prompt (e.g. a run started by an agent message). The index is into `messages`, so the
/// caller can tell whether the request's last chat message is the human turn itself.
pub fn human_turn(messages: &[crate::view::MessageView]) -> Option<(usize, String)> {
    messages.iter().enumerate().rev().find_map(|(i, m)| {
        if !m.is_user_text() {
            return None;
        }
        let texts = m.stripped_texts();
        (classify_prompt(&texts).0 == "human").then(|| (i, texts.join("\n")))
    })
}

/// The task of a request for compression (BM25) and evaluation (CBE): `(text, kind)`. `text` is the
/// [`human_turn`] text ("" when the history has no human prompt). `kind` says who wrote the instruction the
/// request answers: `subagent` for a subagent run (its prompt is the parent agent's), otherwise the
/// [`classify_prompt`] kind of the latest prompt (`human`, `agent_message`, `notification`, ...), or `none` when
/// the history has no prompt.
pub fn turn_task(messages: &[crate::view::MessageView], is_subagent: bool) -> (String, &'static str) {
    let text = human_turn(messages).map(|(_, t)| t).unwrap_or_default();
    if is_subagent {
        return (text, "subagent");
    }
    let kind = messages.iter().rev().find_map(|m| m.prompt_kind()).map_or("none", |k| k.0);
    (text, kind)
}

/// Text that is machine-made even though it has words (a nudge or a continued summary).
fn is_machine_text(text: &str) -> bool {
    piece_kind(text) != "unknown"
}

/// (origin, sender) of a run: `subagent` for a child run, `agent_message` (with the sender) when its first
/// decisive prompt came from another session, `script` for a client other than Claude Code, `human` when a
/// person typed it, `unknown` until a decisive prompt was seen. `kind`/`sender` come from [`classify_prompt`].
pub fn run_origin(kind: &str, sender: &str, is_subagent: bool, client: &str) -> (&'static str, String) {
    if is_subagent {
        return ("subagent", String::new());
    }
    match kind {
        "agent_message" => ("agent_message", sanitize_sender(sender)),
        "human" => {
            let c = client.trim().to_lowercase().replace('-', "_");
            if matches!(c.as_str(), "" | "unknown" | "claude_code" | "claudecode") {
                ("human", String::new())
            } else {
                ("script", String::new())
            }
        }
        _ => ("unknown", String::new()),
    }
}

/// Why a run's origin stayed `unknown`, from the same inputs as [`run_origin`]: `continued` (a resumed session's
/// summary), `hook` (a hook's text), `notification` (a task or command notice), `nudge` (a bare "continue"), or
/// `no_prompt` (no prompt was seen at all). `""` when the origin is decided (the reason is only for `unknown`).
pub fn run_origin_reason(kind: &str, sender: &str, is_subagent: bool, client: &str) -> &'static str {
    if run_origin(kind, sender, is_subagent, client).0 != "unknown" {
        return "";
    }
    match kind {
        "continued" => "continued",
        "hook" => "hook",
        "notification" | "command_output" => "notification",
        "nudge" => "nudge",
        _ => "no_prompt",
    }
}

/// PII replaced one-way (`[EMAIL_1]`) with the `pii` feature; unchanged without it.
#[cfg(feature = "pii")]
pub fn redact_pii(text: &str) -> String {
    static SCANNER: std::sync::LazyLock<cc_safety::SafetyScanner> = std::sync::LazyLock::new(cc_safety::SafetyScanner::new);
    SCANNER.scan_and_redact_pii(text).0
}

/// PII replaced one-way (`[EMAIL_1]`) with the `pii` feature; unchanged without it.
#[cfg(not(feature = "pii"))]
pub fn redact_pii(text: &str) -> String {
    text.to_string()
}

/// (name, type) of a Task/Agent tool_use input: description (collapsed, redacted, <= 200 chars)
/// and subagent_type (collapsed, <= 64 chars). Empty for a missing value.
pub fn agent_label(description: Option<&str>, subagent_type: Option<&str>) -> (String, String) {
    let name = description
        .map(|d| take_chars(&redact_pii(&redact_secrets(&collapse_ws(&take_chars(d, AGENT_NAME_WINDOW)))), AGENT_NAME_LEN))
        .unwrap_or_default();
    let kind = subagent_type.map(|t| take_chars(&collapse_ws(t), AGENT_TYPE_LEN)).unwrap_or_default();
    (name, kind)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unclosed_reminder_keeps_rest() {
        assert_eq!(strip_reminders("a<system-reminder>x</system-reminder>b<system-reminder>y"), "ab<system-reminder>y");
        assert_eq!(strip_reminders("<system-reminder>unclosed"), "<system-reminder>unclosed");
    }

    #[cfg(feature = "pii")]
    #[test]
    fn titles_and_agent_names_carry_no_pii() {
        let t = title(&["mail alice@example.com about card 4111 1111 1111 1111".to_string()]);
        assert!(!t.contains("alice@example.com") && !t.contains("4111"), "{t}");
        assert!(t.contains("[EMAIL_1]"));
        let (name, _) = agent_label(Some("ask bob@example.org for the logs"), None);
        assert!(!name.contains("bob@example.org"), "{name}");
    }

    #[test]
    fn redaction_happens_before_title_cut() {
        let key = format!("{}{}{}", "AK", "IA", "ABCDEFGHIJKLMNOP");
        let t = title(&[format!("{} {}", "x".repeat(395), key)]);
        assert!(!t.contains("AKIA") && !t.contains("ABCDE"));
        assert_eq!(t.chars().count(), TITLE_LEN);
        assert!(t.ends_with("x [RED"));
    }

    #[test]
    fn agent_name_redaction_window_is_four_name_lengths() {
        assert_eq!(AGENT_NAME_WINDOW, 800);
        let key = format!("{}{}{}", "AK", "IA", "ABCDEFGHIJKLMNOP");
        // A secret ending inside the window is redacted whole, even though it crosses the 200-char cut.
        let inside = format!("{} {key}", "x".repeat(190));
        let (name, _) = agent_label(Some(&inside), None);
        assert_eq!(name.chars().count(), AGENT_NAME_LEN);
        assert!(!name.contains("AKIA") && name.ends_with("x [REDACTED"));
        // Text beyond the window never reaches the redactor: a secret placed after it is cut away unredacted,
        // and a secret straddling the window edge is only partly present (too short to match, so not redacted).
        let beyond = format!("{} {key}", "y".repeat(AGENT_NAME_WINDOW));
        assert_eq!(take_chars(&beyond, AGENT_NAME_WINDOW).matches("AKIA").count(), 0);
        let straddle = format!("{} {key}", "y".repeat(AGENT_NAME_WINDOW - 5));
        let seen = take_chars(&straddle, AGENT_NAME_WINDOW);
        assert!(seen.ends_with(" AKIA") && redact_secrets(&seen) == seen);
        // The redactor itself never sees more than the window, however long the description is.
        let (long, _) = agent_label(Some(&"z".repeat(1_000_000)), None);
        assert_eq!(long.chars().count(), AGENT_NAME_LEN);
        let seen = crate::redact::LAST_REDACT_CHARS.with(|c| c.get());
        assert!(seen > 0 && seen <= AGENT_NAME_WINDOW, "redactor saw {seen} chars");
    }

    fn t(s: &str) -> String {
        title(&[s.to_string()])
    }

    #[test]
    fn wrapper_text_is_not_a_title() {
        assert_eq!(t("<local-command-caveat>Caveat: ran local commands</local-command-caveat>"), "");
        assert_eq!(
            t("<command-name>/clear</command-name><command-message>clear</command-message><command-args></command-args>"),
            ""
        );
        assert_eq!(t("<local-command-stdout>ok</local-command-stdout>"), "");
        assert_eq!(
            t("<command-name>/review</command-name><command-args>fix the flaky test</command-args>"),
            "fix the flaky test"
        );
        assert_eq!(t("<local-command-stdout>x</local-command-stdout> now fix login"), "now fix login");
        // an unclosed reminder survives strip_reminders; only a tag-less text is a title
        assert_eq!(t("<task-notification>done</task-notification>"), "");
    }

    #[test]
    fn continued_session_summary_is_skipped() {
        let summary = "This session is being continued from a previous conversation that ran out of context. Summary: ...";
        assert_eq!(t(summary), "");
        assert_eq!(title(&[summary.to_string(), "add a Runs filter".to_string()]), "add a Runs filter");
        assert!(is_continued_summary(summary));
        assert_eq!(repair_title(summary, "claude_code", 0).as_deref(), Some(CONTINUED_TITLE));
    }

    #[test]
    fn cross_session_message_names_its_sender() {
        let raw = "Another Claude session sent a message: <cross-session-message from=\"planner\" id=\"7\">Please run the migration and report back</cross-session-message>";
        assert_eq!(t(raw), "Message from planner: Please run the migration and report back");
        let long = format!("<cross-session-message from='b'>{}</cross-session-message>", "word ".repeat(60));
        assert!(t(&long).starts_with("Message from b: word word") && t(&long).chars().count() <= 100);
        assert_eq!(t("<cross-session-message>hi</cross-session-message>"), "Message from another session: hi");
    }

    #[test]
    fn nothing_human_gives_empty_and_fallback() {
        assert_eq!(title(&[]), "");
        assert_eq!(t("   "), "");
        assert_eq!(fallback_title("claude_code", 1_791_973_800), "Claude Code session \u{b7} Oct 14 10:30 UTC");
        assert_eq!(fallback_title("", 0), "Session \u{b7} Jan 1 00:00 UTC");
    }

    #[test]
    fn repair_title_is_idempotent_and_leaves_good_titles() {
        assert_eq!(repair_title("fix the bug", "claude_code", 0), None);
        assert_eq!(repair_title("Message from planner: go", "claude_code", 0), None);
        assert_eq!(repair_title("Continued session", "claude_code", 0), None);
        let first = repair_title("", "claude_code", 1_791_973_800).unwrap();
        assert_eq!(first, "Claude Code session \u{b7} Oct 14 10:30 UTC");
        assert_eq!(repair_title(&first, "claude_code", 1_791_973_800), None);
        let raw = "Another Claude session sent a message: <cross-session-message from=\"p\">go on</cross-session-message>";
        assert_eq!(repair_title(raw, "claude_code", 0).as_deref(), Some("Message from p: go on"));
        assert_eq!(
            repair_title("<local-command-stdout>x</local-command-stdout>", "claude_code", 1_791_973_800).unwrap(),
            "Claude Code session \u{b7} Oct 14 10:30 UTC"
        );
    }

    #[test]
    fn cross_session_body_is_redacted() {
        let key = format!("{}{}{}", "AK", "IA", "ABCDEFGHIJKLMNOP");
        let out = t(&format!("<cross-session-message from=\"a\">use {key} now</cross-session-message>"));
        assert!(!out.contains("AKIA"), "{out}");
    }

    fn k(s: &str) -> (&'static str, String) {
        classify_prompt(&[s.to_string()])
    }

    #[test]
    fn every_prompt_kind_is_classified() {
        assert_eq!(k("fix the login bug"), ("human", String::new()));
        assert_eq!(k("<command-name>/review</command-name><command-args>pr 5</command-args>"), ("human", String::new()));
        assert_eq!(
            k("Another Claude session sent a message: <cross-session-message from=\"planner\">go</cross-session-message>"),
            ("agent_message", "planner".to_string())
        );
        assert_eq!(k("This session is being continued from a previous conversation. Summary"), ("continued", String::new()));
        assert_eq!(k("<task-notification>build finished</task-notification>").0, "notification");
        assert_eq!(k("<local-command-stdout>ok</local-command-stdout>").0, "command_output");
        assert_eq!(k("<user-prompt-submit-hook>blocked</user-prompt-submit-hook>").0, "hook");
        assert_eq!(k("The user hasn't heard from you in a while").0, "nudge");
        assert_eq!(classify_prompt(&[]).0, "unknown");
        // human words next to a summary: human
        assert_eq!(
            classify_prompt(&["This session is being continued from a previous conversation".into(), "add a filter".into()]).0,
            "human"
        );
    }

    #[test]
    fn run_origin_rules() {
        assert_eq!(run_origin("human", "", true, "claude_code").0, "subagent");
        assert_eq!(run_origin("human", "", false, "claude_code").0, "human");
        assert_eq!(run_origin("human", "", false, "sdk").0, "script");
        assert_eq!(run_origin("human", "", false, "unknown").0, "human");
        assert_eq!(run_origin("agent_message", "planner", false, "claude_code"), ("agent_message", "planner".to_string()));
        assert_eq!(run_origin("continued", "", false, "claude_code").0, "unknown");
        assert_eq!(run_origin_reason("continued", "", false, "claude_code"), "continued");
        assert_eq!(run_origin_reason("hook", "", false, "claude_code"), "hook");
        assert_eq!(run_origin_reason("notification", "", false, "claude_code"), "notification");
        assert_eq!(run_origin_reason("command_output", "", false, "claude_code"), "notification");
        assert_eq!(run_origin_reason("nudge", "", false, "claude_code"), "nudge");
        assert_eq!(run_origin_reason("", "", false, "claude_code"), "no_prompt");
        assert_eq!(run_origin_reason("none", "", false, "claude_code"), "no_prompt");
        // a decided origin has no reason
        assert_eq!(run_origin_reason("human", "", false, "claude_code"), "");
        assert_eq!(run_origin_reason("hook", "", true, "claude_code"), "");
    }

    #[test]
    fn prose_mentioning_wrapper_tags_is_human_with_its_full_sentence() {
        for s in [
            "fix the parser for <local-command-stdout> tags please",
            "add support for <task-notification> parsing",
            "rename <hook-config> to settings",
            "the user hasn't heard from you message is annoying",
            "explain what <command-name> does",
        ] {
            assert_eq!(k(s), ("human", String::new()), "{s}");
            assert_eq!(t(s), s, "{s}");
        }
    }

    #[test]
    fn sender_is_sanitised_everywhere() {
        let raw = "<cross-session-message from=\"evil\u{7}\u{202e}<b>bob</b>\">hi</cross-session-message>";
        let (kind, who) = k(raw);
        assert_eq!(kind, "agent_message");
        assert_eq!(who, "evilb"); // the tag head ends at the first `>`
        let title = t(raw);
        assert!(title.starts_with("Message from evilb: "), "{title}");
        assert!(!title.chars().any(|c| c.is_control() || c == '\u{202e}' || c == '<'));
        assert_eq!(sanitize_sender(&"a".repeat(100)).len(), 64);
        assert_eq!(run_origin("agent_message", "x\u{7}y<", false, "claude_code").1, "xy");
    }

    #[test]
    fn py_whitespace_includes_separators() {
        assert_eq!(strip_reminders("\x1ctext\x1f"), "text");
    }
}
