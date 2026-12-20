//! Content-free descriptors of the attachments in one provider request body, and of one Files API upload.
//!
//! What is read: block type, source kind, declared media type, decoded byte count, image dimensions from the
//! header (PNG, GIF, JPEG, WebP), a keyed content fingerprint, keyed digests of file ids, URLs and file names (plus
//! the lowercase extension). What is never kept: the bytes, the text, the URL, the file id, the file name. Nothing
//! is fetched: a URL or file reference is recorded as `reference_only` with that limitation.
use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use serde::Serialize;
use serde_json::Value;

/// Request-level caps.
pub const MAX_OCCURRENCES: usize = 2048;
/// Nesting depth walked inside tool results and documents.
pub const MAX_DEPTH: usize = 4;
/// Uploads larger than this are not hashed (the hash runs on the response path): recorded with limitation
/// `too_large` and no fingerprint.
pub const MAX_UPLOAD_HASH_BYTES: usize = 32 * 1024 * 1024;
/// Decoded bytes read for an image header.
pub const HEADER_BYTES: usize = 64 * 1024;

const FINGERPRINT_CTX: &str = "cc-attach 2026-10-17 content fingerprint";
const REF_CTX: &str = "cc-attach 2026-10-17 reference digest";
const NAME_CTX: &str = "cc-attach 2026-10-17 file name digest";
const SCOPE_CTX: &str = "cc-attach 2026-10-17 account scope";

/// The keys derived from one installation secret (32 bytes, held by the host).
#[derive(Clone)]
pub struct Keys {
    fingerprint: [u8; 32],
    reference: [u8; 32],
    name: [u8; 32],
    scope: [u8; 32],
}

fn hex32(h: blake3::Hash) -> String {
    h.to_hex().as_str()[..32].to_string()
}

impl Keys {
    /// Derives the four subkeys.
    pub fn new(secret: &[u8; 32]) -> Keys {
        Keys {
            fingerprint: blake3::derive_key(FINGERPRINT_CTX, secret),
            reference: blake3::derive_key(REF_CTX, secret),
            name: blake3::derive_key(NAME_CTX, secret),
            scope: blake3::derive_key(SCOPE_CTX, secret),
        }
    }
    /// Keyed digest of a reference (file id, URL).
    pub fn reference(&self, provider: &str, r: &str) -> String {
        let mut h = blake3::Hasher::new_keyed(&self.reference);
        h.update(provider.as_bytes()).update(&[0]).update(r.as_bytes());
        hex32(h.finalize())
    }
    /// Keyed digest of a file name.
    pub fn name(&self, n: &str) -> String {
        hex32(blake3::keyed_hash(&self.name, n.as_bytes()))
    }
    /// Keyed digest of the account a credential belongs to: file ids are scoped to it.
    pub fn account_scope(&self, provider: &str, credential: &str) -> String {
        let mut h = blake3::Hasher::new_keyed(&self.scope);
        h.update(provider.as_bytes()).update(&[0]).update(credential.as_bytes());
        hex32(h.finalize())
    }
    fn hasher(&self, project: &str) -> blake3::Hasher {
        let mut h = blake3::Hasher::new_keyed(&self.fingerprint);
        h.update(&(project.len() as u64).to_le_bytes()).update(project.as_bytes());
        h
    }
}

/// What the proxy had access to for one occurrence.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Inspection {
    /// The bytes were in the request and were read.
    Bytes,
    /// Inline text (a plain-text or custom-content document); its length is counted.
    Text,
    /// Only a URL or file id was seen: the content is not available here and is never fetched.
    ReferenceOnly,
}

/// One attachment occurrence in a request.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Occurrence {
    /// Position: `m<i>.<j>` (Anthropic / Chat Completions) or `i<i>.<j>` (Responses), `.<k>` per nesting level.
    pub position: String,
    /// Block type as sent (`image`, `document`, `container_upload`, `image_url`, `file`, `input_image`, ...).
    pub block: String,
    /// `base64`, `data_url`, `url`, `file`, `text`, `content` or `none`.
    pub source: String,
    /// Media type as declared (a data URL's or the block's), lowercased; bounded to 100 chars.
    pub media_type: Option<String>,
    /// Media type from the header bytes (`image/png`, `application/pdf`, ...).
    pub sniffed_type: Option<String>,
    /// Decoded bytes (base64) or UTF-8 bytes (text).
    pub bytes: Option<u64>,
    /// Pixel dimensions from the header.
    pub dims: Option<[u32; 2]>,
    /// Keyed fingerprint of the decoded bytes, scoped to the project.
    pub fingerprint: Option<String>,
    /// Keyed digest of the file id or URL.
    pub reference: Option<String>,
    /// Keyed digest of a file name the block carried.
    pub name_digest: Option<String>,
    /// Lowercase extension of that name (1-8 alphanumerics), else None.
    pub extension: Option<String>,
    /// What was available.
    pub inspection: Option<Inspection>,
    /// A cache breakpoint on the block.
    pub cache_control: bool,
    /// Why something could not be read (`invalid_base64`, `unknown_header`, `not_fetched`, ...).
    pub limitation: Option<String>,
}

