//! A tool call's `arguments` string (OpenAI): read as Python's `json.loads` reads it, with key order kept, and
//! written back as `json.dumps(v, separators=(",", ":"), ensure_ascii=False)` writes it. `serde_json` here sorts
//! keys (the workspace does not enable `preserve_order`), so this small parser keeps its own ordered tree.
//!
//! Python differences handled: `NaN`, `Infinity` and `-Infinity` are accepted; a repeated key keeps its first
//! position and its last value; integers keep their digits (`-0` is `0`) and floats are written as Python's `repr`.
//! Text Python would refuse, or would read into a string this crate cannot hold (a lone surrogate), is `None`: the
//! caller then treats the whole string as one opaque slot. Nesting deeper than [`MAX_ARGS_DEPTH`] is refused too.
use crate::path::{dump_str, PathPart};
use std::collections::HashMap;

/// Arguments nested deeper than this are not parsed (the string stays one opaque slot).
pub const MAX_ARGS_DEPTH: usize = 128;

/// Python refuses to read an integer with more digits than this (`sys.get_int_max_str_digits()`).
const MAX_INT_DIGITS: usize = 4300;

/// A parsed `arguments` value, keys in their written order.
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum J {
    Null,
    Bool(bool),
    /// An integer, as its digits (Python ints are unbounded).
    Int(String),
    Float(f64),
    Str(String),
    Arr(Vec<J>),
    Obj(Vec<(String, J)>),
}

struct P<'a> {
    b: &'a [u8],
    i: usize,
}

