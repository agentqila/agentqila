#![deny(missing_docs)]
//! Middle-end optimization passes for AgentQila.

pub mod bm25;
pub mod clause;
pub mod code_dedup;
/// Auto-generated English compression dictionary.
#[allow(missing_docs)]
pub mod dict_english;
/// Dictionary-based lossless compression pass.
pub mod dict_compress;
/// Shorthand abbreviation dictionary (dev, env, config, auth).
#[allow(missing_docs)]
pub mod dict_shorthand;
pub mod cross_source_dedup;
pub mod dedup;
pub mod fold;
pub mod delta;
pub mod discourse;
pub mod knowledge_graph;
pub mod log_collapse;
pub mod near_dedup;
pub mod pass;
pub mod quality;
pub mod relevance;
pub mod reorder;
pub mod repetition_collapse;
pub mod sample;
pub mod sections;
pub mod select;
pub mod semantic;
pub mod summarize;
pub mod slot_frame;
pub mod structural;
pub mod prose_compact;
pub mod structured_compact;
pub mod textrank;
pub mod triples;
pub mod url_shortener;
pub mod whitespace;

use cc_mir::TokenGraph;
use cc_types::{audit, AcceptedEdit, CompilerConfig, ProposedEdit};
use pass::Pass;

pub use code_dedup::CodeDedupPass;
pub use cross_source_dedup::CrossSourceDedupPass;
pub use dict_compress::{DictCompressPass, DictCompressor};
pub use dedup::ExactDedupPass;
pub use log_collapse::LogCollapsePass;
pub use near_dedup::NearDedupPass;
pub use prose_compact::ProseCompactPass;
pub use quality::estimate_quality;
pub use relevance::RelevanceScorerPass;
pub use reorder::LocalityReorderPass;
pub use repetition_collapse::RepetitionCollapsePass;
pub use semantic::SemanticPass;
pub use structural::StructuralSummaryPass;
pub use structured_compact::StructuredCompactPass;
pub use textrank::TextRankPass;
pub use slot_frame::SlotFramePass;
pub use url_shortener::UrlShortenerPass;
pub use whitespace::WhitespaceNormPass;

/// Outcome of an optimization run, including the accepted edit ledger.
#[derive(Debug, Clone, Default)]
pub struct OptimizeOutcome {
    /// Names of passes that ran successfully.
    pub passes_run: Vec<String>,
    /// Validated edits accepted by the executor.
    pub accepted_edits: Vec<AcceptedEdit>,
    /// Raw lexical retention (words in output vs original, 0..1).
    pub raw_retention: f32,
    /// Adjusted retention accounting for validated edits (0..1).
    pub adjusted_retention: f32,
    /// Passes not run because their expected gain was too small (see [`GainGate`]).
    pub passes_gated: Vec<String>,
}

/// When the scheduler skips an expensive pass instead of running it.
///
/// A pass that can bound how many words any change of it removes ([`Pass::min_words_removed`]) is skipped when
/// the quality floor would roll every such change back (exact: the output is the same as running it), or when the
/// most it could save and still pass the floor is below both thresholds (`min_gain_pct` of the graph's tokens and
/// `min_gain_tokens`). Passes without a bound always run.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct GainGate {
    /// Skip when the best accepted saving is below this percentage of the graph's tokens...
    pub min_gain_pct: f32,
    /// ...and below this many tokens.
    pub min_gain_tokens: u32,
    /// Whether the gate is on at all.
    pub enabled: bool,
}

impl Default for GainGate {
    fn default() -> Self {
        Self { min_gain_pct: 1.0, min_gain_tokens: 50, enabled: true }
    }
}

impl GainGate {
    /// Never skip a pass.
    pub fn off() -> Self {
        Self { enabled: false, ..Self::default() }
    }

