//! LLM profiles — model-aware compression and context utilization tracking.
//!
//! Knows each model's context window, optimal usage zone, and tokenizer.
//! Auto-adjusts budget allocation based on the target model.

use serde::{Deserialize, Serialize};

/// Tokenizer type used by the model.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum TokenizerType {
    /// OpenAI's cl100k_base (GPT-4, GPT-4o).
    Cl100kBase,
    /// Anthropic's Claude tokenizer.
    Claude,
    /// Google's SentencePiece (Gemini).
    SentencePiece,
    /// Generic (estimate: 4 chars per token).
    Generic,
}

/// Profile for a specific LLM model.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LlmProfile {
    /// Model name/ID.
    pub name: String,
    /// Provider.
    pub provider: String,
    /// Maximum context window in tokens.
    pub context_window: u32,
    /// Optimal context usage ratio (0.0–1.0).
    /// Using more than this may degrade response quality.
    pub optimal_usage: f32,
    /// Tokenizer type for accurate token counting.
    pub tokenizer: TokenizerType,
    /// Whether the model supports a separate system message.
    pub supports_system: bool,
    /// Whether the model supports tool/function calling.
    pub supports_tools: bool,
    /// Maximum output tokens the model can generate.
    pub max_output_tokens: u32,
}

impl LlmProfile {
    /// Get the recommended budget (tokens) for this model.
    pub fn recommended_budget(&self) -> u32 {
        (self.context_window as f32 * self.optimal_usage) as u32
    }

    /// Calculate available tokens after reserving for output.
    pub fn available_input_tokens(&self) -> u32 {
        self.context_window.saturating_sub(self.max_output_tokens)
    }

    /// Look up a model by name. Returns None for unknown models.
    pub fn from_model_name(name: &str) -> Option<Self> {
        known_profiles().into_iter().find(|m| {
            m.name.eq_ignore_ascii_case(name) || name.starts_with(&m.name)
        })
    }

    /// Get the default profile (generic, 128K context).
    pub fn default_profile() -> Self {
        Self {
            name: "generic".to_string(),
            provider: "unknown".to_string(),
            context_window: 128_000,
            optimal_usage: 0.6,
            tokenizer: TokenizerType::Generic,
            supports_system: true,
            supports_tools: true,
            max_output_tokens: 4096,
        }
    }
}

/// Context utilization report.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextUtilization {
    /// Target model profile.
    pub model: String,
    /// Total context window.
    pub window_tokens: u32,
    /// Tokens used by each region.
    pub system_tokens: u32,
    /// User message tokens.
    pub user_tokens: u32,
    /// Tool definition tokens.
    pub tool_def_tokens: u32,
    /// Tool result tokens.
    pub tool_result_tokens: u32,
    /// Conversation history tokens.
    pub history_tokens: u32,
    /// Total tokens used.
    pub total_used: u32,
    /// Usage percentage.
    pub usage_pct: f32,
    /// Available tokens.
    pub available: u32,
    /// Whether we're in the optimal zone.
    pub in_optimal_zone: bool,
    /// Recommended action.
    pub recommendation: String,
}

impl ContextUtilization {
    /// Build a utilization report.
    pub fn compute(
        profile: &LlmProfile,
        system_tokens: u32,
        user_tokens: u32,
        tool_def_tokens: u32,
        tool_result_tokens: u32,
        history_tokens: u32,
    ) -> Self {
        let total_used = system_tokens + user_tokens + tool_def_tokens + tool_result_tokens + history_tokens;
        let available_input = profile.available_input_tokens();
        let usage_pct = total_used as f32 / available_input as f32 * 100.0;
        let optimal_threshold = profile.optimal_usage * 100.0;

        let recommendation = if usage_pct < 30.0 {
            "Low usage — compression optional, consider adding more context".to_string()
        } else if usage_pct < optimal_threshold {
            "Optimal zone — good balance of context and quality".to_string()
        } else if usage_pct < 90.0 {
            "High usage — compression recommended to maintain quality".to_string()
        } else {
            "Critical — near window limit, aggressive compression needed".to_string()
        };

        Self {
            model: profile.name.clone(),
            window_tokens: profile.context_window,
            system_tokens,
            user_tokens,
            tool_def_tokens,
            tool_result_tokens,
            history_tokens,
            total_used,
            usage_pct,
            available: available_input.saturating_sub(total_used),
            in_optimal_zone: usage_pct <= optimal_threshold,
            recommendation,
        }
    }

