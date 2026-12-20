//! The one call a host makes per request or upload: observe (no lock), record in the bounded registry (one lock),
//! estimate, and return a content-free report: a summary for the trace and one ledger row per event, already in
//! the `cc_attachment_events` shape, so the host only inserts.
use serde::Serialize;
use std::sync::Mutex;

use crate::capability::Registry as Capabilities;
use crate::estimate::{estimate, Basis, Estimate, Input, Reason};
use crate::observe::{observe_request, observe_upload, Keys, Occurrence};
use crate::registry::{Limits, Registry, Resolution, Stats};

/// One `cc_attachment_events` row. No content, names, URLs or file ids: digests, enums and counts.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Row {
    /// `upload` or `inclusion`.
    pub event: &'static str,
    /// `anthropic` or `openai`.
    pub api: String,
    /// Model requested (inclusions).
    pub model: String,
    /// Position in the request (inclusions).
    pub position: String,
    /// Block type (inclusions) or `upload`.
    pub block: String,
    /// Source kind.
    pub source: String,
    /// `bytes`, `text` or `reference_only`.
    pub inspection: String,
    /// Declared media type.
    pub media_type: Option<String>,
    /// Sniffed media type.
    pub sniffed_type: Option<String>,
    /// Lowercase extension.
    pub extension: Option<String>,
    /// Bytes.
    pub bytes: Option<u64>,
    /// Width, px.
    pub width: Option<u32>,
    /// Height, px.
    pub height: Option<u32>,
    /// Attachment id.
    pub attachment_id: Option<String>,
    /// Keyed name digest.
    pub name_digest: Option<String>,
    /// Keyed reference digest.
    pub reference_digest: Option<String>,
    /// `inline`, `mapped`, `unresolved`, `text`, or `upload`.
    pub resolution: String,
    /// A repeat inclusion or a repeat upload.
    pub repeat: bool,
    /// Seen earlier in the same request.
    pub duplicate_in_request: bool,
    /// `estimated` or `unavailable`.
    pub est_status: &'static str,
    /// Estimated tokens.
    pub est_tokens: Option<u64>,
    /// Estimation method.
    pub est_method: Option<String>,
    /// Why unavailable.
    pub est_reason: Option<Reason>,
    /// Capability registry version.
    pub registry_version: String,
    /// What could not be read.
    pub limitation: Option<String>,
}

/// The per-request summary for the trace step detail.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Summary {
    /// Occurrences.
    pub occurrences: u64,
    /// Occurrences beyond the per-request cap (counted, not described).
    pub skipped: u64,
    /// By block type.
    pub by_block: std::collections::BTreeMap<String, u64>,
    /// Occurrences whose bytes were read.
    pub inspected: u64,
    /// Occurrences seen by reference only (never fetched).
    pub reference_only: u64,
    /// References resolved through an upload mapping.
    pub mapped: u64,
    /// Repeat inclusions.
    pub repeats: u64,
    /// Decoded bytes read.
    pub bytes: u64,
    /// Sum of the estimates that are numbers.
    pub est_tokens: u64,
    /// Occurrences with an estimate.
    pub estimated: u64,
    /// Occurrences without one.
    pub unavailable: u64,
    /// Capability registry version.
    pub registry_version: String,
}

/// The report of one request or upload.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Report {
    /// Summary.
    pub summary: Summary,
    /// Ledger rows.
    pub rows: Vec<Row>,
    /// The body was not parsable JSON.
    pub unparsed: bool,
}

impl Report {
    /// One line for the trace step's decision text.
    pub fn decision(&self) -> String {
        let s = &self.summary;
        let blocks: Vec<String> = s.by_block.iter().map(|(b, n)| format!("{n} {b}")).collect();
        let est = if s.estimated == 0 {
            "no estimate".to_string()
        } else {
            format!("est. {} tokens for {} of {}", s.est_tokens, s.estimated, s.occurrences)
        };
        format!("{} attachment(s): {}; {} by reference (not fetched); {} repeat; {est}",
                s.occurrences, blocks.join(", "), s.reference_only, s.repeats)
    }
}

/// Dimensions, media type and where they came from, per occurrence.
type Known = (Option<[u32; 2]>, Option<String>, Basis);