impl P<'_> {
    fn ws(&mut self) {
        while self.i < self.b.len() && matches!(self.b[self.i], b' ' | b'\t' | b'\n' | b'\r') {
            self.i += 1;
        }
    }

    fn eat(&mut self, lit: &[u8]) -> bool {
        if self.b[self.i..].starts_with(lit) {
            self.i += lit.len();
            true
        } else {
            false
        }
    }

    fn value(&mut self, depth: usize) -> Option<J> {
        if depth > MAX_ARGS_DEPTH {
            return None;
        }
        self.ws();
        match *self.b.get(self.i)? {
            b'{' => {
                self.i += 1;
                let mut items: Vec<(String, J)> = Vec::new();
                // key -> position, so a repeated key is found without a scan (linear in the object's size)
                let mut seen: HashMap<String, usize> = HashMap::new();
                self.ws();
                if self.eat(b"}") {
                    return Some(J::Obj(items));
                }
                loop {
                    self.ws();
                    if self.b.get(self.i) != Some(&b'"') {
                        return None;
                    }
                    let k = self.string()?;
                    self.ws();
                    if !self.eat(b":") {
                        return None;
                    }
                    let v = self.value(depth + 1)?;
                    match seen.get(&k) {
                        Some(&n) => items[n].1 = v,
                        None => {
                            seen.insert(k.clone(), items.len());
                            items.push((k, v));
                        }
                    }
                    self.ws();
                    if self.eat(b",") {
                        continue;
                    }
                    if self.eat(b"}") {
                        return Some(J::Obj(items));
                    }
                    return None;
                }
            }
            b'[' => {
                self.i += 1;
                let mut items = Vec::new();
                self.ws();
                if self.eat(b"]") {
                    return Some(J::Arr(items));
                }
                loop {
                    items.push(self.value(depth + 1)?);
                    self.ws();
                    if self.eat(b",") {
                        continue;
                    }
                    if self.eat(b"]") {
                        return Some(J::Arr(items));
                    }
                    return None;
                }
            }
            b'"' => self.string().map(J::Str),
            b'n' => self.eat(b"null").then_some(J::Null),
            b't' => self.eat(b"true").then_some(J::Bool(true)),
            b'f' => self.eat(b"false").then_some(J::Bool(false)),
            b'N' => self.eat(b"NaN").then_some(J::Float(f64::NAN)),
            b'I' => self.eat(b"Infinity").then_some(J::Float(f64::INFINITY)),
            b'-' if self.b[self.i..].starts_with(b"-Infinity") => {
                self.i += 9;
                Some(J::Float(f64::NEG_INFINITY))
            }
            b'-' | b'0'..=b'9' => self.number(),
            _ => None,
        }
    }

    fn digits(&mut self) -> usize {
        let s = self.i;
        while self.i < self.b.len() && self.b[self.i].is_ascii_digit() {
            self.i += 1;
        }
        self.i - s
    }

    fn number(&mut self) -> Option<J> {
        let start = self.i;
        let neg = self.eat(b"-");
        let int_start = self.i;
        let n = self.digits();
        if n == 0 || (n > 1 && self.b[int_start] == b'0') {
            // Python reads "01" as 0 then refuses the extra data; either way the text is not JSON
            return None;
        }
        let mut float = false;
        if self.b.get(self.i) == Some(&b'.') {
            self.i += 1;
            if self.digits() == 0 {
                return None;
            }
            float = true;
        }
        if matches!(self.b.get(self.i), Some(b'e' | b'E')) {
            self.i += 1;
            if matches!(self.b.get(self.i), Some(b'+' | b'-')) {
                self.i += 1;
            }
            if self.digits() == 0 {
                return None;
            }
            float = true;
        }
        let text = std::str::from_utf8(&self.b[start..self.i]).ok()?;
        if float {
            return text.parse::<f64>().ok().map(J::Float);
        }
        let digits = &self.b[int_start..self.i];
        if digits.len() > MAX_INT_DIGITS {
            return None;
        }
        let d = std::str::from_utf8(digits).ok()?;
        Some(J::Int(if neg && d != "0" { format!("-{d}") } else { d.to_string() }))
    }

    fn hex4(&mut self) -> Option<u32> {
        let h = self.b.get(self.i..self.i + 4)?;
        let s = std::str::from_utf8(h).ok()?;
        if !s.bytes().all(|c| c.is_ascii_hexdigit()) {
            return None;
        }
        self.i += 4;
        u32::from_str_radix(s, 16).ok()
    }

    fn string(&mut self) -> Option<String> {
        self.i += 1; // the opening quote
        let mut out = String::new();
        loop {
            // copy the run of plain bytes up to the next quote, backslash or control byte
            let s = self.i;
            while self.i < self.b.len() && !matches!(self.b[self.i], b'"' | b'\\' | 0..=0x1f) {
                self.i += 1;
            }
            out.push_str(std::str::from_utf8(&self.b[s..self.i]).ok()?);
            match *self.b.get(self.i)? {
                b'"' => {
                    self.i += 1;
                    return Some(out);
                }
                b'\\' => {
                    self.i += 1;
                    let c = *self.b.get(self.i)?;
                    self.i += 1;
                    match c {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{8}'),
                        b'f' => out.push('\u{c}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let hi = self.hex4()?;
                            let cp = if (0xD800..0xDC00).contains(&hi) {
                                // a high surrogate must be followed by an escaped low one (a lone one is refused)
                                if !self.eat(b"\\u") {
                                    return None;
                                }
                                let lo = self.hex4()?;
                                if !(0xDC00..0xE000).contains(&lo) {
                                    return None;
                                }
                                0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)
                            } else if (0xDC00..0xE000).contains(&hi) {
                                return None;
                            } else {
                                hi
                            };
                            out.push(char::from_u32(cp)?);
                        }
                        _ => return None,
                    }
                }
                // a raw control character (Python's strict mode refuses it)
                _ => return None,
            }
        }
    }
}

/// `json.loads(text)`, or `None` when Python would refuse it (or read a lone surrogate).
pub(crate) fn parse(text: &str) -> Option<J> {
    let mut p = P { b: text.as_bytes(), i: 0 };
    let v = p.value(0)?;
    p.ws();
    (p.i == p.b.len()).then_some(v)
}

