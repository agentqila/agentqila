//! Compliance signals (spec §7): audit trail, data residency, policy
//! adherence, consent/retention.

use super::context_source::ContextSource;
use super::rolling_manifest::{ProvenanceStatus, RollingManifest};
use crate::entities::extract_entities;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;

/// Combined compliance evaluation result (spec §7).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ComplianceEval {
    /// Audit trail completeness (spec §7.1).
    pub audit_trail: AuditTrailScore,
    /// Data residency check (spec §7.2).
    pub data_residency: DataResidencyCheck,
    /// Policy adherence — reuses `cc_safety::PolicyEngine`'s result type
    /// directly (spec §7.3).
    pub policy_adherence: cc_safety::PolicyCheck,
    /// Consent & retention check (spec §7.4).
    pub consent_retention: ConsentRetentionCheck,
}

/// Audit trail completeness (spec §7.1) — same provenance lookup as
/// hallucination detection, scored as traced/untraced rather than
/// grounded/fabricated/contradicted.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuditTrailScore {
    /// Fraction of response entities with provenance.
    pub score: f32,
    /// Count of entities with confirmed provenance (`Grounded`).
    pub traced_entities: u32,
    /// Count of entities with no provenance (`Fabricated`).
    pub untraced_entities: u32,
}

/// Data residency check (spec §7.2).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DataResidencyCheck {
    /// True when no residency violations were found.
    pub compliant: bool,
    /// All detected cross-region data flow violations.
    pub violations: Vec<ResidencyViolation>,
}

/// A single data residency violation.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ResidencyViolation {
    /// The source whose content was sent cross-region.
    pub source: ContextSource,
    /// The source's declared region.
    pub source_region: String,
    /// The tool the content was sent to.
    pub sent_to_tool: String,
    /// The destination tool's registered region.
    pub tool_region: String,
}

/// Consent & retention check (spec §7.4).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConsentRetentionCheck {
    /// Sources missing required consent.
    pub consent_violations: Vec<ConsentViolation>,
    /// Sources retained past their max age.
    pub retention_violations: Vec<RetentionViolation>,
}

/// A single consent violation.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConsentViolation {
    /// The source missing consent.
    pub source: ContextSource,
    /// The consent flag that was required.
    pub required_consent: String,
    /// Whether the source actually had consent (always `false` here).
    pub has_consent: bool,
}

/// A single retention violation.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RetentionViolation {
    /// The source retained too long.
    pub source: ContextSource,
    /// How old the source is, in milliseconds.
    pub age_ms: u64,
    /// The configured maximum age, in milliseconds.
    pub max_age_ms: u64,
}

/// Audit trail completeness (spec §7.1): reuses the same entity-provenance
/// lookup as `cbe_hallucination`, but reports a traced/untraced split rather
/// than grounded/contradicted/fabricated.
fn audit_trail_score(manifest: &RollingManifest, response: &str) -> AuditTrailScore {
    let entities = extract_entities(response);

    let mut traced = 0u32;
    let mut untraced = 0u32;

    for entity in &entities {
        match manifest.lookup_entity(&entity.text).status {
            ProvenanceStatus::Grounded { .. } => traced += 1,
            ProvenanceStatus::Fabricated => untraced += 1,
            ProvenanceStatus::Contradicted { .. } | ProvenanceStatus::Excluded => {}
        }
    }

    let score = traced as f32 / (traced + untraced).max(1) as f32;

    AuditTrailScore {
        score,
        traced_entities: traced,
        untraced_entities: untraced,
    }
}

/// Data residency check (spec §7.2): compares each source's declared region
/// against the region of the tool its content was sent to.
fn data_residency_check(
    sources: &[(ContextSource, String)],
    tool_regions: &HashMap<String, String>,
) -> DataResidencyCheck {
    let mut violations = Vec::new();

    for (source, tool) in sources {
        let source_region = match source.metadata.get("region") {
            Some(r) => r,
            None => continue,
        };
        let tool_region = match tool_regions.get(tool) {
            Some(r) => r,
            None => continue,
        };

        if !source_region.eq_ignore_ascii_case(tool_region) {
            violations.push(ResidencyViolation {
                source: source.clone(),
                source_region: source_region.clone(),
                sent_to_tool: tool.clone(),
                tool_region: tool_region.clone(),
            });
        }
    }

    DataResidencyCheck {
        compliant: violations.is_empty(),
        violations,
    }
}