    /// Only skip passes the quality floor would roll back anyway (output-identical).
    pub fn exact() -> Self {
        Self { min_gain_pct: 0.0, min_gain_tokens: 0, enabled: true }
    }
}

fn word_count(graph: &TokenGraph) -> usize {
    graph.nodes().map(|n| n.content.split_whitespace().count()).sum()
}

/// Same nodes with the same content, token count, classification and section, and the same edges: nothing a
/// quality, protection or hidden-mutation check looks at has changed. (A pass that only re-prioritises nodes
/// still counts as unchanged: no check reads the priorities of the optimized graph.)
fn same_content(a: &TokenGraph, b: &TokenGraph) -> bool {
    a.node_count() == b.node_count()
        && a.edges() == b.edges()
        && a.nodes().zip(b.nodes()).all(|(x, y)| {
            x.id == y.id
                && x.content == y.content
                && x.token_count == y.token_count
                && x.classification == y.classification
                && x.section == y.section
        })
}

/// Why a pass is skipped, or `None` to run it.
fn gate_reason(
    gate: &GainGate,
    pass: &dyn Pass,
    graph: &TokenGraph,
    reference: &TokenGraph,
    min_quality: Option<f32>,
) -> Option<&'static str> {
    if !gate.enabled {
        return None;
    }
    let q = min_quality?;
    let small = |gain: f64, tokens: f64| {
        gain < gate.min_gain_tokens as f64 && gain < tokens * gate.min_gain_pct as f64 / 100.0
    };
    let tokens = graph.total_tokens() as f64;
    if let Some(removed) = pass.min_words_removed(graph) {
        if removed == usize::MAX {
            return Some("no eligible content");
        }
        let total = word_count(reference);
        if total > 0 {
            let words = word_count(graph);
            // Retention is at most (words left) / (reference words): below the floor every change rolls back.
            // Exact: an accepted change keeps at most `words - removed` words, and every kept reference word
            // needs an output word of its own.
            if (words.saturating_sub(removed) as f32 / total as f32) < q {
                return Some("quality floor would roll it back");
            }
        }
    }
    // The "expected gain too small" test uses only a true upper bound on the tokens an accepted change can save
    // (no words-to-tokens estimate): an accepted output keeps the floor's share of the reference words, so it
    // has at least `min_retained_chars` bytes, i.e. at least that / 4 tokens.
    if pass.retention_bounded() {
        let gain = tokens - min_retained_chars(reference, q) as f64 / 4.0;
        if gain <= 0.0 {
            return Some("quality floor would roll it back");
        }
        if small(gain, tokens) {
            return Some("expected gain too small");
        }
    }
    None
}

/// The fewest bytes an output can have and still keep `q` of `reference`'s words in order (output retention,
/// which the quality estimate never exceeds): the shortest qualifying number of reference words, one byte apart.
/// Token counts are bytes / 4 rounded up per node, so an accepted output has at least this / 4 tokens.
fn min_retained_chars(reference: &TokenGraph, q: f32) -> usize {
    let mut lens: Vec<usize> = reference
        .nodes()
        .flat_map(|n| n.content.split_whitespace().map(str::len))
        .collect();
    let total = lens.len();
    if total == 0 || q <= 0.0 {
        return 0;
    }
    // Smallest k with k / total >= q, computed the way the quality check does (f32).
    let mut k = ((q as f64 * total as f64).ceil() as usize).min(total);
    while k > 0 && ((k - 1) as f32 / total as f32) >= q {
        k -= 1;
    }
    while k < total && (k as f32 / total as f32) < q {
        k += 1;
    }
    if k == 0 {
        return 0;
    }
    lens.select_nth_unstable(k - 1);
    lens[..k].iter().sum::<usize>() + (k - 1)
}

/// The middle-end stage of AgentQila.
/// Runs optimization passes on the Token Graph.
pub struct MiddleEnd {
    passes: Vec<Box<dyn Pass>>,
    gain_gate: GainGate,
}

