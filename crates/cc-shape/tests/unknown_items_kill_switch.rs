//! The install kill switch `CC_UNKNOWN_ITEMS=refuse` forces `refuse` whatever a profile asks for (its own test binary:
//! it sets the process environment).
use cc_shape::responses::{try_slots, unknown_output_items, Refusal};
use cc_shape::unknown_items::{current, with_scope, Policy, KILL_SWITCH_ENV};
use serde_json::json;

#[test]
fn kill_switch_forces_refuse() {
    std::env::set_var(KILL_SWITCH_ENV, "refuse");
    let body = json!({"input": [{"type": "agent_message", "text": "payload"}]});
    let reply = json!({"output": [{"type": "agent_message", "text": "payload"}]});
    with_scope(Policy::ScanAndForward, "codex", "codex_cli_rs/0.167.0", || {
        assert_eq!(current(), Policy::Refuse);
        assert_eq!(try_slots(&body), Err(Refusal::UnknownItem { kind: "agent_message".into() }));
        assert_eq!(unknown_output_items(&reply).len(), 1);
    });
    std::env::remove_var(KILL_SWITCH_ENV);
    with_scope(Policy::ScanAndForward, "codex", "", || assert!(try_slots(&body).is_ok()));
}
