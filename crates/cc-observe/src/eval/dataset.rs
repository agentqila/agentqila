//! Canonical eval dataset items, JSONL import and order-independent hashes.
//!
//! # Canonical form
//! An item is serialised as JSON with object keys sorted (bytewise, recursively), no whitespace, and serde_json's
//! string escaping. Every known field is always present (empty lists, `null` options) so that omitting a field
//! and writing its default give the same hash. [`item_hash`] is [`crate::quality_ab::pin_hash`] (hex blake3) of
//! that text.
//!
//! # Set hash
//! [`set_hash`] sorts items by `item_id` (ties by item hash, so a slice with duplicates is still deterministic) and
//! hashes the lines `"{item_id}\t{item_hash}\n"` concatenated. It is therefore independent of item order and of key
//! order inside items, and changes on any content change. The empty set hashes the empty string.
//!
//! # Versions
//! A dataset version is append-only and named by its content: [`version_id`] is `"v-"` plus the first 16 hex
//! characters of the set hash. Editing an item makes a new version; nothing is rewritten in place.
//!
//! # Unicode
//! No Unicode normalisation is applied: text is hashed exactly as given, so NFC and NFD spellings of the same
//! word hash differently. This is deliberate: normalising would make the hash claim two byte-different inputs
//! sent to a model are the same item. Importers that want NFC must normalise before import.
//!
//! # Numbers and other canonicalisation details
//! Numbers are written with serde_json's `Value::to_string`: `1` and `1.0` differ, `-0.0` stays `-0.0`, integers
//! up to u64/i64 are exact, larger ones are parsed as f64 and lose precision. Duplicate keys in an input object
//! keep the last value. List order is significant: reordering `tags`, `context` or `context_ids` changes the
//! hash. Unknown fields inside an `expected_tools` entry are dropped. Policy: any change to the canonical form
//! requires bumping [`SCHEMA_VERSION`] in the header and the [`version_id`] prefix.
//!
//! # Ids
//! `item_id` may not contain control characters. The set-hash row format `"{item_id}\t{item_hash}\n"` relies on
//! this: without tabs or newlines in ids the rows cannot be ambiguous.
//!
//! # Limits (all in one place)
//! - one item / JSONL line: at most [`MAX_ITEM_BYTES`] (exactly 1 MiB passes);
//! - items per dataset: at most [`MAX_ITEMS`]; `parse_jsonl` stops reading once that is passed;
//! - `item_id`: at most [`MAX_ID_BYTES`] bytes, no control characters;
//! - errors collected: at most [`MAX_ERRORS`], then one `TooManyErrors` entry and reading stops
//!   (`call_json` reports `errors_truncated: true`);
//! - `call_json` input text: at most [`MAX_CALL_BYTES`].
//!
//! Exceeding a limit is a typed [`ItemError`], never a panic. Errors carry positions and field names only, never
//! item content. `index` is 0-based for items ([`ErrorSource::Item`]: `validate`, `call_json` with `items`) and
//! 1-based for lines ([`ErrorSource::Line`]: `parse_jsonl`, `call_json` with `jsonl`); `source` says which.
//!
//! # Header
//! `{"schema":"cc-eval-dataset","version":1}` plus optional string fields `name`, `created_at`, `source`.
//! Unknown header fields are ignored; no header field enters an item or set hash.

use crate::quality_ab::pin_hash;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};

/// JSONL header `schema` value.
pub const SCHEMA_NAME: &str = "cc-eval-dataset";
/// JSONL header `version` this code reads and writes.
pub const SCHEMA_VERSION: u64 = 1;
/// Largest accepted serialised item (one JSONL line), in bytes: 1 MiB.
pub const MAX_ITEM_BYTES: usize = 1 << 20;
/// Most items in one dataset.
pub const MAX_ITEMS: usize = 100_000;
/// Longest accepted `item_id`, in bytes.
pub const MAX_ID_BYTES: usize = 256;
/// Most errors collected before reading stops.
pub const MAX_ERRORS: usize = 100;
/// Largest `call_json` input text: 64 MiB.
pub const MAX_CALL_BYTES: usize = 64 << 20;
const HEADER_FIELDS: [&str; 3] = ["name", "created_at", "source"];

const KNOWN: [&str; 11] = [
    "item_id", "input", "expected_output", "context", "context_ids", "relevant_context_ids", "expected_tools",
    "expected_steps", "check", "metadata", "tags",
];

/// A tool call the item expects the agent to make.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExpectedTool {
    /// Tool name.
    pub name: String,
    /// Expected arguments, if checked.
    #[serde(default)]
    pub args: Option<Value>,
}