impl MiddleEnd {
    /// Create a middle-end with the given passes.
    pub fn new(passes: Vec<Box<dyn Pass>>) -> Self {
        Self { passes, gain_gate: GainGate::default() }
    }

    /// Use `gate` to decide when expensive passes are skipped.
    pub fn with_gain_gate(mut self, gate: GainGate) -> Self {
        self.gain_gate = gate;
        self
    }

    /// Drop the passes named in `names` from the schedule (a capability switched them off). An empty list changes nothing.
    pub fn without_passes(mut self, names: &[String]) -> Self {
        if !names.is_empty() {
            self.passes.retain(|p| !names.iter().any(|n| n == p.name()));
        }
        self
    }

    /// Create a middle-end with the default O1 passes.
    pub fn default_o1() -> Self {
        Self::new(vec![
            Box::new(WhitespaceNormPass),
            Box::new(DictCompressPass::default()),
            Box::new(StructuredCompactPass::default()),
            Box::new(ExactDedupPass),
            Box::new(LocalityReorderPass::default()),
        ])
    }

    /// Create a middle-end with O2 passes (includes O1 passes).
    pub fn default_o2(task: Option<String>) -> Self {
        let structured = StructuredCompactPass::from_task(task.as_deref());
        Self::new(vec![
            // O1 passes
            Box::new(WhitespaceNormPass),
            Box::new(structured),
            Box::new(ExactDedupPass),
            Box::new(CrossSourceDedupPass),
            // O2 passes
            Box::new(LogCollapsePass),
            Box::new(CodeDedupPass),
            Box::new(RepetitionCollapsePass),
            Box::new(NearDedupPass::default()),
            Box::new(RelevanceScorerPass::new(task, 0.0)), // rank before selection; do not prune blindly
            Box::new(LocalityReorderPass::default()),
            Box::new(SlotFramePass),
            Box::new(ProseCompactPass),
            Box::new(TextRankPass::default()),
            Box::new(SemanticPass::default()),
            Box::new(StructuralSummaryPass::default()),
            Box::new(UrlShortenerPass::default()),
        ])
    }

    /// Run configured passes using the same transactional schedule as the compiler.
    pub fn optimize(&self, graph: &mut TokenGraph, config: &CompilerConfig) {
        self.optimize_observed(graph, config, config.constraints.min_quality, |_, _, _| {});
    }

    /// Run passes, roll back constraint violations, and observe accepted transitions.
    /// The returned names describe actual accepted executions, including no-op passes.
    pub fn optimize_observed(
        &self,
        graph: &mut TokenGraph,
        config: &CompilerConfig,
        min_quality: Option<f32>,
        mut observe: impl FnMut(&str, &TokenGraph, &TokenGraph),
    ) -> Vec<String> {
        self.optimize_full(graph, config, min_quality, &mut observe).passes_run
    }

