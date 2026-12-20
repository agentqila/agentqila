//! Guard rule engine: the rule format, validation, the metric/action catalogue, condition evaluation,
//! plain-words descriptions, outcome resolution, request edits and throttles, and the stateful [`RuleEngine`] that runs the built-in guard
//! rules (a port of `python/context_compiler/guard.py`) and user rules.
//!
//! No I/O anywhere: hosts pass events and time in, and carry out the returned actions.
#![deny(missing_docs)]

pub mod activity;
pub mod api;
pub mod budget;
pub mod builtin;
pub mod cache;
pub mod cache_guard;
pub mod catalogue;
pub mod client_filter;
pub mod condition;
pub mod cost;
pub mod describe;
pub mod edit;
pub mod engine;
pub mod model_stats;
pub mod moderation;
pub mod host;
pub mod history;
pub mod notify;
pub mod outcome;
pub mod output_split;
pub mod output_timing;
pub mod plan_shape;
pub mod quality_signals;
pub mod readiness;
pub mod reconcile;
pub mod pyfmt;
pub mod repeat;
pub mod rule;
pub mod spend;
pub mod stale;
pub mod state;
pub mod stream_usage;
pub mod templates;
pub mod throttle;
pub mod validate;

pub use api::{validate as validate_set, Validation};
pub use budget::{
    forecast_of, period_of, refusal_message, refusal_message_json, status_of, usd_to_micros, verdict_from_json, verdict_json, Action as BudgetAction, BudgetBook, BudgetDef,
    Enforce, FailMode, Period, Verdict,
};
pub use builtin::{limits_from_rules, rules_from_limits};
pub use cache::{
    fingerprint_from_parts, fingerprint_head, fingerprint_of, fingerprint_of_pieces, fingerprint_of_view, history_digests_of, history_pieces_of,
    first_divergence, piece_digests, predict, predict_cause, tail_share, Divergence, Fingerprint, JsonView, Key, Kind, Piece,
    PieceKind, Prediction,
};
pub use catalogue::catalogue;
pub use condition::{eval, MetricSource};
pub use cost::Prices;
pub use describe::describe;
pub use edit::{apply_edits, EditFacts, EditOp};
pub use engine::{CheckpointHealth, ContextFacts, RequestCtx, RuleEngine, Summary, UsageCtx};
pub use outcome::{resolve, Edit, Finding, Firing, FiringLog, GuardEvent, GuardView, HostAction, MemoryLog, Match, Outcome};
pub use repeat::{Repeat, Step};
pub use rule::{Action, Cond, Filters, Mode, Op, Over, Rule, Scope, Trigger};
pub use throttle::{SlotPoll, ThrottleNote, ThrottleView};
pub use validate::{load, RuleError, RuleSet};
