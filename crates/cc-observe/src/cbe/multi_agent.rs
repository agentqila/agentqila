//! Multi-agent signals (spec §6): routing, handoff, conflict, duplication, coherence.
//!
//! Each sub-signal takes exactly the evidence it needs (there's no existing
//! multi-agent orchestration state anywhere in `cc-observe` to read from
//! automatically) and degrades gracefully when its evidence is unavailable:
//! "nothing to compare" is treated as "nothing wrong" (perfect/neutral score)
//! rather than as a failure.

use super::rolling_manifest::RollingManifest;
use crate::entities::extract_entities;
use crate::rouge::rouge_l;
use regex::Regex;
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};

/// Combined multi-agent evaluation result (spec §6).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MultiAgentEval {
    /// Routing accuracy (spec §6.1).
    pub routing_accuracy: RoutingScore,
    /// Handoff quality (spec §6.2).
    pub handoff_quality: HandoffScore,
    /// Conflict detection (spec §6.3).
    pub conflict_detection: Vec<AgentConflict>,
    /// Duplication detection (spec §6.4).
    pub duplication: DuplicationScore,
    /// Chain coherence (spec §6.5).
    pub coherence: CoherenceScore,
}

/// Routing accuracy (spec §6.1) — did the orchestrator pick the
/// best-matching agent for the task, by keyword overlap with each agent's
/// system prompt?
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RoutingScore {
    /// 1.0 when `selected_agent` is the best match (or ties for first), else
    /// `selected_overlap / best_overlap`.
    pub score: f32,
    /// The agent the orchestrator actually selected.
    pub selected_agent: String,
    /// The agent with the highest task/system-prompt keyword overlap.
    pub best_match_agent: String,
    /// Per-agent keyword overlap ratio.
    pub agent_scores: HashMap<String, f32>,
}

/// Handoff quality (spec §6.2) — entities lost when context passes from one
/// agent to the next.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HandoffScore {
    /// `entities_preserved / (entities_preserved + entities_lost)`.
    pub score: f32,
    /// Count of agent_a's entities that also reached agent_b.
    pub entities_preserved: u32,
    /// Count of agent_a's entities that did not reach agent_b.
    pub entities_lost: u32,
    /// The lost entities themselves (from `RollingManifest::handoff_diff`).
    pub lost_entities: Vec<String>,
}

/// A single detected conflict between two agents' responses: the same key
/// reported with different values.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentConflict {
    /// The conflicting key/entity name.
    pub entity: String,
    /// First agent's id.
    pub agent_a: String,
    /// First agent's value for `entity`.
    pub agent_a_value: String,
    /// Second agent's id.
    pub agent_b: String,
    /// Second agent's value for `entity`.
    pub agent_b_value: String,
}

/// Duplication detection (spec §6.4) — how much two agents' responses
/// overlap, i.e. redundant work.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DuplicationScore {
    /// 1.0 = no duplication, 0.0 = identical.
    pub score: f32,
    /// ROUGE-L F1 between the two responses.
    pub rouge_l_overlap: f32,
    /// Jaccard ratio of extracted entity sets.
    pub entity_overlap_ratio: f32,
    /// `(agent_a, agent_b)` pairs flagged as duplicates (`rouge_l_overlap > 0.8`).
    pub duplicated_agents: Vec<(String, String)>,
}

/// Chain coherence (spec §6.5) — do entities survive, appear, or
/// contradict each other as they pass through a multi-agent pipeline?
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CoherenceScore {
    /// 1.0 = fully coherent chain, lower as entities drop/contradict.
    pub score: f32,
    /// `(entity, by_agent)` — entities newly introduced by that agent.
    pub entities_introduced: Vec<(String, String)>,
    /// `(entity, by_agent)` — entities present before that agent but absent
    /// from that agent's response.
    pub entities_dropped: Vec<(String, String)>,
    /// `(entity, agent_a_value, agent_b_value)` — key/value contradictions
    /// between consecutive agents.
    pub entities_contradicted: Vec<(String, String, String)>,
}

