//! Eval store trait and in-memory implementation.
//!
//! Provides persistence for inline and span evaluations.

use crate::types::*;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::sync::{Arc, Mutex};

/// A snapshot of one response, for repeat-query consistency scoring
/// (spec §5.4). `entity_hash`/`structure_hash` are cheap fingerprints;
/// `response_text` is kept so a later ROUGE-L comparison can be computed
/// against the actual text, not just the hash.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResponseFingerprint {
    /// Hash of the sorted lowercased entity set extracted from the response.
    pub entity_hash: u64,
    /// Hash of the response length, bucketed to the nearest 50 chars.
    pub structure_hash: u64,
    /// The raw response text, kept for a later ROUGE-L comparison.
    pub response_text: String,
    /// Millisecond timestamp the fingerprint was recorded.
    pub timestamp: u64,
}

/// Error type for store operations.
#[derive(Debug)]
pub enum StoreError {
    /// Span not found.
    NotFound(String),
    /// Internal error.
    Internal(String),
}

impl std::fmt::Display for StoreError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            StoreError::NotFound(id) => write!(f, "not found: {}", id),
            StoreError::Internal(msg) => write!(f, "internal error: {}", msg),
        }
    }
}

impl std::error::Error for StoreError {}

/// Trait for storing and retrieving evaluations.
pub trait EvalStore: Send + Sync {
    /// Record an inline evaluation result.
    fn record_inline(&self, eval: InlineEval) -> Result<(), StoreError>;
    /// Record the start of a span.
    fn record_span_start(&self, span_id: &str, metadata: SpanMetadata) -> Result<(), StoreError>;
    /// Record the end of a span.
    fn record_span_end(&self, span_id: &str) -> Result<(), StoreError>;
    /// Get a span's aggregated evaluation.
    fn get_span(&self, span_id: &str) -> Result<Option<SpanEval>, StoreError>;
    /// Get recent spans, newest first.
    fn get_recent_spans(&self, limit: usize) -> Result<Vec<SpanEval>, StoreError>;
    /// Get all inline evals for a span.
    fn get_calls_for_span(&self, span_id: &str) -> Result<Vec<InlineEval>, StoreError>;

    /// Record a response fingerprint under `task_key` (a caller-chosen
    /// normalization of the task's keywords — see `reliability.rs`'s
    /// `cbe_consistency_score` for how it's derived). Default: no-op.
    fn record_fingerprint(&self, task_key: &str, fingerprint: ResponseFingerprint) -> Result<(), StoreError> {
        let _ = (task_key, fingerprint);
        Ok(())
    }

    /// Get all fingerprints recorded under `task_key`, oldest first.
    /// Default: empty (no history available).
    fn get_fingerprints(&self, task_key: &str) -> Result<Vec<ResponseFingerprint>, StoreError> {
        let _ = task_key;
        Ok(vec![])
    }

    /// Append one quality score to `span_id`'s rolling history. Default: no-op.
    fn record_quality_score(&self, span_id: &str, score: f32) -> Result<(), StoreError> {
        let _ = (span_id, score);
        Ok(())
    }

    /// Get `span_id`'s quality score history, oldest first. Default: empty.
    fn get_quality_trend(&self, span_id: &str) -> Result<Vec<f32>, StoreError> {
        let _ = span_id;
        Ok(vec![])
    }
}

/// In-memory eval store for testing and short-lived processes.
#[derive(Clone)]
pub struct InMemoryStore {
    inner: Arc<Mutex<InMemoryStoreInner>>,
}

struct InMemoryStoreInner {
    calls: Vec<InlineEval>,
    spans: HashMap<String, SpanRecord>,
    fingerprints: HashMap<String, Vec<ResponseFingerprint>>,
    quality_trends: HashMap<String, Vec<f32>>,
}

struct SpanRecord {
    #[allow(dead_code)]
    metadata: SpanMetadata,
    start_time: u64,
    end_time: Option<u64>,
}

impl InMemoryStore {
    /// Create a new empty in-memory store.
    pub fn new() -> Self {
        Self {
            inner: Arc::new(Mutex::new(InMemoryStoreInner {
                calls: Vec::new(),
                spans: HashMap::new(),
                fingerprints: HashMap::new(),
                quality_trends: HashMap::new(),
            })),
        }
    }
}

