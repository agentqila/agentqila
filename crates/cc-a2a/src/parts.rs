//! Message parts (AG23) and CC metadata stripping (AG10).
//!
//! [`classify`] sorts one A2A 1.0 `Part` into what the content policy does with it, with its size:
//! - `text` (a `text` part) and `data` (a `data` part, scanned as compact JSON text) pass the secret guard;
//! - `raw_text` (a `raw` part with a text-like `mediaType`: `text/*`, JSON, XML, YAML, CSV, NDJSON and their `+json` /
//!   `+xml` / `+yaml` suffixes; at most 4 MiB decoded) is decoded and scanned the same way (invalid UTF-8 is scanned
//!   lossily, so a declared text part never passes unscanned);
//! - `raw_binary` (any other `raw` part) is refused unless the agent allows binary parts;
//! - `url` is refused (`file_url_not_permitted`) towards an agent;
//! - `package` (a `data` part with `mediaType` `application/vnd.contextcompiler.governed-package+json`) is a governed
//!   handoff package (AG25).
//!
//! A part must be an object with exactly one of `text`, `raw`, `url`, `data` and nothing besides `metadata`
//! (object), `filename` (string) and `mediaType` (string): any other member could carry content the gate never
//! scans, so it is `invalid_part`. `raw` is base64 (standard or URL-safe alphabet, padding optional). The package
//! media type on a part that is not `data` is `invalid_part`. A message has at most 256 parts (`too_many_parts`).
//!
//! [`strip_cc_metadata`] removes, at any depth, every `metadata` member whose key is in CC's namespace
//! (`http(s)://contextcompiler.dev/…`, any case) and every such URI from an `extensions` list of strings, so neither a
//! caller nor an upstream can speak for CC (AG10).

use crate::card::is_cc_namespace;
use base64::alphabet;
use base64::engine::{DecodePaddingMode, GeneralPurpose, GeneralPurposeConfig};
use base64::Engine as _;
use serde_json::Value;
use std::borrow::Cow;

/// Most parts in one message.
pub const MAX_PARTS: usize = 256;
/// Most decoded bytes of a text-like raw part.
pub const MAX_TEXT_RAW_BYTES: usize = 4 * 1024 * 1024;
/// The governed handoff package media type (AG25).
pub const PACKAGE_MEDIA_TYPE: &str = "application/vnd.contextcompiler.governed-package+json";

const CONFIG: GeneralPurposeConfig = GeneralPurposeConfig::new()
    .with_decode_padding_mode(DecodePaddingMode::Indifferent)
    .with_decode_allow_trailing_bits(false);
const STANDARD: GeneralPurpose = GeneralPurpose::new(&alphabet::STANDARD, CONFIG);
const URL_SAFE: GeneralPurpose = GeneralPurpose::new(&alphabet::URL_SAFE, CONFIG);

/// What the content policy does with a part.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PartKind {
    Text,
    Data,
    RawText,
    RawBinary,
    Url,
    Package,
}

impl PartKind {
    pub fn as_str(self) -> &'static str {
        match self {
            PartKind::Text => "text",
            PartKind::Data => "data",
            PartKind::RawText => "raw_text",
            PartKind::RawBinary => "raw_binary",
            PartKind::Url => "url",
            PartKind::Package => "package",
        }
    }
    /// Whether the secret guard scans this kind as text.
    pub fn scanned(self) -> bool {
        matches!(self, PartKind::Text | PartKind::Data | PartKind::RawText)
    }
}

/// One classified part.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PartInfo {
    pub kind: PartKind,
    /// Text bytes, compact JSON bytes (data, package), decoded bytes (raw) or URL bytes.
    pub bytes: usize,
    /// The normalised media type (lowercase, parameters dropped), if given.
    pub media_type: Option<String>,
}

/// `type/subtype` lowercased without parameters.
fn normalise_media_type(m: &str) -> String {
    m.split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase()
}