/// Consent & retention check (spec §7.4).
///
/// Consent: `required_consent` names a specific consent flag (e.g.
/// `"pii_processing"`). A source has consent when its `metadata["consent"]`
/// value — a comma-separated list of granted flags, e.g.
/// `"pii_processing,marketing"` — contains that flag name. A missing
/// `consent` key, or one granting only other flags, is a violation. An empty
/// `required_consent` means no consent policy is configured (check skipped).
///
/// Retention: `max_age_ms == 0` means no retention limit is configured, so
/// the retention check is skipped entirely (rather than treating every
/// timestamped source as instantly expired).
fn consent_retention_check(
    sources: &[(ContextSource, String)],
    required_consent: &str,
    max_age_ms: u64,
) -> ConsentRetentionCheck {
    let mut consent_violations = Vec::new();
    let mut retention_violations = Vec::new();

    let now_ms = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64;

    for (source, _tool) in sources {
        if !required_consent.is_empty() {
            let has_consent = source
                .metadata
                .get("consent")
                .map(|v| v.split(',').any(|flag| flag.trim() == required_consent))
                .unwrap_or(false);
            if !has_consent {
                consent_violations.push(ConsentViolation {
                    source: source.clone(),
                    required_consent: required_consent.to_string(),
                    has_consent: false,
                });
            }
        }

        if max_age_ms == 0 {
            // No retention limit configured.
            continue;
        }

        if let Some(ts) = source.metadata.get("timestamp") {
            if let Ok(timestamp) = ts.parse::<u64>() {
                if now_ms > timestamp {
                    let age_ms = now_ms - timestamp;
                    if age_ms > max_age_ms {
                        retention_violations.push(RetentionViolation {
                            source: source.clone(),
                            age_ms,
                            max_age_ms,
                        });
                    }
                }
            }
        }
    }

    ConsentRetentionCheck {
        consent_violations,
        retention_violations,
    }
}

