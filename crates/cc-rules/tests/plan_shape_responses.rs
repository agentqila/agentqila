//! M12: a Codex `update_plan` call read through the cc-runs Responses view gives the same plan snapshot
//! (statuses and counts) as a Claude Code `TodoWrite` with the same statuses.

use cc_rules::plan_shape::snapshot_of;
use cc_runs::view::responses_call_arguments;
use serde_json::json;

#[test]
fn plan_shape_m12_update_plan_matches_todowrite() {
    let args = json!({"explanation": "e", "plan": [
        {"step": "a", "status": "completed"}, {"step": "b", "status": "in_progress"}, {"step": "c", "status": "pending"}]});
    let todo = snapshot_of("TodoWrite", &json!({"todos": [
        {"content": "a", "status": "completed"}, {"content": "b", "status": "in_progress"},
        {"content": "c", "status": "pending"}]}))
    .unwrap();
    // `arguments` as a JSON string (the Responses wire form) and as an object
    for arguments in [json!(args.to_string()), args.clone()] {
        let item = json!({"type": "function_call", "call_id": "c1", "name": "update_plan", "arguments": arguments});
        let input = responses_call_arguments(&item).unwrap();
        let s = snapshot_of("update_plan", &input).unwrap();
        assert_eq!(s.statuses, todo.statuses);
        assert_eq!((s.items, s.pending, s.in_progress, s.completed, s.other), (3, 1, 1, 1, 0));
    }
    assert!(responses_call_arguments(&json!({"type": "function_call", "arguments": "{bad"})).is_none());
    assert!(responses_call_arguments(&json!({"type": "message"})).is_none());
}