/// The attachments of one request.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct RequestObservation {
    /// `anthropic` or `openai`.
    pub api: String,
    /// Occurrences in request order.
    pub occurrences: Vec<Occurrence>,
    /// More than [`MAX_OCCURRENCES`] were present; the rest are counted in `skipped` only.
    pub truncated: bool,
    /// Occurrences beyond the cap.
    pub skipped: u64,
    /// The body was not JSON or had no message list.
    pub unparsed: bool,
}

/// A label for a file that never contains the name: the first 8 hex of its keyed digest, then `.<ext>` when the name
/// has a usable extension. The same name gives the same label under one key, so repeats are still visible.
pub fn file_label(keys: &Keys, name: &str) -> String {
    let d = keys.name(name);
    match extension(name) {
        Some(e) => format!("{}.{e}", &d[..8]),
        None => d[..8].to_string(),
    }
}

/// The extension of a file name, lowercased, when it is 1-8 ASCII alphanumerics.
pub fn extension(name: &str) -> Option<String> {
    let base = name.rsplit(['/', '\\']).next().unwrap_or("");
    let (stem, ext) = base.rsplit_once('.')?;
    (!stem.is_empty() && (1..=8).contains(&ext.len()) && ext.bytes().all(|b| b.is_ascii_alphanumeric()))
        .then(|| ext.to_ascii_lowercase())
}

/// Shared `null` so absent members are borrowed, not cloned.
static NULL: Value = Value::Null;

fn media(v: Option<&Value>) -> Option<String> {
    let s = v?.as_str()?.trim().to_ascii_lowercase();
    (!s.is_empty() && s.len() <= 100 && s.bytes().all(|b| b.is_ascii_graphic())).then_some(s)
}

/// Media type and dimensions from the first bytes of a file.
pub fn sniff(b: &[u8]) -> (Option<&'static str>, Option<[u32; 2]>) {
    let be32 = |i: usize| b.get(i..i + 4).map(|s| u32::from_be_bytes([s[0], s[1], s[2], s[3]]));
    let le16 = |i: usize| b.get(i..i + 2).map(|s| u16::from_le_bytes([s[0], s[1]]) as u32);
    let le24 = |i: usize| b.get(i..i + 3).map(|s| s[0] as u32 | (s[1] as u32) << 8 | (s[2] as u32) << 16);
    if b.starts_with(b"\x89PNG\r\n\x1a\n") {
        let dims = (b.get(12..16) == Some(b"IHDR")).then(|| be32(16).zip(be32(20))).flatten();
        return (Some("image/png"), dims.map(|(w, h)| [w, h]));
    }
    if b.starts_with(b"GIF87a") || b.starts_with(b"GIF89a") {
        return (Some("image/gif"), le16(6).zip(le16(8)).map(|(w, h)| [w, h]));
    }
    if b.starts_with(b"%PDF-") {
        return (Some("application/pdf"), None);
    }
    if b.len() >= 12 && &b[0..4] == b"RIFF" && &b[8..12] == b"WEBP" {
        let dims = match b.get(12..16) {
            Some(b"VP8 ") => le16(26).zip(le16(28)).map(|(w, h)| [w & 0x3fff, h & 0x3fff]),
            Some(b"VP8L") => b.get(21..25).map(|s| {
                let v = u32::from_le_bytes([s[0], s[1], s[2], s[3]]);
                [(v & 0x3fff) + 1, ((v >> 14) & 0x3fff) + 1]
            }),
            Some(b"VP8X") => le24(24).zip(le24(27)).map(|(w, h)| [w + 1, h + 1]),
            _ => None,
        };
        return (Some("image/webp"), dims);
    }
    if b.starts_with(&[0xff, 0xd8]) {
        let mut i = 2;
        while i + 9 < b.len() {
            if b[i] != 0xff {
                i += 1;
                continue;
            }
            let marker = b[i + 1];
            if marker == 0xff || marker == 0x01 || (0xd0..=0xd9).contains(&marker) {
                i += if marker == 0xff { 1 } else { 2 };
                continue;
            }
            let len = u16::from_be_bytes([b[i + 2], b[i + 3]]) as usize;
            let sof = matches!(marker, 0xc0..=0xcf) && !matches!(marker, 0xc4 | 0xc8 | 0xcc);
            if sof {
                let h = u16::from_be_bytes([b[i + 5], b[i + 6]]) as u32;
                let w = u16::from_be_bytes([b[i + 7], b[i + 8]]) as u32;
                return (Some("image/jpeg"), Some([w, h]));
            }
            if len < 2 {
                break;
            }
            i += 2 + len;
        }
        return (Some("image/jpeg"), None);
    }
    if b.starts_with(b"PK\x03\x04") {
        return (Some("application/zip"), None);
    }
    (None, None)
}