/// One canonical dataset item.
#[derive(Debug, Clone, PartialEq)]
pub struct EvalItem {
    /// Stable id, unique within a dataset.
    pub item_id: String,
    /// Model input (text or structured messages); must not be empty.
    pub input: Value,
    /// Reference answer.
    pub expected_output: Option<String>,
    /// Inline context passages.
    pub context: Vec<String>,
    /// Ids of the context items available to the run.
    pub context_ids: Vec<String>,
    /// Ids of the context items that are actually relevant.
    pub relevant_context_ids: Vec<String>,
    /// Tool calls the run should make.
    pub expected_tools: Vec<ExpectedTool>,
    /// Expected number of agent steps.
    pub expected_steps: Option<u32>,
    /// A mechanical check in the `quality_ab::run_check` format.
    pub check: Option<Value>,
    /// Free metadata; unknown top-level fields from imports land here.
    pub metadata: Map<String, Value>,
    /// Tags.
    pub tags: Vec<String>,
}

/// What went wrong with an item.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ItemErrorKind {
    /// Line is not valid JSON.
    InvalidJson,
    /// Item is not a JSON object.
    NotObject,
    /// `item_id` missing, empty, not a string or too long.
    BadId,
    /// `item_id` already used by an earlier item.
    DuplicateId,
    /// `input` missing, null, empty string, empty array or empty object.
    EmptyInput,
    /// A known field has the wrong type.
    BadField,
    /// Item larger than [`MAX_ITEM_BYTES`] or dataset larger than [`MAX_ITEMS`].
    TooLarge,
    /// JSONL header missing or malformed.
    BadHeader,
    /// JSONL header has a different schema version.
    VersionMismatch,
    /// More than [`MAX_ERRORS`] errors; reading stopped.
    TooManyErrors,
}

/// What `ItemError::index` counts.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorSource {
    /// 0-based item position.
    Item,
    /// 1-based JSONL line number.
    Line,
}

/// A typed item error.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ItemError {
    /// Item index (0-based) or line number (1-based), see `source`.
    pub index: usize,
    /// What `index` counts.
    pub source: ErrorSource,
    /// Error kind.
    pub kind: ItemErrorKind,
    /// Short message; names fields only, never content.
    pub message: String,
}

fn err(index: usize, kind: ItemErrorKind, message: impl Into<String>) -> ItemError {
    ItemError { index, source: ErrorSource::Item, kind, message: message.into() }
}

fn line_err(index: usize, kind: ItemErrorKind, message: impl Into<String>) -> ItemError {
    ItemError { source: ErrorSource::Line, ..err(index, kind, message) }
}

fn str_list(o: &Map<String, Value>, k: &str) -> Result<Vec<String>, String> {
    match o.get(k) {
        None | Some(Value::Null) => Ok(vec![]),
        Some(Value::Array(a)) => a.iter().map(|v| v.as_str().map(str::to_string).ok_or(format!("'{k}' must be a list of strings"))).collect(),
        Some(_) => Err(format!("'{k}' must be a list of strings")),
    }
}

fn is_empty_input(v: &Value) -> bool {
    match v {
        Value::Null => true,
        Value::String(s) => s.trim().is_empty(),
        Value::Array(a) => a.is_empty(),
        Value::Object(o) => o.is_empty(),
        _ => false,
    }
}

fn parse_item(index: usize, v: &Value) -> Result<EvalItem, ItemError> {
    let o = v.as_object().ok_or_else(|| err(index, ItemErrorKind::NotObject, "item must be a JSON object"))?;
    let item_id = match o.get("item_id").and_then(Value::as_str) {
        Some(s) if !s.is_empty() && s.len() <= MAX_ID_BYTES && !s.chars().any(char::is_control) => s.to_string(),
        _ => return Err(err(index, ItemErrorKind::BadId, format!("'item_id' must be a non-empty string of at most {MAX_ID_BYTES} bytes without control characters"))),
    };
    let input = o.get("input").cloned().unwrap_or(Value::Null);
    if is_empty_input(&input) {
        return Err(err(index, ItemErrorKind::EmptyInput, "'input' is empty"));
    }
    let bad = |m: String| err(index, ItemErrorKind::BadField, m);
    let expected_output = match o.get("expected_output") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.clone()),
        Some(_) => return Err(bad("'expected_output' must be a string".into())),
    };
    let expected_tools = match o.get("expected_tools") {
        None | Some(Value::Null) => vec![],
        Some(t) => serde_json::from_value::<Vec<ExpectedTool>>(t.clone()).map_err(|_| bad("'expected_tools' must be a list of {name, args}".into()))?,
    };
    let expected_steps = match o.get("expected_steps") {
        None | Some(Value::Null) => None,
        Some(n) => Some(n.as_u64().and_then(|n| u32::try_from(n).ok()).ok_or_else(|| bad("'expected_steps' must be a non-negative integer".into()))?),
    };
    let check = o.get("check").filter(|c| !c.is_null()).cloned();
    let mut metadata = match o.get("metadata") {
        None | Some(Value::Null) => Map::new(),
        Some(Value::Object(m)) => m.clone(),
        Some(_) => return Err(bad("'metadata' must be an object".into())),
    };
    for (k, val) in o {
        if !KNOWN.contains(&k.as_str()) {
            if metadata.contains_key(k) {
                return Err(bad(format!("unknown field '{k}' collides with the same key in 'metadata'")));
            }
            metadata.insert(k.clone(), val.clone());
        }
    }
    Ok(EvalItem {
        item_id,
        input,
        expected_output,
        context: str_list(o, "context").map_err(bad)?,
        context_ids: str_list(o, "context_ids").map_err(bad)?,
        relevant_context_ids: str_list(o, "relevant_context_ids").map_err(bad)?,
        expected_tools,
        expected_steps,
        check,
        metadata,
        tags: str_list(o, "tags").map_err(bad)?,
    })
}