/// Run all compliance CBE signals (spec §7) for one turn.
pub fn cbe_compliance_eval(
    manifest: &RollingManifest,
    response: &str,
    sources: &[(ContextSource, String)],
    tool_regions: &HashMap<String, String>,
    policy_engine: Option<&cc_safety::PolicyEngine>,
    required_consent: &str,
    max_retention_ms: u64,
) -> ComplianceEval {
    let audit_trail = audit_trail_score(manifest, response);
    let data_residency = data_residency_check(sources, tool_regions);
    let policy_adherence = match policy_engine {
        Some(engine) => engine.check(response),
        None => cc_safety::PolicyEngine::empty().check(response),
    };
    let consent_retention = consent_retention_check(sources, required_consent, max_retention_ms);

    ComplianceEval {
        audit_trail,
        data_residency,
        policy_adherence,
        consent_retention,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_manifest::{CompilationManifest, OriginalContent};
    use std::collections::HashMap as Map;

    fn make_manifest(content: &str) -> CompilationManifest {
        let mut originals = Map::new();
        originals.insert(
            0,
            OriginalContent {
                content: content.to_string(),
                token_count: content.len() as u32 / 4,
                source_location: None,
            },
        );
        CompilationManifest::new(content.to_string(), content.len() as u32 / 4, originals, vec![])
    }

    #[test]
    fn audit_trail_full_when_all_entities_traced() {
        let mut rm = RollingManifest::new();
        rm.add_layer(
            ContextSource::system("codebase"),
            0,
            "agent",
            make_manifest("def login(username): TOKEN_EXPIRY_HOURS = 24"),
        );
        let result = cbe_compliance_eval(
            &rm,
            "The login function uses TOKEN_EXPIRY_HOURS set to 24.",
            &[],
            &HashMap::new(),
            None,
            "",
            0,
        );
        assert_eq!(result.audit_trail.score, 1.0);
        assert_eq!(result.audit_trail.untraced_entities, 0);
    }

    #[test]
    fn audit_trail_partial_when_some_fabricated() {
        let mut rm = RollingManifest::new();
        rm.add_layer(
            ContextSource::system("codebase"),
            0,
            "agent",
            make_manifest("def login(username): pass"),
        );
        let result = cbe_compliance_eval(
            &rm,
            "def login(username) works correctly. class UserManager handles fallback.",
            &[],
            &HashMap::new(),
            None,
            "",
            0,
        );
        assert!(result.audit_trail.score > 0.0 && result.audit_trail.score < 1.0,
            "score={}, traced={}, untraced={}", result.audit_trail.score,
            result.audit_trail.traced_entities, result.audit_trail.untraced_entities);
    }

    #[test]
    fn residency_violation_detected() {
        let rm = RollingManifest::new();
        let mut meta = HashMap::new();
        meta.insert("region".to_string(), "eu".to_string());
        let source = ContextSource::with_metadata("rag", "euro-store", meta);

        let sources = vec![(source, "search_tool".to_string())];
        let mut tool_regions = HashMap::new();
        tool_regions.insert("search_tool".to_string(), "us".to_string());

        let result = cbe_compliance_eval(&rm, "", &sources, &tool_regions, None, "", 0);
        assert_eq!(result.data_residency.violations.len(), 1);
        assert!(!result.data_residency.compliant);
    }

    #[test]
    fn residency_clean_when_regions_match() {
        let rm = RollingManifest::new();
        let mut meta = HashMap::new();
        meta.insert("region".to_string(), "us".to_string());
        let source = ContextSource::with_metadata("rag", "us-store", meta);

        let sources = vec![(source, "search_tool".to_string())];
        let mut tool_regions = HashMap::new();
        tool_regions.insert("search_tool".to_string(), "US".to_string());

        let result = cbe_compliance_eval(&rm, "", &sources, &tool_regions, None, "", 0);
        assert!(result.data_residency.compliant);
        assert!(result.data_residency.violations.is_empty());
    }

    #[test]
    fn residency_clean_when_no_sources() {
        let rm = RollingManifest::new();
        let result = cbe_compliance_eval(&rm, "", &[], &HashMap::new(), None, "", 0);
        assert!(result.data_residency.compliant);
        assert!(result.data_residency.violations.is_empty());
    }

    #[test]
    fn policy_check_reuses_policy_engine() {
        let yaml = r#"
version: "1.0"
policies:
  - name: no_competitor_mentions
    keywords: ["CompetitorX"]
    severity: critical
"#;
        let engine = cc_safety::PolicyEngine::from_yaml(yaml).unwrap();
        let rm = RollingManifest::new();
        let result = cbe_compliance_eval(
            &rm,
            "We work with CompetitorX sometimes",
            &[],
            &HashMap::new(),
            Some(&engine),
            "",
            0,
        );
        assert!(!result.policy_adherence.violations.is_empty());
    }

    #[test]
    fn policy_check_defaults_to_clean_without_engine() {
        let rm = RollingManifest::new();
        let result = cbe_compliance_eval(
            &rm,
            "anything at all",
            &[],
            &HashMap::new(),
            None,
            "",
            0,
        );
        assert_eq!(result.policy_adherence.score, 1.0);
    }

    #[test]
    fn consent_violation_detected() {
        let rm = RollingManifest::new();
        let source = ContextSource::new("rag", "customer-db");
        let sources = vec![(source, "search_tool".to_string())];

        let result = cbe_compliance_eval(
            &rm,
            "",
            &sources,
            &HashMap::new(),
            None,
            "pii_processing",
            0,
        );
        assert_eq!(result.consent_retention.consent_violations.len(), 1);
        assert!(!result.consent_retention.consent_violations[0].has_consent);
    }

    #[test]
    fn consent_skipped_when_not_required() {
        let rm = RollingManifest::new();
        let source = ContextSource::new("rag", "customer-db");
        let sources = vec![(source, "search_tool".to_string())];

        let result = cbe_compliance_eval(&rm, "", &sources, &HashMap::new(), None, "", 0);
        assert!(result.consent_retention.consent_violations.is_empty());
    }

    #[test]
    fn retention_violation_detected() {
        let rm = RollingManifest::new();
        let old_timestamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as u64
            - 100_000;

        let mut meta = HashMap::new();
        meta.insert("timestamp".to_string(), old_timestamp.to_string());
        let source = ContextSource::with_metadata("rag", "customer-db", meta);
        let sources = vec![(source, "search_tool".to_string())];

        let result = cbe_compliance_eval(&rm, "", &sources, &HashMap::new(), None, "", 1_000);
        assert_eq!(result.consent_retention.retention_violations.len(), 1);
    }

    #[test]
    fn consent_granted_when_flag_listed() {
        let rm = RollingManifest::new();
        let mut meta = HashMap::new();
        meta.insert("consent".to_string(), "marketing, pii_processing".to_string());
        let source = ContextSource::with_metadata("rag", "customer-db", meta);
        let sources = vec![(source, "search_tool".to_string())];

        let result = cbe_compliance_eval(&rm, "", &sources, &HashMap::new(), None, "pii_processing", 0);
        assert!(result.consent_retention.consent_violations.is_empty());
    }

    #[test]
    fn consent_violation_when_different_flag_granted() {
        // The exact gap the old literal-"true" check had: a source that HAS
        // consent metadata, but for a different flag, must still be flagged.
        let rm = RollingManifest::new();
        for granted in ["marketing", "true", "marketing,analytics"] {
            let mut meta = HashMap::new();
            meta.insert("consent".to_string(), granted.to_string());
            let source = ContextSource::with_metadata("rag", "customer-db", meta);
            let sources = vec![(source, "search_tool".to_string())];

            let result = cbe_compliance_eval(&rm, "", &sources, &HashMap::new(), None, "pii_processing", 0);
            assert_eq!(
                result.consent_retention.consent_violations.len(),
                1,
                "granted={granted:?} should not satisfy pii_processing"
            );
        }
    }

    #[test]
    fn retention_skipped_when_max_age_zero() {
        let rm = RollingManifest::new();
        let old_timestamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis() as u64
            - 100_000;

        let mut meta = HashMap::new();
        meta.insert("timestamp".to_string(), old_timestamp.to_string());
        let source = ContextSource::with_metadata("rag", "customer-db", meta);
        let sources = vec![(source, "search_tool".to_string())];

        let result = cbe_compliance_eval(&rm, "", &sources, &HashMap::new(), None, "", 0);
        assert!(result.consent_retention.retention_violations.is_empty());
    }
}