/// Python's `repr(float)`: the shortest text that reads back, positional for exponents -4..16, else scientific.
pub(crate) fn py_float(f: f64) -> String {
    if f.is_nan() {
        return "NaN".into();
    }
    if f.is_infinite() {
        return if f > 0.0 { "Infinity".into() } else { "-Infinity".into() };
    }
    let s = format!("{f:e}");
    let (mant, exp) = s.split_once('e').unwrap_or((s.as_str(), "0"));
    let exp: i32 = exp.parse().unwrap_or(0);
    let neg = mant.starts_with('-');
    let digits: String = mant.chars().filter(char::is_ascii_digit).collect();
    let mut out = String::from(if neg { "-" } else { "" });
    if (-4..16).contains(&exp) {
        if exp >= 0 {
            let int_len = (exp + 1) as usize;
            if digits.len() <= int_len {
                out.push_str(&digits);
                out.push_str(&"0".repeat(int_len - digits.len()));
                out.push_str(".0");
            } else {
                out.push_str(&digits[..int_len]);
                out.push('.');
                out.push_str(&digits[int_len..]);
            }
        } else {
            out.push_str("0.");
            out.push_str(&"0".repeat((-exp - 1) as usize));
            out.push_str(&digits);
        }
    } else {
        out.push_str(&digits[..1]);
        if digits.len() > 1 {
            out.push('.');
            out.push_str(&digits[1..]);
        }
        out.push_str(&format!("e{}{:02}", if exp < 0 { '-' } else { '+' }, exp.unsigned_abs()));
    }
    out
}

fn dump_into(v: &J, out: &mut String) {
    match v {
        J::Null => out.push_str("null"),
        J::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        J::Int(d) => out.push_str(d),
        J::Float(f) => out.push_str(&py_float(*f)),
        J::Str(s) => dump_str(s, false, out),
        J::Arr(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                dump_into(x, out);
            }
            out.push(']');
        }
        J::Obj(m) => {
            out.push('{');
            for (i, (k, x)) in m.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                dump_str(k, false, out);
                out.push(':');
                dump_into(x, out);
            }
            out.push('}');
        }
    }
}

/// `json.dumps(v, separators=(",", ":"), ensure_ascii=False)`.
pub(crate) fn dump(v: &J) -> String {
    let mut out = String::new();
    dump_into(v, &mut out);
    out
}

/// The paths of every non-empty string value in `v` (the root itself when it is one), in written order.
pub(crate) fn string_paths(v: &J, base: &mut Vec<PathPart>, out: &mut Vec<Vec<PathPart>>) {
    match v {
        J::Str(s) if !s.is_empty() => out.push(base.clone()),
        J::Arr(a) => {
            for (i, x) in a.iter().enumerate() {
                base.push(PathPart::Index(i));
                string_paths(x, base, out);
                base.pop();
            }
        }
        J::Obj(m) => {
            for (k, x) in m {
                base.push(PathPart::Owned(k.clone()));
                string_paths(x, base, out);
                base.pop();
            }
        }
        _ => {}
    }
}

/// A path as a short unique text, to look paths up by (`#3` an index, `.4:name` a key with its length).
pub(crate) fn path_key(path: &[PathPart]) -> String {
    use std::fmt::Write;
    let mut s = String::new();
    for p in path {
        match p.key() {
            None => {
                if let PathPart::Index(i) = p {
                    let _ = write!(s, "#{i}");
                }
            }
            Some(k) => {
                let _ = write!(s, ".{}:{k}", k.len());
            }
        }
    }
    s
}

/// Every string value in `v` by its path's key ([`path_key`]): one walk, so reading many values of one arguments
/// string is linear in its size.
pub(crate) fn strings_by_path(v: &J) -> HashMap<String, &str> {
    fn walk<'a>(v: &'a J, base: &mut Vec<PathPart>, out: &mut HashMap<String, &'a str>) {
        match v {
            J::Str(s) => {
                out.insert(path_key(base), s);
            }
            J::Arr(a) => {
                for (i, x) in a.iter().enumerate() {
                    base.push(PathPart::Index(i));
                    walk(x, base, out);
                    base.pop();
                }
            }
            J::Obj(m) => {
                for (k, x) in m {
                    base.push(PathPart::Owned(k.clone()));
                    walk(x, base, out);
                    base.pop();
                }
            }
            _ => {}
        }
    }
    let mut out = HashMap::new();
    walk(v, &mut Vec::new(), &mut out);
    out
}

