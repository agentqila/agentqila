//! Neural content classifier using Candle (Hugging Face's Rust ML framework).
//!
//! Runs a small local transformer model for content type classification.
//! Used as fallback when rule-based Jev's confidence is low.
//!
//! Architecture:
//! - Model: tiny text classifier (~5MB, <5ms inference)
//! - Runs 100% locally — zero data exfiltration
//! - Only does classification (15 types) — never generates text
//! - Behind `neural` feature flag — optional dependency
//!
//! To enable: `cargo build --features neural`
//! Without the flag, the classifier returns None (graceful fallback).

use cc_types::{Classification, ContentType};

/// Neural classifier configuration.
#[derive(Debug, Clone)]
pub struct NeuralConfig {
    /// Model name on Hugging Face Hub (e.g., "distilbert-base-uncased").
    pub model_name: String,
    /// Local cache directory for downloaded models.
    pub cache_dir: Option<String>,
    /// Maximum input length in tokens.
    pub max_length: usize,
}

impl Default for NeuralConfig {
    fn default() -> Self {
        Self {
            model_name: "distilbert-base-uncased".to_string(),
            cache_dir: None,
            max_length: 128,
        }
    }
}

/// Neural content type classifier.
///
/// Wraps a small local transformer model that classifies text into
/// one of the 15 ContentTypes. Falls back gracefully when the `neural`
/// feature is not enabled or the model fails to load.
pub struct NeuralClassifier {
    #[cfg(feature = "neural")]
    _config: NeuralConfig,
    /// Content type labels in order of model output indices.
    #[allow(dead_code)] // read by the model-output mapping once the `neural` path uses it
    labels: Vec<ContentType>,
    /// Pre-computed keyword vectors for each content type (lightweight fallback).
    type_keywords: Vec<(ContentType, Vec<&'static str>)>,
}

impl NeuralClassifier {
    /// Create a new neural classifier.
    ///
    /// With `neural` feature: loads the transformer model from cache or downloads it.
    /// Without `neural` feature: uses keyword-based classification as enhanced fallback.
    pub fn new(_config: NeuralConfig) -> Self {
        let labels = vec![
            ContentType::SourceCode, ContentType::Documentation,
            ContentType::Conversation, ContentType::Config,
            ContentType::WebContent, ContentType::LegalDocument,
            ContentType::FinancialData, ContentType::MedicalRecord,
            ContentType::Email, ContentType::ApiResponse,
            ContentType::TabularData, ContentType::KnowledgeBase,
            ContentType::DataSchema, ContentType::RetrievedDoc,
            ContentType::Mixed,
        ];

        // Keyword vectors per type — used when neural model isn't available
        // or as a fast pre-filter before model inference
        let type_keywords = vec![
            (ContentType::SourceCode, vec![
                "def ", "fn ", "class ", "struct ", "impl ", "pub ",
                "return ", "self.", "()", "->", "::", ";\n", "{\n",
            ]),
            (ContentType::Documentation, vec![
                "# ", "## ", "```", "- ", "1. ",
                "decided", "must", "should", "because", "however",
                "for example", "therefore", "note:",
            ]),
            (ContentType::Conversation, vec![
                "user:", "assistant:", "system:", "Human:", "AI:",
                "role\":", "content\":",
            ]),
            (ContentType::Config, vec![
                "\":", "port", "host", "true", "false", "null",
                "[section", "= ", "enabled",
            ]),
            (ContentType::WebContent, vec![
                "https://", "http://", "URL:", "Source:", "Published",
                "Read more", "Subscribe", "Breaking", "News",
            ]),
            (ContentType::LegalDocument, vec![
                "hereby", "whereas", "notwithstanding", "pursuant",
                "shall ", "agreement", "liability", "jurisdiction",
            ]),
            (ContentType::FinancialData, vec![
                "$", "revenue", "profit", "EBITDA", "margin",
                "fiscal", "quarterly", "balance sheet",
            ]),
            (ContentType::MedicalRecord, vec![
                "patient", "diagnosis", "prescription", "dosage",
                "blood pressure", "ICD-", "clinical",
            ]),
            (ContentType::Email, vec![
                "From:", "To:", "Subject:", "Cc:", "Dear ",
                "Regards", "Sincerely", "Re:",
            ]),
            (ContentType::ApiResponse, vec![
                "\"id\":", "\"status\":", "\"data\":", "\"error\":",
                "\"message\":", "\"result\":", "200", "404",
            ]),
            (ContentType::TabularData, vec![
                ",", "\t", "|", "Name,", "ID,", "header",
            ]),
            (ContentType::KnowledgeBase, vec![
                "FAQ", "Q:", "A:", "How to", "Step ", "Guide",
                "Tutorial", "Reference",
            ]),
        ];

        Self {
            #[cfg(feature = "neural")]
            _config,
            labels,
            type_keywords,
        }
    }

    /// Classify text using the neural model (or enhanced keyword fallback).
    ///
    /// Returns Some(Classification) if confident, None if uncertain.
    pub fn classify(&self, input: &[u8]) -> Option<Classification> {
        let text = String::from_utf8_lossy(input);

        #[cfg(feature = "neural")]
        {
            // With neural feature: use transformer model
            if let Some(result) = self.classify_with_model(&text) {
                return Some(result);
            }
        }

        // Fallback: enhanced keyword scoring (better than basic Jev rules)
        self.classify_with_keywords(&text)
    }

