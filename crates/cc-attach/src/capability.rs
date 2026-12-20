//! The versioned provider capability registry: per provider, which attachment blocks and media types are accepted,
//! how the provider processes them (processing mode), which token-estimation method applies, which model is on
//! which image tier, and what each accounting category costs. Data, not code: `data/capabilities.json`, with the
//! documentation URLs each entry came from. Token rules live here; prices do not (see [`crate::estimate`]).
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// The bundled registry.
pub const BUNDLED: &str = include_str!("../data/capabilities.json");
/// The registry schema this crate reads.
pub const SCHEMA: &str = "cc.attach.capabilities/1";

/// How far a method is implemented.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MethodStatus {
    /// Implemented in [`crate::estimate`]; estimates come out as numbers.
    Implemented,
    /// Documented by the provider, not implemented here: estimates are unavailable.
    Documented,
    /// No reliable estimate exists (for example no per-page constant).
    Unavailable,
    /// The content does not enter the model context directly.
    NotApplicable,
}

/// One image tier's limits.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct TierLimits {
    /// Longest side after downscaling, px.
    pub max_edge_px: u32,
    /// Visual-token budget per image.
    pub max_visual_tokens: u32,
}

/// A token-estimation method.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Method {
    /// Implementation status.
    pub status: MethodStatus,
    /// What the provider documents, in one paragraph.
    pub summary: String,
    /// Tier limits (image methods with tiers).
    #[serde(default)]
    pub tiers: BTreeMap<String, TierLimits>,
    /// Documentation URLs.
    #[serde(default)]
    pub sources: Vec<String>,
}

/// How a model id is matched.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ModelMatch {
    /// The id, or the id followed by `-`, `@` or `[` and anything (a family and its dated or suffixed ids).
    Prefix,
    /// The id alone or followed by `-YYYYMMDD` (so `claude-opus-4` never matches `claude-opus-4-9`).
    Dated,
}

/// Which image tier a model is on.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ImageTier {
    /// Provider id.
    pub provider: String,
    /// Model id or family prefix.
    pub model: String,
    /// How `model` is matched.
    #[serde(rename = "match")]
    pub matching: ModelMatch,
    /// Tier name, a key of the method's `tiers`.
    pub tier: String,
}

/// How a provider processes one block type and media type.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FormatRule {
    /// Provider id.
    pub provider: String,
    /// Request block type (`image`, `document`, `image_url`, `input_file`, ...).
    pub block: String,
    /// Accepted media types; `["*"]` is any; empty means the block carries no media type.
    pub media_types: Vec<String>,
    /// Processing mode (`visual`, `text_and_page_images`, `text`, `text_extraction`, ...).
    pub mode: String,
    /// Key of the estimation method in [`Registry::methods`].
    pub method: String,
}

/// One accounting category of one provider.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Accounting {
    /// Provider id.
    pub provider: String,
    /// `inference`, `file_storage`, `upload_bandwidth` or `retrieval_tools`.
    pub category: String,
    /// `documented` or `unavailable`.
    pub status: String,
    /// What the provider states.
    pub note: String,
    /// Documentation URLs.
    #[serde(default)]
    pub sources: Vec<String>,
}

/// The registry.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Registry {
    /// Must be [`SCHEMA`].
    pub schema: String,
    /// Registry version, carried by every estimate.
    pub version: String,
    /// When the provider documentation was read.
    pub retrieved: String,
    /// Estimation methods by key.
    pub methods: BTreeMap<String, Method>,
    /// Image tiers.
    pub image_tiers: Vec<ImageTier>,
    /// Block and media-type rules.
    pub formats: Vec<FormatRule>,
    /// Accounting categories.
    pub accounting: Vec<Accounting>,
}

/// The id with `[...]` suffixes (`[1m]`) removed, lowercased.
pub fn normalize_model(model: &str) -> String {
    let m = model.trim();
    let m = m.split('[').next().unwrap_or("");
    m.to_ascii_lowercase()
}