/// Validate raw items: shape, non-empty input, unique ids. All errors are collected (index = 0-based position).
pub fn validate(items: &[Value]) -> Result<Vec<EvalItem>, Vec<ItemError>> {
    validate_at(items.iter().enumerate(), ErrorSource::Item, Vec::new())
}

fn push_capped(errors: &mut Vec<ItemError>, e: ItemError) -> bool {
    if errors.len() >= MAX_ERRORS {
        let (index, source) = (e.index, e.source);
        errors.push(ItemError { index, source, kind: ItemErrorKind::TooManyErrors, message: format!("more than {MAX_ERRORS} errors; reading stopped") });
        return false;
    }
    errors.push(e);
    true
}

fn validate_at<'a>(
    items: impl Iterator<Item = (usize, &'a Value)>,
    source: ErrorSource,
    mut errors: Vec<ItemError>,
) -> Result<Vec<EvalItem>, Vec<ItemError>> {
    let mut out = Vec::new();
    let mut seen = std::collections::HashSet::new();
    let truncated = errors.last().is_some_and(|e| e.kind == ItemErrorKind::TooManyErrors);
    for (count, (index, v)) in items.enumerate() {
        if truncated {
            break;
        }
        let mut e = if count >= MAX_ITEMS {
            let mut e = err(index, ItemErrorKind::TooLarge, format!("more than {MAX_ITEMS} items"));
            e.source = source;
            errors.push(e);
            break;
        } else {
            match parse_item(index, v) {
                Ok(item) if seen.contains(&item.item_id) => err(index, ItemErrorKind::DuplicateId, "duplicate 'item_id'"),
                Ok(item) => {
                    seen.insert(item.item_id.clone());
                    out.push(item);
                    continue;
                }
                Err(e) => e,
            }
        };
        e.source = source;
        if !push_capped(&mut errors, e) {
            break;
        }
    }
    if errors.is_empty() {
        Ok(out)
    } else {
        errors.sort_by_key(|e| (e.kind == ItemErrorKind::TooManyErrors, e.index));
        Err(errors)
    }
}

/// The canonical JSON value of an item (all known fields present).
pub fn to_value(item: &EvalItem) -> Value {
    json!({
        "item_id": item.item_id, "input": item.input, "expected_output": item.expected_output,
        "context": item.context, "context_ids": item.context_ids, "relevant_context_ids": item.relevant_context_ids,
        "expected_tools": item.expected_tools, "expected_steps": item.expected_steps, "check": item.check,
        "metadata": item.metadata, "tags": item.tags,
    })
}

/// Canonical JSON text: keys sorted bytewise at every level, no whitespace. Independent of serde_json's
/// `preserve_order` feature.
pub fn canonical_json(v: &Value) -> String {
    let mut s = String::new();
    write_canonical(v, &mut s);
    s
}

fn write_canonical(v: &Value, s: &mut String) {
    match v {
        Value::Object(o) => {
            let mut keys: Vec<&String> = o.keys().collect();
            keys.sort();
            s.push('{');
            for (i, k) in keys.iter().enumerate() {
                if i > 0 {
                    s.push(',');
                }
                s.push_str(&Value::String((*k).clone()).to_string());
                s.push(':');
                write_canonical(&o[*k], s);
            }
            s.push('}');
        }
        Value::Array(a) => {
            s.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    s.push(',');
                }
                write_canonical(x, s);
            }
            s.push(']');
        }
        other => s.push_str(&other.to_string()),
    }
}

/// Hex blake3 ([`pin_hash`]) of the item's canonical JSON.
pub fn item_hash(item: &EvalItem) -> String {
    pin_hash(&canonical_json(&to_value(item)))
}

/// Order-independent hash of a set of items (see module docs).
pub fn set_hash(items: &[EvalItem]) -> String {
    let mut rows: Vec<(&str, String)> = items.iter().map(|i| (i.item_id.as_str(), item_hash(i))).collect();
    rows.sort();
    let text: String = rows.iter().map(|(id, h)| format!("{id}\t{h}\n")).collect();
    pin_hash(&text)
}

/// Content-derived, append-only version id: `"v-"` plus the first 16 hex characters of [`set_hash`].
pub fn version_id(items: &[EvalItem]) -> String {
    format!("v-{}", &set_hash(items)[..16])
}