/// Extract `KEY = value` / `KEY: value`-shaped pairs from free text.
///
/// `RollingManifest::lookup_value` uses the same `[=:]`-separated pattern
/// but needs a known key up front (it's keyed by `key` in its regex). Here
/// we don't have a known key to look for — we want ALL key/value pairs in
/// the text so we can compare two responses' pairs against each other — so
/// this is a new, slightly more general regex that scans for the same
/// `KEY = value` shape generically rather than for one specific key.
fn extract_key_values(text: &str) -> Vec<(String, String)> {
    static PATTERN: &str = r"(?i)\b([A-Z_][A-Z0-9_]{2,})\s*[=:]\s*(\S+)";
    let re = match Regex::new(PATTERN) {
        Ok(r) => r,
        Err(_) => return vec![],
    };

    re.captures_iter(text)
        .filter_map(|cap| {
            let key = cap.get(1)?.as_str().to_string();
            let val = cap.get(2)?.as_str().trim_end_matches(|c: char| !c.is_alphanumeric()).to_string();
            Some((key, val))
        })
        .collect()
}

/// Routing accuracy (spec §6.1). See `RoutingScore` for the formula.
///
/// If there is nothing meaningful to compare the selection against —
/// `agent_system_prompts` is empty, no agent has any keyword overlap with
/// the task, or `selected_agent` is empty / not a known agent — we assume
/// the routing decision was correct (neutral score 1.0).
///
/// The best-match agent is chosen deterministically: agents are visited in
/// sorted `agent_id` order and ties go to the smallest `agent_id`, so the
/// same input always produces the same result across runs/processes.
pub fn cbe_routing_score(
    agent_system_prompts: &HashMap<String, String>,
    task: &str,
    selected_agent: &str,
) -> RoutingScore {
    if agent_system_prompts.is_empty() {
        return RoutingScore {
            score: 1.0,
            selected_agent: selected_agent.to_string(),
            best_match_agent: selected_agent.to_string(),
            agent_scores: HashMap::new(),
        };
    }

    let task_entities: HashSet<String> = extract_entities(task)
        .into_iter()
        .map(|e| e.text.to_lowercase())
        .collect();
    let task_count = task_entities.len();

    let mut agent_scores: HashMap<String, f32> = HashMap::new();
    let mut best_match_agent = selected_agent.to_string();
    let mut best_score = -1.0f32;

    // Iterate agents in sorted agent_id order so the result never depends
    // on `HashMap`'s per-process randomized iteration order. Ties on overlap
    // are broken deterministically in favour of the lexicographically
    // smallest agent_id (the first one seen in sorted order wins, since only
    // a strictly greater ratio replaces the current best).
    let mut sorted_agents: Vec<(&String, &String)> = agent_system_prompts.iter().collect();
    sorted_agents.sort_by(|a, b| a.0.cmp(b.0));

    for (agent_id, system_prompt) in sorted_agents {
        let prompt_entities: HashSet<String> = extract_entities(system_prompt)
            .into_iter()
            .map(|e| e.text.to_lowercase())
            .collect();
        let overlap = task_entities.intersection(&prompt_entities).count();
        let ratio = overlap as f32 / task_count.max(1) as f32;
        agent_scores.insert(agent_id.clone(), ratio);

        if ratio > best_score {
            best_score = ratio;
            best_match_agent = agent_id.clone();
        }
    }

    // Nothing meaningful to compare against — no agent overlaps the task at
    // all, or no (known) agent was selected (this includes
    // `EvalConfig::default()`'s empty `selected_agent`). Same "assume
    // correct" neutral convention as the empty-`agent_system_prompts` case.
    if best_score <= 0.0
        || selected_agent.is_empty()
        || !agent_system_prompts.contains_key(selected_agent)
    {
        return RoutingScore {
            score: 1.0,
            selected_agent: selected_agent.to_string(),
            best_match_agent: selected_agent.to_string(),
            agent_scores,
        };
    }

    let score = if selected_agent == best_match_agent {
        1.0
    } else {
        let selected_overlap = agent_scores.get(selected_agent).copied().unwrap_or(0.0);
        let best_overlap = agent_scores.get(&best_match_agent).copied().unwrap_or(0.0);
        selected_overlap / best_overlap.max(0.001)
    };

    RoutingScore {
        score,
        selected_agent: selected_agent.to_string(),
        best_match_agent,
        agent_scores,
    }
}

