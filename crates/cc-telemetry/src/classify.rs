//! Tool decision classifier: what happened to each tool call the client just sent back.
//!
//! Reads only the request's newest user turn ([`cc_rules::host::trailing_user_turn`], the walk the guard uses for
//! tool results, here with trailing `system` messages skipped). Each `tool_result` is matched by `tool_use_id` to
//! the `tool_use` in the assistant message before the turn, for the tool name and (Bash) a command class: never
//! arguments. Outcomes: approved, failed, rejected_user, denied_rule, denied_hook, interrupted. A decision text wins
//! over the interrupt marker, which then sets `interrupted`. Patterns are anchored and apply only to error results
//! (`is_error: true`); the turn's interrupt flag is read from the turn's own text blocks, not from result bodies. Patterns are per client and versioned; only wording
//! verified from real sessions is listed (denied_rule / denied_hook stay empty until real samples confirm them, so
//! those results land in `failed` and count as unclassified errors). Reads the body through [`JsonView`], so the
//! Python binding reads the request dicts in place (no JSON copy on the request thread).
use crate::catalog::{COMMAND_VOCAB, GIT_SUBCOMMANDS};
use cc_rules::host::trailing_user_turn;
use cc_rules::{JsonView, Key};
use cc_rules::cache::Kind;
use regex::Regex;
use serde::Serialize;
use std::collections::HashMap;
use std::sync::OnceLock;

/// Outcomes decided by text on the result (a refusal).
pub const DECISION_OUTCOMES: [&str; 3] = ["rejected_user", "denied_rule", "denied_hook"];
/// Longest unclassified result text kept for local capture.
pub const CAPTURE_TEXT_LEN: usize = 400;

/// `client -> [(outcome, regex, since_version)]`. Verified wording only (see the module docs).
pub const PATTERNS: [(&str, &str, &str, &str); 3] = [
    ("claude_code", "rejected_user", r"^The user doesn[’']t want to proceed with this tool use\. The tool use was rejected", "1.0.0"),
    ("claude_code", "interrupted", r"^\[Request interrupted by user for tool use\]", "1.0.0"),
    ("claude_code", "interrupted", r"^\[Request interrupted by user\]", "1.0.0"),
];

/// A compiled pattern table: client -> [(outcome, regex, since)].
pub type Patterns = HashMap<String, Vec<(String, Regex, String)>>;

/// Compiles a pattern table (`[(client, outcome, regex, since)]`). Errors name the bad regex. Every pattern is
/// anchored at the start of the text (always wrapped as `\A(?:...)`, so neither an alternation such as `^a|b` nor
/// a `(?m)` flag can unanchor it): wording quoted mid-text never matches.
pub fn compile_patterns(rows: &[(String, String, String, String)]) -> Result<Patterns, String> {
    let mut out: Patterns = HashMap::new();
    for (client, outcome, rx, since) in rows {
        // The row must compile on its own first: an unbalanced row such as `a)|(b` would otherwise close the
        // wrapper group and escape the anchor.
        Regex::new(rx).map_err(|e| format!("invalid pattern {rx:?}: {e}"))?;
        let anchored = format!(r"\A(?:{rx})");
        let r = Regex::new(&anchored).map_err(|e| format!("invalid pattern {rx:?}: {e}"))?;
        out.entry(client.clone()).or_default().push((outcome.clone(), r, since.clone()));
    }
    Ok(out)
}

/// The shipped table, compiled once.
pub fn default_patterns() -> &'static Patterns {
    static P: OnceLock<Patterns> = OnceLock::new();
    P.get_or_init(|| {
        let rows: Vec<_> = PATTERNS.iter().map(|(c, o, r, s)| (c.to_string(), o.to_string(), r.to_string(), s.to_string())).collect();
        compile_patterns(&rows).expect("shipped patterns compile")
    })
}

fn ver(s: &str) -> Vec<u64> {
    s.split(|c: char| !c.is_ascii_digit()).filter(|p| !p.is_empty()).take(4).filter_map(|p| p.parse().ok()).collect()
}

fn applies(since: &str, version: &str) -> bool {
    version.is_empty() || ver(version) >= ver(since)
}

/// The client's version from its User-Agent (`claude-cli/2.1.291 (external, cli)` -> `2.1.291`), or "".
pub fn client_version(user_agent: &str) -> String {
    static R: OnceLock<Regex> = OnceLock::new();
    let r = R.get_or_init(|| Regex::new(r"(?:claude-cli|codex_cli_rs|codex)/([0-9][0-9A-Za-z.\-+]{0,31})").unwrap());
    r.captures(user_agent).map(|c| c[1].to_string()).unwrap_or_default()
}