    /// Full optimization with validated edit ledger and dual retention reporting.
    pub fn optimize_full(
        &self,
        graph: &mut TokenGraph,
        config: &CompilerConfig,
        min_quality: Option<f32>,
        observe: &mut dyn FnMut(&str, &TokenGraph, &TokenGraph),
    ) -> OptimizeOutcome {
        let original = graph.clone();
        let original_tokens = original.total_tokens();
        let mut outcome = OptimizeOutcome::default();

        if graph
            .nodes()
            .all(|n| n.classification.content_type == cc_types::ContentType::WebContent)
        {
            outcome.raw_retention = 1.0;
            outcome.adjusted_retention = 1.0;
            return outcome;
        }

        // The validated reference starts as a copy of the original.
        // Only validated edits advance it — never the full current graph.
        let mut validated_reference = original.clone();

        for pass in &self.passes {
            if !config.is_pass_active(pass.name(), pass.native_level()) {
                continue;
            }
            if gate_reason(&self.gain_gate, pass.as_ref(), graph, &validated_reference, min_quality).is_some() {
                outcome.passes_gated.push(pass.name().to_string());
                continue;
            }
            let checkpoint = graph.clone();

            // Use audited execution to get proposed edits
            let proposed_edits = pass.run_audited(graph);

            // Nothing changed: every check below would see the state the previous pass left, so accept the
            // (no-op) pass without re-estimating quality.
            if proposed_edits.is_empty() && same_content(&checkpoint, graph) {
                observe(pass.name(), &checkpoint, graph);
                outcome.passes_run.push(pass.name().to_string());
                continue;
            }

            // Check: pass must not silently delete nodes, change classifications,
            // or modify dependencies beyond the proposed content changes.
            let hidden_mutation = checkpoint.nodes().any(|n| {
                match graph.get_node(n.id) {
                    None => {
                        // Node deleted — only allowed if no edit was proposed for it
                        !proposed_edits.is_empty()
                    }
                    Some(after) => {
                        // Classification or section changed without an edit
                        (after.classification != n.classification || after.section != n.section)
                            && proposed_edits.iter().any(|e| e.node_id == n.id.0)
                    }
                }
            });

            // Validate proposed edits against checkpoint
            let validated = if !proposed_edits.is_empty() && !hidden_mutation {
                validate_proposed_edits(&checkpoint, graph, &proposed_edits)
            } else {
                vec![]
            };

            // Apply validated edits to the reference
            if !validated.is_empty() {
                for edit in &validated {
                    if let Some(ref_node) = validated_reference.get_node_mut(
                        cc_mir::GraphNodeId(edit.edit.node_id),
                    ) {
                        if let Some(new_content) =
                            audit::replay_edits(&ref_node.content, std::slice::from_ref(&edit.edit))
                        {
                            ref_node.token_count = cc_hir::estimate_tokens(&new_content);
                            ref_node.content = new_content;
                        }
                    }
                }
                outcome.accepted_edits.extend(validated);
            }

            // Standard protection checks
            let protected_changed = checkpoint.nodes().any(|n| {
                (n.classification.content_type == cc_types::ContentType::WebContent
                    || config
                        .constraints
                        .is_protected(&n.content, n.section.as_deref()))
                    && graph.get_node(n.id).map(|after| &after.content) != Some(&n.content)
            });
            let floor = config
                .constraints
                .token_floor
                .unwrap_or(0)
                .min(original_tokens);
            let too_small = graph.total_tokens() < floor
                || config.constraints.max_compression.is_some_and(|max| {
                    (graph.total_tokens() as f64) < original_tokens as f64 * (1.0 - max as f64)
                });

            // Quality check against the validated reference, not the raw original
            let below_quality = min_quality.is_some_and(|q| {
                estimate_quality(&validated_reference, graph) < q
            });

            if protected_changed || too_small || below_quality || hidden_mutation {
                *graph = checkpoint;
                // Rollback reference edits from this pass
                outcome.accepted_edits.retain(|e| {
                    !proposed_edits.iter().any(|p| p.rule_id == e.edit.rule_id
                        && p.node_id == e.edit.node_id
                        && p.byte_range == e.edit.byte_range)
                });
                // Rebuild validated reference without this pass's edits
                validated_reference = rebuild_reference(&original, &outcome.accepted_edits);
            } else {
                observe(pass.name(), &checkpoint, graph);
                outcome.passes_run.push(pass.name().to_string());
            }
        }

        // Compute dual retention values
        outcome.raw_retention = estimate_quality(&original, graph);
        outcome.adjusted_retention = estimate_quality(&validated_reference, graph);

        outcome
    }
}

