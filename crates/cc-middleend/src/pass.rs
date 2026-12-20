//! The `Pass` trait for middle-end optimization passes.

use cc_manifest::ManifestRecorder;
use cc_mir::TokenGraph;
use cc_types::{OptLevel, ProposedEdit};

/// A single optimization pass that transforms the Token Graph.
pub trait Pass: Send + Sync {
    /// The name of this pass (used for enable/disable config).
    fn name(&self) -> &str;

    /// The optimization level at which this pass activates by default.
    fn native_level(&self) -> OptLevel;

    /// Run the pass, mutating the graph in place.
    fn run(&self, graph: &mut TokenGraph);

    /// A lower bound on the whitespace-separated words any change this pass makes removes from `graph`, or
    /// `None` when it cannot say. `Some(usize::MAX)` means the pass cannot change `graph` at all. The scheduler
    /// uses it to skip a pass the quality floor would roll back anyway (see `GainGate`). Must be cheap.
    fn min_words_removed(&self, _graph: &TokenGraph) -> Option<usize> {
        None
    }

    /// True when the pass proposes no audited edits (the validated reference stays as it is), so a change of it
    /// is accepted only if the output keeps the quality floor's share of the reference words, in order. The
    /// scheduler then bounds the most such a change can save (see `GainGate`). Only declare it for a pass that
    /// does not override `run_audited`.
    fn retention_bounded(&self) -> bool {
        false
    }

    /// Run the pass with an edit ledger. Returns proposed edits for executor
    /// validation. Default: delegates to `run()` with no proposed edits.
    fn run_audited(&self, graph: &mut TokenGraph) -> Vec<ProposedEdit> {
        self.run(graph);
        vec![]
    }

    /// Run the pass with manifest recording. Default: delegates to run().
    fn run_with_manifest(&self, graph: &mut TokenGraph, _recorder: &mut ManifestRecorder) {
        self.run(graph);
    }
}