fn matches(rule: &ImageTier, model: &str) -> bool {
    let Some(rest) = model.strip_prefix(rule.model.as_str()) else { return false };
    match rule.matching {
        ModelMatch::Prefix => rest.is_empty() || rest.starts_with(['-', '@', '[']),
        ModelMatch::Dated => {
            rest.is_empty()
                || (rest.len() == 9 && rest.starts_with('-') && rest[1..].bytes().all(|b| b.is_ascii_digit()))
        }
    }
}

impl Registry {
    /// Parses and validates a registry: the schema, a version, every format's method and every tier name exist.
    pub fn from_json(json: &str) -> Result<Registry, String> {
        let r: Registry = serde_json::from_str(json).map_err(|e| format!("invalid registry: {e}"))?;
        if r.schema != SCHEMA {
            return Err(format!("unsupported registry schema '{}'", r.schema));
        }
        if r.version.is_empty() {
            return Err("registry has no version".into());
        }
        for f in &r.formats {
            if !r.methods.contains_key(&f.method) {
                return Err(format!("format {}/{} names unknown method '{}'", f.provider, f.block, f.method));
            }
        }
        let tiered: Vec<&Method> = r.methods.values().filter(|m| !m.tiers.is_empty()).collect();
        for t in &r.image_tiers {
            if !tiered.iter().any(|m| m.tiers.contains_key(&t.tier)) {
                return Err(format!("image tier '{}' of {} is not defined by any method", t.tier, t.model));
            }
        }
        Ok(r)
    }

    /// The bundled registry (validated by a test, so this never fails).
    pub fn bundled() -> Registry {
        Registry::from_json(BUNDLED).expect("bundled capability registry is valid")
    }

    /// 16 hex of BLAKE3 over the canonical (re-serialized) registry: changes whenever any entry changes.
    pub fn digest(&self) -> String {
        let canon = serde_json::to_string(self).unwrap_or_default();
        blake3::hash(canon.as_bytes()).to_hex().as_str()[..16].to_string()
    }

    /// The rule for `provider` / `block` / `media_type`: an exact media type first, then `*`, then a rule with no
    /// media types (blocks that carry none); with no media type given, the block's only rule when it has exactly
    /// one (an `image` by file id is an image whatever its type). `None`: the registry does not know this.
    pub fn format(&self, provider: &str, block: &str, media_type: Option<&str>) -> Option<&FormatRule> {
        let same = |f: &&FormatRule| f.provider == provider && f.block == block;
        let mt = media_type.map(|m| m.to_ascii_lowercase());
        if let Some(mt) = &mt {
            if let Some(f) = self.formats.iter().filter(same).find(|f| f.media_types.iter().any(|t| t == mt)) {
                return Some(f);
            }
            if let Some(f) = self.formats.iter().filter(same).find(|f| f.media_types.iter().any(|t| t == "*")) {
                return Some(f);
            }
        }
        if let Some(f) = self.formats.iter().filter(same).find(|f| f.media_types.is_empty()) {
            return Some(f);
        }
        let mut all = self.formats.iter().filter(same);
        match (mt, all.next(), all.next()) {
            (None, Some(only), None) => Some(only),
            _ => None,
        }
    }

    /// The image tier of `model` at `provider` (longest matching rule wins); `None`: unknown model.
    pub fn image_tier(&self, provider: &str, model: &str) -> Option<&ImageTier> {
        let m = normalize_model(model);
        self.image_tiers
            .iter()
            .filter(|t| t.provider == provider && matches(t, &m))
            .max_by_key(|t| t.model.len())
    }

    /// The method named `key`.
    pub fn method(&self, key: &str) -> Option<&Method> {
        self.methods.get(key)
    }

