//! The provider table (preset catalogue) and the schema the UI renders its dropdowns from.

use crate::roles;
use serde_json::{json, Value};

/// Data classes, narrowest exposure first. `local`: on this machine. `self_hosted`: the organisation's own network.
/// `third_party`: anyone else.
pub const DATA_CLASSES: [&str; 3] = ["local", "self_hosted", "third_party"];
/// How much of a request a model may be sent, least first.
pub const HANDLING: [&str; 3] = ["metadata_only", "redacted", "full"];

/// One provider preset.
pub struct Provider {
    pub id: &'static str,
    pub label: &'static str,
    /// Wire protocol the Test and the calls use.
    pub protocol: &'static str,
    pub default_endpoint: &'static str,
    /// `required`, `optional` or `none`.
    pub credential: &'static str,
    pub credential_example: &'static str,
    pub default_class: &'static str,
    /// A hosted service: always `third_party`, never declarable as anything else.
    pub hosted: bool,
    /// Extra fields the provider needs (`region`, `project`, `api_version`).
    pub extra: &'static [&'static str],
    pub discovery: &'static str,
    /// The guided-setup door this preset belongs to.
    pub door: &'static str,
    /// Roles that cannot use this provider (it has no such API).
    pub lacks: &'static [&'static str],
    pub note: &'static str,
}

pub static PROVIDERS: [Provider; 12] = [
    Provider { id: "anthropic", label: "Anthropic", protocol: "anthropic", default_endpoint: "https://api.anthropic.com", credential: "required",
        credential_example: "env:CC_MODEL_SECRET_ANTHROPIC", default_class: "third_party", hosted: true, extra: &[], discovery: "none", door: "hosted_api",
        lacks: &["embedder"], note: "Claude models." },
    Provider { id: "openai", label: "OpenAI", protocol: "openai", default_endpoint: "https://api.openai.com", credential: "required",
        credential_example: "env:CC_MODEL_SECRET_OPENAI", default_class: "third_party", hosted: true, extra: &[], discovery: "openai_models", door: "hosted_api",
        lacks: &[], note: "OpenAI models." },
    Provider { id: "azure_openai", label: "Azure OpenAI", protocol: "azure_openai", default_endpoint: "", credential: "required",
        credential_example: "env:CC_MODEL_SECRET_AZURE_OPENAI", default_class: "third_party", hosted: true, extra: &["api_version"], discovery: "none",
        door: "hosted_api", lacks: &[], note: "Your Azure resource endpoint; models are deployment names." },
    Provider { id: "bedrock", label: "AWS Bedrock", protocol: "bedrock", default_endpoint: "", credential: "required",
        credential_example: "env:CC_MODEL_SECRET_AWS_PROFILE", default_class: "third_party", hosted: true, extra: &["region"], discovery: "none", door: "hosted_api",
        lacks: &[], note: "Endpoint is derived from the region." },
    Provider { id: "vertex", label: "Google Vertex AI", protocol: "vertex", default_endpoint: "", credential: "required",
        credential_example: "file:vertex-service-account.json", default_class: "third_party", hosted: true, extra: &["region", "project"],
        discovery: "none", door: "hosted_api", lacks: &[], note: "Endpoint is derived from the region and project." },
    Provider { id: "mistral", label: "Mistral", protocol: "openai", default_endpoint: "https://api.mistral.ai", credential: "required",
        credential_example: "env:CC_MODEL_SECRET_MISTRAL", default_class: "third_party", hosted: true, extra: &[], discovery: "openai_models", door: "hosted_api",
        lacks: &[], note: "OpenAI-compatible wire format." },
    Provider { id: "openrouter", label: "OpenRouter", protocol: "openai", default_endpoint: "https://openrouter.ai/api", credential: "required",
        credential_example: "env:CC_MODEL_SECRET_OPENROUTER", default_class: "third_party", hosted: true, extra: &[], discovery: "openai_models",
        door: "hosted_api", lacks: &[], note: "A router in front of many providers; your data goes to it and onward." },
    Provider { id: "ollama", label: "Ollama", protocol: "ollama", default_endpoint: "http://localhost:11434", credential: "none",
        credential_example: "", default_class: "local", hosted: false, extra: &[], discovery: "ollama_tags", door: "local_slm", lacks: &[],
        note: "Small models on this machine; nothing leaves it." },
    Provider { id: "lm_studio", label: "LM Studio", protocol: "openai", default_endpoint: "http://localhost:1234", credential: "none",
        credential_example: "", default_class: "local", hosted: false, extra: &[], discovery: "openai_models", door: "local_slm", lacks: &[],
        note: "Local server with an OpenAI-compatible API." },
    Provider { id: "vllm", label: "vLLM", protocol: "openai", default_endpoint: "http://localhost:8000", credential: "optional",
        credential_example: "env:CC_MODEL_SECRET_VLLM", default_class: "self_hosted", hosted: false, extra: &[], discovery: "openai_models", door: "own_endpoint",
        lacks: &[], note: "Your own inference server." },
    Provider { id: "litellm", label: "LiteLLM", protocol: "openai", default_endpoint: "http://localhost:4000", credential: "optional",
        credential_example: "env:CC_MODEL_SECRET_LITELLM", default_class: "self_hosted", hosted: false, extra: &[], discovery: "openai_models",
        door: "own_endpoint", lacks: &[], note: "Your own LiteLLM proxy; set the data class to match where it sends data." },
    Provider { id: "openai_compatible", label: "Other OpenAI-compatible endpoint", protocol: "openai", default_endpoint: "", credential: "optional",
        credential_example: "env:CC_MODEL_SECRET_MY_ENDPOINT", default_class: "third_party", hosted: false, extra: &[], discovery: "openai_models",
        door: "own_endpoint", lacks: &[], note: "Any server that speaks the OpenAI chat API." },
];

