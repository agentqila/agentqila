//! Hybrid classifier combining fast Jev rules with neural fallback.
//!
//! Flow:
//! 1. Jev rules classify input (~0.1ms)
//! 2. If confidence >= threshold → use Jev result
//! 3. If confidence < threshold → use NeuralClassifier (~1-5ms)
//! 4. If neural returns None → fall back to Jev result

use cc_types::Classification;
use crate::classifier::{Classifier, JevClassifier};
use crate::neural::NeuralClassifier;

/// Hybrid classifier that uses Jev for fast classification and
/// falls back to neural classification when confidence is low.
pub struct HybridClassifier {
    fast: JevClassifier,
    neural: NeuralClassifier,
    confidence_threshold: f32,
}

impl HybridClassifier {
    /// Create a hybrid classifier with default neural config.
    pub fn new(jev: JevClassifier, confidence_threshold: f32) -> Self {
        Self {
            fast: jev,
            neural: NeuralClassifier::default(),
            confidence_threshold,
        }
    }

    /// Create with custom neural config.
    pub fn with_neural(
        jev: JevClassifier,
        neural: NeuralClassifier,
        confidence_threshold: f32,
    ) -> Self {
        Self {
            fast: jev,
            neural,
            confidence_threshold,
        }
    }
}

impl Classifier for HybridClassifier {
    fn classify(&self, input: &[u8]) -> Classification {
        let jev_result = self.fast.classify(input);

        if jev_result.confidence >= self.confidence_threshold {
            return jev_result;
        }

        // Jev isn't confident — try neural classifier
        if let Some(neural_result) = self.neural.classify(input) {
            if neural_result.confidence > jev_result.confidence {
                return neural_result;
            }
        }

        // Neural didn't help — return Jev's best guess
        jev_result
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_types::ContentType;

    #[test]
    fn hybrid_uses_jev_when_confident() {
        let hybrid = HybridClassifier::new(JevClassifier::new(), 0.3);
        let input = b"def hello():\n    print('hello')\n";
        let result = hybrid.classify(input);
        assert_eq!(result.content_type, ContentType::SourceCode);
        assert!(result.confidence >= 0.3);
    }

    #[test]
    fn hybrid_falls_back_to_neural_for_prose() {
        let hybrid = HybridClassifier::new(JevClassifier::new(), 0.99);
        let input = b"We decided to use AWS because of scalability. The system must never expose credentials. However, we should monitor performance.";
        let result = hybrid.classify(input);
        // Neural keyword classifier should identify this as Documentation
        assert_eq!(result.content_type, ContentType::Documentation,
            "result: {:?}", result);
    }

    #[test]
    fn hybrid_handles_low_confidence() {
        let hybrid = HybridClassifier::new(JevClassifier::new(), 0.99);
        let input = b"some ambiguous text";
        let result = hybrid.classify(input);
        // Returns something — doesn't panic
        assert!(result.content_type != ContentType::SourceCode || result.confidence < 0.99);
    }

    #[test]
    fn mixed_content_classified_correctly() {
        let hybrid = HybridClassifier::new(JevClassifier::new(), 0.5);
        let input = b"We decided to use Kubernetes. The system must support 99.9% uptime. Because latency was high, we added caching.";
        let result = hybrid.classify(input);
        // Should NOT be SourceCode
        assert_ne!(result.content_type, ContentType::SourceCode,
            "mixed prose should not be code: {:?}", result);
    }
}