/// Validate proposed edits from a pass against the checkpoint.
/// Returns only the edits that pass all checks.
fn validate_proposed_edits(
    checkpoint: &TokenGraph,
    proposed_graph: &TokenGraph,
    edits: &[ProposedEdit],
) -> Vec<AcceptedEdit> {
    let mut accepted = Vec::new();

    // Group edits by node, in node order (the accepted list is reported; a HashMap's order differs per process)
    let mut edits_by_node: std::collections::BTreeMap<u32, Vec<&ProposedEdit>> =
        std::collections::BTreeMap::new();
    for edit in edits {
        edits_by_node.entry(edit.node_id).or_default().push(edit);
    }

    for (&node_id, node_edits) in &edits_by_node {
        let gid = cc_mir::GraphNodeId(node_id);

        // Node must exist in both checkpoint and proposed graph
        let checkpoint_node = match checkpoint.get_node(gid) {
            Some(n) => n,
            None => continue,
        };
        let proposed_node = match proposed_graph.get_node(gid) {
            Some(n) => n,
            None => continue,
        };

        // Classification and section must not have changed
        if proposed_node.classification != checkpoint_node.classification
            || proposed_node.section != checkpoint_node.section
        {
            continue;
        }

        // Check each edit for authorization
        let mut valid_edits: Vec<&ProposedEdit> = Vec::new();
        for edit in node_edits {
            // Rule must be authorized
            if !audit::is_authorized_rule(&edit.rule_id) {
                continue;
            }
            // Replay against checkpoint text must succeed
            if edit.byte_range.end > checkpoint_node.content.len() {
                continue;
            }
            if checkpoint_node.content[edit.byte_range.clone()] != edit.original_text {
                continue;
            }
            // Edit replacement must match what the rule claims
            // (for now we trust the pass's replacement since the rule ID is authorized)
            valid_edits.push(edit);
        }

        // Replay all valid edits and confirm the result matches the proposed content
        let replay_result = audit::replay_edits(
            &checkpoint_node.content,
            &valid_edits.iter().map(|e| (*e).clone()).collect::<Vec<_>>(),
        );
        match replay_result {
            Some(replayed) if replayed == proposed_node.content => {
                // All edits validated — accept them
                let revision = audit::content_hash(&checkpoint_node.content);
                for edit in valid_edits {
                    accepted.push(AcceptedEdit {
                        edit: edit.clone(),
                        revision_hash: revision,
                    });
                }
            }
            _ => {
                // Replay doesn't match proposed output — extra unauthorized changes
                // Reject all edits for this node
            }
        }
    }

    accepted
}

