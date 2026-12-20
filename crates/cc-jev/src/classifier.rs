//! The `Classifier` trait and `JevClassifier` implementation.

use cc_types::Classification;
use crate::rules;

/// Trait for content classifiers. All implementations must be thread-safe.
pub trait Classifier: Send + Sync {
    /// Classify a single input chunk.
    fn classify(&self, input: &[u8]) -> Classification;

    /// Classify multiple input chunks. Default implementation calls classify() in a loop.
    fn classify_batch(&self, inputs: &[&[u8]]) -> Vec<Classification> {
        inputs.iter().map(|input| self.classify(input)).collect()
    }
}

/// State-machine-based classifier. No neural network, no external dependencies.
/// Designed to classify content in <1 microsecond per chunk.
pub struct JevClassifier;

impl JevClassifier {
    /// Create a new Jev classifier.
    pub fn new() -> Self {
        Self
    }
}

impl Default for JevClassifier {
    fn default() -> Self {
        Self::new()
    }
}

impl Classifier for JevClassifier {
    fn classify(&self, input: &[u8]) -> Classification {
        if input.is_empty() {
            return Classification::default();
        }

        let (content_type, confidence) = rules::detect_content_type(input);
        let text = String::from_utf8_lossy(input);
        let structural_role = rules::detect_structural_role(&text, content_type);
        let density = rules::detect_density(&text);
        let complexity = rules::detect_complexity(&text);

        Classification {
            content_type,
            structural_role,
            density,
            complexity,
            confidence,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_types::*;

    #[test]
    fn classify_python_code() {
        let jev = JevClassifier::new();
        let input = b"def hello():\n    print('hello')\n";
        let result = jev.classify(input);
        assert_eq!(result.content_type, ContentType::SourceCode);
        assert!(result.confidence > 0.5);
    }

    #[test]
    fn classify_markdown_doc() {
        let jev = JevClassifier::new();
        let input = b"# Getting Started\n\nThis guide explains how to install the project.\n";
        let result = jev.classify(input);
        assert_eq!(result.content_type, ContentType::Documentation);
    }

    #[test]
    fn classify_json_config() {
        let jev = JevClassifier::new();
        let input = b"{\n  \"port\": 8080,\n  \"host\": \"localhost\"\n}";
        let result = jev.classify(input);
        assert_eq!(result.content_type, ContentType::Config);
    }

    #[test]
    fn classify_conversation() {
        let jev = JevClassifier::new();
        let input = b"user: How do I fix this?\nassistant: You need to update the config.\n";
        let result = jev.classify(input);
        assert_eq!(result.content_type, ContentType::Conversation);
    }

    #[test]
    fn classify_empty_input() {
        let jev = JevClassifier::new();
        let result = jev.classify(b"");
        assert_eq!(result.content_type, ContentType::Mixed);
        assert_eq!(result.confidence, 0.0);
    }

    #[test]
    fn classify_batch_returns_correct_count() {
        let jev = JevClassifier::new();
        let inputs: Vec<&[u8]> = vec![
            b"def foo(): pass",
            b"# Title\nSome docs",
            b"{ \"key\": 1 }",
        ];
        let results = jev.classify_batch(&inputs);
        assert_eq!(results.len(), 3);
        assert_eq!(results[0].content_type, ContentType::SourceCode);
        assert_eq!(results[1].content_type, ContentType::Documentation);
        assert_eq!(results[2].content_type, ContentType::Config);
    }

    #[test]
    fn classify_complex_code() {
        let jev = JevClassifier::new();
        let input = b"def process(data):\n    for item in data:\n        if item.valid:\n            for sub in item.children:\n                if sub.type == 'nested':\n                    match sub.value:\n                        case 1: handle_one()\n                        case _: handle_other()\n";
        let result = jev.classify(input);
        assert_eq!(result.complexity, Complexity::High);
    }

    #[test]
    fn classify_simple_code() {
        let jev = JevClassifier::new();
        let input = b"PORT = 8080\nHOST = 'localhost'\n";
        let result = jev.classify(input);
        assert_eq!(result.complexity, Complexity::Low);
    }

    #[test]
    fn jev_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<JevClassifier>();
    }

    #[test]
    fn classify_web_content() {
        let jev = JevClassifier::new();
        let input = b"Breaking News: India wins gold\nPublished 2026-09-27\nRead more at https://news.com/article\nhttps://example.com/share\nSubscribe for updates\nURL: https://test.com/page";
        let result = jev.classify(input);
        assert_eq!(result.content_type, ContentType::WebContent);
    }

    #[test]
    fn classify_legal_document() {
        let jev = JevClassifier::new();
        let input = b"WHEREAS the parties hereby agree to the terms and conditions set forth herein. Notwithstanding any provisions to the contrary, the liability shall be governed by applicable jurisdiction.";
        let result = jev.classify(input);
        assert_eq!(result.content_type, ContentType::LegalDocument);
    }

    #[test]
    fn classify_financial_data() {
        let jev = JevClassifier::new();
        let input = b"Revenue: $45.2M (+12% YoY)\nEBITDA margin: 23.5%\nNet profit: $8.1M\nFiscal Q3 2026 results\nCash flow from operations: $12.3M";
        let result = jev.classify(input);
        assert_eq!(result.content_type, ContentType::FinancialData);
    }

    #[test]
    fn classify_email() {
        let jev = JevClassifier::new();
        let input = b"From: john@example.com\nTo: team@company.com\nSubject: Re: Project Update\nDate: 2026-09-27\n\nDear Team,\n\nPlease find the update below.\n\nBest regards,\nJohn";
        let result = jev.classify(input);
        assert_eq!(result.content_type, ContentType::Email);
    }

    #[test]
    fn classify_api_response() {
        let jev = JevClassifier::new();
        let input = b"{\"id\": 123, \"status\": \"success\", \"data\": {\"items\": [{\"name\": \"test\", \"created_at\": \"2026-09-27\"}], \"total\": 1, \"page\": 1}}";
        let result = jev.classify(input);
        assert!(result.content_type == ContentType::ApiResponse || result.content_type == ContentType::Config);
    }

    #[test]
    fn classify_tabular_data() {
        let jev = JevClassifier::new();
        let input = b"Name,Age,City,Score\nAlice,30,New York,95\nBob,25,London,87\nCharlie,35,Tokyo,92\nDiana,28,Paris,91";
        let result = jev.classify(input);
        assert_eq!(result.content_type, ContentType::TabularData);
    }

    #[test]
    fn classify_medical_record() {
        let jev = JevClassifier::new();
        let input = b"Patient: John Doe\nDiagnosis: Type 2 Diabetes\nBlood pressure: 130/85\nPrescription: Metformin 500mg twice daily\nDosage: Take with meals\nClinical notes: Patient reports improved symptoms";
        let result = jev.classify(input);
        assert_eq!(result.content_type, ContentType::MedicalRecord);
    }

    #[test]
    fn high_fidelity_types_get_definition_role() {
        let jev = JevClassifier::new();
        let legal = jev.classify(b"WHEREAS the parties hereby agree to the terms notwithstanding any liability pursuant to this agreement");
        assert_eq!(rules::detect_structural_role("contract text", legal.content_type), StructuralRole::Definition);
    }
}