/// Optional descriptive header fields; never hashed.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct HeaderMeta {
    /// Dataset name.
    pub name: Option<String>,
    /// Creation time as the caller wrote it.
    pub created_at: Option<String>,
    /// Where the data came from.
    pub source: Option<String>,
}

/// JSONL header line for this schema version, with no optional fields.
pub fn header_line() -> String {
    header_line_with(&HeaderMeta::default())
}

/// JSONL header line carrying the given optional fields.
pub fn header_line_with(meta: &HeaderMeta) -> String {
    let mut h = Map::new();
    h.insert("schema".into(), json!(SCHEMA_NAME));
    h.insert("version".into(), json!(SCHEMA_VERSION));
    for (k, v) in [("name", &meta.name), ("created_at", &meta.created_at), ("source", &meta.source)] {
        if let Some(v) = v {
            h.insert(k.into(), json!(v));
        }
    }
    canonical_json(&Value::Object(h))
}

fn header_meta(head: &Value, mk: impl Fn(String) -> ItemError) -> Result<HeaderMeta, ItemError> {
    let mut m = HeaderMeta::default();
    for k in HEADER_FIELDS {
        let v = match head.get(k) {
            None | Some(Value::Null) => None,
            Some(Value::String(s)) => Some(s.clone()),
            Some(_) => return Err(mk(format!("header '{k}' must be a string"))),
        };
        match k {
            "name" => m.name = v,
            "created_at" => m.created_at = v,
            _ => m.source = v,
        }
    }
    Ok(m)
}

/// Parse a JSONL dataset: line 1 is the header, every further non-blank line one item. CRLF line ends and a
/// leading BOM are accepted. Errors carry 1-based line numbers; reading stops after [`MAX_ITEMS`] items or
/// [`MAX_ERRORS`] errors.
pub fn parse_jsonl(text: &str) -> Result<Vec<EvalItem>, Vec<ItemError>> {
    parse_jsonl_with_header(text).map(|(_, items)| items)
}

/// [`parse_jsonl`] that also returns the header's optional fields.
pub fn parse_jsonl_with_header(text: &str) -> Result<(HeaderMeta, Vec<EvalItem>), Vec<ItemError>> {
    let mut lines = text.lines().enumerate().map(|(i, l)| (i + 1, l));
    let Some((_, head)) = lines.next() else {
        return Err(vec![line_err(1, ItemErrorKind::BadHeader, "missing header line")]);
    };
    let head: Value = serde_json::from_str(head.trim_start_matches('\u{feff}'))
        .map_err(|_| vec![line_err(1, ItemErrorKind::BadHeader, "header is not valid JSON")])?;
    if head.get("schema").and_then(Value::as_str) != Some(SCHEMA_NAME) {
        return Err(vec![line_err(1, ItemErrorKind::BadHeader, format!("header 'schema' must be '{SCHEMA_NAME}'"))]);
    }
    match head.get("version").and_then(Value::as_u64) {
        Some(SCHEMA_VERSION) => {}
        Some(v) => return Err(vec![line_err(1, ItemErrorKind::VersionMismatch, format!("schema version {v}, expected {SCHEMA_VERSION}"))]),
        None => return Err(vec![line_err(1, ItemErrorKind::BadHeader, "header 'version' must be an integer")]),
    }
    let meta = header_meta(&head, |m| line_err(1, ItemErrorKind::BadHeader, m)).map_err(|e| vec![e])?;
    let (mut values, mut errors) = (Vec::new(), Vec::new());
    let mut seen_lines = 0usize;
    for (n, line) in lines {
        if line.trim().is_empty() {
            continue;
        }
        seen_lines += 1;
        if seen_lines > MAX_ITEMS {
            errors.push(line_err(n, ItemErrorKind::TooLarge, format!("more than {MAX_ITEMS} items")));
            break;
        }
        let e = if line.len() > MAX_ITEM_BYTES {
            line_err(n, ItemErrorKind::TooLarge, format!("line longer than {MAX_ITEM_BYTES} bytes"))
        } else {
            match serde_json::from_str::<Value>(line) {
                Ok(v) => {
                    values.push((n, v));
                    continue;
                }
                Err(e) => line_err(n, ItemErrorKind::InvalidJson, format!("invalid JSON at column {}", e.column())),
            }
        };
        if !push_capped(&mut errors, e) {
            break;
        }
    }
    validate_at(values.iter().map(|(n, v)| (*n, v)), ErrorSource::Line, errors).map(|items| (meta, items))
}

/// Write items as JSONL (header plus one canonical line per item, sorted by `item_id`).
pub fn to_jsonl(items: &[EvalItem]) -> String {
    to_jsonl_with(items, &HeaderMeta::default())
}