pub fn provider(id: &str) -> Option<&'static Provider> {
    PROVIDERS.iter().find(|p| p.id == id)
}

/// Where a host sits: `loopback`, `private` (RFC 1918, link-local, `.local`, `.internal`, `.svc`, a bare name) or `public`.
pub fn host_class(host: &str) -> &'static str {
    let h = host.trim_matches(|c| c == '[' || c == ']').to_ascii_lowercase();
    if h == "localhost" || h == "::1" || h.starts_with("127.") || h.ends_with(".localhost") {
        return "loopback";
    }
    let parts: Vec<&str> = h.split('.').collect();
    let o: Vec<u32> = parts.iter().filter_map(|p| p.parse().ok()).collect();
    if parts.len() == 4 && o.len() == 4 {
        let private = o[0] == 10 || (o[0] == 192 && o[1] == 168) || (o[0] == 172 && (16..=31).contains(&o[1])) || (o[0] == 169 && o[1] == 254);
        return if private { "private" } else { "public" };
    }
    if h.contains(':') {
        return if h.starts_with("fc") || h.starts_with("fd") || h.starts_with("fe80") { "private" } else { "public" };
    }
    if !h.contains('.') || h.ends_with(".local") || h.ends_with(".internal") || h.ends_with(".svc") || h.ends_with(".lan") {
        return "private";
    }
    "public"
}

/// `(scheme, host)` of an http(s) URL, or None.
pub fn split_url(u: &str) -> Option<(&str, String)> {
    let (scheme, rest) = if let Some(r) = u.strip_prefix("https://") {
        ("https", r)
    } else if let Some(r) = u.strip_prefix("http://") {
        ("http", r)
    } else {
        return None;
    };
    let auth = rest.split(['/', '?', '#']).next().unwrap_or("");
    let host = if let Some(stripped) = auth.strip_prefix('[') {
        stripped.split(']').next().unwrap_or("").to_string()
    } else {
        auth.split(':').next().unwrap_or("").to_string()
    };
    if host.is_empty() {
        None
    } else {
        Some((scheme, host))
    }
}

/// The data classes a connection of this provider may declare: a hosted service is always `third_party`.
pub fn allowed_classes(p: &Provider) -> Vec<&'static str> {
    if p.hosted {
        vec!["third_party"]
    } else {
        DATA_CLASSES.to_vec()
    }
}

/// The schema the UI renders its dropdowns and guided setup from (no hard-coded option lists in the browser).
pub fn schema() -> Value {
    let providers: Vec<Value> = PROVIDERS
        .iter()
        .map(|p| {
            json!({
                "id": p.id, "label": p.label, "protocol": p.protocol, "default_endpoint": p.default_endpoint, "credential": p.credential,
                "credential_example": p.credential_example, "default_data_class": p.default_class, "hosted": p.hosted,
                "extra_fields": p.extra, "discovery": p.discovery, "door": p.door, "unsupported_roles": p.lacks, "note": p.note,
                "allowed_data_classes": allowed_classes(p),
            })
        })
        .collect();
    json!({
        "providers": providers,
        "data_classes": DATA_CLASSES,
        "data_class_help": {"local": "Runs on this machine; nothing leaves it.", "self_hosted": "Runs in your own network.",
            "third_party": "Run by someone else; content is sent only when policy and an admin allow it."},
        "handling": HANDLING,
        "content_allowed": ["none", "redacted", "full"],
        "content_allowed_help": {"none": "No content: metadata only.", "redacted": "Text with secrets and personal data removed.", "full": "The text as it is."},
        "handling_help": {"metadata_only": "Counts, ids and codes only; no text.", "redacted": "Text with secrets and personal data removed.", "full": "The text as it is."},
        "roles": roles::role_table(),
        "doors": [
            {"id": "local_slm", "label": "Local small model (Ollama)", "providers": ["ollama", "lm_studio"], "note": "Free and private; good for classification and compression."},
            {"id": "hosted_api", "label": "Hosted API (bring your key)", "providers": ["anthropic", "openai", "azure_openai", "bedrock", "vertex", "mistral", "openrouter"], "note": "You supply a reference to your key, never the key."},
            {"id": "own_endpoint", "label": "My own endpoint (OpenAI-compatible)", "providers": ["vllm", "litellm", "openai_compatible"], "note": "A server you run, or any OpenAI-compatible URL."}],
        "credential_forms": ["env:CC_MODEL_SECRET_<NAME>", "file:<path inside CC_MODEL_SECRETS_DIR>", "none"],
        "fail_modes": ["deterministic", "skip", "error"],
        "limits": {"max_models": 100, "max_name_chars": 80, "max_price_per_mtok": 1000.0, "max_spend_cap_usd_day": 10000.0, "max_timeout_s": 600},
    })
}