/// An observer: keys, the capability registry and the bounded registry.
pub struct Observer {
    keys: Keys,
    caps: Capabilities,
    state: Mutex<Registry>,
}

fn est_fields(row: &mut Row, e: &Estimate) {
    match e {
        Estimate::Estimated { tokens, method, .. } => {
            row.est_status = "estimated";
            row.est_tokens = Some(*tokens);
            row.est_method = Some(method.clone());
        }
        Estimate::Unavailable { reason, method, .. } => {
            row.est_status = "unavailable";
            row.est_reason = Some(*reason);
            row.est_method = method.clone();
        }
    }
}

impl Observer {
    /// A new observer with the installation secret and limits.
    pub fn new(secret: &[u8; 32], limits: Limits) -> Observer {
        Observer { keys: Keys::new(secret), caps: Capabilities::bundled(), state: Mutex::new(Registry::new(limits)) }
    }

    /// The keyed account scope of a credential.
    pub fn account_scope(&self, provider: &str, credential: &str) -> String {
        self.keys.account_scope(provider, credential)
    }

    /// The provider deleted `file_id` (`DELETE /v1/files/<id>` answered 2xx): forget its mapping so a later
    /// reference reads as unresolved. Returns whether a mapping existed.
    pub fn forget_file(&self, provider: &str, account: &str, file_id: &str) -> bool {
        let reference = self.keys.reference(provider, file_id);
        self.lock().forget_reference(account, &reference)
    }