/// Handoff quality (spec §6.2). Reuses `RollingManifest::handoff_diff`
/// directly rather than reimplementing the diff logic.
pub fn cbe_handoff_score(manifest: &RollingManifest, agent_a: &str, agent_b: &str) -> HandoffScore {
    let lost_entities = manifest.handoff_diff(agent_a, agent_b);
    let entities_lost = lost_entities.len() as u32;

    let agent_a_entities = manifest.all_entities_for_agent(agent_a);
    let entities_preserved = agent_a_entities.len() as u32 - entities_lost;

    let score = entities_preserved as f32 / (entities_preserved + entities_lost).max(1) as f32;

    HandoffScore {
        score,
        entities_preserved,
        entities_lost,
        lost_entities,
    }
}

/// Conflict detection (spec §6.3) — key/value pairs reported differently by
/// two agents in the same workflow.
pub fn cbe_conflict_detection(
    agent_a: &str,
    agent_a_response: &str,
    agent_b: &str,
    agent_b_response: &str,
) -> Vec<AgentConflict> {
    let pairs_a: HashMap<String, String> = extract_key_values(agent_a_response).into_iter().collect();
    let pairs_b: HashMap<String, String> = extract_key_values(agent_b_response).into_iter().collect();

    let mut conflicts = Vec::new();
    for (key, val_a) in &pairs_a {
        if let Some(val_b) = pairs_b.get(key) {
            if val_a != val_b {
                conflicts.push(AgentConflict {
                    entity: key.clone(),
                    agent_a: agent_a.to_string(),
                    agent_a_value: val_a.clone(),
                    agent_b: agent_b.to_string(),
                    agent_b_value: val_b.clone(),
                });
            }
        }
    }
    conflicts
}

/// Duplication detection (spec §6.4). See `DuplicationScore` for the formula.
pub fn cbe_duplication_score(
    agent_a: &str,
    agent_a_response: &str,
    agent_b: &str,
    agent_b_response: &str,
) -> DuplicationScore {
    let (_, _, rouge_l_overlap) = rouge_l(agent_a_response, agent_b_response);

    let entities_a: HashSet<String> = extract_entities(agent_a_response)
        .into_iter()
        .map(|e| e.text.to_lowercase())
        .collect();
    let entities_b: HashSet<String> = extract_entities(agent_b_response)
        .into_iter()
        .map(|e| e.text.to_lowercase())
        .collect();
    let union = entities_a.union(&entities_b).count();
    let intersection = entities_a.intersection(&entities_b).count();
    let entity_overlap_ratio = if union == 0 {
        0.0
    } else {
        intersection as f32 / union as f32
    };

    let score = 1.0 - rouge_l_overlap.max(entity_overlap_ratio);
    let duplicated_agents = if rouge_l_overlap > 0.8 {
        vec![(agent_a.to_string(), agent_b.to_string())]
    } else {
        vec![]
    };

    DuplicationScore {
        score,
        rouge_l_overlap,
        entity_overlap_ratio,
        duplicated_agents,
    }
}