impl Default for InMemoryStore {
    fn default() -> Self {
        Self::new()
    }
}

impl EvalStore for InMemoryStore {
    fn record_inline(&self, eval: InlineEval) -> Result<(), StoreError> {
        let mut inner = self.inner.lock().map_err(|e| StoreError::Internal(e.to_string()))?;
        inner.calls.push(eval);
        Ok(())
    }

    fn record_span_start(&self, span_id: &str, metadata: SpanMetadata) -> Result<(), StoreError> {
        let mut inner = self.inner.lock().map_err(|e| StoreError::Internal(e.to_string()))?;
        inner.spans.insert(span_id.to_string(), SpanRecord {
            metadata,
            start_time: std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap_or_default()
                .as_millis() as u64,
            end_time: None,
        });
        Ok(())
    }

    fn record_span_end(&self, span_id: &str) -> Result<(), StoreError> {
        let mut inner = self.inner.lock().map_err(|e| StoreError::Internal(e.to_string()))?;
        let record = inner.spans.get_mut(span_id)
            .ok_or_else(|| StoreError::NotFound(span_id.to_string()))?;
        record.end_time = Some(
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap_or_default()
                .as_millis() as u64
        );
        Ok(())
    }

    fn get_span(&self, span_id: &str) -> Result<Option<SpanEval>, StoreError> {
        let inner = self.inner.lock().map_err(|e| StoreError::Internal(e.to_string()))?;
        let record = match inner.spans.get(span_id) {
            Some(r) => r,
            None => return Ok(None),
        };

        let calls: Vec<InlineEval> = inner.calls.iter()
            .filter(|c| c.span_id.as_deref() == Some(span_id))
            .cloned()
            .collect();

        let mut span = crate::online::aggregate_span(&calls);
        span.span_id = span_id.to_string();
        span.start_time = record.start_time;
        span.end_time = record.end_time;

        Ok(Some(span))
    }

    fn get_recent_spans(&self, limit: usize) -> Result<Vec<SpanEval>, StoreError> {
        let inner = self.inner.lock().map_err(|e| StoreError::Internal(e.to_string()))?;
        let mut span_ids: Vec<(&String, &SpanRecord)> = inner.spans.iter().collect();
        span_ids.sort_by_key(|s| std::cmp::Reverse(s.1.start_time));

        let mut results = Vec::new();
        for (span_id, record) in span_ids.into_iter().take(limit) {
            let calls: Vec<InlineEval> = inner.calls.iter()
                .filter(|c| c.span_id.as_deref() == Some(span_id.as_str()))
                .cloned()
                .collect();

            let mut span = crate::online::aggregate_span(&calls);
            span.span_id = span_id.clone();
            span.start_time = record.start_time;
            span.end_time = record.end_time;
            results.push(span);
        }

        Ok(results)
    }

    fn get_calls_for_span(&self, span_id: &str) -> Result<Vec<InlineEval>, StoreError> {
        let inner = self.inner.lock().map_err(|e| StoreError::Internal(e.to_string()))?;
        Ok(inner.calls.iter()
            .filter(|c| c.span_id.as_deref() == Some(span_id))
            .cloned()
            .collect())
    }

    fn record_fingerprint(&self, task_key: &str, fingerprint: ResponseFingerprint) -> Result<(), StoreError> {
        let mut inner = self.inner.lock().map_err(|e| StoreError::Internal(e.to_string()))?;
        inner.fingerprints.entry(task_key.to_string()).or_default().push(fingerprint);
        Ok(())
    }

    fn get_fingerprints(&self, task_key: &str) -> Result<Vec<ResponseFingerprint>, StoreError> {
        let inner = self.inner.lock().map_err(|e| StoreError::Internal(e.to_string()))?;
        Ok(inner.fingerprints.get(task_key).cloned().unwrap_or_default())
    }

    fn record_quality_score(&self, span_id: &str, score: f32) -> Result<(), StoreError> {
        let mut inner = self.inner.lock().map_err(|e| StoreError::Internal(e.to_string()))?;
        inner.quality_trends.entry(span_id.to_string()).or_default().push(score);
        Ok(())
    }