    /// The capability registry.
    pub fn capabilities(&self) -> &Capabilities {
        &self.caps
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Registry> {
        self.state.lock().unwrap_or_else(|p| p.into_inner())
    }

    /// Observes and records one model request.
    #[allow(clippy::too_many_arguments)]
    pub fn request(&self, body: &[u8], api: &str, provider: &str, model: &str, scope: &str, account: &str,
                   now: u64) -> Report {
        let obs = observe_request(body, api, provider, scope, &self.keys);
        let mut report = Report { unparsed: obs.unparsed, ..Default::default() };
        report.summary.registry_version = self.caps.version.clone();
        report.summary.skipped = obs.skipped;
        if obs.occurrences.is_empty() {
            return report;
        }
        // Per occurrence: dimensions and media type, from the block itself or (for a mapped reference) from the
        // attachment recorded at upload.
        let (resolved, known): (Vec<_>, Vec<Known>) = {
            let mut reg = self.lock();
            let resolved = reg.record_request(scope, account, &obs, now);
            let known = resolved.iter().zip(&obs.occurrences).map(|(r, o)| {
                let declared = o.media_type.clone().or_else(|| o.sniffed_type.clone());
                if r.resolution == Resolution::Mapped {
                    let a = r.fingerprint.as_deref().and_then(|fp| reg.attachment(scope, fp));
                    let mt = declared.or_else(|| a.and_then(|a| a.media_type.clone().or_else(|| a.sniffed_type.clone())));
                    (o.dims.or_else(|| a.and_then(|a| a.dims)), mt, Basis::RecordedDims)
                } else {
                    (o.dims, declared, Basis::HeaderDims)
                }
            }).collect();
            (resolved, known)
        };
        for ((occ, r), (d, mt, basis)) in obs.occurrences.iter().zip(&resolved).zip(known) {
            let e = estimate(&self.caps, &Input {
                provider, model, block: &occ.block, media_type: mt.as_deref(), dims: d.map(|[w, h]| (w, h)), basis });
            let mut row = row_of(occ, api, model, &self.caps.version);
            row.attachment_id = r.attachment.clone();
            row.resolution = serde_json::to_value(r.resolution).ok().and_then(|v| v.as_str().map(String::from))
                .unwrap_or_default();
            row.repeat = r.repeat;
            row.duplicate_in_request = r.duplicate_in_request;
            if row.width.is_none() {
                if let Some([w, h]) = d {
                    row.width = Some(w);
                    row.height = Some(h);
                }
            }
            est_fields(&mut row, &e);
            let s = &mut report.summary;
            s.occurrences += 1;
            *s.by_block.entry(occ.block.clone()).or_default() += 1;
            s.inspected += u64::from(occ.inspection == Some(crate::observe::Inspection::Bytes));
            s.reference_only += u64::from(occ.inspection == Some(crate::observe::Inspection::ReferenceOnly));
            s.mapped += u64::from(r.resolution == Resolution::Mapped);
            s.repeats += u64::from(r.repeat);
            s.bytes += if occ.inspection == Some(crate::observe::Inspection::Bytes) { occ.bytes.unwrap_or(0) } else { 0 };
            match e.tokens() {
                Some(t) => {
                    s.est_tokens += t;
                    s.estimated += 1;
                }
                None => s.unavailable += 1,
            }
            report.rows.push(row);
        }
        report
    }

    /// Observes and records one Files API upload and the provider's answer.
    #[allow(clippy::too_many_arguments)]
    pub fn upload(&self, content_type: &str, body: &[u8], response: &[u8], api: &str, provider: &str, scope: &str,
                  account: &str, now: u64) -> Report {
        let u = observe_upload(content_type, body, response, provider, scope, &self.keys);
        let ev = self.lock().record_upload(scope, account, &u, now);
        let row = Row {
            event: "upload", api: api.into(), block: "upload".into(), source: "multipart".into(),
            inspection: if u.found { "bytes" } else { "reference_only" }.into(), media_type: u.media_type.clone(),
            sniffed_type: u.sniffed_type.clone(), extension: u.extension.clone(),
            bytes: u.found.then_some(u.bytes), width: u.dims.map(|d| d[0]), height: u.dims.map(|d| d[1]),
            attachment_id: ev.attachment.clone(), name_digest: u.name_digest.clone(), reference_digest: u.reference.clone(),
            resolution: if ev.mapped { "mapped" } else { "upload" }.into(), repeat: ev.repeat, est_status: "unavailable",
            est_reason: Some(Reason::NotInContext), registry_version: self.caps.version.clone(),
            limitation: u.limitation.clone(), ..Default::default()
        };
        Report { summary: Summary { registry_version: self.caps.version.clone(), bytes: row.bytes.unwrap_or(0),
                                    inspected: u64::from(u.found), ..Default::default() },
                 rows: vec![row], unparsed: false }
    }

    /// Registry counters.
    pub fn stats(&self) -> Stats {
        self.lock().stats()
    }
}

fn row_of(o: &Occurrence, api: &str, model: &str, version: &str) -> Row {
    Row {
        event: "inclusion", api: api.into(), model: model.chars().take(128).collect(), position: o.position.clone(),
        block: o.block.clone(), source: o.source.clone(),
        inspection: o.inspection.and_then(|i| serde_json::to_value(i).ok()).and_then(|v| v.as_str().map(String::from))
            .unwrap_or_else(|| "none".into()),
        media_type: o.media_type.clone(), sniffed_type: o.sniffed_type.clone(), extension: o.extension.clone(),
        bytes: o.bytes, width: o.dims.map(|d| d[0]), height: o.dims.map(|d| d[1]), name_digest: o.name_digest.clone(),
        reference_digest: o.reference.clone(), registry_version: version.into(), limitation: o.limitation.clone(),
        est_status: "unavailable", ..Default::default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn png_b64(w: u32, h: u32) -> String {
        use base64::Engine;
        let mut b = b"\x89PNG\r\n\x1a\n\0\0\0\x0dIHDR".to_vec();
        b.extend_from_slice(&w.to_be_bytes());
        b.extend_from_slice(&h.to_be_bytes());
        b.extend_from_slice(&[8, 2, 0, 0, 0, 0, 0, 0, 0]);
        base64::engine::general_purpose::STANDARD.encode(b)
    }

    fn body(blocks: serde_json::Value) -> Vec<u8> {
        serde_json::to_vec(&json!({"model": "claude-opus-4-6", "messages": [{"role": "user", "content": blocks}]}))
            .unwrap()
    }

    #[test]
    fn a_request_report_has_a_row_per_occurrence_and_an_honest_summary() {
        let o = Observer::new(&[1; 32], Limits::default());
        let b = body(json!([
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64(1920, 1080)}},
            {"type": "document", "source": {"type": "file", "file_id": "file_1"}}]));
        let r = o.request(&b, "anthropic", "anthropic", "claude-opus-4-6", "local", "acct", 10);
        assert_eq!(r.rows.len(), 2);
        assert_eq!((r.rows[0].est_status, r.rows[0].est_tokens), ("estimated", Some(1560)));
        // a document by file id with no upload seen: its media type (PDF or text) is unknown
        assert_eq!((r.rows[1].est_status, r.rows[1].est_reason), ("unavailable", Some(Reason::UnknownFormat)));
        let s = &r.summary;
        assert_eq!((s.occurrences, s.inspected, s.reference_only, s.estimated, s.unavailable, s.est_tokens),
                   (2, 1, 1, 1, 1, 1560));
        assert_eq!(r.decision(),
                   "2 attachment(s): 1 document, 1 image; 1 by reference (not fetched); 0 repeat; est. 1560 tokens for 1 of 2");
        let again = o.request(&b, "anthropic", "anthropic", "claude-opus-4-6", "local", "acct", 11);
        assert!(again.rows[0].repeat && again.summary.repeats == 1);
    }