/// Streaming decode of standard base64: fingerprint, decoded length and the first [`HEADER_BYTES`]; `None` when
/// the text is not valid base64. Fast path: 4 KiB slices decoded in place; text with whitespace (line-wrapped
/// base64) takes the filtering path.
fn read_base64(data: &str, keys: &Keys, project: &str) -> Option<(String, u64, Vec<u8>)> {
    let bytes = data.as_bytes();
    if !bytes.iter().any(u8::is_ascii_whitespace) {
        return decode_chunks(bytes.chunks(4096), keys, project);
    }
    let clean: Vec<u8> = bytes.iter().copied().filter(|c| !c.is_ascii_whitespace()).collect();
    decode_chunks(clean.chunks(4096), keys, project)
}

fn decode_chunks<'a>(chunks: impl Iterator<Item = &'a [u8]>, keys: &Keys, project: &str)
    -> Option<(String, u64, Vec<u8>)> {
    let mut h = keys.hasher(project);
    let mut head = Vec::new();
    let mut total = 0u64;
    let mut out = vec![0u8; 3072];
    for chunk in chunks {
        let n = STANDARD.decode_slice(chunk, &mut out).ok()?;
        h.update(&out[..n]);
        if head.len() < HEADER_BYTES {
            let take = (HEADER_BYTES - head.len()).min(n);
            head.extend_from_slice(&out[..take]);
        }
        total += n as u64;
    }
    Some((hex32(h.finalize()), total, head))
}

struct Walk<'a> {
    keys: &'a Keys,
    project: &'a str,
    provider: &'a str,
    out: RequestObservation,
}

