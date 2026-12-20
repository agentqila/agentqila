//! Replays the `scenarios` golden vectors recorded from the Python run tracker.

use cc_runs::tracker::{RunContext, RunIdentity};
use cc_runs::view::{RequestView, ToolUse};
use serde_json::{json, Value};

fn headers(v: &Value) -> Vec<(String, String)> {
    v.as_array()
        .map(|a| {
            a.iter()
                .filter_map(|h| Some((h.get(0)?.as_str()?.to_string(), h.get(1)?.as_str()?.to_string())))
                .collect()
        })
        .unwrap_or_default()
}

/// Raw tool_use blocks as the proxy would hand them over: only well-formed ones convert.
fn blocks(v: &Value) -> Vec<ToolUse> {
    v.as_array().unwrap().iter().filter_map(ToolUse::from_block).collect()
}

fn fields(c: &RunContext) -> Value {
    json!({
        "run_id": c.run_id, "parent_run_id": c.parent_run_id, "tool_use_id": c.tool_use_id,
        "session_id": c.session_id, "turn_seq": c.turn_seq, "new_turn": c.new_turn,
        "first_request": c.first_request, "title": c.title, "counted": c.counted,
        "first_for_model": c.first_for_model, "retry": c.retry,
        "agent_name": c.agent_name, "agent_type": c.agent_type,
        "prompt_kind": c.prompt_kind, "prompt_sender": c.prompt_sender,
    })
}

#[test]
fn scenario_vectors() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../python/tests/fixtures/run_identity_vectors.json");
    let doc: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let mut failures = vec![];
    let (mut ok, mut total) = (0, 0);
    for sc in doc["scenarios"].as_array().unwrap() {
        let name = sc["name"].as_str().unwrap();
        let ri = RunIdentity::new(sc["max_tracked"].as_u64().unwrap() as usize, None);
        let mut sc_ok = true;
        for (i, st) in sc["steps"].as_array().unwrap().iter().enumerate() {
            match st["op"].as_str().unwrap() {
                "note_spawns" => ri.note_spawns(st["run_id"].as_str().unwrap(), &blocks(&st["blocks"])),
                "resolve" => {
                    let view = RequestView::from_json(&headers(&st["headers"]), &st["data"]);
                    let got = fields(&ri.resolve(&view, st["conv_key"].as_str().unwrap(), st["count"].as_bool().unwrap()));
                    for (k, exp) in st["expect"].as_object().unwrap() {
                        if &got[k] != exp {
                            sc_ok = false;
                            failures.push(format!("{name} step {i} field {k}: expected {exp} got {}", got[k]));
                        }
                    }
                }
                other => panic!("unknown op {other}"),
            }
        }
        total += 1;
        ok += usize::from(sc_ok);
    }
    println!("scenarios: {ok}/{total}");
    assert!(failures.is_empty(), "{} mismatches:\n{}", failures.len(), failures.join("\n"));
}

/// Codex (OpenAI Responses) scenarios.
///
/// Harvest (Decision 22), done from code, docs, fixtures and tests only (by ruling no database was queried):
/// - Found: the Responses call item types `function_call`, `custom_tool_call`, `local_shell_call`, `shell_call`,
///   `apply_patch_call` with names per `cc-catalog/src/tool_gate.rs` `responses_call` (`local_shell`, `shell`,
///   `apply_patch`; `function_call`/`custom_tool_call` use their `name`); output item types
///   `function_call_output`, `custom_tool_call_output`, `local_shell_call_output`, `shell_call_output`,
///   `apply_patch_call_output` (cc-shape `responses.rs` and its conformance fixture
///   `responses_slots/17-client-executed-outputs-...json`: `shell_call_output.output[].outcome = {type: "exit",
///   exit_code}`, `apply_patch_call_output.status`, `local_shell_call_output` keyed by `id`). Codex built-in names
///   `apply_patch`, `local_shell`, `shell`, `update_plan` (cc-telemetry `BUILTIN_TOOLS`).
/// - Not found anywhere: a Codex delegation / sub-agent tool name (grepped collab, spawn, delegate, subagent).
///   None is invented: `RESPONSES_AGENT_TOOLS` is empty until filled from live traffic (Task 17 step 6). The
///   name `spawn_agent` below is a test probe only, chosen to show an unlisted name links nothing.
/// - Assumed (unconfirmed): the `update_plan` argument shape (see cc-rules plan_shape); `function_call_output`
///   failure via a JSON output carrying `metadata.exit_code` (Codex shell run as a function tool);
///   `local_shell_call_output` failure via a JSON output carrying `exit_code`.
mod codex {
    use cc_runs::tracker::RunIdentity;
    use cc_runs::view::{RequestView, ToolResult};
    use serde_json::json;