/// Writes `edits` (path key -> new text) into the string values of `v` in one walk; returns how many changed.
pub(crate) fn set_strings(v: &mut J, edits: &HashMap<String, &str>) -> usize {
    fn walk(v: &mut J, base: &mut Vec<PathPart>, edits: &HashMap<String, &str>, n: &mut usize) {
        match v {
            J::Str(s) => {
                if let Some(t) = edits.get(&path_key(base)) {
                    if s != t {
                        *s = (*t).to_string();
                        *n += 1;
                    }
                }
            }
            J::Arr(a) => {
                for (i, x) in a.iter_mut().enumerate() {
                    base.push(PathPart::Index(i));
                    walk(x, base, edits, n);
                    base.pop();
                }
            }
            J::Obj(m) => {
                for (k, x) in m.iter_mut() {
                    base.push(PathPart::Owned(k.clone()));
                    walk(x, base, edits, n);
                    base.pop();
                }
            }
            _ => {}
        }
    }
    let mut n = 0;
    walk(v, &mut Vec::new(), edits, &mut n);
    n
}

fn step<'a>(v: &'a J, p: &PathPart) -> Option<&'a J> {
    match (v, p) {
        (J::Arr(a), PathPart::Index(i)) => a.get(*i),
        (J::Obj(m), k) => {
            let k = k.key()?;
            m.iter().find(|(ek, _)| ek == k).map(|(_, x)| x)
        }
        _ => None,
    }
}

fn step_mut<'a>(v: &'a mut J, p: &PathPart) -> Option<&'a mut J> {
    match (v, p) {
        (J::Arr(a), PathPart::Index(i)) => a.get_mut(*i),
        (J::Obj(m), k) => {
            let k = k.key()?;
            m.iter_mut().find(|(ek, _)| ek == k).map(|(_, x)| x)
        }
        _ => None,
    }
}

/// The value at `path`, mutable.
pub(crate) fn get_mut<'a>(v: &'a mut J, path: &[PathPart]) -> Option<&'a mut J> {
    path.iter().try_fold(v, step_mut)
}

/// The value at `inner`.
pub(crate) fn get<'a>(v: &'a J, inner: &[PathPart]) -> Option<&'a J> {
    inner.iter().try_fold(v, step)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rt(s: &str) -> Option<String> {
        parse(s).map(|v| dump(&v))
    }

    #[test]
    fn compact_dump_keeps_key_order() {
        assert_eq!(rt(r#" { "b" : 1 , "a" : [ true , null ] } "#).as_deref(), Some(r#"{"b":1,"a":[true,null]}"#));
        assert_eq!(rt(r#"{"a":1,"b":2,"a":3}"#).as_deref(), Some(r#"{"a":3,"b":2}"#));
        assert_eq!(rt(r#""\u00e9\ud83d\ude00\/""#).as_deref(), Some("\"é😀/\""));
    }

    #[test]
    fn numbers_print_as_python_does() {
        let cases = [
            ("-0", "0"),
            ("10", "10"),
            ("1.50", "1.5"),
            ("1E5", "100000.0"),
            ("1e16", "1e+16"),
            ("1e15", "1000000000000000.0"),
            ("0.0001", "0.0001"),
            ("0.00001", "1e-05"),
            ("-0.0", "-0.0"),
            ("1.5e300", "1.5e+300"),
            ("1e400", "Infinity"),
            ("123456789012345678901234567890", "123456789012345678901234567890"),
            ("NaN", "NaN"),
            ("-Infinity", "-Infinity"),
            ("2.5e-7", "2.5e-07"),
            ("123.456", "123.456"),
        ];
        for (i, o) in cases {
            assert_eq!(rt(i).as_deref(), Some(o), "{i}");
        }
    }

    #[test]
    fn refusals() {
        for bad in [
            "", "{", "[1,]", "{\"a\" 1}", "01", "1.", "1e", "\"\\ud800\"", "\"\\udc00\"", "\"a\nb\"", "\"\\x\"",
            "nul", "{} x", "{'a':1}", "-", "+1", ".5",
        ] {
            assert_eq!(parse(bad), None, "{bad:?}");
        }
        let deep = "[".repeat(MAX_ARGS_DEPTH + 2) + &"]".repeat(MAX_ARGS_DEPTH + 2);
        assert_eq!(parse(&deep), None);
        let ok = "[".repeat(MAX_ARGS_DEPTH) + &"]".repeat(MAX_ARGS_DEPTH);
        assert!(parse(&ok).is_some());
        assert_eq!(parse(&"9".repeat(MAX_INT_DIGITS + 1)), None);
    }
}