/// A Bash command's class: its first token through `COMMAND_VOCAB` (git: + a `GIT_SUBCOMMANDS` entry), else other.
/// Leading `NAME=value` assignments are skipped; paths and `.exe` are stripped; never arguments.
pub fn command_class(command: &str) -> String {
    let tokens: Vec<&str> = command.split(|c: char| c.is_whitespace() || ";&|()".contains(c)).filter(|t| !t.is_empty()).collect();
    let is_assign = |t: &str| {
        t.split_once('=').is_some_and(|(k, _)| {
            !k.is_empty() && k.chars().next().is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
                && k.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
        })
    };
    let mut it = tokens.iter().copied().skip_while(|t| is_assign(t));
    let Some(first) = it.next() else { return "other".into() };
    let mut head = first.trim_matches(|c| c == '"' || c == '\'').rsplit(['\\', '/']).next().unwrap_or("").to_lowercase();
    if let Some(h) = head.strip_suffix(".exe") {
        head = h.to_string();
    }
    let head = match head.as_str() {
        "python3" | "py" => "python".to_string(),
        "pip3" => "pip".to_string(),
        "pwsh" => "powershell".to_string(),
        _ => head,
    };
    if head == "git" {
        let sub = it.find(|t| !t.starts_with('-')).map(str::to_lowercase).unwrap_or_default();
        return if GIT_SUBCOMMANDS.contains(&sub.as_str()) { format!("git {sub}") } else { "git other".into() };
    }
    if COMMAND_VOCAB.contains(&head.as_str()) { head } else { "other".into() }
}

/// One classified tool result.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Decision {
    /// tool_use id (local only; at most 64 characters).
    pub tool_use_id: String,
    /// Raw tool name (local only; at most 128 characters; "unknown" when no tool_use matched).
    pub tool: String,
    /// Bash command class, else "".
    pub command_class: String,
    /// Outcome.
    pub outcome: String,
    /// Refused or failed in a turn the user interrupted.
    pub interrupted: bool,
}

/// The classification of one request.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Classification {
    /// One per tool_result of the newest user turn, in order.
    pub decisions: Vec<Decision>,
    /// Error results no pattern matched (outcome failed).
    pub unclassified_errors: u32,
    /// An interrupt marker anywhere in the newest user turn.
    pub interrupted: bool,
    /// (tool, text) of those results, only when asked for (local capture of new wording).
    pub unclassified: Vec<(String, String)>,
}

/// How much of a text is read: the head of an error result (enough for an anchored pattern and the capture), the
/// head of a turn text block (enough for an interrupt marker). Nothing past it is copied on the request thread.
const SCAN_LEN: usize = CAPTURE_TEXT_LEN;
/// Longest Bash command prefix read for its class (the class needs the first tokens only).
const COMMAND_SCAN_LEN: usize = 1024;

/// The first `n` characters of `s` (a borrowed slice, no copy).
fn head(s: &str, n: usize) -> &str {
    match s.char_indices().nth(n) {
        Some((i, _)) => &s[..i],
        None => s,
    }
}

fn s_of<J: JsonView>(v: Option<J>, n: usize) -> Option<String> {
    v.and_then(|x| match x.kind() {
        Kind::Str(s) => Some(head(&s, n).to_string()),
        _ => None,
    })
}

/// The node is the string `want` (no copy for borrowed views).
fn is_str<J: JsonView>(v: Option<J>, want: &str) -> bool {
    v.is_some_and(|x| matches!(x.kind(), Kind::Str(s) if s == want))
}

fn id_of<J: JsonView>(v: Option<J>) -> String {
    match v {
        None => String::new(),
        Some(x) => match x.kind() {
            Kind::Str(s) => head(&s, 64).to_string(),
            Kind::Null => String::new(),
            _ => head(&x.display(), 64).to_string(),
        },
    }
}

/// The first `n` characters of a content value's text: a string, or the `text` of its `text` blocks joined by
/// newlines (blocks past the first `n` characters are not read).
fn text_head<J: JsonView>(content: Option<J>, n: usize) -> String {
    let Some(c) = content else { return String::new() };
    match c.kind() {
        Kind::Str(s) => head(&s, n).to_string(),
        Kind::Array(len) => {
            let mut out = String::new();
            let mut left = n;
            for b in (0..len).filter_map(|i| c.item(i)) {
                if left == 0 {
                    break;
                }
                if !is_str(b.field(Key::Type), "text") {
                    continue;
                }
                if let Some(t) = b.field(Key::Text) {
                    if let Kind::Str(s) = t.kind() {
                        if !out.is_empty() {
                            out.push('\n');
                            left -= 1;
                        }
                        let h = head(&s, left);
                        left -= h.chars().count();
                        out.push_str(h);
                    }
                }
            }
            out
        }
        _ => String::new(),
    }
}