/// [`to_jsonl`] with optional header fields.
pub fn to_jsonl_with(items: &[EvalItem], meta: &HeaderMeta) -> String {
    let mut sorted: Vec<&EvalItem> = items.iter().collect();
    sorted.sort_by(|a, b| a.item_id.cmp(&b.item_id));
    let mut s = header_line_with(meta);
    s.push('\n');
    for i in sorted {
        s.push_str(&canonical_json(&to_value(i)));
        s.push('\n');
    }
    s
}

fn truncated(e: &[ItemError]) -> bool {
    e.iter().any(|e| e.kind == ItemErrorKind::TooManyErrors)
}

/// Operation dispatcher; input is JSON text of at most [`MAX_CALL_BYTES`].
///
/// Dataset ops take exactly one of `{"items": [...]}` (errors indexed 0-based) or `{"jsonl": "..."}` (1-based
/// lines); giving both or neither is an error for every dataset op.
/// - `validate` -> `{ok, items, errors, errors_truncated}`
/// - `set_hash` -> `{set_hash, version_id, count}` or `Err` listing errors
/// - `to_jsonl` (optional `header: {name, created_at, source}`) -> `{jsonl}`
/// - `header` (optional `name`, `created_at`, `source`) -> `{header}`
pub fn call_json(op: &str, input: &str) -> Result<String, String> {
    if input.len() > MAX_CALL_BYTES {
        return Err(format!("input larger than {MAX_CALL_BYTES} bytes"));
    }
    let v: Value = serde_json::from_str(input).map_err(|e| format!("invalid JSON: {e}"))?;
    let bad_header = |m: String| err(0, ItemErrorKind::BadHeader, m);
    if op == "header" {
        let meta = header_meta(&v, bad_header).map_err(|e| e.message)?;
        return Ok(json!({"header": header_line_with(&meta)}).to_string());
    }
    if !matches!(op, "validate" | "set_hash" | "to_jsonl") {
        return Err(format!("unknown eval dataset op '{op}'"));
    }
    let parsed = match (v.get("items"), v.get("jsonl")) {
        (Some(_), Some(_)) => return Err("give 'items' or 'jsonl', not both".into()),
        (None, Some(Value::String(text))) => parse_jsonl(text),
        (Some(Value::Array(a)), None) if a.len() > MAX_ITEMS => return Err(format!("more than {MAX_ITEMS} items")),
        (Some(Value::Array(a)), None) => validate(a),
        _ => return Err("input needs 'items' (array) or 'jsonl' (string)".into()),
    };
    let out = match (op, parsed) {
        ("validate", Ok(items)) => json!({"ok": true, "items": items.iter().map(to_value).collect::<Vec<_>>(), "errors": [], "errors_truncated": false}),
        ("validate", Err(e)) => json!({"ok": false, "items": [], "errors_truncated": truncated(&e), "errors": e}),
        (_, Err(e)) => return Err(format!("dataset invalid: {}", serde_json::to_string(&e).unwrap_or_default())),
        ("set_hash", Ok(items)) => json!({"set_hash": set_hash(&items), "version_id": version_id(&items), "count": items.len()}),
        (_, Ok(items)) => {
            let meta = header_meta(v.get("header").unwrap_or(&Value::Null), bad_header).map_err(|e| e.message)?;
            json!({"jsonl": to_jsonl_with(&items, &meta)})
        }
    };
    Ok(out.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn items(vs: Vec<Value>) -> Vec<EvalItem> {
        validate(&vs).expect("valid")
    }

    #[test]
    fn valid_item_round_trips() {
        let raw = json!({"item_id": "a", "input": "hi", "expected_output": "yo", "tags": ["t"], "expected_steps": 2,
            "expected_tools": [{"name": "search"}], "context_ids": ["c1"]});
        let it = &items(vec![raw])[0];
        assert_eq!(it.expected_steps, Some(2));
        assert_eq!(it.expected_tools[0].name, "search");
        let again = &items(vec![to_value(it)])[0];
        assert_eq!(it, again);
        let jl = parse_jsonl(&to_jsonl(std::slice::from_ref(it))).unwrap();
        assert_eq!(&jl[0], it);
    }

    #[test]
    fn unknown_fields_land_in_metadata() {
        let it = &items(vec![json!({"item_id": "a", "input": "x", "source": "csv", "metadata": {"k": 1}})])[0];
        assert_eq!(it.metadata.get("source"), Some(&json!("csv")));
        assert_eq!(it.metadata.get("k"), Some(&json!(1)));
    }

    #[test]
    fn duplicate_ids_and_empty_input_are_errors_with_index() {
        let e = validate(&[json!({"item_id": "a", "input": "x"}), json!({"item_id": "b", "input": ""}), json!({"item_id": "a", "input": "y"})]).unwrap_err();
        // index 1: empty string input; index 2: repeats "a" from index 0.
        assert_eq!(e.len(), 2);
        assert_eq!((e[0].index, &e[0].kind), (1, &ItemErrorKind::EmptyInput));
        assert_eq!((e[1].index, &e[1].kind), (2, &ItemErrorKind::DuplicateId));
    }

    #[test]
    fn canonical_json_golden() {
        // All 11 known fields, keys sorted bytewise: check < context < context_ids < expected_output <
        // expected_steps < expected_tools < input < item_id < metadata < relevant_context_ids < tags.
        let it = &items(vec![json!({"item_id": "a", "input": "x"})])[0];
        assert_eq!(
            canonical_json(&to_value(it)),
            r#"{"check":null,"context":[],"context_ids":[],"expected_output":null,"expected_steps":null,"expected_tools":[],"input":"x","item_id":"a","metadata":{},"relevant_context_ids":[],"tags":[]}"#
        );
    }

    #[test]
    fn empty_dataset_hash_is_blake3_of_empty_string() {
        // Published BLAKE3 test vector for the empty input.
        assert_eq!(set_hash(&[]), "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262");
        assert_eq!(version_id(&[]), "v-af1349b9f5f9a1a6");
    }

    #[test]
    fn set_hash_golden_pin() {
        // Regression pin: the set text is "a\t{item_hash(a)}\n" and item_hash(a) is blake3 of the canonical
        // string asserted in canonical_json_golden. Value recorded from the first green run.
        let s = items(vec![json!({"item_id": "a", "input": "x"})]);
        assert_eq!(set_hash(&s), pin_hash(&format!("a\t{}\n", item_hash(&s[0]))));
        assert_eq!(set_hash(&s), GOLDEN_ONE);
    }
    const GOLDEN_ONE: &str = "1d0e2697072127848254224eea36590ea224ac37f21f11ffd9602b4167df8219";

    #[test]
    fn set_hash_order_and_key_order_independent() {
        let a = json!({"item_id": "a", "input": "x", "expected_output": "1"});
        let b = json!({"item_id": "b", "input": {"q": 1, "r": 2}});
        let b_keys: Value = serde_json::from_str(r#"{"input":{"r":2,"q":1},"item_id":"b"}"#).unwrap();
        let h1 = set_hash(&items(vec![a.clone(), b.clone()]));
        assert_eq!(h1, set_hash(&items(vec![b.clone(), a.clone()])));
        assert_eq!(h1, set_hash(&items(vec![a.clone(), b_keys])));
        let a2 = json!({"item_id": "a", "input": "x", "expected_output": "2"});
        assert_ne!(h1, set_hash(&items(vec![a2, b.clone()])));
        let a3 = json!({"item_id": "a", "input": "y", "expected_output": "1"});
        assert_ne!(h1, set_hash(&items(vec![a3, b])));
    }

    #[test]
    fn jsonl_reports_malformed_lines_with_numbers() {
        let text = format!("{}\n{{\"item_id\":\"a\",\"input\":\"x\"}}\nnot json\n\n[1]\n{{\"item_id\":\"a\",\"input\":\"z\"}}\n", header_line());
        let e = parse_jsonl(&text).unwrap_err();
        // line 3 bad JSON, line 5 not an object, line 6 duplicate of line 2 (line 4 blank, skipped).
        let got: Vec<(usize, ItemErrorKind)> = e.into_iter().map(|e| (e.index, e.kind)).collect();
        assert_eq!(got, vec![(3, ItemErrorKind::InvalidJson), (5, ItemErrorKind::NotObject), (6, ItemErrorKind::DuplicateId)]);
    }

    #[test]
    fn jsonl_header_checks_and_empty() {
        assert_eq!(parse_jsonl("").unwrap_err()[0].kind, ItemErrorKind::BadHeader);
        assert_eq!(parse_jsonl("{\"item_id\":\"a\"}").unwrap_err()[0].kind, ItemErrorKind::BadHeader);
        assert_eq!(parse_jsonl("{\"schema\":\"cc-eval-dataset\",\"version\":2}").unwrap_err()[0].kind, ItemErrorKind::VersionMismatch);
        assert_eq!(parse_jsonl(&header_line()).unwrap(), vec![]);
    }

    #[test]
    fn oversize_line_is_typed_error() {
        let big = format!("{}\n{{\"item_id\":\"a\",\"input\":\"{}\"}}", header_line(), "x".repeat(MAX_ITEM_BYTES));
        assert_eq!(parse_jsonl(&big).unwrap_err()[0].kind, ItemErrorKind::TooLarge);
    }

    #[test]
    fn call_json_ops() {
        let r: Value = serde_json::from_str(&call_json("set_hash", r#"{"items":[]}"#).unwrap()).unwrap();
        assert_eq!(r["count"], 0);
        let r: Value = serde_json::from_str(&call_json("validate", r#"{"items":[{"item_id":"a"}]}"#).unwrap()).unwrap();
        assert_eq!(r["errors"][0]["kind"], "empty_input");
        assert!(call_json("nope", "{\"items\":[]}").is_err());
        assert!(call_json("validate", "{").is_err());
    }

    const CANON_A_X: &str = r#"{"check":null,"context":[],"context_ids":[],"expected_output":null,"expected_steps":null,"expected_tools":[],"input":"x","item_id":"a","metadata":{},"relevant_context_ids":[],"tags":[]}"#;

    #[test]
    fn item_hash_is_pin_hash_of_canonical_literal() {
        let it = &items(vec![json!({"item_id": "a", "input": "x"})])[0];
        assert_eq!(item_hash(it), pin_hash(CANON_A_X));
    }

    #[test]
    fn metadata_collision_is_error_and_no_collision_preserved() {
        let e = validate(&[json!({"item_id": "a", "input": "x", "source": "top", "metadata": {"source": "inner"}})]).unwrap_err();
        assert_eq!(e[0].kind, ItemErrorKind::BadField);
        assert!(e[0].message.contains("'source'"));
        assert!(!e[0].message.contains("top") && !e[0].message.contains("inner"));
        let it = &items(vec![json!({"item_id": "a", "input": "x", "source": "top", "metadata": {"k": "v"}})])[0];
        assert_eq!(it.metadata.get("source"), Some(&json!("top")));
        assert_eq!(it.metadata.get("k"), Some(&json!("v")));
    }

    #[test]
    fn control_chars_in_id_rejected() {
        for id in ["a\tb", "a\nb", "a\u{0}b", "a\u{7f}"] {
            assert_eq!(validate(&[json!({"item_id": id, "input": "x"})]).unwrap_err()[0].kind, ItemErrorKind::BadId);
        }
    }

    #[test]
    fn id_length_limit() {
        assert!(validate(&[json!({"item_id": "i".repeat(256), "input": "x"})]).is_ok());
        assert_eq!(validate(&[json!({"item_id": "i".repeat(257), "input": "x"})]).unwrap_err()[0].kind, ItemErrorKind::BadId);
    }

    #[test]
    fn too_many_items_fail() {
        let vs: Vec<Value> = (0..MAX_ITEMS + 1).map(|i| json!({"item_id": i.to_string(), "input": "x"})).collect();
        let e = validate(&vs).unwrap_err();
        assert_eq!((e[0].index, &e[0].kind), (MAX_ITEMS, &ItemErrorKind::TooLarge));
        let mut text = header_line();
        for i in 0..MAX_ITEMS + 1 {
            text.push_str(&format!("\n{{\"item_id\":\"{i}\",\"input\":\"x\"}}"));
        }
        let e = parse_jsonl(&text).unwrap_err();
        // header is line 1, item k is line k+2: the 100,001st item (k = 100,000) is line 100,002.
        assert_eq!((e[0].index, &e[0].kind, e[0].source), (MAX_ITEMS + 2, &ItemErrorKind::TooLarge, ErrorSource::Line));
        let big = json!({"items": vs}).to_string();
        assert!(call_json("set_hash", &big).unwrap_err().contains("more than"));
    }

    #[test]
    fn line_size_limit_exact() {
        // {"item_id":"a","input":"..."} has 26 bytes of framing around the input text.
        let framing = r#"{"item_id":"a","input":""}"#.len();
        let line = |n: usize| format!("{{\"item_id\":\"a\",\"input\":\"{}\"}}", "x".repeat(n - framing));
        assert_eq!(line(MAX_ITEM_BYTES).len(), MAX_ITEM_BYTES);
        assert!(parse_jsonl(&format!("{}\n{}", header_line(), line(MAX_ITEM_BYTES))).is_ok());
        let e = parse_jsonl(&format!("{}\n{}", header_line(), line(MAX_ITEM_BYTES + 1))).unwrap_err();
        assert_eq!(e.len(), 1);
        assert_eq!((e[0].index, &e[0].kind, e[0].source), (2, &ItemErrorKind::TooLarge, ErrorSource::Line));
    }

    #[test]
    fn crlf_bom_and_truncated_last_line() {
        let t = format!("\u{feff}{}\r\n{{\"item_id\":\"a\",\"input\":\"x\"}}\r\n", header_line());
        assert_eq!(parse_jsonl(&t).unwrap()[0].input, json!("x"));
        let t = format!("{}\n{{\"item_id\":\"a\",\"input\":\"x\"}}\n{{\"item_id\":\"b\",\"inp", header_line());
        let e = parse_jsonl(&t).unwrap_err();
        assert_eq!((e[0].index, &e[0].kind), (3, &ItemErrorKind::InvalidJson));
    }

    #[test]
    fn duplicate_ids_via_call_json_and_jsonl() {
        let r: Value = serde_json::from_str(&call_json("validate", r#"{"items":[{"item_id":"a","input":"x"},{"item_id":"a","input":"y"}]}"#).unwrap()).unwrap();
        assert_eq!((r["errors"][0]["kind"].as_str(), r["errors"][0]["index"].as_u64(), r["errors"][0]["source"].as_str()), (Some("duplicate_id"), Some(1), Some("item")));
        let jl = format!("{}\n{{\"item_id\":\"a\",\"input\":\"x\"}}\n{{\"item_id\":\"a\",\"input\":\"y\"}}", header_line());
        let r: Value = serde_json::from_str(&call_json("validate", &json!({"jsonl": jl}).to_string()).unwrap()).unwrap();
        assert_eq!((r["errors"][0]["index"].as_u64(), r["errors"][0]["source"].as_str()), (Some(3), Some("line")));
        assert!(call_json("set_hash", &json!({"jsonl": jl}).to_string()).is_err());
    }

    #[test]
    fn number_canonicalisation() {
        let h = |v: Value| item_hash(&items(vec![json!({"item_id": "a", "input": {"n": v}})])[0]);
        assert_ne!(h(json!(1)), h(json!(1.0))); // "1" vs "1.0"
        assert_eq!(canonical_json(&json!(-0.0)), "-0.0");
        assert_eq!(canonical_json(&json!(u64::MAX)), "18446744073709551615");
        let big: Value = serde_json::from_str("123456789012345678901234567890").unwrap();
        assert_eq!(canonical_json(&big), "1.2345678901234568e+29"); // f64 above u64: precision lost
        let dup: Value = serde_json::from_str(r#"{"k":1,"k":2}"#).unwrap();
        assert_eq!(canonical_json(&dup), r#"{"k":2}"#); // last wins
    }

    #[test]
    fn list_order_matters_and_tool_extras_dropped() {
        let t = |tags: Value| set_hash(&items(vec![json!({"item_id": "a", "input": "x", "tags": tags})]));
        assert_ne!(t(json!(["p", "q"])), t(json!(["q", "p"])));
        let it = &items(vec![json!({"item_id": "a", "input": "x", "expected_tools": [{"name": "s", "extra": 1}]})])[0];
        assert_eq!(to_value(it)["expected_tools"], json!([{"name": "s", "args": null}]));
    }

    #[test]
    fn privacy_no_content_in_errors() {
        const S: &str = "SENTINEL-7f3a-secret";
        let bad = [
            json!({"item_id": "a", "input": S, "expected_output": 5, "x": S}),
            json!({"item_id": "b", "input": S, "metadata": {"x": S}, "x": S}),
            json!({"item_id": S.repeat(20), "input": S}),
            json!([S]),
        ];
        let e = validate(&bad).unwrap_err();
        assert_eq!(e.len(), 4);
        let jl = format!("{}\n{{\"item_id\":\"a\",\"input\":\"{S}\",bad}}", header_line());
        let mut all = e;
        all.extend(parse_jsonl(&jl).unwrap_err());
        let r = call_json("set_hash", &json!({"items": bad}).to_string()).unwrap_err();
        assert!(!format!("{all:?}").contains(S) && !serde_json::to_string(&all).unwrap().contains(S) && !r.contains(S));
    }

    #[test]
    fn error_cap_truncates() {
        let mut t = header_line();
        for _ in 0..MAX_ERRORS + 50 {
            t.push_str("\nnot json");
        }
        let e = parse_jsonl(&t).unwrap_err();
        assert_eq!(e.len(), MAX_ERRORS + 1);
        assert_eq!(e.last().unwrap().kind, ItemErrorKind::TooManyErrors);
        let r: Value = serde_json::from_str(&call_json("validate", &json!({"jsonl": t}).to_string()).unwrap()).unwrap();
        assert_eq!(r["errors_truncated"], true);
    }

    #[test]
    fn header_ops_and_both_inputs_error() {
        let r: Value = serde_json::from_str(&call_json("header", r#"{"name":"n","source":"s"}"#).unwrap()).unwrap();
        assert_eq!(r["header"], r#"{"name":"n","schema":"cc-eval-dataset","source":"s","version":1}"#);
        assert!(call_json("header", r#"{"name":1}"#).is_err());
        let r: Value = serde_json::from_str(&call_json("to_jsonl", r#"{"items":[{"item_id":"a","input":"x"}],"header":{"name":"n"}}"#).unwrap()).unwrap();
        let jl = r["jsonl"].as_str().unwrap();
        assert_eq!(jl, format!("{{\"name\":\"n\",\"schema\":\"cc-eval-dataset\",\"version\":1}}\n{CANON_A_X}\n"));
        // header fields and unknown header fields never change hashes
        let (meta, parsed) = parse_jsonl_with_header(&jl.replace("\"name\":\"n\"", "\"name\":\"n\",\"zz\":1")).unwrap();
        assert_eq!(meta.name.as_deref(), Some("n"));
        assert_eq!(set_hash(&parsed), GOLDEN_ONE);
        for op in ["validate", "set_hash", "to_jsonl"] {
            assert!(call_json(op, r#"{"items":[],"jsonl":""}"#).unwrap_err().contains("not both"));
        }
    }
}