/// Rebuild the validated reference by replaying all accepted edits against the original.
fn rebuild_reference(original: &TokenGraph, edits: &[AcceptedEdit]) -> TokenGraph {
    let mut reference = original.clone();
    // Group by node
    let mut by_node: std::collections::BTreeMap<u32, Vec<&AcceptedEdit>> =
        std::collections::BTreeMap::new();
    for edit in edits {
        by_node.entry(edit.edit.node_id).or_default().push(edit);
    }
    for (&node_id, node_edits) in &by_node {
        let gid = cc_mir::GraphNodeId(node_id);
        if let Some(node) = reference.get_node_mut(gid) {
            // Verify revision hash matches
            if audit::content_hash(&node.content) != node_edits[0].revision_hash {
                continue;
            }
            let proposed: Vec<ProposedEdit> =
                node_edits.iter().map(|e| e.edit.clone()).collect();
            if let Some(new_content) = audit::replay_edits(&node.content, &proposed) {
                node.token_count = cc_hir::estimate_tokens(&new_content);
                node.content = new_content;
            }
        }
    }
    reference
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::*;
    use cc_types::*;

    fn node(content: &str, tokens: u32) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: tokens,
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        }
    }

    fn prose_graph(text: &str) -> TokenGraph {
        let mut graph = TokenGraph::new();
        graph.add_node(node(text, cc_hir::estimate_tokens(text)));
        graph
    }

    fn article() -> String {
        (0..40)
            .map(|i| format!("Sentence number {i} talks about topic {} with detail {}.", i % 7, i * 13))
            .collect::<Vec<_>>()
            .join(" ")
    }

    #[test]
    fn textrank_is_gated_when_the_quality_floor_rolls_back_any_change() {
        let config = CompilerConfig { level: OptLevel::O2, ..Default::default() };
        let gated = MiddleEnd::new(vec![Box::new(TextRankPass::default())]);
        let ungated = MiddleEnd::new(vec![Box::new(TextRankPass::default())]).with_gain_gate(GainGate::off());
        let (mut a, mut b) = (prose_graph(&article()), prose_graph(&article()));
        let out_a = gated.optimize_full(&mut a, &config, Some(1.0), &mut |_, _, _| {});
        let out_b = ungated.optimize_full(&mut b, &config, Some(1.0), &mut |_, _, _| {});
        assert_eq!(a.nodes().map(|n| n.content.clone()).collect::<Vec<_>>(),
                   b.nodes().map(|n| n.content.clone()).collect::<Vec<_>>());
        assert!(out_b.passes_run.is_empty(), "the floor rolled textrank back: {:?}", out_b.passes_run);
        assert_eq!(out_a.passes_gated, vec!["textrank".to_string()]);
    }

    #[test]
    fn semantic_is_gated_when_the_floor_leaves_no_room_and_runs_when_it_does() {
        let config = CompilerConfig { level: OptLevel::O2, ..Default::default() };
        let text = article();
        let me = MiddleEnd::new(vec![Box::new(SemanticPass::default())]);
        let mut g = prose_graph(&text);
        let out = me.optimize_full(&mut g, &config, Some(1.0), &mut |_, _, _| {});
        assert_eq!(out.passes_gated, vec!["semantic".to_string()]);
        assert_eq!(g.nodes().next().unwrap().content, text);
        let mut g = prose_graph(&text);
        let out = me.optimize_full(&mut g, &config, Some(0.3), &mut |_, _, _| {});
        assert!(out.passes_gated.is_empty());
    }

    #[test]
    fn a_classification_or_token_count_change_is_not_a_no_op() {
        let a = prose_graph("Some text here.");
        let mut b = a.clone();
        assert!(same_content(&a, &b));
        b.get_node_mut(GraphNodeId(0)).unwrap().classification.content_type = ContentType::SourceCode;
        assert!(!same_content(&a, &b));
        let mut c = a.clone();
        c.get_node_mut(GraphNodeId(0)).unwrap().token_count += 1;
        assert!(!same_content(&a, &c));
        let mut d = a.clone();
        d.get_node_mut(GraphNodeId(0)).unwrap().priority = 0.99; // priorities alone: still a no-op
        assert!(same_content(&a, &d));
    }

    #[test]
    fn min_retained_chars_counts_the_shortest_words_the_floor_needs() {
        let g = prose_graph("aaaa bb c dddddd");
        assert_eq!(min_retained_chars(&g, 1.0), 4 + 2 + 1 + 6 + 3);
        assert_eq!(min_retained_chars(&g, 0.5), 1 + 2 + 1);
        assert_eq!(min_retained_chars(&g, 0.0), 0);
    }

    #[test]
    fn textrank_still_runs_when_the_floor_allows_its_gain() {
        let config = CompilerConfig { level: OptLevel::O2, ..Default::default() };
        let me = MiddleEnd::new(vec![Box::new(TextRankPass::default())]);
        let mut g = prose_graph(&article());
        let before = g.total_tokens();
        let out = me.optimize_full(&mut g, &config, Some(0.2), &mut |_, _, _| {});
        assert!(out.passes_gated.is_empty());
        assert_eq!(out.passes_run, vec!["textrank".to_string()]);
        assert!(g.total_tokens() < before);
    }

    #[test]
    fn an_unchanged_graph_is_accepted_without_a_quality_check_and_unchanged() {
        let config = CompilerConfig { level: OptLevel::O2, ..Default::default() };
        let me = MiddleEnd::default_o2(None);
        let text = "Short note without any redundancy at all.";
        let mut g = prose_graph(text);
        let out = me.optimize_full(&mut g, &config, Some(1.0), &mut |_, _, _| {});
        assert_eq!(g.nodes().next().unwrap().content, text);
        assert!(out.passes_run.contains(&"whitespace_norm".to_string()));
    }

    #[test]
    fn o0_runs_no_passes() {
        let me = MiddleEnd::default_o1();
        let mut graph = TokenGraph::new();
        graph.add_node(node("hello", 10));
        graph.add_node(node("hello", 10));

        let config = CompilerConfig {
            level: OptLevel::O0,
            ..Default::default()
        };
        me.optimize(&mut graph, &config);

        // Dedup did NOT run — still 2 nodes
        assert_eq!(graph.node_count(), 2);
    }

    #[test]
    fn o1_runs_all_default_passes() {
        let me = MiddleEnd::default_o1();
        let mut graph = TokenGraph::new();
        graph.add_node(node("hello", 10));
        graph.add_node(node("hello", 10));

        let config = CompilerConfig {
            level: OptLevel::O1,
            ..Default::default()
        };
        me.optimize(&mut graph, &config);

        // Dedup ran — only 1 node
        assert_eq!(graph.node_count(), 1);
    }

    #[test]
    fn disabled_pass_does_not_run() {
        let me = MiddleEnd::default_o1();
        let mut graph = TokenGraph::new();
        graph.add_node(node("dup", 10));
        graph.add_node(node("dup", 10));

        let config = CompilerConfig {
            level: OptLevel::O1,
            disabled_passes: vec!["exact_dedup".to_string()],
            ..Default::default()
        };
        me.optimize(&mut graph, &config);

        assert_eq!(graph.node_count(), 2); // dedup was disabled
    }

    // ── Executor validation tests ─────────────────────────────

    fn prose_node(content: &str) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: cc_hir::estimate_tokens(content),
            priority: 0.5,
            classification: Classification {
                content_type: ContentType::Documentation,
                ..Default::default()
            },
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn validate_rejects_forged_ledger_unknown_rule() {
        let mut checkpoint = TokenGraph::new();
        checkpoint.add_node(prose_node("Hello world."));
        let mut proposed = checkpoint.clone();
        proposed.get_node_mut(GraphNodeId(0)).unwrap().content = "Hi world.".into();

        let forged = vec![ProposedEdit {
            rule_id: "nonexistent_rule".into(),
            node_id: 0,
            byte_range: 0..5,
            original_text: "Hello".into(),
            replacement: "Hi".into(),
        }];

        let accepted = validate_proposed_edits(&checkpoint, &proposed, &forged);
        assert!(accepted.is_empty(), "unknown rule must be rejected");
    }

    #[test]
    fn validate_rejects_stale_offsets() {
        let mut checkpoint = TokenGraph::new();
        checkpoint.add_node(prose_node("In order to start."));
        let mut proposed = checkpoint.clone();
        proposed.get_node_mut(GraphNodeId(0)).unwrap().content = "To start.".into();

        let stale = vec![ProposedEdit {
            rule_id: "in_order_to".into(),
            node_id: 0,
            byte_range: 5..16, // wrong range
            original_text: "In order to".into(),
            replacement: "To".into(),
        }];

        let accepted = validate_proposed_edits(&checkpoint, &proposed, &stale);
        assert!(accepted.is_empty(), "stale offset must be rejected");
    }

    #[test]
    fn validate_rejects_valid_range_wrong_replacement() {
        let mut checkpoint = TokenGraph::new();
        checkpoint.add_node(prose_node("In order to start."));
        // Proposed content doesn't match what replay would produce
        let mut proposed = checkpoint.clone();
        proposed.get_node_mut(GraphNodeId(0)).unwrap().content = "WRONG start.".into();

        let edits = vec![ProposedEdit {
            rule_id: "in_order_to".into(),
            node_id: 0,
            byte_range: 0..11,
            original_text: "In order to".into(),
            replacement: "To".into(),
        }];

        let accepted = validate_proposed_edits(&checkpoint, &proposed, &edits);
        // Replay produces "To start." but proposed has "WRONG start."
        assert!(accepted.is_empty(), "mismatch between replay and proposed must be rejected");
    }

    #[test]
    fn validate_rejects_hidden_classification_change() {
        let mut checkpoint = TokenGraph::new();
        checkpoint.add_node(prose_node("In order to start."));
        let mut proposed = checkpoint.clone();
        let node = proposed.get_node_mut(GraphNodeId(0)).unwrap();
        node.content = "To start.".into();
        node.classification.content_type = ContentType::SourceCode; // sneaky change

        let edits = vec![ProposedEdit {
            rule_id: "in_order_to".into(),
            node_id: 0,
            byte_range: 0..11,
            original_text: "In order to".into(),
            replacement: "To".into(),
        }];

        let accepted = validate_proposed_edits(&checkpoint, &proposed, &edits);
        assert!(accepted.is_empty(), "classification change must be rejected");
    }

    #[test]
    fn validate_accepts_legitimate_edit() {
        let mut checkpoint = TokenGraph::new();
        checkpoint.add_node(prose_node("In order to start the service, run the script."));
        let mut proposed = checkpoint.clone();
        proposed.get_node_mut(GraphNodeId(0)).unwrap().content =
            "To start the service, run the script.".into();

        let edits = vec![ProposedEdit {
            rule_id: "in_order_to".into(),
            node_id: 0,
            byte_range: 0..11,
            original_text: "In order to".into(),
            replacement: "To".into(),
        }];

        let accepted = validate_proposed_edits(&checkpoint, &proposed, &edits);
        assert_eq!(accepted.len(), 1);
        assert_eq!(accepted[0].edit.rule_id, "in_order_to");
    }

    #[test]
    fn validate_rejects_extra_unauthorized_changes() {
        let mut checkpoint = TokenGraph::new();
        checkpoint.add_node(prose_node("In order to start. Keep this sentence."));
        // Pass claims one edit but also deletes the second sentence
        let mut proposed = checkpoint.clone();
        proposed.get_node_mut(GraphNodeId(0)).unwrap().content = "To start.".into();

        let edits = vec![ProposedEdit {
            rule_id: "in_order_to".into(),
            node_id: 0,
            byte_range: 0..11,
            original_text: "In order to".into(),
            replacement: "To".into(),
        }];

        let accepted = validate_proposed_edits(&checkpoint, &proposed, &edits);
        // Replay would produce "To start. Keep this sentence." but proposed has "To start."
        assert!(accepted.is_empty(), "extra deletions must be rejected");
    }

    #[test]
    fn optimize_full_reports_dual_retention() {
        let me = MiddleEnd::new(vec![Box::new(ProseCompactPass)]);
        let mut graph = TokenGraph::new();
        graph.add_node(prose_node("In order to deploy the service, run the deployment script."));

        let config = CompilerConfig {
            level: OptLevel::O2,
            ..Default::default()
        };
        let outcome = me.optimize_full(&mut graph, &config, Some(1.0), &mut |_, _, _| {});

        // The prose pass should have run and been accepted
        assert!(
            outcome.passes_run.contains(&"prose_compact".to_string()),
            "prose_compact should have run: {:?}",
            outcome.passes_run
        );
        // Adjusted retention should be high (edits are validated)
        assert!(
            outcome.adjusted_retention > 0.9,
            "adjusted retention should be high: {}",
            outcome.adjusted_retention
        );
        // Accepted edits should exist
        assert!(
            !outcome.accepted_edits.is_empty(),
            "should have accepted edits"
        );
    }
}