    fn get_quality_trend(&self, span_id: &str) -> Result<Vec<f32>, StoreError> {
        let inner = self.inner.lock().map_err(|e| StoreError::Internal(e.to_string()))?;
        Ok(inner.quality_trends.get(span_id).cloned().unwrap_or_default())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_inline(span_id: &str, quality: f32) -> InlineEval {
        InlineEval {
            call_id: format!("call-{}", quality as u32),
            span_id: Some(span_id.to_string()),
            timestamp: 0,
            input_tokens: 1000,
            output_tokens: 500,
            compression_ratio: 0.5,
            pii_detected: 0,
            safety_flags: 0,
            groundedness: GroundednessResult {
                score: quality,
                grounded_entities: vec![],
                ungrounded_entities: vec![],
            },
            relevancy: RelevancyResult {
                score: quality,
                addressed_keywords: 0,
                total_keywords: 0,
                missed_keywords: vec![],
            },
            hallucinations: vec![],
            tool_call_eval: None,
            quality_score: quality,
        }
    }

    #[test]
    fn store_record_and_retrieve() {
        let store = InMemoryStore::new();
        store.record_span_start("span-1", SpanMetadata {
            name: "test".to_string(),
            agent_id: None,
            environment: None,
        }).unwrap();

        store.record_inline(make_inline("span-1", 0.9)).unwrap();
        store.record_inline(make_inline("span-1", 0.95)).unwrap();

        let calls = store.get_calls_for_span("span-1").unwrap();
        assert_eq!(calls.len(), 2);

        let span = store.get_span("span-1").unwrap().unwrap();
        assert_eq!(span.call_count, 2);
        assert_eq!(span.span_id, "span-1");
    }

    #[test]
    fn store_span_not_found() {
        let store = InMemoryStore::new();
        let result = store.get_span("nonexistent").unwrap();
        assert!(result.is_none());
    }

    #[test]
    fn store_recent_spans() {
        let store = InMemoryStore::new();
        store.record_span_start("s1", SpanMetadata { name: "a".into(), agent_id: None, environment: None }).unwrap();
        store.record_span_start("s2", SpanMetadata { name: "b".into(), agent_id: None, environment: None }).unwrap();

        let recent = store.get_recent_spans(10).unwrap();
        assert_eq!(recent.len(), 2);
    }

    #[test]
    fn store_end_span() {
        let store = InMemoryStore::new();
        store.record_span_start("s1", SpanMetadata { name: "test".into(), agent_id: None, environment: None }).unwrap();
        store.record_span_end("s1").unwrap();

        let span = store.get_span("s1").unwrap().unwrap();
        assert!(span.end_time.is_some());
    }

    #[test]
    fn store_end_nonexistent_span_errors() {
        let store = InMemoryStore::new();
        let result = store.record_span_end("nope");
        assert!(result.is_err());
    }

    #[test]
    fn fingerprint_round_trip() {
        let store = InMemoryStore::new();
        let fp = ResponseFingerprint {
            entity_hash: 42,
            structure_hash: 7,
            response_text: "hello world".to_string(),
            timestamp: 123,
        };
        store.record_fingerprint("task-a", fp.clone()).unwrap();

        let fingerprints = store.get_fingerprints("task-a").unwrap();
        assert_eq!(fingerprints.len(), 1);
        assert_eq!(fingerprints[0].entity_hash, fp.entity_hash);
        assert_eq!(fingerprints[0].structure_hash, fp.structure_hash);
        assert_eq!(fingerprints[0].response_text, fp.response_text);
        assert_eq!(fingerprints[0].timestamp, fp.timestamp);
    }

    #[test]
    fn quality_trend_accumulates() {
        let store = InMemoryStore::new();
        store.record_quality_score("span-x", 0.9).unwrap();
        store.record_quality_score("span-x", 0.8).unwrap();
        store.record_quality_score("span-x", 0.7).unwrap();

        let trend = store.get_quality_trend("span-x").unwrap();
        assert_eq!(trend, vec![0.9, 0.8, 0.7]);
    }
}