impl Walk<'_> {
    fn push(&mut self, o: Occurrence) {
        if self.out.occurrences.len() >= MAX_OCCURRENCES {
            self.out.truncated = true;
            self.out.skipped += 1;
        } else {
            self.out.occurrences.push(o);
        }
    }

    fn inline(&self, o: &mut Occurrence, data: &str) {
        o.inspection = Some(Inspection::Bytes);
        match read_base64(data, self.keys, self.project) {
            None => o.limitation = Some("invalid_base64".into()),
            Some((fp, n, head)) => {
                let (t, dims) = sniff(&head);
                o.fingerprint = Some(fp);
                o.bytes = Some(n);
                o.sniffed_type = t.map(str::to_string);
                o.dims = dims;
                if t.is_none() || (t.is_some_and(|t| t.starts_with("image/")) && dims.is_none()) {
                    o.limitation = Some("unknown_header".into());
                }
            }
        }
    }

    fn reference(&self, o: &mut Occurrence, kind: &str, r: &str) {
        o.source = kind.into();
        o.inspection = Some(Inspection::ReferenceOnly);
        o.reference = Some(self.keys.reference(self.provider, r));
        o.limitation = Some("not_fetched".into());
    }

    fn data_url(&self, o: &mut Occurrence, url: &str) {
        if let Some(rest) = url.strip_prefix("data:") {
            o.source = "data_url".into();
            let (meta, data) = rest.split_once(',').unwrap_or((rest, ""));
            o.media_type = media(Some(&Value::from(meta.split(';').next().unwrap_or(""))));
            if meta.ends_with(";base64") {
                self.inline(o, data);
            } else {
                o.inspection = Some(Inspection::Text);
                o.bytes = Some(data.len() as u64);
            }
        } else {
            self.reference(o, "url", url);
        }
    }

    fn name(&self, o: &mut Occurrence, n: Option<&Value>) {
        if let Some(n) = n.and_then(Value::as_str).filter(|n| !n.is_empty()) {
            o.name_digest = Some(self.keys.name(n));
            o.extension = extension(n);
        }
    }

    /// One content block; nested lists are walked (tool results, custom-content documents).
    fn block(&mut self, pos: String, b: &Value, depth: usize) {
        let Some(t) = b.get("type").and_then(Value::as_str) else { return };
        let mut o = Occurrence { position: pos.clone(), block: t.into(), source: "none".into(),
                                 cache_control: b.get("cache_control").is_some(), ..Default::default() };
        match t {
            "image" | "document" => {
                let src = b.get("source").unwrap_or(&NULL);
                let kind = src.get("type").and_then(Value::as_str).unwrap_or("none");
                o.source = kind.into();
                o.media_type = media(src.get("media_type"));
                match kind {
                    "base64" => self.inline(&mut o, src.get("data").and_then(Value::as_str).unwrap_or("")),
                    "url" => self.reference(&mut o, "url", src.get("url").and_then(Value::as_str).unwrap_or("")),
                    "file" => self.reference(&mut o, "file", src.get("file_id").and_then(Value::as_str).unwrap_or("")),
                    "text" => {
                        o.inspection = Some(Inspection::Text);
                        o.bytes = src.get("data").and_then(Value::as_str).map(|s| s.len() as u64);
                    }
                    "content" => {
                        o.inspection = Some(Inspection::Text);
                        if let Some(list) = src.get("content").and_then(Value::as_array) {
                            o.bytes = Some(list.iter().filter_map(|x| x.get("text").and_then(Value::as_str))
                                .map(|s| s.len() as u64).sum());
                            self.push(o);
                            if depth < MAX_DEPTH {
                                for (k, x) in list.iter().enumerate() {
                                    self.block(format!("{pos}.{k}"), x, depth + 1);
                                }
                            }
                            return;
                        }
                    }
                    _ => o.limitation = Some("unknown_source".into()),
                }
                if t == "document" {
                    self.name(&mut o, b.get("title"));
                    o.extension = None; // a title is not a file name
                }
            }
            "container_upload" => {
                let id = b.get("file_id").and_then(Value::as_str).unwrap_or("");
                self.reference(&mut o, "file", id);
            }
            "image_url" => {
                let url = b.get("image_url").and_then(|u| u.get("url").or(Some(u))).and_then(Value::as_str);
                self.data_url(&mut o, url.unwrap_or(""));
            }
            "input_image" => {
                if let Some(id) = b.get("file_id").and_then(Value::as_str) {
                    self.reference(&mut o, "file", id);
                } else {
                    self.data_url(&mut o, b.get("image_url").and_then(Value::as_str).unwrap_or(""));
                }
            }
            "file" | "input_file" => {
                let f = if t == "file" { b.get("file").unwrap_or(&NULL) } else { b };
                self.name(&mut o, f.get("filename"));
                if let Some(id) = f.get("file_id").and_then(Value::as_str) {
                    self.reference(&mut o, "file", id);
                } else if let Some(u) = f.get("file_url").and_then(Value::as_str) {
                    self.reference(&mut o, "url", u);
                } else if let Some(d) = f.get("file_data").and_then(Value::as_str) {
                    if d.starts_with("data:") {
                        self.data_url(&mut o, d);
                    } else {
                        o.source = "base64".into();
                        self.inline(&mut o, d);
                    }
                }
            }
            "input_audio" => {
                o.source = "base64".into();
                let a = b.get("input_audio").unwrap_or(&NULL);
                o.media_type = media(a.get("format")).map(|f| format!("audio/{f}"));
                self.inline(&mut o, a.get("data").and_then(Value::as_str).unwrap_or(""));
                o.dims = None;
                if o.limitation.as_deref() == Some("unknown_header") {
                    o.limitation = None;
                }
            }
            "tool_result" => {
                if let (Some(list), true) = (b.get("content").and_then(Value::as_array), depth < MAX_DEPTH) {
                    for (k, x) in list.iter().enumerate() {
                        self.block(format!("{pos}.{k}"), x, depth + 1);
                    }
                }
                return;
            }
            _ => return,
        }
        self.push(o);
    }
}

/// Byte patterns that every attachment block contains; a body without any of them has no attachments.
pub const MARKERS: [&[u8]; 6] = [b"\"image", b"\"document\"", b"\"container_upload\"", b"\"input_file\"",
                                  b"\"file\"", b"\"input_audio\""];

fn contains(hay: &[u8], needle: &[u8]) -> bool {
    memchr::memmem::find(hay, needle).is_some()
}

