//! Run and session ids, and the conversation key.

use crate::text::{is_py_space, py_strip};
use regex::Regex;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::sync::LazyLock;
use uuid::Uuid;

/// Fixed namespace of fallback run ids. Never change it.
pub const RUN_NAMESPACE: Uuid = Uuid::from_u128(0x2b7f6c1e_4d3a_5e8b_9f10_6c5d4e3b2a19);

const UUID_PAT: &str = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}";
static UUID_FULL: LazyLock<Regex> = LazyLock::new(|| Regex::new(&format!("^{UUID_PAT}$")).expect("static regex"));
static SESSION_IN_USER_ID: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(&format!("_session_({UUID_PAT})")).expect("static regex"));

/// Trimmed, lower-cased UUID text, or `None` when `value` is not a hyphenated UUID.
pub fn canonical_uuid(value: &str) -> Option<String> {
    let v = py_strip(value);
    UUID_FULL.is_match(v).then(|| v.to_ascii_lowercase())
}

/// Claude Code session id: the (already extracted) session header first, then
/// `_session_<uuid>` in `user_id`, then a JSON `user_id` with a `session_id`. Never panics.
pub fn session_id(header: Option<&str>, user_id: Option<&str>) -> Option<String> {
    if let Some(sid) = header.and_then(canonical_uuid) {
        return Some(sid);
    }
    let uid = user_id?;
    if let Some(c) = SESSION_IN_USER_ID.captures(uid) {
        return Some(c[1].to_ascii_lowercase());
    }
    if uid.trim_start_matches(is_py_space).starts_with('{') {
        if let Ok(Value::Object(o)) = serde_json::from_str::<Value>(uid) {
            return o.get("session_id").and_then(Value::as_str).and_then(canonical_uuid);
        }
    }
    None
}

/// uuid5 of the proxy's conversation key under [`RUN_NAMESPACE`].
pub fn fallback_run_id(conv_key: &str) -> String {
    Uuid::new_v5(&RUN_NAMESPACE, format!("conversation:{conv_key}").as_bytes()).to_string()
}

/// The workspace whose runs keep the workspace-free ids (and every id from before workspaces).
pub const DEFAULT_WORKSPACE: &str = "ws_default";

/// Root run id of a session (or, without one, a conversation) in a workspace other than [`DEFAULT_WORKSPACE`]:
/// uuid5 of `workspace:<ws>:session:<sid>` (or `workspace:<ws>:conversation:<conv_key>`) under [`RUN_NAMESPACE`].
pub fn workspace_run_id(workspace: &str, session: &str, conv_key: &str) -> String {
    let name = if session.is_empty() {
        format!("workspace:{workspace}:conversation:{conv_key}")
    } else {
        format!("workspace:{workspace}:session:{session}")
    };
    Uuid::new_v5(&RUN_NAMESPACE, name.as_bytes()).to_string()
}

/// The conversation key of a request under its caller's credential (tm-frameworks G2): a run without a session is
/// keyed by message text, so two applications that send the same opening prompt would share one run. With an
/// application id the key is `app:<application>\x1f<conv_key>`, else with a principal `principal:<principal>\x1f
/// <conv_key>`; with neither (a tokenless local request) the key is unchanged, so every earlier run id stays valid.
/// The workspace is scoped separately ([`workspace_run_id`]); a session's root run id does not read this key.
pub fn credential_conv_key(application: &str, principal: &str, conv_key: &str) -> String {
    if !application.is_empty() {
        format!("app:{application}\u{1f}{conv_key}")
    } else if !principal.is_empty() {
        format!("principal:{principal}\u{1f}{conv_key}")
    } else {
        conv_key.to_string()
    }
}

/// uuid5 of a parent run id and a tool_use id; `None` when the parent is not a UUID.
pub fn child_run_id(parent: &str, tool_use_id: &str) -> Option<String> {
    let p = Uuid::parse_str(parent).ok()?;
    Some(Uuid::new_v5(&p, tool_use_id.as_bytes()).to_string())
}

/// Python's `repr(float)` for a finite float.
fn py_float_repr(f: f64) -> String {
    if f == 0.0 {
        return if f.is_sign_negative() { "-0.0".into() } else { "0.0".into() };
    }
    let sci = format!("{:e}", f.abs());
    let (mant, exp) = sci.split_once('e').expect("exp form");
    let exp: i32 = exp.parse().expect("exp int");
    let digits: String = mant.chars().filter(|c| *c != '.').collect();
    let sign = if f < 0.0 { "-" } else { "" };
    if (-4..16).contains(&exp) {
        let n = digits.len() as i32;
        let body = if exp >= 0 {
            if n <= exp + 1 {
                format!("{}{}.0", digits, "0".repeat((exp + 1 - n) as usize))
            } else {
                format!("{}.{}", &digits[..(exp + 1) as usize], &digits[(exp + 1) as usize..])
            }
        } else {
            format!("0.{}{}", "0".repeat((-exp - 1) as usize), digits)
        };
        format!("{sign}{body}")
    } else {
        let m = if digits.len() > 1 { format!("{}.{}", &digits[..1], &digits[1..]) } else { digits };
        format!("{sign}{m}e{}{:02}", if exp < 0 { '-' } else { '+' }, exp.abs())
    }
}

