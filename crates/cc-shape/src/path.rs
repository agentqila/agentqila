//! Paths into a JSON body (object keys and array indexes), the walk over every string value below a node, and
//! Python's `json.dumps` with its default separators. Moved unchanged from `cc-embed::runtime::shape`.
use serde_json::{Map, Value};

/// Nesting deeper than this is not walked by [`string_slots`]. A body parsed by `serde_json` never reaches it (its
/// parser stops at 128 levels, counted from the body root); a value built in memory cannot make the walk overflow
/// the stack.
pub const MAX_DEPTH: usize = 128;

/// A step of a path: an object key (static or owned) or an array index.
#[derive(Clone, Debug)]
pub enum PathPart {
    /// An object key known at compile time.
    Key(&'static str),
    /// An array index.
    Index(usize),
    /// An object key read from the body.
    Owned(String),
}

impl PathPart {
    /// The key this step names, if it is an object key.
    pub fn key(&self) -> Option<&str> {
        match self {
            PathPart::Key(k) => Some(k),
            PathPart::Owned(k) => Some(k),
            PathPart::Index(_) => None,
        }
    }
}

impl PartialEq for PathPart {
    /// Keys compare by their text (a static and an owned key with the same text are equal).
    fn eq(&self, other: &Self) -> bool {
        match (self, other) {
            (PathPart::Index(a), PathPart::Index(b)) => a == b,
            (PathPart::Index(_), _) | (_, PathPart::Index(_)) => false,
            (a, b) => a.key() == b.key(),
        }
    }
}

impl Eq for PathPart {}

/// A path as JSON: keys as strings, indexes as numbers.
pub fn path_to_json(path: &[PathPart]) -> Value {
    Value::Array(
        path.iter()
            .map(|p| match p {
                PathPart::Index(i) => Value::from(*i),
                PathPart::Key(k) => Value::String((*k).to_string()),
                PathPart::Owned(k) => Value::String(k.clone()),
            })
            .collect(),
    )
}

/// A path from JSON (strings and non-negative integers); `None` for anything else.
pub fn path_from_json(v: &Value) -> Option<Vec<PathPart>> {
    v.as_array()?
        .iter()
        .map(|p| match p {
            Value::String(s) => Some(PathPart::Owned(s.clone())),
            Value::Number(n) => n.as_u64().and_then(|i| usize::try_from(i).ok()).map(PathPart::Index),
            _ => None,
        })
        .collect()
}

/// The value at `path`.
pub fn at<'a>(v: &'a Value, path: &[PathPart]) -> Option<&'a Value> {
    path.iter().try_fold(v, |cur, p| match p {
        PathPart::Key(k) => cur.get(*k),
        PathPart::Owned(k) => cur.get(k.as_str()),
        PathPart::Index(i) => cur.get(*i),
    })
}

/// The value at `path`, mutable.
pub fn at_mut<'a>(v: &'a mut Value, path: &[PathPart]) -> Option<&'a mut Value> {
    path.iter().try_fold(v, |cur, p| match p {
        PathPart::Key(k) => cur.get_mut(*k),
        PathPart::Owned(k) => cur.get_mut(k.as_str()),
        PathPart::Index(i) => cur.get_mut(*i),
    })
}

/// Every string value inside a JSON object or array (`_json_string_slots`), as paths below `base`, in the value's
/// order. Nesting below [`MAX_DEPTH`] is not walked.
pub fn string_slots(v: &Value, base: &[PathPart], out: &mut Vec<Vec<PathPart>>) {
    walk(v, base, out, 0);
}

fn walk(v: &Value, base: &[PathPart], out: &mut Vec<Vec<PathPart>>, depth: usize) {
    if depth >= MAX_DEPTH {
        return;
    }
    let mut visit = |p: Vec<PathPart>, x: &Value| match x {
        Value::String(_) => out.push(p),
        Value::Object(_) | Value::Array(_) => walk(x, &p, out, depth + 1),
        _ => {}
    };
    match v {
        Value::Object(m) => {
            for (k, x) in m {
                let mut p = base.to_vec();
                p.push(PathPart::Owned(k.clone()));
                visit(p, x);
            }
        }
        Value::Array(a) => {
            for (i, x) in a.iter().enumerate() {
                let mut p = base.to_vec();
                p.push(PathPart::Index(i));
                visit(p, x);
            }
        }
        _ => {}
    }
}

/// Python's `json.dumps(v, ensure_ascii=...)` with its default separators (`, ` and `: `): the text the proxy writes
/// when it rewrites a reply or an event. Keys come in this crate's map order (sorted), so only a parse of the text,
/// never its bytes, equals the proxy's.
pub fn py_dumps(v: &Value, ensure_ascii: bool) -> String {
    let mut out = String::new();
    dump(v, ensure_ascii, &mut out);
    out
}

/// Python's `json.dumps` string escaping (`ensure_ascii` escapes everything above `~` as `\uXXXX`, in UTF-16 units).
pub(crate) fn dump_str(s: &str, ensure_ascii: bool, out: &mut String) {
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
            c if (c as u32) < 0x20 || (ensure_ascii && (c as u32) > 0x7e) => {
                let mut buf = [0u16; 2];
                for unit in c.encode_utf16(&mut buf) {
                    out.push_str(&format!("\\u{unit:04x}"));
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn dump_map(m: &Map<String, Value>, ensure_ascii: bool, out: &mut String) {
    out.push('{');
    for (i, (k, x)) in m.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        dump_str(k, ensure_ascii, out);
        out.push_str(": ");
        dump(x, ensure_ascii, out);
    }
    out.push('}');
}

fn dump(v: &Value, ensure_ascii: bool, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => out.push_str(&n.to_string()),
        Value::String(s) => dump_str(s, ensure_ascii, out),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                dump(x, ensure_ascii, out);
            }
            out.push(']');
        }
        Value::Object(m) => dump_map(m, ensure_ascii, out),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn paths_round_trip_through_json() {
        let p = vec![PathPart::Key("messages"), PathPart::Index(2), PathPart::Owned("content".into())];
        let j = path_to_json(&p);
        assert_eq!(j, json!(["messages", 2, "content"]));
        assert_eq!(path_from_json(&j), Some(p));
        assert_eq!(path_from_json(&json!(["a", -1])), None);
        assert_eq!(path_from_json(&json!("a")), None);
    }

    #[test]
    fn string_slots_stop_at_the_depth_cap() {
        let mut v = json!("s");
        for _ in 0..(MAX_DEPTH + 10) {
            v = Value::Array(vec![v]);
        }
        let mut out = Vec::new();
        string_slots(&v, &[], &mut out);
        assert!(out.is_empty());
        // keep the drop shallow enough for the test thread
        let mut cur = v;
        while let Value::Array(mut a) = cur {
            cur = a.pop().unwrap_or(Value::Null);
        }
    }

    #[test]
    fn py_dumps_matches_python_separators_and_escapes() {
        assert_eq!(py_dumps(&json!({"a": [1, "é\n"]}), true), "{\"a\": [1, \"\\u00e9\\n\"]}");
        assert_eq!(py_dumps(&json!({"a": [1, "é"]}), false), "{\"a\": [1, \"é\"]}");
    }
}