/// The attachments in a request body. `api` is `anthropic` (Messages: `system`, `messages[].content[]`) or
/// `openai` (Chat Completions `messages[].content[]`, Responses `input[]` and `input[].content[]`). `project`
/// scopes the fingerprints. Never panics; a body without attachment markers returns at once.
pub fn observe_request(body: &[u8], api: &str, provider: &str, project: &str, keys: &Keys) -> RequestObservation {
    let mut w = Walk { keys, project, provider,
                       out: RequestObservation { api: api.into(), ..Default::default() } };
    if !MARKERS.iter().any(|m| contains(body, m)) {
        return w.out;
    }
    let Ok(v) = serde_json::from_slice::<Value>(body) else {
        w.out.unparsed = true;
        return w.out;
    };
    let lists: Vec<(String, &Value)> = match (v.get("messages"), v.get("input")) {
        (Some(Value::Array(ms)), _) => ms.iter().enumerate().map(|(i, m)| (format!("m{i}"), m)).collect(),
        (None, Some(Value::Array(items))) => items.iter().enumerate().map(|(i, m)| (format!("i{i}"), m)).collect(),
        _ => {
            w.out.unparsed = true;
            return w.out;
        }
    };
    for (pos, m) in lists {
        match m.get("content") {
            Some(Value::Array(blocks)) => {
                for (j, b) in blocks.iter().enumerate() {
                    w.block(format!("{pos}.{j}"), b, 0);
                }
            }
            _ if m.get("type").is_some() => w.block(pos, m, 0),
            _ => {}
        }
    }
    w.out
}

/// One Files API upload, as seen on the way through.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct UploadObservation {
    /// The multipart `file` part was found and read.
    pub found: bool,
    /// Declared media type of the part.
    pub media_type: Option<String>,
    /// From the header bytes.
    pub sniffed_type: Option<String>,
    /// Part size.
    pub bytes: u64,
    /// Image dimensions from the header.
    pub dims: Option<[u32; 2]>,
    /// Keyed fingerprint, scoped to the project.
    pub fingerprint: Option<String>,
    /// Keyed digest of the part's file name.
    pub name_digest: Option<String>,
    /// Lowercase extension of the file name.
    pub extension: Option<String>,
    /// Keyed digest of the file id the provider answered with.
    pub reference: Option<String>,
    /// Why the upload could not be read.
    pub limitation: Option<String>,
}

fn header_param(h: &str, key: &str) -> Option<String> {
    h.split(';').map(str::trim).find_map(|p| {
        let (k, v) = p.split_once('=')?;
        k.trim().eq_ignore_ascii_case(key).then(|| v.trim().trim_matches('"').to_string())
    })
}

fn find(hay: &[u8], needle: &[u8], from: usize) -> Option<usize> {
    if needle.is_empty() || from > hay.len() {
        return None;
    }
    memchr::memmem::find(&hay[from..], needle).map(|p| p + from)
}