fn dump_str(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            _ => {
                let mut buf = [0u16; 2];
                for u in c.encode_utf16(&mut buf) {
                    out.push_str(&format!("\\u{u:04x}"));
                }
            }
        }
    }
    out.push('"');
}

fn dump(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                out.push_str(&i.to_string());
            } else if let Some(u) = n.as_u64() {
                out.push_str(&u.to_string());
            } else {
                out.push_str(&py_float_repr(n.as_f64().unwrap_or(0.0)));
            }
        }
        Value::String(s) => dump_str(s, out),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                dump(x, out);
            }
            out.push(']');
        }
        Value::Object(o) => {
            let mut entries: Vec<_> = o.iter().collect();
            entries.sort_by(|a, b| a.0.cmp(b.0));
            out.push('{');
            for (i, (k, x)) in entries.into_iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                dump_str(k, out);
                out.push_str(": ");
                dump(x, out);
            }
            out.push('}');
        }
    }
}

/// Python's `json.dumps(v, sort_keys=True)` (default separators, `ensure_ascii`).
pub fn python_json_dumps(v: &Value) -> String {
    let mut s = String::new();
    dump(v, &mut s);
    s
}

/// Annotations on a content block that only steer the provider's prompt cache, never the content: left out of the
/// conversation key. Claude Code puts `cache_control` on the last message, which in a conversation's first request is
/// the first message, so keeping it would give request 1 a key of its own.
const CACHE_ONLY_FIELDS: [&str; 1] = ["cache_control"];

fn has_cache_annotation(v: &Value) -> bool {
    match v {
        Value::Array(a) => a.iter().any(|b| match b {
            Value::Object(o) => {
                CACHE_ONLY_FIELDS.iter().any(|f| o.contains_key(*f)) || o.get("content").is_some_and(has_cache_annotation)
            }
            _ => false,
        }),
        _ => false,
    }
}

/// `content` (a message's content: a string or a list of blocks) without the cache-only fields of its blocks, nested
/// block lists (a tool_result's `content`) included. Only blocks are touched: a string, or a key inside a block's
/// other fields (a tool input), is content.
fn without_cache_annotations(v: &Value) -> Value {
    match v {
        Value::Array(a) => Value::Array(
            a.iter()
                .map(|b| match b {
                    Value::Object(o) => Value::Object(
                        o.iter()
                            .filter(|(k, _)| !CACHE_ONLY_FIELDS.contains(&k.as_str()))
                            .map(|(k, x)| (k.clone(), if k == "content" { without_cache_annotations(x) } else { x.clone() }))
                            .collect(),
                    ),
                    other => other.clone(),
                })
                .collect(),
        ),
        other => other.clone(),
    }
}

/// The proxy's conversation key: first 16 hex chars of sha256 of the Python-style JSON dump of
/// the first message's content, without its blocks' cache-only annotations (`cache_control`): request 1 of a
/// Claude Code conversation (breakpoint on its first message) and requests 2+ (none there) get the same key.
pub fn conversation_key(first_content: &Value) -> String {
    let dumped = if has_cache_annotation(first_content) {
        python_json_dumps(&without_cache_annotations(first_content))
    } else {
        python_json_dumps(first_content)
    };
    let h = Sha256::digest(dumped.as_bytes());
    let mut s: String = h.iter().map(|b| format!("{b:02x}")).collect();
    s.truncate(16);
    s
}

/// Roles that hold a system prompt in OpenAI-style input (`messages[0]` there is usually the system message).
const SYSTEM_ROLES: [&str; 2] = ["system", "developer"];

/// Index of the message whose content keys a conversation in the runtime path (the in-process interceptor): the
/// first message whose role is not a system role. OpenAI-style input starts with the system message, so keying
/// on `messages[0]` would put every conversation with the same system prompt into one run. `None` when every
/// message is a system message (or there are none). The proxy keeps keying on `messages[0]`
/// ([`conversation_key`] of the first message's content).
pub fn runtime_key_index<I, S>(roles: I) -> Option<usize>
where
    I: IntoIterator<Item = Option<S>>,
    S: AsRef<str>,
{
    roles.into_iter().position(|r| !r.is_some_and(|r| SYSTEM_ROLES.contains(&r.as_ref())))
}