    /// The accounting entry for `provider` / `category`; `None` is "unavailable".
    pub fn accounting(&self, provider: &str, category: &str) -> Option<&Accounting> {
        self.accounting.iter().find(|a| a.provider == provider && a.category == category)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_bundled_registry_is_valid_versioned_and_cites_every_method() {
        let r = Registry::bundled();
        assert_eq!(r.schema, SCHEMA);
        assert_eq!(r.version, "2026-10-17.1");
        for (k, m) in &r.methods {
            assert!(!m.sources.is_empty(), "{k} has no source");
            assert!(m.sources.iter().all(|s| s.starts_with("https://")), "{k}");
        }
        assert_eq!(r.digest().len(), 16);
    }

    #[test]
    fn tiers_match_families_and_dated_ids_but_not_later_versions() {
        let r = Registry::bundled();
        let tier = |m: &str| r.image_tier("anthropic", m).map(|t| t.tier.as_str());
        assert_eq!(tier("claude-opus-5-5"), Some("high"));
        assert_eq!(tier("claude-opus-4-7"), Some("high"));
        assert_eq!(tier("claude-opus-4-6[1m]"), Some("standard"));
        assert_eq!(tier("Claude-Haiku-4-5-20251001"), Some("standard"));
        assert_eq!(tier("claude-opus-4-20250514"), Some("standard"));
        assert_eq!(tier("claude-opus-4"), Some("standard"));
        assert_eq!(tier("claude-opus-4-9"), None, "a later 4.x is not assumed standard");
        assert_eq!(tier("claude-opus-50"), None);
        assert_eq!(tier("gpt-4o"), None);
        assert_eq!(r.image_tier("openai", "claude-opus-5-5"), None);
    }

    #[test]
    fn formats_resolve_exact_then_wildcard_then_typeless() {
        let r = Registry::bundled();
        assert_eq!(r.format("anthropic", "image", Some("IMAGE/PNG")).unwrap().mode, "visual");
        assert_eq!(r.format("anthropic", "document", Some("application/pdf")).unwrap().mode, "text_and_page_images");
        assert_eq!(r.format("anthropic", "image", Some("image/tiff")), None);
        assert_eq!(r.format("anthropic", "container_upload", None).unwrap().mode, "tool_container");
        assert_eq!(r.format("openai", "input_file", Some("text/csv")).unwrap().mode, "spreadsheet_augmentation");
        assert_eq!(r.format("openai", "input_file", Some("application/msword")).unwrap().mode, "text_extraction");
        assert_eq!(r.format("mistral", "image", Some("image/png")), None);
        assert_eq!(r.format("anthropic", "image", None).unwrap().mode, "visual");
        assert_eq!(r.format("anthropic", "document", None), None, "a PDF or a text document: unknown");
    }

    #[test]
    fn a_registry_naming_an_unknown_method_or_schema_is_refused() {
        let mut v: serde_json::Value = serde_json::from_str(BUNDLED).unwrap();
        v["formats"][0]["method"] = "nope".into();
        assert!(Registry::from_json(&v.to_string()).unwrap_err().contains("unknown method"));
        let mut v: serde_json::Value = serde_json::from_str(BUNDLED).unwrap();
        v["schema"] = "cc.attach.capabilities/9".into();
        assert!(Registry::from_json(&v.to_string()).unwrap_err().contains("unsupported registry schema"));
        let mut v: serde_json::Value = serde_json::from_str(BUNDLED).unwrap();
        v["image_tiers"][0]["tier"] = "ultra".into();
        assert!(Registry::from_json(&v.to_string()).is_err());
    }

    #[test]
    fn a_changed_entry_changes_the_digest() {
        let a = Registry::bundled();
        let mut b = a.clone();
        b.image_tiers.pop();
        assert_ne!(a.digest(), b.digest());
    }

    #[test]
    fn accounting_is_per_provider_and_category() {
        let r = Registry::bundled();
        assert!(r.accounting("anthropic", "file_storage").unwrap().note.contains("free"));
        assert_eq!(r.accounting("openai", "file_storage").unwrap().status, "unavailable");
        assert!(r.accounting("gemini", "inference").is_none());
    }
}