/// Whether a normalised media type is text the secret guard can scan.
pub fn text_like(m: &str) -> bool {
    m.starts_with("text/")
        || matches!(
            m,
            "application/json"
                | "application/xml"
                | "application/yaml"
                | "application/x-yaml"
                | "application/csv"
                | "application/x-ndjson"
                | "application/ndjson"
                | "application/jsonl"
        )
        || m.ends_with("+json")
        || m.ends_with("+xml")
        || m.ends_with("+yaml")
}

/// The decoded bytes of a base64 `raw` value; `None` when it is not base64.
pub fn decode_raw(s: &str) -> Option<Vec<u8>> {
    STANDARD.decode(s).or_else(|_| URL_SAFE.decode(s)).ok()
}

/// Classifies one part (see the module documentation).
pub fn classify(part: &Value) -> Result<PartInfo, &'static str> {
    const INVALID: &str = "invalid_part";
    let Value::Object(o) = part else {
        return Err(INVALID);
    };
    let mut content = None;
    for (k, v) in o {
        match k.as_str() {
            "text" | "raw" | "url" | "data" => {
                if content.replace((k.as_str(), v)).is_some() {
                    return Err(INVALID);
                }
            }
            "metadata" if v.is_object() => {}
            "filename" | "mediaType" if v.is_string() => {}
            _ => return Err(INVALID),
        }
    }
    let (key, value) = content.ok_or(INVALID)?;
    let media_type = o
        .get("mediaType")
        .and_then(Value::as_str)
        .map(normalise_media_type);
    let is_package = media_type.as_deref() == Some(PACKAGE_MEDIA_TYPE);
    if is_package && key != "data" {
        return Err(INVALID);
    }
    let (kind, bytes) = match (key, value) {
        ("text", Value::String(s)) => (PartKind::Text, s.len()),
        ("url", Value::String(s)) => (PartKind::Url, s.len()),
        ("data", v) => (
            if is_package {
                PartKind::Package
            } else {
                PartKind::Data
            },
            serde_json::to_string(v).map(|s| s.len()).unwrap_or(0),
        ),
        ("raw", Value::String(s)) => {
            let text = media_type.as_deref().is_some_and(text_like);
            // Refused before decoding when even the longest padding could not bring it under the cap.
            if text && s.len() / 4 * 3 > MAX_TEXT_RAW_BYTES + 3 {
                return Err("part_too_large");
            }
            let decoded = decode_raw(s).ok_or(INVALID)?;
            if text && decoded.len() > MAX_TEXT_RAW_BYTES {
                return Err("part_too_large");
            }
            (
                if text {
                    PartKind::RawText
                } else {
                    PartKind::RawBinary
                },
                decoded.len(),
            )
        }
        _ => return Err(INVALID),
    };
    Ok(PartInfo {
        kind,
        bytes,
        media_type,
    })
}

/// The text the secret guard scans for a classified part: the text, the compact JSON of `data`, or the decoded
/// `raw` text (lossy UTF-8). `None` for kinds that are not scanned.
pub fn scan_text<'a>(part: &'a Value, info: &PartInfo) -> Option<Cow<'a, str>> {
    match info.kind {
        PartKind::Text => part.get("text").and_then(Value::as_str).map(Cow::Borrowed),
        PartKind::Data => part
            .get("data")
            .and_then(|d| serde_json::to_string(d).ok())
            .map(Cow::Owned),
        PartKind::RawText => part
            .get("raw")
            .and_then(Value::as_str)
            .and_then(decode_raw)
            .map(|b| Cow::Owned(String::from_utf8_lossy(&b).into_owned())),
        _ => None,
    }
}

/// A classification error and the index of the part it is about (none for the list itself).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PartsError {
    pub reason: &'static str,
    pub index: Option<usize>,
}

/// Classifies a message's `parts` list: at most 256 parts, each as [`classify`].
pub fn classify_all(parts: &Value) -> Result<Vec<PartInfo>, PartsError> {
    let Value::Array(list) = parts else {
        return Err(PartsError {
            reason: "invalid_part",
            index: None,
        });
    };
    if list.len() > MAX_PARTS {
        return Err(PartsError {
            reason: "too_many_parts",
            index: None,
        });
    }
    list.iter()
        .enumerate()
        .map(|(i, p)| {
            classify(p).map_err(|reason| PartsError {
                reason,
                index: Some(i),
            })
        })
        .collect()
}

