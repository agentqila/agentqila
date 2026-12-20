//! The egress tripwire's decisions (embedded adapter gaps, 2026-11-19; owner rule: nothing bypasses autowiring).
//!
//! Once an application has called `auto_instrument()`, every request it sends to a model provider must pass through
//! the governed path (guard, compression, accounting, attribution). The host process hooks its HTTP clients and asks
//! this module one question per outgoing request: is the destination a provider, did the request come through the
//! governed client, and is the process strict? The answer is [`Decision`]; the host only acts on it.
//!
//! - The provider host table is data here, not in the bindings: a host is a provider when it equals a listed domain or
//!   is a subdomain of one, or matches one of the cloud-hosted shapes ([`is_provider_host`]). The caller may add hosts
//!   (a self-hosted gateway, a test provider) with `extra`.
//! - A governed request is allowed. An ungoverned request to a provider is recorded (`Record`), or refused before it is
//!   sent when the process is strict (`Block`). A host that is not a provider is not this module's business.
//! - [`bypass_label`] is the content-free label of the recorded event: host, path (no query, no body) and framework,
//!   bounded and printable so the run's execution tree takes it as a label.
//!
//! Pure: no I/O, no clock, never panics on any input, never echoes anything beyond the bounded label.

/// Domains of model providers. A request host equal to one, or a subdomain of one, is a provider call.
pub const PROVIDER_DOMAINS: &[&str] = &[
    "anthropic.com",
    "openai.com",
    "openai.azure.com",
    "cognitiveservices.azure.com",
    "services.ai.azure.com",
    "aiplatform.googleapis.com",
    "cohere.com",
    "cohere.ai",
    "mistral.ai",
    "groq.com",
    "x.ai",
    "deepseek.com",
    "together.xyz",
    "fireworks.ai",
    "perplexity.ai",
    "openrouter.ai",
    "generativelanguage.googleapis.com",
];

/// What the host does with one outgoing request.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Decision {
    /// The destination is not a model provider: not this module's business.
    NotProvider,
    /// A provider call that came through the governed client.
    Governed,
    /// A provider call that did not: record a bypass event, send it.
    Record,
    /// A provider call that did not, in a strict process: refuse it before it is sent.
    Block,
}

impl Decision {
    /// The wire name the bindings return.
    pub fn as_str(self) -> &'static str {
        match self {
            Decision::NotProvider => "not_provider",
            Decision::Governed => "governed",
            Decision::Record => "record",
            Decision::Block => "block",
        }
    }
}

/// The host as compared: lower case, no port, no brackets, no trailing dot. Empty for a host that is not text we trust.
pub fn normalize_host(host: &str) -> String {
    let h = host.trim().to_ascii_lowercase();
    let h = h.strip_prefix('[').and_then(|x| x.split(']').next()).unwrap_or(&h).to_string();
    let h = match h.rsplit_once(':') {
        Some((name, port)) if !name.contains(':') && port.chars().all(|c| c.is_ascii_digit()) => name.to_string(),
        _ => h,
    };
    h.trim_end_matches('.').to_string()
}

fn under(host: &str, domain: &str) -> bool {
    host == domain || (host.len() > domain.len() && host.ends_with(domain) && host.as_bytes()[host.len() - domain.len() - 1] == b'.')
}

/// True when `host` is a model provider: a listed domain or its subdomain, an AWS Bedrock runtime endpoint, or one of
/// the caller's `extra` hosts (exact, or a subdomain).
pub fn is_provider_host(host: &str, extra: &[String]) -> bool {
    let h = normalize_host(host);
    if h.is_empty() {
        return false;
    }
    if PROVIDER_DOMAINS.iter().any(|d| under(&h, d)) {
        return true;
    }
    if h.ends_with("-aiplatform.googleapis.com") {
        return true; // Vertex regional endpoints: `us-central1-aiplatform.googleapis.com`
    }
    if (h.starts_with("bedrock-runtime") || h.starts_with("bedrock-agent-runtime") || h.starts_with("bedrock-mantle"))
        && (h.ends_with(".amazonaws.com") || h.ends_with(".amazonaws.com.cn"))
    {
        return true;
    }
    extra.iter().any(|e| {
        let e = normalize_host(e);
        !e.is_empty() && under(&h, &e)
    })
}

