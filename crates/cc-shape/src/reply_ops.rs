//! Whole-reply operations of the Responses family that are not slot walks (R4 Task 5): the notice that replaces an
//! output item the walker does not know (RA20) and the re-basing of `output_text.annotations` after a reply's text
//! changed (RA21). Both hosts (the proxy through the Python binding, the embedded runtime directly) call these.
//!
//! Annotation index unit: Unicode code points (Python `str` positions), the end exclusive. The provider documents
//! `start_index` / `end_index` as "characters" without naming the unit; code points is the reading that matches
//! slicing the text in Python (see the spec's Decisions).
use crate::path::PathPart;
use serde_json::{json, Value};

/// The message item that stands in for an output item of an unknown type (RA20), the shape the tool gate uses for a
/// withheld call. `kind` is the sanitised type name.
pub fn notice_item(kind: &str) -> Value {
    let text = format!("[cc: output item \"{kind}\" withheld: not governed]");
    json!({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": []}]})
}

/// `(output index, notice item)` for every output item the reply walker does not know (RA20), in output order.
pub fn unknown_item_replacements(reply: &Value) -> Vec<(usize, Value)> {
    crate::responses::unknown_output_items(reply).into_iter().map(|(i, kind)| (i, notice_item(&kind))).collect()
}

/// Largest edit distance (inserted plus deleted characters) the aligner follows; beyond it the part's annotations
/// are dropped (a citation is never pointed at the wrong words).
const MAX_EDIT: usize = 1000;

/// Equal runs `(old start, new start, length)` of two texts, in order; `None` when they differ by more than
/// [`MAX_EDIT`].
fn equal_runs(a: &[char], b: &[char]) -> Option<Vec<(usize, usize, usize)>> {
    let pre = a.iter().zip(b).take_while(|(x, y)| x == y).count();
    let (a2, b2) = (&a[pre..], &b[pre..]);
    let suf = a2.iter().rev().zip(b2.iter().rev()).take_while(|(x, y)| x == y).count();
    let (a3, b3) = (&a2[..a2.len() - suf], &b2[..b2.len() - suf]);
    let mut runs = Vec::new();
    if pre > 0 {
        runs.push((0, 0, pre));
    }
    for (x, y, l) in myers(a3, b3)? {
        runs.push((x + pre, y + pre, l));
    }
    if suf > 0 {
        runs.push((a.len() - suf, b.len() - suf, suf));
    }
    Some(runs)
}

fn myers(a: &[char], b: &[char]) -> Option<Vec<(usize, usize, usize)>> {
    let (n, m) = (a.len() as isize, b.len() as isize);
    if n == 0 || m == 0 {
        return Some(Vec::new());
    }
    let dmax = ((n + m) as usize).min(MAX_EDIT) as isize;
    let off = dmax + 1;
    let idx = |k: isize| (k + off) as usize;
    let mut v = vec![0isize; (2 * dmax + 3) as usize];
    let mut trace: Vec<Vec<isize>> = Vec::new();
    for d in 0..=dmax {
        trace.push(v.clone());
        let mut k = -d;
        while k <= d {
            let mut x = if k == -d || (k != d && v[idx(k - 1)] < v[idx(k + 1)]) { v[idx(k + 1)] } else { v[idx(k - 1)] + 1 };
            let mut y = x - k;
            while x < n && y < m && a[x as usize] == b[y as usize] {
                x += 1;
                y += 1;
            }
            v[idx(k)] = x;
            if x >= n && y >= m {
                return Some(backtrack(&trace, d, n, m, off));
            }
            k += 2;
        }
    }
    None
}

fn backtrack(trace: &[Vec<isize>], last: isize, n: isize, m: isize, off: isize) -> Vec<(usize, usize, usize)> {
    let idx = |k: isize| (k + off) as usize;
    let (mut x, mut y) = (n, m);
    let mut runs = Vec::new();
    for d in (0..=last).rev() {
        let v = &trace[d as usize];
        let k = x - y;
        let prev_k = if k == -d || (k != d && v[idx(k - 1)] < v[idx(k + 1)]) { k + 1 } else { k - 1 };
        let (px, py) = (v[idx(prev_k)], v[idx(prev_k)] - prev_k);
        let (mx, my) = if d == 0 {
            (0, 0)
        } else if prev_k == k + 1 {
            (px, py + 1)
        } else {
            (px + 1, py)
        };
        if x > mx {
            runs.push((mx as usize, my as usize, (x - mx) as usize));
        }
        x = px;
        y = py;
    }
    runs.reverse();
    runs
}

/// Where the old text's characters went: `new_of[i]` for a kept character; `gaps` are the changed regions
/// `(old start, old end, new start, new end)`.
struct Alignment {
    new_of: Vec<Option<usize>>,
    gaps: Vec<(usize, usize, usize, usize)>,
    new_len: usize,
}

fn align(old: &[char], new: &[char]) -> Option<Alignment> {
    let runs = equal_runs(old, new)?;
    let mut new_of = vec![None; old.len()];
    let mut gaps = Vec::new();
    let (mut a, mut b) = (0, 0);
    for (x, y, l) in runs {
        if x > a || y > b {
            gaps.push((a, x, b, y));
        }
        for i in 0..l {
            new_of[x + i] = Some(y + i);
        }
        a = x + l;
        b = y + l;
    }
    if a < old.len() || b < new.len() {
        gaps.push((a, old.len(), b, new.len()));
    }
    Some(Alignment { new_of, gaps, new_len: new.len() })
}

impl Alignment {
    /// The new position of a boundary before old character `s`; `None` when it falls inside a changed region.
    fn start_of(&self, s: usize) -> Option<usize> {
        if s >= self.new_of.len() {
            return None;
        }
        if let Some(n) = self.new_of[s] {
            return Some(n);
        }
        self.gaps.iter().find(|g| g.0 == s && g.1 > g.0).map(|g| g.2)
    }

    /// The new position after old character `e - 1`; `None` when it falls inside a changed region.
    fn end_of(&self, e: usize) -> Option<usize> {
        if e == 0 || e > self.new_of.len() {
            return None;
        }
        if let Some(n) = self.new_of[e - 1] {
            return Some(n + 1);
        }
        self.gaps.iter().find(|g| g.1 == e && g.1 > g.0).map(|g| g.3)
    }

    fn kept_in(&self, s: usize, e: usize) -> bool {
        self.new_of[s..e].iter().any(Option::is_some)
    }

    /// One annotation re-based; `None` drops it (it overlaps text that was replaced or withheld, or its indices are
    /// not integers).
    fn rebase(&self, ann: &Value) -> Option<Value> {
        let mut out = ann.clone();
        let o = out.as_object_mut()?;
        if o.contains_key("start_index") || o.contains_key("end_index") {
            let s = ann.get("start_index").and_then(Value::as_u64)? as usize;
            let e = ann.get("end_index").and_then(Value::as_u64)? as usize;
            if s >= e || e > self.new_of.len() || !self.kept_in(s, e) {
                return None;
            }
            o.insert("start_index".into(), json!(self.start_of(s)?));
            o.insert("end_index".into(), json!(self.end_of(e)?));
        } else if let Some(i) = ann.get("index") {
            let i = i.as_u64()? as usize;
            let n = if i == self.new_of.len() { self.new_len } else { self.start_of(i)? };
            o.insert("index".into(), json!(n));
        }
        Some(out)
    }
}

fn output_texts(reply: &Value) -> Vec<(Vec<PathPart>, &Value)> {
    let mut out = Vec::new();
    for (i, it) in reply.get("output").and_then(Value::as_array).into_iter().flatten().enumerate() {
        if it.get("type").and_then(Value::as_str) != Some("message") {
            continue;
        }
        for (j, p) in it.get("content").and_then(Value::as_array).into_iter().flatten().enumerate() {
            if p.get("type").and_then(Value::as_str) == Some("output_text") {
                out.push((vec![PathPart::Key("output"), PathPart::Index(i), PathPart::Key("content"), PathPart::Index(j)], p));
            }
        }
    }
    out
}

/// The `output_text` parts of `after` whose text differs from the same part of `before` and that carry annotations:
/// each part's path, old text, new text and annotations. `f` answers the annotations to keep; `after` is updated and
/// the path of every part handled is returned.
fn update_annotations(before: &Value, after: &mut Value, f: impl Fn(&str, &str, &[Value]) -> Vec<Value>) -> Vec<Vec<PathPart>> {
    let old = output_texts(before);
    let mut updates: Vec<(Vec<PathPart>, Vec<Value>)> = Vec::new();
    for (path, new_part) in output_texts(after) {
        let Some((_, old_part)) = old.iter().find(|(p, _)| *p == path) else { continue };
        let (Some(t0), Some(t1)) = (old_part.get("text").and_then(Value::as_str), new_part.get("text").and_then(Value::as_str)) else {
            continue;
        };
        match new_part.get("annotations").and_then(Value::as_array) {
            Some(a) if !a.is_empty() && t0 != t1 => updates.push((path, f(t0, t1, a))),
            _ => {}
        }
    }
    let mut changed = Vec::new();
    for (path, kept) in updates {
        if let Some(Value::Object(o)) = crate::path::at_mut(after, &path) {
            o.insert("annotations".into(), Value::Array(kept));
            changed.push(path);
        }
    }
    changed
}

/// Re-bases the `annotations` of every `output_text` part of `after` whose text differs from the same part of
/// `before` by restoration (RA21): an annotation follows its text through every restored value before it, is kept
/// when it lies on unchanged text or around a restored value, and is dropped when its range was replaced (or the
/// texts differ by more than the aligner follows, or an index is not an integer). Returns the path of each part
/// whose annotations were handled, `after` already updated.
pub fn rebase_annotations(before: &Value, after: &mut Value) -> Vec<Vec<PathPart>> {
    update_annotations(before, after, |t0, t1, anns| {
        let (a, b): (Vec<char>, Vec<char>) = (t0.chars().collect(), t1.chars().collect());
        match align(&a, &b) {
            Some(al) => anns.iter().filter_map(|x| al.rebase(x)).collect(),
            None => Vec::new(),
        }
    })
}

/// Drops the `annotations` of every `output_text` part of `after` whose text a guard replaced or cut (a secret
/// marker, withheld moderated text): its words are gone, so no citation of them can be kept (RA21). Returns the path
/// of each part cleared.
pub fn drop_changed_annotations(before: &Value, after: &mut Value) -> Vec<Vec<PathPart>> {
    update_annotations(before, after, |_, _, _| Vec::new())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn reply(text: &str, anns: Value) -> Value {
        json!({"output": [{"type": "message", "content": [{"type": "output_text", "text": text, "annotations": anns}]}]})
    }

    fn rebased(before: &str, after: &str, anns: Value) -> Value {
        let b = reply(before, anns.clone());
        let mut a = reply(after, anns);
        rebase_annotations(&b, &mut a);
        a["output"][0]["content"][0]["annotations"].clone()
    }

    fn cite(s: usize, e: usize) -> Value {
        json!({"type": "url_citation", "start_index": s, "end_index": e, "url": "https://e.example", "title": "t"})
    }

    #[test]
    fn a_restoration_before_the_citation_shifts_it() {
        let out = rebased("mail [EMAIL_1] now cited", "mail ann@example.com now cited", json!([cite(15, 24)]));
        assert_eq!(out, json!([cite(21, 30)]));
    }

    #[test]
    fn a_restoration_inside_the_citation_widens_it() {
        let out = rebased("see [EMAIL_1] ok", "see ann@example.com ok", json!([cite(0, 16)]));
        assert_eq!(out, json!([cite(0, 22)]));
    }

    #[test]
    fn a_withheld_range_drops_the_citation_and_the_rest_keeps_its_place() {
        let out = rebased("abc secret xyz", "abc [MARK] xyz", json!([cite(4, 10), cite(11, 14)]));
        assert_eq!(out, json!([cite(11, 14)]));
    }

    #[test]
    fn code_points_not_bytes_or_utf16() {
        let out = rebased("\u{1F600}\u{00e9} [EMAIL_1] z", "\u{1F600}\u{00e9} a@b.co z", json!([cite(13, 14)]));
        assert_eq!(out, json!([cite(10, 11)]));
    }

    #[test]
    fn unchanged_text_is_left_alone() {
        let b = reply("same", json!([cite(0, 4)]));
        let mut a = b.clone();
        assert!(rebase_annotations(&b, &mut a).is_empty());
        assert_eq!(a, b);
    }

    #[test]
    fn a_replaced_text_loses_its_annotations() {
        let b = reply("secret text here", json!([cite(0, 16)]));
        let mut a = reply("[BLOCKED]", json!([cite(0, 16)]));
        assert_eq!(drop_changed_annotations(&b, &mut a).len(), 1);
        assert_eq!(a["output"][0]["content"][0]["annotations"], json!([]));
    }

    #[test]
    fn the_notice_names_the_type() {
        assert_eq!(notice_item("hologram")["content"][0]["text"], "[cc: output item \"hologram\" withheld: not governed]");
    }
}