/// The runtime conversation key of a request's `messages`: [`conversation_key`] of the content of the first
/// non-system message (see [`runtime_key_index`]), or of `""` when there is none.
pub fn conversation_key_for_runtime(messages: &[Value]) -> String {
    let roles = messages.iter().map(|m| m.get("role").and_then(Value::as_str));
    let content = runtime_key_index(roles)
        .and_then(|i| messages[i].as_object())
        .map(|o| o.get("content").cloned().unwrap_or_else(|| Value::String(String::new())))
        .unwrap_or_else(|| Value::String(String::new()));
    conversation_key(&content)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn surrogate_pairs_and_escapes() {
        let got = python_json_dumps(&json!("a\u{1F600}\u{e9}\u{7f}\u{1}\""));
        let want = ["\"a", "\\ud83d", "\\ude00", "\\u00e9", "\\u007f", "\\u0001", "\\\"\""].concat();
        assert_eq!(got, want);
    }

    #[test]
    fn keys_sorted_and_separators() {
        assert_eq!(python_json_dumps(&json!({"b": [1, 2.0], "a": null})), r#"{"a": null, "b": [1, 2.0]}"#);
    }

    #[test]
    fn float_repr_matches_python() {
        for (f, s) in [
            (1e-7, "1e-07"),
            (1e22, "1e+22"),
            (1.0, "1.0"),
            (0.1, "0.1"),
            (123456789.125, "123456789.125"),
            (1e16, "1e+16"),
            (1e15, "1000000000000000.0"),
            (0.0001, "0.0001"),
            (-2.5e-5, "-2.5e-05"),
        ] {
            assert_eq!(py_float_repr(f), s);
        }
    }

    #[test]
    fn cache_control_is_not_part_of_the_conversation_key() {
        // Claude Code's request 1 carries the cache breakpoint on the first message (it is also the last one);
        // requests 2+ resend it without. Both must key the same conversation.
        let plain = json!([{"type": "text", "text": "<system-reminder>ctx</system-reminder>"},
                           {"type": "text", "text": "fix the bug"}]);
        let first = json!([{"type": "text", "text": "<system-reminder>ctx</system-reminder>"},
                           {"type": "text", "text": "fix the bug", "cache_control": {"type": "ephemeral"}}]);
        let one_hour = json!([{"type": "text", "text": "<system-reminder>ctx</system-reminder>",
                               "cache_control": {"type": "ephemeral", "ttl": "1h"}},
                              {"type": "text", "text": "fix the bug"}]);
        assert_eq!(conversation_key(&first), conversation_key(&plain));
        assert_eq!(conversation_key(&one_hour), conversation_key(&plain));
        // Nested blocks (a tool_result's content) too.
        let nested = |cc: bool| {
            let mut inner = json!({"type": "text", "text": "out"});
            if cc {
                inner["cache_control"] = json!({"type": "ephemeral"});
            }
            json!([{"type": "tool_result", "tool_use_id": "t", "content": [inner]}])
        };
        assert_eq!(conversation_key(&nested(true)), conversation_key(&nested(false)));
        // Unchanged where there is no annotation (keys of requests 2+ stay what they were).
        assert_eq!(conversation_key(&json!([{"type": "text", "text": "hi"}])), "81afd74418cf0080");
        assert_eq!(conversation_key(&json!([{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}])),
                   "81afd74418cf0080");
        // Text that merely mentions the word is content, and a different text is a different conversation.
        assert_ne!(conversation_key(&json!("cache_control")), conversation_key(&json!("")));
        assert_ne!(conversation_key(&json!([{"type": "text", "text": "hj"}])), "81afd74418cf0080");
        // The runtime key follows.
        let msgs = [json!({"role": "user", "content": first.clone()})];
        assert_eq!(conversation_key_for_runtime(&msgs), conversation_key(&plain));
    }

    #[test]
    fn runtime_key_skips_system_messages() {
        let sys = json!({"role": "system", "content": "You are helpful."});
        let a = conversation_key_for_runtime(&[sys.clone(), json!({"role": "user", "content": "fix the bug"})]);
        let b = conversation_key_for_runtime(&[sys.clone(), json!({"role": "user", "content": "write a poem"})]);
        assert_ne!(a, b, "same system prompt, different first user message: different conversations");
        assert_eq!(a, conversation_key(&json!("fix the bug")));
        // No system message: the same key as the proxy's.
        assert_eq!(conversation_key_for_runtime(&[json!({"role": "user", "content": "hi"})]), conversation_key(&json!("hi")));
        assert_eq!(conversation_key_for_runtime(&[sys]), conversation_key(&json!("")));
        assert_eq!(conversation_key_for_runtime(&[]), conversation_key(&json!("")));
        assert_eq!(runtime_key_index([Some("developer"), None, Some("user")]), Some(1));
    }

    #[test]
    fn credential_conv_key_separates_callers_and_keeps_tokenless_keys() {
        assert_eq!(credential_conv_key("", "", "k"), "k");
        let a = credential_conv_key("app_1", "svc_1", "k");
        let b = credential_conv_key("app_2", "svc_1", "k");
        let p = credential_conv_key("", "svc_1", "k");
        let q = credential_conv_key("", "svc_2", "k");
        assert!(a != b && p != q && a != p && a != "k" && p != "k");
        // An application id that looks like a principal key cannot collide with it.
        assert_ne!(credential_conv_key("x", "", "k"), credential_conv_key("", "x", "k"));
        assert_ne!(fallback_run_id(&a), fallback_run_id(&b));
    }

    #[test]
    fn session_precedence() {
        let a = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01";
        assert_eq!(session_id(Some(&a.to_uppercase()), None).as_deref(), Some(a));
        assert_eq!(session_id(Some("bad"), Some(&format!("u_session_{a}"))).as_deref(), Some(a));
    }
}