/// Chain coherence (spec §6.5). See `CoherenceScore` for the formula.
///
/// A chain shorter than 2 agents has nothing to compare, so it scores
/// perfect.
pub fn cbe_coherence_score(agent_chain: &[(String, String)]) -> CoherenceScore {
    if agent_chain.len() < 2 {
        return CoherenceScore {
            score: 1.0,
            entities_introduced: vec![],
            entities_dropped: vec![],
            entities_contradicted: vec![],
        };
    }

    let mut entities_introduced = Vec::new();
    let mut entities_dropped = Vec::new();
    let mut entities_contradicted = Vec::new();
    let mut seen_entities: HashSet<String> = HashSet::new();

    for window in agent_chain.windows(2) {
        let (agent_a, resp_a) = &window[0];
        let (agent_b, resp_b) = &window[1];

        let resp_a_lower = resp_a.to_lowercase();
        let resp_b_lower = resp_b.to_lowercase();

        let entities_a: HashSet<String> = extract_entities(resp_a)
            .into_iter()
            .map(|e| e.text.to_lowercase())
            .collect();
        let entities_b: HashSet<String> = extract_entities(resp_b)
            .into_iter()
            .map(|e| e.text.to_lowercase())
            .collect();

        for entity in &entities_a {
            if !resp_b_lower.contains(entity.as_str()) {
                entities_dropped.push((entity.clone(), agent_a.clone()));
            }
            seen_entities.insert(entity.clone());
        }

        for entity in &entities_b {
            if !seen_entities.contains(entity) && !resp_a_lower.contains(entity.as_str()) {
                entities_introduced.push((entity.clone(), agent_b.clone()));
            }
        }
        seen_entities.extend(entities_b.iter().cloned());

        let pairs_a: HashMap<String, String> = extract_key_values(resp_a).into_iter().collect();
        let pairs_b: HashMap<String, String> = extract_key_values(resp_b).into_iter().collect();
        for (key, val_a) in &pairs_a {
            if let Some(val_b) = pairs_b.get(key) {
                if val_a != val_b {
                    entities_contradicted.push((key.clone(), val_a.clone(), val_b.clone()));
                }
            }
        }
    }

    let bad = (entities_dropped.len() + entities_contradicted.len()) as f32;
    let total = (entities_introduced.len() + entities_dropped.len() + entities_contradicted.len()).max(1) as f32;
    let score = (1.0 - bad / total).clamp(0.0, 1.0);

    CoherenceScore {
        score,
        entities_introduced,
        entities_dropped,
        entities_contradicted,
    }
}