    /// Render as a compact report.
    pub fn report(&self) -> String {
        let mut lines = Vec::new();
        lines.push(format!("Context Window: {} ({} tokens)", self.model, self.window_tokens));
        lines.push(format!("├── System:      {:>6}t  ({:.1}%)", self.system_tokens, self.system_tokens as f32 / self.window_tokens as f32 * 100.0));
        lines.push(format!("├── User:        {:>6}t  ({:.1}%)", self.user_tokens, self.user_tokens as f32 / self.window_tokens as f32 * 100.0));
        lines.push(format!("├── Tool defs:   {:>6}t  ({:.1}%)", self.tool_def_tokens, self.tool_def_tokens as f32 / self.window_tokens as f32 * 100.0));
        lines.push(format!("├── Tool results:{:>6}t  ({:.1}%)", self.tool_result_tokens, self.tool_result_tokens as f32 / self.window_tokens as f32 * 100.0));
        lines.push(format!("├── History:     {:>6}t  ({:.1}%)", self.history_tokens, self.history_tokens as f32 / self.window_tokens as f32 * 100.0));
        lines.push(format!("├── TOTAL USED:  {:>6}t  ({:.1}%)", self.total_used, self.usage_pct));
        lines.push(format!("├── AVAILABLE:   {:>6}t", self.available));
        lines.push(format!("└── {}", self.recommendation));
        lines.join("\n")
    }
}

/// Build a known model profile.
fn make_profile(name: &str, provider: &str, window: u32, optimal: f32, tok: TokenizerType, max_out: u32) -> LlmProfile {
    LlmProfile {
        name: name.to_string(),
        provider: provider.to_string(),
        context_window: window,
        optimal_usage: optimal,
        tokenizer: tok,
        supports_system: true,
        supports_tools: true,
        max_output_tokens: max_out,
    }
}

/// Get all known model profiles.
fn known_profiles() -> Vec<LlmProfile> {
    vec![
        // Anthropic
        make_profile("claude-opus-4-6", "anthropic", 200_000, 0.6, TokenizerType::Claude, 16_384),
        make_profile("claude-sonnet-4-6", "anthropic", 200_000, 0.6, TokenizerType::Claude, 16_384),
        make_profile("claude-haiku-4-5", "anthropic", 200_000, 0.6, TokenizerType::Claude, 8_192),
        // OpenAI
        make_profile("gpt-4o", "openai", 128_000, 0.6, TokenizerType::Cl100kBase, 16_384),
        make_profile("gpt-4o-mini", "openai", 128_000, 0.65, TokenizerType::Cl100kBase, 16_384),
        make_profile("gpt-4.1", "openai", 1_000_000, 0.5, TokenizerType::Cl100kBase, 32_768),
        make_profile("gpt-4-turbo", "openai", 128_000, 0.6, TokenizerType::Cl100kBase, 4_096),
        // Google
        make_profile("gemini-2.0", "google", 1_000_000, 0.5, TokenizerType::SentencePiece, 8_192),
        make_profile("gemini-1.5-pro", "google", 2_000_000, 0.4, TokenizerType::SentencePiece, 8_192),
    ]
}

/// List all known model names.
pub fn known_models() -> Vec<String> {
    known_profiles().iter().map(|m| m.name.clone()).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lookup_known_model() {
        let profile = LlmProfile::from_model_name("gpt-4o-mini").unwrap();
        assert_eq!(profile.context_window, 128_000);
        assert_eq!(profile.provider, "openai");
    }

    #[test]
    fn lookup_claude() {
        let profile = LlmProfile::from_model_name("claude-opus-4-6").unwrap();
        assert_eq!(profile.context_window, 200_000);
        assert_eq!(profile.tokenizer, TokenizerType::Claude);
    }

    #[test]
    fn unknown_model_returns_none() {
        assert!(LlmProfile::from_model_name("unknown-model").is_none());
    }

    #[test]
    fn recommended_budget() {
        let profile = LlmProfile::from_model_name("gpt-4o-mini").unwrap();
        let budget = profile.recommended_budget();
        assert!(budget > 50_000 && budget < 100_000, "budget={}", budget);
    }

    #[test]
    fn context_utilization_low() {
        let profile = LlmProfile::from_model_name("gpt-4o-mini").unwrap();
        let util = ContextUtilization::compute(&profile, 1000, 500, 800, 2000, 1000);
        assert!(util.usage_pct < 10.0, "usage={}%", util.usage_pct);
        assert!(util.recommendation.contains("Low usage"));
    }

    #[test]
    fn context_utilization_high() {
        let profile = LlmProfile::from_model_name("gpt-4o-mini").unwrap();
        let util = ContextUtilization::compute(&profile, 30_000, 5_000, 10_000, 50_000, 20_000);
        assert!(util.usage_pct > 80.0);
        assert!(util.recommendation.contains("compression"));
    }

    #[test]
    fn utilization_report() {
        let profile = LlmProfile::default_profile();
        let util = ContextUtilization::compute(&profile, 3000, 500, 1000, 5000, 2000);
        let report = util.report();
        assert!(report.contains("System:"));
        assert!(report.contains("TOTAL USED:"));
        assert!(report.contains("AVAILABLE:"));
    }

    #[test]
    fn known_models_list() {
        let models = known_models();
        assert!(models.iter().any(|m| m == "gpt-4o"));
        assert!(models.iter().any(|m| m == "claude-opus-4-6"));
        assert!(models.len() >= 8);
    }
}