/// A multipart/form-data upload (`content_type` is the request's Content-Type header) and the provider's JSON
/// answer (`response`, may be empty): the `file` part's descriptor and the keyed digest of the returned `id`.
pub fn observe_upload(content_type: &str, body: &[u8], response: &[u8], provider: &str, project: &str,
                      keys: &Keys) -> UploadObservation {
    let mut out = UploadObservation::default();
    if let Ok(r) = serde_json::from_slice::<Value>(response) {
        if let Some(id) = r.get("id").and_then(Value::as_str) {
            out.reference = Some(keys.reference(provider, id));
        }
    }
    let Some(boundary) = header_param(content_type, "boundary").filter(|b| !b.is_empty() && b.len() <= 200) else {
        out.limitation = Some("not_multipart".into());
        return out;
    };
    let delim = format!("--{boundary}").into_bytes();
    let mut at = 0;
    while let Some(start) = find(body, &delim, at) {
        let head_start = start + delim.len();
        let Some(head_end) = find(body, b"\r\n\r\n", head_start) else { break };
        let headers = String::from_utf8_lossy(&body[head_start..head_end]);
        let data_start = head_end + 4;
        let end_delim = [b"\r\n".as_slice(), &delim].concat();
        let data_end = find(body, &end_delim, data_start).unwrap_or(body.len());
        let disposition = headers.lines().find(|l| l.to_ascii_lowercase().starts_with("content-disposition"));
        if disposition.and_then(|d| header_param(d, "name")).as_deref() == Some("file") {
            let data = &body[data_start..data_end];
            let (t, dims) = sniff(&data[..data.len().min(HEADER_BYTES)]);
            out.found = true;
            out.bytes = data.len() as u64;
            if data.len() > MAX_UPLOAD_HASH_BYTES {
                out.limitation = Some("too_large".into());
            } else {
                let mut h = keys.hasher(project);
                h.update(data);
                out.fingerprint = Some(hex32(h.finalize()));
            }
            out.sniffed_type = t.map(str::to_string);
            out.dims = dims;
            out.media_type = headers.lines()
                .find(|l| l.to_ascii_lowercase().starts_with("content-type"))
                .and_then(|l| l.split_once(':'))
                .and_then(|(_, v)| media(Some(&Value::from(v.trim()))));
            if let Some(n) = disposition.and_then(|d| header_param(d, "filename")).filter(|n| !n.is_empty()) {
                out.name_digest = Some(keys.name(&n));
                out.extension = extension(&n);
            }
            return out;
        }
        at = data_end;
    }
    out.limitation = Some("no_file_part".into());
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const PNG_1X1: &str = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC";

    fn keys() -> Keys {
        Keys::new(&[7u8; 32])
    }

    fn png(w: u32, h: u32) -> Vec<u8> {
        let mut b = b"\x89PNG\r\n\x1a\n\0\0\0\x0dIHDR".to_vec();
        b.extend_from_slice(&w.to_be_bytes());
        b.extend_from_slice(&h.to_be_bytes());
        b.extend_from_slice(&[8, 2, 0, 0, 0, 0, 0, 0, 0]);
        b
    }

    #[test]
    fn headers_give_type_and_dimensions() {
        assert_eq!(sniff(&png(1920, 1080)), (Some("image/png"), Some([1920, 1080])));
        assert_eq!(sniff(b"GIF89a\x40\x01\xf0\x00rest"), (Some("image/gif"), Some([320, 240])));
        let jpeg = [0xff, 0xd8, 0xff, 0xe0, 0, 4, 0, 0, 0xff, 0xc0, 0, 11, 8, 0x02, 0x58, 0x03, 0x20, 3, 0, 0];
        assert_eq!(sniff(&jpeg), (Some("image/jpeg"), Some([800, 600])));
        let mut vp8x = b"RIFF\0\0\0\0WEBPVP8X\x0a\0\0\0\0\0\0\0".to_vec();
        vp8x.extend_from_slice(&[0x7f, 0x02, 0, 0xdf, 0x01, 0]);
        assert_eq!(sniff(&vp8x), (Some("image/webp"), Some([640, 480])));
        assert_eq!(sniff(b"%PDF-1.7\n"), (Some("application/pdf"), None));
        assert_eq!(sniff(b"hello"), (None, None));
        assert_eq!(sniff(&[0xff, 0xd8, 0xff]), (Some("image/jpeg"), None));
        assert_eq!(sniff(&[]), (None, None));
    }

    #[test]
    fn anthropic_blocks_are_described_without_content() {
        let body = json!({"model": "claude-opus-5-5", "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "see"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_1X1}},
                {"type": "document", "title": "Q3 board pack.pdf",
                 "source": {"type": "file", "file_id": "file_011CNha8iCJcU1wXNR6q4V8w"}},
                {"type": "image", "source": {"type": "url", "url": "https://example.com/secret-plan.png"}},
                {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "abc"}},
                {"type": "container_upload", "file_id": "file_x"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_1X1}}]}]}]});
        let raw = serde_json::to_vec(&body).unwrap();
        let o = observe_request(&raw, "anthropic", "anthropic", "p", &keys());
        let pos: Vec<&str> = o.occurrences.iter().map(|x| x.position.as_str()).collect();
        assert_eq!(pos, ["m0.1", "m0.2", "m0.3", "m0.4", "m0.5", "m1.0.0"]);
        let img = &o.occurrences[0];
        assert_eq!((img.inspection, img.bytes, img.dims), (Some(Inspection::Bytes), Some(69), Some([1, 1])));
        assert_eq!(img.sniffed_type.as_deref(), Some("image/png"));
        assert_eq!(img.fingerprint, o.occurrences[5].fingerprint, "same bytes, same fingerprint");
        let doc = &o.occurrences[1];
        assert_eq!((doc.inspection, doc.limitation.as_deref()), (Some(Inspection::ReferenceOnly), Some("not_fetched")));
        assert!(doc.reference.is_some() && doc.name_digest.is_some() && doc.extension.is_none());
        assert_eq!(o.occurrences[3].bytes, Some(3));
        assert_eq!(o.occurrences[4].block, "container_upload");
        let text = serde_json::to_string(&o).unwrap();
        for secret in ["file_011CNha8iCJcU1wXNR6q4V8w", "secret-plan", "board pack", "example.com", "abc\"", PNG_1X1] {
            assert!(!text.contains(secret), "{secret} leaked");
        }
    }

    #[test]
    fn openai_chat_and_responses_shapes_are_read() {
        let chat = json!({"model": "gpt-4o", "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": format!("data:image/png;base64,{PNG_1X1}"), "detail": "low"}},
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
            {"type": "file", "file": {"filename": "Invoice 2026.PDF", "file_data": "data:application/pdf;base64,JVBERi0xLjcK"}},
            {"type": "file", "file": {"file_id": "file-abc"}}]}]});
        let o = observe_request(&serde_json::to_vec(&chat).unwrap(), "openai", "openai", "p", &keys());
        assert_eq!(o.occurrences.len(), 4);
        assert_eq!((o.occurrences[0].source.as_str(), o.occurrences[0].dims), ("data_url", Some([1, 1])));
        assert_eq!(o.occurrences[1].inspection, Some(Inspection::ReferenceOnly));
        assert_eq!(o.occurrences[2].extension.as_deref(), Some("pdf"));
        assert_eq!(o.occurrences[2].sniffed_type.as_deref(), Some("application/pdf"));
        assert_eq!(o.occurrences[3].source, "file");
        let resp = json!({"model": "gpt-5.5", "input": [{"role": "user", "content": [
            {"type": "input_image", "file_id": "file-1"},
            {"type": "input_file", "file_url": "https://example.com/r.pdf"}]},
            {"type": "input_file", "filename": "x.csv", "file_data": "YSxiCjEsMgo="}]});
        let o = observe_request(&serde_json::to_vec(&resp).unwrap(), "openai", "openai", "p", &keys());
        let blocks: Vec<(&str, &str)> = o.occurrences.iter().map(|x| (x.position.as_str(), x.source.as_str())).collect();
        assert_eq!(blocks, [("i0.0", "file"), ("i0.1", "url"), ("i1", "base64")]);
        assert_eq!(o.occurrences[2].bytes, Some(8));
    }

    #[test]
    fn line_wrapped_base64_reads_like_the_unwrapped_text() {
        let k = keys();
        let wrapped: String = PNG_1X1.as_bytes().chunks(20).map(|c| std::str::from_utf8(c).unwrap())
            .collect::<Vec<_>>().join("
");
        assert_eq!(read_base64(&wrapped, &k, "p"), read_base64(PNG_1X1, &k, "p"));
        let big = STANDARD.encode(vec![7u8; 100_000]);
        let (_, n, head) = read_base64(&big, &k, "p").unwrap();
        assert_eq!((n, head.len()), (100_000, HEADER_BYTES));
    }

    #[test]
    fn fingerprints_are_scoped_and_keyed() {
        let body = json!({"messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_1X1}}]}]});
        let raw = serde_json::to_vec(&body).unwrap();
        let fp = |p: &str, k: &Keys| observe_request(&raw, "anthropic", "anthropic", p, k).occurrences[0].fingerprint.clone();
        assert_eq!(fp("a", &keys()), fp("a", &keys()));
        assert_ne!(fp("a", &keys()), fp("b", &keys()));
        assert_ne!(fp("a", &keys()), fp("a", &Keys::new(&[8u8; 32])));
        assert_ne!(keys().reference("anthropic", "file_1"), keys().reference("openai", "file_1"));
    }

    #[test]
    fn bad_input_never_panics_and_says_why() {
        let k = keys();
        assert_eq!(observe_request(b"", "anthropic", "anthropic", "p", &k).occurrences.len(), 0);
        assert!(observe_request(b"{\"image\": [", "anthropic", "anthropic", "p", &k).unparsed);
        let bad = br#"{"messages":[{"role":"user","content":[{"type":"image","source":{"type":"base64","data":"@@@"}},
            {"type":"image","source":{"type":"base64","data":"aGVsbG8="}},{"type":"image"},{"type":"image","source":7}]}]}"#;
        let o = observe_request(bad, "anthropic", "anthropic", "p", &k);
        let lim: Vec<Option<&str>> = o.occurrences.iter().map(|x| x.limitation.as_deref()).collect();
        assert_eq!(lim, [Some("invalid_base64"), Some("unknown_header"), Some("unknown_source"), Some("unknown_source")]);
        let deep = format!("{}{}", "{\"type\":\"tool_result\",\"content\":[".repeat(50), "]}".repeat(50));
        let body = format!("{{\"messages\":[{{\"role\":\"user\",\"content\":[{deep}, {{\"type\":\"image\"}}]}}]}}");
        let _ = observe_request(body.as_bytes(), "anthropic", "anthropic", "p", &k);
    }

    #[test]
    fn the_cap_truncates_and_counts() {
        let blocks: Vec<Value> = (0..MAX_OCCURRENCES + 5)
            .map(|_| json!({"type": "image", "source": {"type": "url", "url": "https://x/y.png"}})).collect();
        let raw = serde_json::to_vec(&json!({"messages": [{"role": "user", "content": blocks}]})).unwrap();
        let o = observe_request(&raw, "anthropic", "anthropic", "p", &keys());
        assert_eq!((o.occurrences.len(), o.truncated, o.skipped), (MAX_OCCURRENCES, true, 5));
    }

    #[test]
    fn a_huge_upload_is_recorded_but_not_hashed() {
        let mut body = b"--XyZ\r\nContent-Disposition: form-data; name=\"file\"; filename=\"big.bin\"\r\n\r\n".to_vec();
        body.resize(body.len() + MAX_UPLOAD_HASH_BYTES + 1, 7);
        body.extend_from_slice(b"\r\n--XyZ--\r\n");
        let u = observe_upload("multipart/form-data; boundary=XyZ", &body, br#"{"id": "file_9"}"#, "anthropic", "p",
                               &keys());
        assert!(u.found && u.fingerprint.is_none());
        assert_eq!((u.limitation.as_deref(), u.bytes), (Some("too_large"), MAX_UPLOAD_HASH_BYTES as u64 + 1));
        assert!(u.reference.is_some());
    }

    #[test]
    fn file_labels_hide_the_name_and_keep_the_extension() {
        let l = file_label(&keys(), "Payroll March.PNG");
        assert!(l.ends_with(".png") && l.len() == 12 && !l.contains("Payroll"), "{l}");
        assert_eq!(l, file_label(&keys(), "Payroll March.PNG"));
        assert_ne!(l[..8], file_label(&keys(), "Other.png")[..8]);
        assert_eq!(file_label(&keys(), "README").len(), 8);
    }

    #[test]
    fn an_upload_is_read_from_multipart_and_linked_to_the_returned_id() {
        let mut body = b"--XyZ\r\nContent-Disposition: form-data; name=\"purpose\"\r\n\r\nuser_data\r\n--XyZ\r\n\
Content-Disposition: form-data; name=\"file\"; filename=\"Payroll March.png\"\r\nContent-Type: image/png\r\n\r\n".to_vec();
        body.extend_from_slice(&png(640, 480));
        body.extend_from_slice(b"\r\n--XyZ--\r\n");
        let u = observe_upload("multipart/form-data; boundary=XyZ", &body, br#"{"id": "file_9", "type": "file"}"#,
                               "anthropic", "p", &keys());
        assert!(u.found && u.bytes == 33 && u.dims == Some([640, 480]));
        assert_eq!((u.media_type.as_deref(), u.extension.as_deref()), (Some("image/png"), Some("png")));
        assert_eq!(u.reference, Some(keys().reference("anthropic", "file_9")));
        assert!(!serde_json::to_string(&u).unwrap().contains("Payroll"));
        let none = observe_upload("application/json", b"{}", b"", "anthropic", "p", &keys());
        assert_eq!(none.limitation.as_deref(), Some("not_multipart"));
        let nofile = observe_upload("multipart/form-data; boundary=XyZ", b"--XyZ--\r\n", b"", "anthropic", "p", &keys());
        assert_eq!(nofile.limitation.as_deref(), Some("no_file_part"));
    }

    #[test]
    fn extensions_are_bounded() {
        assert_eq!(extension("a/b/Report.XLSX").as_deref(), Some("xlsx"));
        assert_eq!(extension(".bashrc"), None);
        assert_eq!(extension("x.tar.gz").as_deref(), Some("gz"));
        assert_eq!(extension("x.verylongext"), None);
        assert_eq!(extension("x.p df"), None);
    }

    #[test]
    fn malformed_headers_never_panic() {
        let full: Vec<Vec<u8>> = vec![
            png(u32::MAX, u32::MAX),
            b"RIFF\0\0\0\0WEBPVP8X\x0a\0\0\0\0\0\0\0\xff\xff\xff\xff\xff\xff".to_vec(),
            b"RIFF\0\0\0\0WEBPVP8L\x05\0\0\0\x2f\xff\xff\xff\xff".to_vec(),
            b"RIFF\0\0\0\0WEBPVP8 \x0a\0\0\0\0\0\0\0\0\0\0\0\0\0\x9d\x01\x2a\xff\xff\xff\xff".to_vec(),
            vec![0xff, 0xd8, 0xff, 0xe0, 0xff, 0xff, 0, 0, 0xff, 0xc0, 0xff, 0xff, 8, 0xff, 0xff, 0xff, 0xff, 3, 0, 0],
            vec![0xff, 0xd8, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff],
            vec![0xff, 0xd8, 0xff, 0xe0, 0, 0, 0xff, 0xe0, 0, 1, 0xff, 0xd9, 0xff, 0xd9, 0, 0, 0, 0],
            b"GIF89a\xff\xff\xff\xff".to_vec(),
        ];
        for f in &full {
            for n in 0..=f.len() {
                let _ = sniff(&f[..n]); // every truncation
            }
        }
        // huge claimed dimensions are read as numbers, and a request carrying them is observed without panic
        assert_eq!(sniff(&full[0]).1, Some([u32::MAX, u32::MAX]));
        for f in &full {
            let data = base64::Engine::encode(&base64::engine::general_purpose::STANDARD, f);
            let body = json!({"model": "m", "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}]}]});
            let obs = observe_request(body.to_string().as_bytes(), "anthropic", "anthropic", "p", &keys());
            assert_eq!(obs.occurrences.len(), 1);
        }
    }
}