/// Run all multi-agent CBE signals (spec §6) for one multi-agent workflow.
/// Each sub-signal takes exactly the evidence it needs; callers with only
/// some of this evidence available can still call the individual functions
/// (`cbe_routing_score`, `cbe_handoff_score`, etc.) directly if this
/// combined entry point's required inputs don't all apply to their case.
///
/// Optional pairs default to "nothing to compare = perfect/neutral score"
/// when `None`:
/// - `handoff_pair: None` → `HandoffScore { score: 1.0, .. }` (no handoff to check).
/// - `conflict_pair: None` → empty conflict list (nothing to compare).
/// - `duplication_pair: None` → `DuplicationScore { score: 1.0, .. }` (no pair to overlap).
#[allow(clippy::too_many_arguments)] // public entry point; one argument per evidence source
pub fn cbe_multi_agent_eval(
    manifest: &RollingManifest,
    agent_system_prompts: &HashMap<String, String>,
    task: &str,
    selected_agent: &str,
    handoff_pair: Option<(&str, &str)>,
    conflict_pair: Option<(&str, &str, &str, &str)>,
    duplication_pair: Option<(&str, &str, &str, &str)>,
    agent_chain: &[(String, String)],
) -> MultiAgentEval {
    let routing_accuracy = cbe_routing_score(agent_system_prompts, task, selected_agent);

    let handoff_quality = match handoff_pair {
        Some((agent_a, agent_b)) => cbe_handoff_score(manifest, agent_a, agent_b),
        None => HandoffScore {
            score: 1.0,
            entities_preserved: 0,
            entities_lost: 0,
            lost_entities: vec![],
        },
    };

    let conflict_detection = match conflict_pair {
        Some((agent_a, resp_a, agent_b, resp_b)) => cbe_conflict_detection(agent_a, resp_a, agent_b, resp_b),
        None => vec![],
    };

    let duplication = match duplication_pair {
        Some((agent_a, resp_a, agent_b, resp_b)) => cbe_duplication_score(agent_a, resp_a, agent_b, resp_b),
        None => DuplicationScore {
            score: 1.0,
            rouge_l_overlap: 0.0,
            entity_overlap_ratio: 0.0,
            duplicated_agents: vec![],
        },
    };

    let coherence = cbe_coherence_score(agent_chain);

    MultiAgentEval {
        routing_accuracy,
        handoff_quality,
        conflict_detection,
        duplication,
        coherence,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cbe::context_source::ContextSource;
    use cc_manifest::{CompilationManifest, OriginalContent};

    fn make_manifest(content: &str) -> CompilationManifest {
        let mut originals = HashMap::new();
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

    // `extract_entities` only recognizes structural patterns (function defs,
    // class defs, constants, file paths, imports, numbers, string literals,
    // and the fixed uppercase acronym list in `TECH_RE`), not generic
    // English words. These fixtures use `TECH_RE` acronyms (`API`, `OAuth`)
    // so the task and system prompts actually produce overlapping entities.
    #[test]
    fn routing_correct_scores_perfect() {
        let mut prompts = HashMap::new();
        prompts.insert("billing-agent".to_string(), "Handles billing operations over the API only".to_string());
        prompts.insert("support-agent".to_string(), "Handles OAuth login and API access for support".to_string());

        let result = cbe_routing_score(&prompts, "Validate the OAuth token before calling the API", "support-agent");
        assert_eq!(result.score, 1.0);
        assert_eq!(result.best_match_agent, "support-agent");
    }

    #[test]
    fn routing_incorrect_scores_partial() {
        let mut prompts = HashMap::new();
        prompts.insert("billing-agent".to_string(), "Handles billing operations over the API only".to_string());
        prompts.insert("support-agent".to_string(), "Handles OAuth login and API access for support".to_string());

        let result = cbe_routing_score(&prompts, "Validate the OAuth token before calling the API", "billing-agent");
        assert!(result.score < 1.0);
    }

    #[test]
    fn routing_empty_prompts_assumes_correct() {
        let prompts = HashMap::new();
        let result = cbe_routing_score(&prompts, "some task", "any-agent");
        assert_eq!(result.score, 1.0);
    }

    #[test]
    fn routing_zero_overlap_is_neutral_and_deterministic() {
        // Natural-language task: no agent overlaps it at all.
        let mut prompts = HashMap::new();
        for id in ["zeta-agent", "alpha-agent", "mid-agent", "beta-agent"] {
            prompts.insert(id.to_string(), "handles general questions".to_string());
        }
        for _ in 0..20 {
            let result = cbe_routing_score(&prompts, "what is the weather today", "mid-agent");
            assert_eq!(result.score, 1.0);
            assert_eq!(result.best_match_agent, "mid-agent");
        }
    }

    #[test]
    fn routing_empty_or_unknown_selected_agent_is_neutral() {
        let mut prompts = HashMap::new();
        prompts.insert("billing-agent".to_string(), "Handles billing operations over the API only".to_string());
        prompts.insert("support-agent".to_string(), "Handles OAuth login and API access for support".to_string());

        let task = "Validate the OAuth token before calling the API";
        // `EvalConfig::default()`'s empty selected_agent.
        assert_eq!(cbe_routing_score(&prompts, task, "").score, 1.0);
        assert_eq!(cbe_routing_score(&prompts, task, "no-such-agent").score, 1.0);
    }

    #[test]
    fn routing_tie_break_is_deterministic() {
        // Both agents overlap the task equally; the lexicographically
        // smallest agent_id must always win the tie.
        let mut prompts = HashMap::new();
        for id in ["zeta-agent", "alpha-agent", "mid-agent"] {
            prompts.insert(id.to_string(), "Handles OAuth and API calls".to_string());
        }
        for _ in 0..20 {
            let result = cbe_routing_score(&prompts, "Validate the OAuth token before calling the API", "zeta-agent");
            assert_eq!(result.best_match_agent, "alpha-agent");
            assert_eq!(result.score, 1.0);
        }
    }

    #[test]
    fn handoff_detects_lost_entities() {
        let mut rm = RollingManifest::new();

        let m1 = make_manifest("def login(): pass\ndef signup(): pass");
        rm.add_layer(ContextSource::system("codebase"), 0, "agent-a", m1);

        let m2 = make_manifest("def login(): pass");
        rm.add_layer(ContextSource::system("codebase"), 1, "agent-b", m2);

        let result = cbe_handoff_score(&rm, "agent-a", "agent-b");
        assert!(result.entities_lost > 0);
        assert!(!result.lost_entities.is_empty());
    }

    #[test]
    fn handoff_no_pair_scores_perfect() {
        let result: HandoffScore = HandoffScore {
            score: 1.0,
            entities_preserved: 0,
            entities_lost: 0,
            lost_entities: vec![],
        };
        // Via the combined entry point, handoff_pair: None should produce
        // exactly this default.
        let rm = RollingManifest::new();
        let eval = cbe_multi_agent_eval(
            &rm,
            &HashMap::new(),
            "task",
            "agent",
            None,
            None,
            None,
            &[],
        );
        assert_eq!(eval.handoff_quality.score, result.score);
        assert_eq!(eval.handoff_quality.entities_lost, 0);
    }

    #[test]
    fn conflict_detects_value_mismatch() {
        let resp_a = "The config says MAX_RETRIES = 3 for this workflow.";
        let resp_b = "I set MAX_RETRIES = 5 based on the latest guidance.";

        let conflicts = cbe_conflict_detection("agent-a", resp_a, "agent-b", resp_b);
        assert_eq!(conflicts.len(), 1);
        assert_eq!(conflicts[0].entity, "MAX_RETRIES");
    }

    #[test]
    fn duplication_detects_near_identical_responses() {
        let resp_a = "The server returned a 500 error when processing the payment request for user 12345.";
        let resp_b = "The server returned a 500 error when processing the payment request for user 12345.";

        let result = cbe_duplication_score("agent-a", resp_a, "agent-b", resp_b);
        assert!(!result.duplicated_agents.is_empty());
        assert!(result.score < 0.5);
    }

    #[test]
    fn duplication_distinct_responses_scores_high() {
        let resp_a = "The weather today is sunny with a light breeze from the north.";
        let resp_b = "Quarterly revenue increased by twelve percent compared to last year.";

        let result = cbe_duplication_score("agent-a", resp_a, "agent-b", resp_b);
        assert!(result.duplicated_agents.is_empty());
        assert!(result.score > 0.5);
    }

    #[test]
    fn coherence_detects_dropped_entity() {
        let chain = vec![
            ("agent-a".to_string(), "def login(): pass\ndef signup(): pass".to_string()),
            ("agent-b".to_string(), "def login(): pass".to_string()),
        ];

        let result = cbe_coherence_score(&chain);
        assert!(!result.entities_dropped.is_empty());
    }

    #[test]
    fn coherence_single_agent_chain_scores_perfect() {
        let chain = vec![("agent-a".to_string(), "def login(): pass".to_string())];
        let result = cbe_coherence_score(&chain);
        assert_eq!(result.score, 1.0);

        let empty: Vec<(String, String)> = vec![];
        let result_empty = cbe_coherence_score(&empty);
        assert_eq!(result_empty.score, 1.0);
    }
}