/// The decision for one outgoing request.
pub fn decide(host: &str, governed: bool, strict: bool, extra: &[String]) -> Decision {
    if !is_provider_host(host, extra) {
        Decision::NotProvider
    } else if governed {
        Decision::Governed
    } else if strict {
        Decision::Block
    } else {
        Decision::Record
    }
}

/// `bypass:<host><path>:<framework>`, content-free and bounded to 128 bytes of printable ASCII: the query is dropped,
/// anything outside `[A-Za-z0-9._/-]` in the path becomes `_`, a long path is cut. `framework` is a short name or empty.
pub fn bypass_label(host: &str, path: &str, framework: &str) -> String {
    fn clean(s: &str, extra_ok: &str) -> String {
        s.chars().map(|c| if c.is_ascii_alphanumeric() || extra_ok.contains(c) { c } else { '_' }).collect()
    }
    let host = clean(&normalize_host(host), ".-");
    let path = clean(path.split(['?', '#']).next().unwrap_or(""), "._/-");
    let fw = clean(framework, "-");
    let tail = if fw.is_empty() { String::new() } else { format!(":{}", &fw[..fw.len().min(24)]) };
    let head = format!("bypass:{host}");
    let room = 128usize.saturating_sub(head.len() + tail.len());
    let path = &path[..path.len().min(room)];
    format!("{head}{path}{tail}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn providers_and_subdomains_are_providers_others_are_not() {
        for h in ["api.anthropic.com", "API.OPENAI.COM:443", "eu.api.openai.com", "my.openai.azure.com",
                  "generativelanguage.googleapis.com", "us-central1-aiplatform.googleapis.com", "aiplatform.googleapis.com",
                  "bedrock-runtime.us-east-1.amazonaws.com", "api.cohere.com", "[api.anthropic.com]:443", "api.openai.com."] {
            assert!(is_provider_host(h, &[]), "{h}");
        }
        for h in ["", "example.com", "notanthropic.com", "anthropic.com.evil.test", "s3.amazonaws.com", "localhost", "127.0.0.1:8743"] {
            assert!(!is_provider_host(h, &[]), "{h}");
        }
    }

    #[test]
    fn extra_hosts_extend_the_table() {
        let extra = vec!["gateway.internal".to_string()];
        assert!(is_provider_host("gateway.internal:8080", &extra));
        assert!(is_provider_host("a.gateway.internal", &extra));
        assert!(!is_provider_host("gateway.internal", &[]));
        assert!(!is_provider_host("x.com", &["".to_string()]));
    }

    #[test]
    fn decisions() {
        assert_eq!(decide("api.openai.com", true, true, &[]), Decision::Governed);
        assert_eq!(decide("api.openai.com", false, false, &[]), Decision::Record);
        assert_eq!(decide("api.openai.com", false, true, &[]), Decision::Block);
        assert_eq!(decide("example.com", false, true, &[]), Decision::NotProvider);
        assert_eq!(decide("api.openai.com", false, true, &[]).as_str(), "block");
    }

    #[test]
    fn label_is_bounded_printable_and_has_no_query() {
        let l = bypass_label("API.OpenAI.com:443", "/v1/responses/input_tokens?key=sk-secret", "crewai");
        assert_eq!(l, "bypass:api.openai.com/v1/responses/input_tokens:crewai");
        let long = bypass_label("api.openai.com", &format!("/{}", "a".repeat(500)), "adk");
        assert_eq!(long.len(), 128);
        assert!(long.ends_with(":adk"));
        assert_eq!(bypass_label("h.com", "/p q\n", ""), "bypass:h.com/p_q_");
        assert!(!bypass_label("api.openai.com", "/x?token=abc", "").contains("abc"));
    }
}