/// Removes CC-namespaced `metadata` keys and `extensions` URIs at any depth; answers how many were removed.
pub fn strip_cc_metadata(v: &mut Value) -> usize {
    match v {
        Value::Object(o) => {
            let mut removed = 0;
            if let Some(Value::Object(m)) = o.get_mut("metadata") {
                let before = m.len();
                m.retain(|k, _| !is_cc_namespace(k));
                removed += before - m.len();
            }
            if let Some(Value::Array(exts)) = o.get_mut("extensions") {
                let before = exts.len();
                exts.retain(|e| !e.as_str().is_some_and(is_cc_namespace));
                removed += before - exts.len();
            }
            removed + o.values_mut().map(strip_cc_metadata).sum::<usize>()
        }
        Value::Array(a) => a.iter_mut().map(strip_cc_metadata).sum(),
        _ => 0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn kinds() {
        let k = |p: Value| classify(&p).map(|i| i.kind);
        assert_eq!(k(json!({"text": "hi"})), Ok(PartKind::Text));
        assert_eq!(k(json!({"data": {"a": 1}})), Ok(PartKind::Data));
        assert_eq!(
            k(json!({"raw": "aGk=", "mediaType": "Text/Plain; charset=utf-8"})),
            Ok(PartKind::RawText)
        );
        assert_eq!(
            k(json!({"raw": "aGk", "mediaType": "application/vnd.x+json"})),
            Ok(PartKind::RawText)
        );
        assert_eq!(
            k(json!({"raw": "AAEC", "mediaType": "image/png"})),
            Ok(PartKind::RawBinary)
        );
        assert_eq!(k(json!({"url": "https://x"})), Ok(PartKind::Url));
        assert_eq!(
            k(json!({"data": {}, "mediaType": PACKAGE_MEDIA_TYPE})),
            Ok(PartKind::Package)
        );
        assert_eq!(k(json!({"text": "a", "data": 1})), Err("invalid_part"));
        assert_eq!(k(json!({"text": "a", "hidden": "x"})), Err("invalid_part"));
        assert_eq!(k(json!({"raw": "not base64!"})), Err("invalid_part"));
        assert_eq!(
            k(json!({"text": "a", "mediaType": PACKAGE_MEDIA_TYPE})),
            Err("invalid_part")
        );
    }

    #[test]
    fn text_like_raw_over_four_mib_is_too_large() {
        use base64::engine::general_purpose::STANDARD as B64;
        let ok = B64.encode(vec![b'a'; MAX_TEXT_RAW_BYTES]);
        let big = B64.encode(vec![b'a'; MAX_TEXT_RAW_BYTES + 1]);
        let p = |raw: &str| json!({"raw": raw, "mediaType": "text/plain"});
        assert_eq!(classify(&p(&ok)).unwrap().bytes, MAX_TEXT_RAW_BYTES);
        assert_eq!(classify(&p(&big)), Err("part_too_large"));
        // A binary part is not capped here (the request cap bounds it).
        assert!(classify(&json!({"raw": big})).is_ok());
    }

    #[test]
    fn raw_text_is_scanned_lossily() {
        let p = json!({"raw": "/2hp", "mediaType": "text/plain"});
        let i = classify(&p).unwrap();
        assert_eq!(scan_text(&p, &i).unwrap(), "\u{fffd}hi");
    }

    #[test]
    fn strips_cc_namespace_everywhere() {
        let mut v = json!({"message": {"metadata": {"HTTPS://ContextCompiler.dev/a2a/ext/delegation/v1": {},
                                                    "https://other.example/x": 1},
                                       "extensions": ["https://contextcompiler.dev/x", "https://other.example/y"],
                                       "parts": [{"text": "a", "metadata": {"http://contextcompiler.dev/z": 1}}]}});
        assert_eq!(strip_cc_metadata(&mut v), 3);
        assert_eq!(
            v["message"]["metadata"],
            json!({"https://other.example/x": 1})
        );
        assert_eq!(
            v["message"]["extensions"],
            json!(["https://other.example/y"])
        );
    }
}