fn cut(s: &str, n: usize) -> String {
    head(s, n).to_string()
}

/// Classifies the tool results of `body`'s newest user turn for `client` at `version` ("" = every pattern applies).
///
/// Patterns are anchored at the start of the text (leading whitespace ignored) and apply to a result only when it
/// carries a literal `is_error: true`: a successful Read/Grep/cat that quotes the wording stays `approved`. The
/// turn's `interrupted` flag comes from the turn's own text (string content and `text` blocks), never from result
/// bodies. Only the head of each error result is read ([`CAPTURE_TEXT_LEN`] characters); successful results' bodies
/// are not read at all.
pub fn classify<J: JsonView>(body: &J, client: &str, version: &str, patterns: &Patterns, keep_unclassified: bool) -> Classification {
    let mut out = Classification::default();
    let Some(messages) = body.field(Key::Messages) else { return out };
    let turn = trailing_user_turn(&messages, true);
    let pats: Vec<(&str, &Regex)> = patterns
        .get(client)
        .map(|v| v.iter().filter(|(_, _, since)| applies(since, version)).map(|(o, r, _)| (o.as_str(), r)).collect())
        .unwrap_or_default();
    let markers: Vec<&Regex> = pats.iter().filter(|(o, _)| *o == "interrupted").map(|(_, r)| *r).collect();
    let decision_pats: Vec<(&str, &Regex)> = pats.iter().copied().filter(|(o, _)| DECISION_OUTCOMES.contains(o)).collect();
    let marked = |t: &str| markers.iter().any(|r| r.is_match(t.trim_start()));

    let mut results: Vec<J> = Vec::new();
    for m in &turn.messages {
        let Some(content) = m.field(Key::Content) else { continue };
        match content.kind() {
            Kind::Str(s) => out.interrupted |= marked(head(&s, SCAN_LEN)),
            Kind::Array(n) => {
                for b in (0..n).filter_map(|i| content.item(i)) {
                    if is_str(b.field(Key::Type), "tool_result") {
                        results.push(b);
                    } else if is_str(b.field(Key::Type), "text") && !out.interrupted {
                        if let Some(t) = b.field(Key::Text) {
                            if let Kind::Str(s) = t.kind() {
                                out.interrupted |= marked(head(&s, SCAN_LEN));
                            }
                        }
                    }
                }
            }
            _ => {}
        }
    }

    let mut uses: HashMap<String, (String, Option<String>)> = HashMap::new();
    if let Some(prev) = &turn.prev_assistant {
        if let Some(content) = prev.field(Key::Content) {
            content.each_item(&mut |b| {
                if is_str(b.field(Key::Type), "tool_use") {
                    let name = s_of(b.field(Key::Name), 128).unwrap_or_default();
                    let cmd = b.field(Key::Input).and_then(|i| s_of(i.field(Key::Command), COMMAND_SCAN_LEN));
                    uses.insert(id_of(b.field(Key::Id)), (name, cmd));
                }
            });
        }
    }
    for r in &results {
        let tid = id_of(r.field(Key::ToolUseId));
        let (name, cmd) = uses.get(&tid).cloned().unwrap_or_default();
        let tool = if name.is_empty() { "unknown".to_string() } else { name };
        let is_error = r.field(Key::IsError).is_some_and(|e| matches!(e.kind(), Kind::Bool(true)));
        let mut own_marker = false;
        let outcome = if is_error {
            let text = text_head(r.field(Key::Content), SCAN_LEN);
            let t = text.trim_start();
            own_marker = markers.iter().any(|rx| rx.is_match(t));
            match decision_pats.iter().find(|(_, rx)| rx.is_match(t)) {
                Some((o, _)) => o.to_string(),
                None if own_marker => "interrupted".into(),
                None => {
                    out.unclassified_errors += 1;
                    if keep_unclassified {
                        out.unclassified.push((tool.clone(), cut(&text, CAPTURE_TEXT_LEN)));
                    }
                    "failed".into()
                }
            }
        } else {
            "approved".into()
        };
        let interrupted = outcome != "approved" && (out.interrupted || own_marker);
        let command_class = if tool == "Bash" { command_class(cmd.as_deref().unwrap_or("")) } else { String::new() };
        out.decisions.push(Decision { tool_use_id: tid, tool, command_class, outcome, interrupted });
    }
    out
}