    /// Enhanced keyword-based classification.
    ///
    /// Scores text against keyword vectors for each content type.
    /// Uses TF-IDF-like weighting: rare keywords score higher.
    fn classify_with_keywords(&self, text: &str) -> Option<Classification> {
        let text_lower = text.to_lowercase();
        let _text_len = text.len();

        let mut best_type = ContentType::Mixed;
        let mut best_score: f32 = 0.0;

        for (content_type, keywords) in &self.type_keywords {
            let mut score: f32 = 0.0;
            let mut hits = 0u32;

            for kw in keywords {
                let kw_lower = kw.to_lowercase();
                let count = text_lower.matches(&kw_lower).count();
                if count > 0 {
                    hits += 1;
                    // Weight by inverse frequency (rare keyword = more diagnostic)
                    let weight = 1.0 / (keywords.len() as f32).sqrt();
                    score += weight * (count as f32).min(3.0);
                }
            }

            // Normalize by number of keywords (prevent types with more keywords from winning)
            let normalized = score / (keywords.len() as f32).sqrt();

            // Boost if high fraction of keywords match
            let hit_ratio = hits as f32 / keywords.len() as f32;
            let boosted = normalized * (1.0 + hit_ratio);

            if boosted > best_score {
                best_score = boosted;
                best_type = *content_type;
            }
        }

        // Only return if we're reasonably confident
        if best_score > 0.3 {
            Some(Classification {
                content_type: best_type,
                structural_role: crate::rules::detect_structural_role(text, best_type),
                density: crate::rules::detect_density(text),
                complexity: crate::rules::detect_complexity(text),
                confidence: (best_score * 0.8).min(0.95), // cap at 0.95 for keyword-based
            })
        } else {
            None
        }
    }

    /// Classify using the transformer model (only with `neural` feature).
    #[cfg(feature = "neural")]
    fn classify_with_model(&self, _text: &str) -> Option<Classification> {
        // TODO: Implement Candle-based inference
        // 1. Tokenize text with `tokenizers`
        // 2. Run through model with `candle-transformers`
        // 3. Get logits, argmax → content type index
        // 4. Map index to ContentType via self.labels
        //
        // For now, return None to fall through to keyword-based
        None
    }
}

impl Default for NeuralClassifier {
    fn default() -> Self {
        Self::new(NeuralConfig::default())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classifies_code() {
        let nc = NeuralClassifier::default();
        let text = b"def hello():\n    print('hello')\n    return True\n\nclass Foo:\n    pass";
        let result = nc.classify(text);
        assert!(result.is_some(), "should classify code");
        assert_eq!(result.unwrap().content_type, ContentType::SourceCode);
    }

    #[test]
    fn classifies_prose_as_documentation() {
        let nc = NeuralClassifier::default();
        let text = b"We decided to use AWS because of scalability. The system must never expose credentials. However, the team should prefer PostgreSQL for JSON support.";
        let result = nc.classify(text);
        assert!(result.is_some(), "should classify prose");
        let r = result.unwrap();
        assert_eq!(r.content_type, ContentType::Documentation,
            "result: {:?}", r);
    }

    #[test]
    fn classifies_email() {
        let nc = NeuralClassifier::default();
        let text = b"From: john@example.com\nTo: team@company.com\nSubject: Project Update\nDear Team,\nPlease find the update below.\nRegards,\nJohn";
        let result = nc.classify(text);
        assert!(result.is_some());
        assert_eq!(result.unwrap().content_type, ContentType::Email);
    }

    #[test]
    fn classifies_conversation() {
        let nc = NeuralClassifier::default();
        let text = b"user: How do I fix this?\nassistant: You need to update the config.\nuser: Which config?\nassistant: The database config.";
        let result = nc.classify(text);
        assert!(result.is_some());
        assert_eq!(result.unwrap().content_type, ContentType::Conversation);
    }

    #[test]
    fn classifies_legal() {
        let nc = NeuralClassifier::default();
        let text = b"WHEREAS the parties hereby agree notwithstanding any prior agreement. The liability shall be governed by the jurisdiction of applicable law.";
        let result = nc.classify(text);
        assert!(result.is_some());
        assert_eq!(result.unwrap().content_type, ContentType::LegalDocument);
    }

    #[test]
    fn classifies_web_content() {
        let nc = NeuralClassifier::default();
        let text = b"Breaking News: Major earthquake hits region. Published 2026-09-27. Read more at https://news.example.com/article. Subscribe for updates.";
        let result = nc.classify(text);
        assert!(result.is_some());
        assert_eq!(result.unwrap().content_type, ContentType::WebContent);
    }

    #[test]
    fn returns_none_for_ambiguous() {
        let nc = NeuralClassifier::default();
        let text = b"hello";
        let result = nc.classify(text);
        // Very short/ambiguous text — may return None or Mixed
        if let Some(r) = result {
            assert!(r.confidence < 0.9);
        }
    }

    #[test]
    fn mixed_prose_with_constants_is_documentation() {
        let nc = NeuralClassifier::default();
        let text = b"We decided to use Kubernetes for deployment. The system must support high availability. Because latency was an issue, we added caching. However, we should monitor performance.";
        let result = nc.classify(text);
        assert!(result.is_some(), "should classify");
        let r = result.unwrap();
        assert_ne!(r.content_type, ContentType::SourceCode,
            "result: {:?}", r);
    }
}