    #[test]
    fn a_text_only_request_returns_an_empty_report_without_touching_the_registry() {
        let o = Observer::new(&[1; 32], Limits::default());
        let r = o.request(&body(json!([{"type": "text", "text": "hi"}])), "anthropic", "anthropic", "m", "local", "", 1);
        assert!(r.rows.is_empty() && r.summary.occurrences == 0 && !r.unparsed);
        assert_eq!(o.stats().inclusions, 0);
    }

    #[test]
    fn an_upload_then_a_reference_estimates_from_the_recorded_dimensions() {
        use base64::Engine;
        let o = Observer::new(&[1; 32], Limits::default());
        let png = base64::engine::general_purpose::STANDARD.decode(png_b64(1000, 1000)).unwrap();
        let mut mp = b"--B\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.png\"\r\nContent-Type: image/png\r\n\r\n".to_vec();
        mp.extend_from_slice(&png);
        mp.extend_from_slice(b"\r\n--B--\r\n");
        let up = o.upload("multipart/form-data; boundary=B", &mp, br#"{"id":"file_7"}"#, "anthropic", "anthropic",
                          "local", "acct", 1);
        assert_eq!((up.rows[0].event, up.rows[0].resolution.as_str(), up.rows[0].width), ("upload", "mapped", Some(1000)));
        let b = body(json!([{"type": "image", "source": {"type": "file", "file_id": "file_7"}}]));
        let r = o.request(&b, "anthropic", "anthropic", "claude-opus-4-6", "local", "acct", 2);
        assert_eq!((r.rows[0].resolution.as_str(), r.rows[0].est_tokens), ("mapped", Some(1296)));
        assert_eq!(r.rows[0].attachment_id, up.rows[0].attachment_id);
        let other = o.request(&b, "anthropic", "anthropic", "claude-opus-4-6", "local", "other-acct", 3);
        assert_eq!((other.rows[0].resolution.as_str(), other.rows[0].est_reason),
                   ("unresolved", Some(Reason::DimensionsUnknown)));
    }

    #[test]
    fn rows_never_carry_names_ids_urls_or_bytes() {
        let o = Observer::new(&[1; 32], Limits::default());
        let data = png_b64(10, 10);
        let b = body(json!([
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
            {"type": "document", "title": "Payroll March", "source": {"type": "file", "file_id": "file_SECRET"}},
            {"type": "image", "source": {"type": "url", "url": "https://intranet.example/payroll.png"}}]));
        let text = serde_json::to_string(&o.request(&b, "anthropic", "anthropic", "m", "local", "a", 1)).unwrap();
        for s in ["Payroll", "file_SECRET", "intranet", data.as_str()] {
            assert!(!text.contains(s), "{s}");
        }
    }

    #[test]
    fn absurd_claimed_dimensions_estimate_without_overflow_or_panic() {
        let o = Observer::new(&[1; 32], Limits::default());
        for (w, h) in [(u32::MAX, u32::MAX), (0, 0), (1, u32::MAX), (u32::MAX, 0)] {
            let b = body(json!([{"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                              "data": png_b64(w, h)}}]));
            let r = o.request(&b, "anthropic", "anthropic", "claude-opus-4-6", "local", "acct", 10);
            assert_eq!(r.rows.len(), 1);
        }
    }
}