    fn body() -> serde_json::Value {
        json!({"model": "gpt-5-codex", "tools": [{"type": "function", "name": "update_plan"}], "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix the bug"}]},
            {"type": "function_call", "call_id": "c1", "name": "update_plan",
             "arguments": "{\"plan\":[{\"step\":\"a\",\"status\":\"pending\"}]}"},
            {"type": "function_call_output", "call_id": "c1", "output": "Plan updated"},
            {"type": "local_shell_call", "id": "ls_1", "call_id": "c2", "status": "completed",
             "action": {"type": "exec", "command": ["ls"]}},
            {"type": "local_shell_call_output", "id": "c2", "output": "{\"stdout\":\"ok\"}"},
            {"type": "shell_call", "call_id": "c3", "action": {"commands": ["false"]}},
            {"type": "shell_call_output", "call_id": "c3",
             "output": [{"stdout": "", "stderr": "boom", "outcome": {"type": "exit", "exit_code": 1}}]},
            {"type": "apply_patch_call", "call_id": "c4", "operation": {"type": "update_file", "path": "a.py"}},
            {"type": "apply_patch_call_output", "call_id": "c4", "status": "failed", "output": "no match"},
            {"type": "custom_tool_call", "call_id": "c5", "name": "freeform", "input": "x"},
            {"type": "custom_tool_call_output", "call_id": "c5", "output": "y"},
            {"type": "function_call", "name": "no_id", "arguments": "{}"},
            {"type": "function_call", "call_id": 7, "name": "bad_id"},
            {"type": "shell_call_output"},
            "not an object", 5, null
        ]})
    }

    #[test]
    fn codex_tool_uses_named_and_ids_from_call_id() {
        let v = RequestView::from_responses(&body());
        let got: Vec<(&str, &str)> = v.tool_uses().map(|t| (t.id.as_str(), t.name.as_str())).collect();
        assert_eq!(
            got,
            vec![("c1", "update_plan"), ("c2", "local_shell"), ("c3", "shell"), ("c4", "apply_patch"), ("c5", "freeform")]
        );
        assert!(v.is_main);
        assert_eq!(v.model, "gpt-5-codex");
        assert_eq!(v.prompt_count(), 1);
    }

    #[test]
    fn codex_tool_results_failure_flags() {
        let r = RequestView::responses_tool_results(&body());
        let t = |id: &str, e: bool| ToolResult { id: id.into(), is_error: e };
        assert_eq!(r, vec![t("c1", false), t("c2", false), t("c3", true), t("c4", true), t("c5", false)]);
        let more = json!({"input": [
            {"type": "shell_call_output", "call_id": "s", "output": [{"outcome": {"type": "exit", "exit_code": 0}}]},
            {"type": "shell_call_output", "call_id": "t", "output": [{"outcome": {"type": "timeout"}}]},
            {"type": "local_shell_call_output", "call_id": "l", "output": "{\"exit_code\": 2}"},
            {"type": "function_call_output", "call_id": "f", "output": "{\"output\":\"\",\"metadata\":{\"exit_code\":127}}"},
            {"type": "function_call_output", "call_id": "g", "output": "fine", "error": {"message": "x"}},
            {"type": "apply_patch_call_output", "call_id": "p", "status": "completed"}]});
        let r = RequestView::responses_tool_results(&more);
        assert_eq!(r, vec![t("s", false), t("t", true), t("l", true), t("f", true), t("g", true), t("p", false)]);
    }

    #[test]
    fn codex_tool_outputs_are_tool_result_messages() {
        let v = RequestView::from_responses(&body());
        assert!(v.messages.iter().any(|m| m.has_tool_result));
        assert!(!v.messages.iter().any(|m| m.has_tool_result && m.is_user_text()));
    }

    #[test]
    fn non_responses_bodies_give_empty_view() {
        for b in [json!({"messages": [{"role": "user", "content": "hi"}]}), json!(null), json!([1]), json!({"input": 5})] {
            let v = RequestView::from_responses(&b);
            assert!(v.messages.is_empty() && v.tool_uses().count() == 0, "{b}");
            assert!(RequestView::responses_tool_results(&b).is_empty());
        }
        // a plain string input is one user prompt
        assert_eq!(RequestView::from_responses(&json!({"input": "hello"})).prompt_count(), 1);
    }

    #[test]
    fn codex_without_known_agent_tool_gets_no_child_and_no_error() {
        let ri = RunIdentity::new(64, None);
        let parent = RequestView::from_responses(&body());
        let p = ri.resolve(&parent, "conv-a", true);
        let spawn = json!({"input": [{"type": "function_call", "call_id": "d1", "name": "spawn_agent",
            "arguments": "{\"prompt\":\"do the subtask\",\"description\":\"sub\"}"}]});
        let uses: Vec<_> = RequestView::from_responses(&spawn).tool_uses().cloned().collect();
        assert_eq!(uses[0].prompt.as_deref(), Some("do the subtask"));
        ri.note_spawns(&p.run_id, &uses);
        let child = RequestView::from_responses(&json!({"input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "do the subtask"}]}]}));
        let c = ri.resolve(&child, "conv-b", true);
        assert!(c.parent_run_id.is_none());
        assert!(c.tool_use_id.is_empty());
        assert_ne!(c.run_id, p.run_id);
    }
}
