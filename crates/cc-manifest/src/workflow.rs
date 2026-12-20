//! Immutable workflow snapshots and content-free revision comparisons.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    schema: u32,
    messages: Vec<Value>,
    events: Vec<Value>,
    configuration: Value,
    case: Option<Value>,
}

fn snapshot(value: &Value, secret: &[u8; 32], workspace: &str) -> Result<Value, String> {
    let mut s: Snapshot =
        serde_json::from_value(value.clone()).map_err(|_| "invalid_workflow_schema")?;
    if s.schema != 1
        || s.messages.is_empty()
        || s.messages.len() > 2000
        || s.events.len() > 5000
        || !s.configuration.is_object()
    {
        return Err("invalid_workflow_bounds".into());
    }
    for m in &s.messages {
        let role = m.get("role").and_then(Value::as_str).unwrap_or("");
        if !["system", "developer", "user", "assistant", "tool"].contains(&role)
            || !m.is_object()
            || !m
                .get("content")
                .is_some_and(|v| v.is_string() || v.is_null())
            || m.as_object()
                .unwrap()
                .keys()
                .any(|k| !["role", "content", "tool_calls", "tool_call_id"].contains(&k.as_str()))
            || m.get("tool_calls").is_some_and(|v| !v.is_array())
            || m.get("tool_call_id").is_some_and(|v| !v.is_string())
        {
            return Err("invalid_workflow_message".into());
        }
    }
    for e in &s.events {
        if !e.is_object()
            || ![
                "message",
                "transformation",
                "tool_proposal",
                "policy_decision",
                "tool_result",
                "model_result",
                "failure",
            ]
            .contains(&e.get("kind").and_then(Value::as_str).unwrap_or(""))
            || e.get("evidence").and_then(Value::as_str) != Some("operator_supplied")
            || !e.get("payload").is_some_and(Value::is_object)
            || e.as_object()
                .unwrap()
                .keys()
                .any(|k| !["kind", "evidence", "payload"].contains(&k.as_str()))
        {
            return Err("invalid_workflow_event".into());
        }
    }
    if let Some(c) = &s.case {
        let normalized = crate::workbench::call("validate", &json!({"case":c}), secret)?;
        if c.get("workspace").and_then(Value::as_str) != Some(workspace) {
            return Err("workflow_workspace_mismatch".into());
        }
        let last_user = s.messages.iter().rev().find(|m| m["role"] == "user");
        if last_user.and_then(|m| m.get("content")) != c.get("input") {
            return Err("workflow_prompt_case_mismatch".into());
        }
        s.case = Some(normalized["case"].clone());
    }
    Ok(serde_json::to_value(s).expect("serializable"))
}

fn canonical(value: &Value) -> Value {
    match value {
        Value::Object(m) => serde_json::to_value(
            m.iter()
                .map(|(k, v)| (k, canonical(v)))
                .collect::<std::collections::BTreeMap<_, _>>(),
        )
        .expect("serializable"),
        Value::Array(a) => Value::Array(a.iter().map(canonical).collect()),
        _ => value.clone(),
    }
}

fn changes(a: &Value, b: &Value, path: &str, out: &mut Vec<String>) {
    if a == b || out.len() >= 256 {
        return;
    }
    // Only fixed top-level paths and array indexes are returned; arbitrary
    // configuration/tool keys may themselves contain content.
    if let (Some(a), Some(b)) = (a.as_array(), b.as_array()) {
        for i in 0..a.len().max(b.len()) {
            if a.get(i) != b.get(i) && out.len() < 256 {
                out.push(format!("{path}/{i}"));
            }
        }
    } else {
        out.push(path.into());
    }
}


// ---- Agent-definition fingerprint (auto workflow capture, Decision 2) ----

/// Settings that shape behaviour. Token limits are excluded: clients change them per turn.
const SETTINGS: [&str; 11] = [
    "temperature", "top_p", "top_k", "tool_choice", "parallel_tool_calls", "reasoning",
    "thinking", "stop", "stop_sequences", "response_format", "text",
];

/// Sorted keys, and every string trimmed with whitespace runs collapsed.
fn canonical_def(value: &Value) -> Value {
    match value {
        Value::String(t) => Value::String(t.split_whitespace().collect::<Vec<_>>().join(" ")),
        Value::Object(m) => serde_json::to_value(
            m.iter()
                .map(|(k, v)| (k.clone(), canonical_def(v)))
                .collect::<std::collections::BTreeMap<_, _>>(),
        )
        .expect("serializable"),
        Value::Array(a) => Value::Array(a.iter().map(canonical_def).collect()),
        _ => value.clone(),
    }
}

fn text_of(v: &Value) -> String {
    match v {
        Value::String(t) => t.clone(),
        Value::Array(a) => a
            .iter()
            .map(|b| b.get("text").and_then(Value::as_str).map(str::to_string).unwrap_or_else(|| text_of(b)))
            .collect::<Vec<_>>()
            .join("
"),
        _ => String::new(),
    }
}

/// One tool as `{name, description, schema}` whatever the API shape.
fn norm_tool(t: &Value) -> Value {
    let f = t.get("function").unwrap_or(t);
    let name = f.get("name").and_then(Value::as_str)
        .or_else(|| t.get("type").and_then(Value::as_str))
        .unwrap_or("");
    let schema = f.get("input_schema").or_else(|| f.get("parameters")).or_else(|| f.get("schema"));
    let schema = match schema {
        Some(s) => s.clone(),
        // Built-in tools: their configuration (minus identity keys) is the schema.
        None => Value::Object(t.as_object().map(|m| m.iter()
            .filter(|(k, _)| !["type", "name", "description"].contains(&k.as_str()))
            .map(|(k, v)| (k.clone(), v.clone())).collect()).unwrap_or_default()),
    };
    json!({"name": name, "description": f.get("description").cloned().unwrap_or(Value::Null), "schema": schema})
}

/// Extract the agent definition from a request body; message content is never read.
fn definition_from(family: &str, body: &Value) -> Result<Value, String> {
    let mut system = Vec::new();
    let turns = match family {
        "anthropic" => {
            system.push(text_of(body.get("system").unwrap_or(&Value::Null)));
            None
        }
        "openai_responses" => {
            system.push(text_of(body.get("instructions").unwrap_or(&Value::Null)));
            body.get("input").and_then(Value::as_array)
        }
        "openai_chat" => body.get("messages").and_then(Value::as_array),
        _ => return Err("unsupported_workflow_family".into()),
    };
    for m in turns.into_iter().flatten() {
        if matches!(m.get("role").and_then(Value::as_str), Some("system" | "developer")) {
            system.push(text_of(m.get("content").unwrap_or(&Value::Null)));
        }
    }
    let settings: serde_json::Map<String, Value> = SETTINGS.iter()
        .filter_map(|k| body.get(*k).map(|v| (k.to_string(), v.clone())))
        .collect();
    Ok(json!({
        "system": system.into_iter().filter(|t| !t.trim().is_empty()).collect::<Vec<_>>().join("
"),
        "tools": body.get("tools").cloned().unwrap_or(json!([])),
        "model": body.get("model").cloned().unwrap_or(Value::Null),
        "settings": settings,
    }))
}

/// Known per-request volatile system lines (decision W17), dropped before a captured definition is hashed: an
/// Anthropic billing-header line (`x-anthropic-billing-header...`), `Today's date is YYYY-MM-DD[.]` and
/// `Current date: ...`. Nothing else is stripped. The stored content snapshot keeps the text as sent.
fn volatile_line(line: &str) -> bool {
    let t = line.trim();
    if t.to_ascii_lowercase().starts_with("x-anthropic-billing-header") || t.starts_with("Current date:") {
        return true;
    }
    if let Some(rest) = t.strip_prefix("Today's date is ") {
        let d = rest.strip_suffix('.').unwrap_or(rest).as_bytes();
        return d.len() == 10 && d.iter().enumerate().all(|(i, c)| if i == 4 || i == 7 { *c == b'-' } else { c.is_ascii_digit() });
    }
    false
}

fn without_volatile(def: &Value) -> Value {
    let mut d = def.clone();
    if let Some(sys) = def.get("system").and_then(Value::as_str) {
        d["system"] = Value::String(sys.lines().filter(|l| !volatile_line(l)).collect::<Vec<_>>().join("
"));
    }
    d
}

fn fingerprint(value: &Value, secret: &[u8; 32], workspace: &str) -> Result<Value, String> {
    let def = match value.get("definition") {
        Some(d) => d.clone(),
        None => definition_from(
            value.get("family").and_then(Value::as_str).ok_or("workflow_family_required")?,
            value.get("body").ok_or("definition_required")?,
        )?,
    };
    if !def.is_object() {
        return Err("invalid_workflow_definition".into());
    }
    let tools_in = def.get("tools").cloned().unwrap_or(json!([]));
    let tools_in = tools_in.as_array().ok_or("invalid_workflow_tools")?;
    if tools_in.len() > 1000 {
        return Err("invalid_workflow_bounds".into());
    }
    let mut tools: Vec<Value> = tools_in.iter().map(|t| canonical_def(&norm_tool(t))).collect();
    tools.sort_by(|a, b| a["name"].as_str().cmp(&b["name"].as_str()).then_with(|| a.to_string().cmp(&b.to_string())));
    let canon = json!({
        "system": canonical_def(&Value::String(text_of(def.get("system").unwrap_or(&Value::Null)))),
        "tools": tools,
        "model": canonical_def(def.get("model").unwrap_or(&Value::Null)),
        "settings": canonical_def(def.get("settings").unwrap_or(&json!({}))),
    });
    let key = blake3::derive_key(
        "cc-workflow-definition-v1",
        &[secret.as_slice(), workspace.as_bytes()].concat(),
    );
    let h = |label: &str, v: &Value| {
        let mut bytes = label.as_bytes().to_vec();
        bytes.push(0);
        bytes.extend(serde_json::to_vec(v).expect("serializable"));
        blake3::keyed_hash(&key, &bytes).to_hex().to_string()
    };
    let mut per_tool = serde_json::Map::new();
    for t in &canon["tools"].as_array().unwrap().clone() {
        per_tool.insert(t["name"].as_str().unwrap_or("").to_string(), json!(h("tool", t)));
    }
    let parts: serde_json::Map<String, Value> = ["system", "tools", "model", "settings"]
        .iter().map(|p| (p.to_string(), json!(h(p, &canon[*p])))).collect();
    let mut servers: Vec<String> = canon["tools"].as_array().unwrap().iter().filter_map(mcp_server).collect();
    servers.sort();
    servers.dedup();
    Ok(json!({"fingerprint": h("definition", &canon), "parts": parts, "tools": per_tool,
        "tool_count": canon["tools"].as_array().unwrap().len(), "mcp_servers": servers}))
}

/// The MCP server a canonical tool comes from: Claude Code names MCP tools `mcp__<server>__<tool>`; a Responses
/// `{type:"mcp", server_label}` tool is normalised to name `mcp` with the label in its schema.
fn mcp_server(t: &Value) -> Option<String> {
    let name = t["name"].as_str()?;
    if let Some(rest) = name.strip_prefix("mcp__") {
        let server = rest.split("__").next().unwrap_or("");
        return (!server.is_empty()).then(|| server.to_string());
    }
    if name == "mcp" {
        return t["schema"]["server_label"].as_str().filter(|s| !s.is_empty()).map(str::to_string);
    }
    None
}

/// Changed part names between two `fingerprint` outputs; needs no content.
fn fingerprint_diff(a: &Value, b: &Value) -> Value {
    let changed: Vec<&str> = ["system", "tools", "model", "settings"].into_iter()
        .filter(|p| a["parts"][*p] != b["parts"][*p]).collect();
    let empty = serde_json::Map::new();
    let ta = a["tools"].as_object().unwrap_or(&empty);
    let tb = b["tools"].as_object().unwrap_or(&empty);
    let added: Vec<&String> = tb.keys().filter(|k| !ta.contains_key(*k)).collect();
    let removed: Vec<&String> = ta.keys().filter(|k| !tb.contains_key(*k)).collect();
    let altered: Vec<&String> = ta.iter().filter(|(k, v)| tb.get(*k).is_some_and(|w| w != *v)).map(|(k, _)| k).collect();
    json!({"same": a["fingerprint"] == b["fingerprint"], "changed": changed,
        "tools_added_count": added.len(), "tools_removed_count": removed.len(), "tools_changed_count": altered.len(),
        "tools_added": added, "tools_removed": removed, "tools_changed": altered})
}

/// The part of a fingerprint a metadata row may keep (slice 3 diff): part digests and per-tool digests keyed by a
/// keyed digest of the tool name, so a stored row holds no tool names. `fingerprint_diff` works on it unchanged
/// (it then names the changed part and counts tools added, removed and changed, without names).
fn storable(fp: &Value, secret: &[u8; 32], workspace: &str) -> Value {
    let key = blake3::derive_key("cc-workflow-tool-name-v1", &[secret.as_slice(), workspace.as_bytes()].concat());
    let tools: serde_json::Map<String, Value> = fp["tools"].as_object().map(|m| m.iter()
        .map(|(k, v)| (blake3::keyed_hash(&key, k.as_bytes()).to_hex().to_string(), v.clone())).collect()).unwrap_or_default();
    let servers: Vec<String> = fp["mcp_servers"].as_array().map(|a| a.iter().filter_map(Value::as_str)
        .map(|s| blake3::keyed_hash(&key, format!("mcp-server\0{s}").as_bytes()).to_hex().to_string()).collect()).unwrap_or_default();
    json!({"fingerprint": fp["fingerprint"], "parts": fp["parts"], "tools": tools, "tool_count": fp["tool_count"],
        "mcp_servers": servers})
}

/// The one approval rule (auto workflow capture slice 4, Decision 6).
pub const APPROVAL_RULE_ID: &str = "same-agent-no-new-tools-v1";

/// Whether the workspace's approval rule approves `candidate` against the last approved version of the same
/// agent. Input `{candidate:{workflow_id, record}, approved:{workflow_id, record}|null}`.
/// Output `{approve, rule_id, reason}`. Anything the rule cannot prove (no record, a record stored before MCP
/// digests were kept, no approved version, another agent) leaves the decision to a person.
fn approval_rule(value: &Value) -> Value {
    let refuse = |reason: &str| json!({"approve": false, "rule_id": APPROVAL_RULE_ID, "reason": reason});
    let cand = &value["candidate"];
    let prev = &value["approved"];
    let usable = |r: &Value| r.get("tools").is_some_and(Value::is_object) && r.get("mcp_servers").is_some_and(Value::is_array);
    if !usable(&cand["record"]) {
        return refuse("definition_record_missing");
    }
    if prev.is_null() || prev.get("workflow_id").is_none() {
        return refuse("no_approved_version");
    }
    if !usable(&prev["record"]) {
        return refuse("approved_record_missing");
    }
    if cand["workflow_id"].as_str().is_none() || cand["workflow_id"] != prev["workflow_id"] {
        return refuse("different_agent");
    }
    let (ct, pt) = (cand["record"]["tools"].as_object().unwrap(), prev["record"]["tools"].as_object().unwrap());
    if ct.keys().any(|k| !pt.contains_key(k)) {
        return refuse("new_tools");
    }
    let (cm, pm) = (cand["record"]["mcp_servers"].as_array().unwrap(), prev["record"]["mcp_servers"].as_array().unwrap());
    if cm.iter().any(|s| !pm.contains(s)) {
        return refuse("new_mcp_servers");
    }
    json!({"approve": true, "rule_id": APPROVAL_RULE_ID, "reason": "same_agent_no_new_tools"})
}

/// Promotion gate: an approval unlocks only the version digest it was given for, and names a person or the rule.
fn promotion_check(value: &Value) -> Result<Value, String> {
    let target = value.get("target").and_then(Value::as_str).unwrap_or("");
    if !["regression_case", "baseline", "release_gate", "production"].contains(&target) {
        return Err("invalid_promotion_target".into());
    }
    let digest = value.get("digest").and_then(Value::as_str).filter(|d| !d.is_empty()).ok_or("workflow_digest_required")?;
    let approval = match value.get("approval") {
        Some(a) if a.is_object() => a,
        _ => return Ok(json!({"allowed": false, "reason": "workflow_approval_required"})),
    };
    if approval.get("digest").and_then(Value::as_str) != Some(digest) {
        return Ok(json!({"allowed": false, "reason": "workflow_approval_digest_mismatch"}));
    }
    let by_person = approval.get("approver_ref").and_then(Value::as_str).is_some_and(|s| !s.is_empty());
    let by_rule = approval.get("rule_id").and_then(Value::as_str) == Some(APPROVAL_RULE_ID);
    if by_person == by_rule {
        return Ok(json!({"allowed": false, "reason": "workflow_approval_invalid"}));
    }
    if target=="production" && (value["certificate"]["certified"]!=true || value["certificate"]["digest"]!=digest) {
        return Ok(json!({"allowed":false,"reason":"production_certificate_required"}));
    }
    Ok(json!({"allowed": true, "target": target, "digest": digest}))
}

/// Content-free run counts for a captured run (follow-up to slice 2): request messages / input items by a fixed role
/// set, round trips, and the decoded body sizes the proxy measured. Roles outside the fixed set count as `other`, so
/// no client string is kept. `turns` = runs of consecutive assistant items in the request history + 1 (this round
/// trip); a Responses turn chained by `previous_response_id` only sees what the request carries. `complete` is false
/// when the proxy saw the stream error or disconnect.
fn run_counts(family: &str, body: &Value, value: &Value) -> Value {
    const ROLES: [&str; 5] = ["system", "developer", "user", "assistant", "tool"];
    let items: Vec<&Value> = match family {
        "anthropic" | "openai_chat" => body.get("messages").and_then(Value::as_array).map(|a| a.iter().collect()).unwrap_or_default(),
        _ => match body.get("input") {
            Some(Value::Array(a)) => a.iter().collect(),
            Some(Value::String(_)) => vec![&Value::Null],
            _ => Vec::new(),
        },
    };
    let mut by_role = serde_json::Map::new();
    let (mut turns, mut in_assistant) = (1u64, false);
    for it in &items {
        let role = match (it.get("role").and_then(Value::as_str), it.get("type").and_then(Value::as_str)) {
            _ if it.is_null() => "user", // a plain string input is one user item
            (Some(r), _) if ROLES.contains(&r) => r,
            (None, Some(t)) if t.ends_with("_output") => "tool",
            (None, Some(t)) if t.ends_with("_call") || t == "reasoning" => "assistant",
            _ => "other",
        };
        let n = by_role.get(role).and_then(Value::as_u64).unwrap_or(0) + 1;
        by_role.insert(role.to_string(), json!(n));
        if role == "assistant" && !in_assistant { turns += 1; }
        in_assistant = role == "assistant";
    }
    let num = |k: &str| value.get(k).and_then(Value::as_u64).unwrap_or(0);
    json!({"message_count": items.len(), "messages": by_role, "turns": turns,
           "request_bytes": num("request_bytes"), "response_bytes": num("response_bytes"),
           "complete": value.get("complete").and_then(Value::as_bool).unwrap_or(true)})
}

/// What one proxied run's capture writes (auto workflow capture slice 2, Decisions 3-5). Input: `family`, `body`,
/// `mode` (`off` | `metadata` | `content`, already resolved), `latest` (the head version's fingerprint for this
/// workspace and agent, or null; `new_version` only says the definition differs from the head: the caller reuses an
/// existing version with the same fingerprint before creating one, decision W17), `content_bytes` / `content_cap` (the workspace's captured ciphertext and its cap).
/// Output `capture`: `skipped` (with a `reason`), `metadata` or `content`. A new version only when the fingerprint
/// differs from `latest`. The content snapshot is returned only for `content` with a new version; metadata output is
/// ids, counts and digests (the per-tool map stays in memory for diffs and is not meant to be stored).
fn capture(value: &Value, secret: &[u8; 32], workspace: &str) -> Result<Value, String> {
    let mode = value.get("mode").and_then(Value::as_str).unwrap_or("off");
    if !["off", "metadata", "content"].contains(&mode) {
        return Err("invalid_capture_mode".into());
    }
    if mode == "off" {
        return Ok(json!({"capture": "skipped", "reason": "off"}));
    }
    let family = value.get("family").and_then(Value::as_str).ok_or("workflow_family_required")?;
    let body = value.get("body").filter(|b| b.is_object()).ok_or("definition_required")?;
    // A Responses turn chained by previous_response_id may leave out what the server carries over: its definition is
    // not the agent's, so it is not captured (the run records as usual, without a version link).
    if family == "openai_responses"
        && body.get("previous_response_id").is_some_and(|v| !v.is_null())
        && (body.get("instructions").is_none_or(Value::is_null) || body.get("tools").is_none_or(Value::is_null))
    {
        return Ok(json!({"capture": "skipped", "reason": "inherited_definition"}));
    }
    let def = definition_from(family, body)?;
    let fp = fingerprint(&json!({"definition": without_volatile(&def)}), secret, workspace)?;
    let latest = value.get("latest").and_then(Value::as_str);
    let new_version = latest != fp["fingerprint"].as_str();
    let used = value.get("content_bytes").and_then(Value::as_u64).unwrap_or(0);
    let cap = value.get("content_cap").and_then(Value::as_u64).unwrap_or(u64::MAX);
    let (effective, notice) = if mode == "content" && used >= cap { ("metadata", Some("content_cap_reached")) } else { (mode, None) };
    let mut out = json!({
        "capture": effective, "fingerprint": fp["fingerprint"], "parts": fp["parts"], "tools": fp["tools"],
        "tool_count": fp["tool_count"], "new_version": new_version, "notice": notice,
        "record": storable(&fp, secret, workspace),
        "counts": run_counts(family, body, value),
    });
    if effective == "content" && new_version {
        out["snapshot"] = json!({
            "schema": 1,
            "messages": [{"role": "system", "content": def["system"]}],
            "events": [],
            "configuration": {"model": def["model"], "settings": def["settings"], "tools": def["tools"]},
            "case": null,
        });
    }
    Ok(out)
}

/// Validate/canonicalize a supplied snapshot, bind a workspace-keyed digest, or
/// compare two snapshots without copying their prompt or tool content.
pub fn call(op: &str, value: &Value, secret: &[u8; 32]) -> Result<Value, String> {
    let workspace = value
        .get("workspace")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty() && s.len() <= 64)
        .ok_or("workflow_workspace_required")?;
    if op == "actor" {
        let actor = value
            .get("actor")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty() && s.len() <= 1024)
            .ok_or("actor_required")?;
        let key = blake3::derive_key(
            "cc-workflow-actor-v1",
            &[secret.as_slice(), workspace.as_bytes()].concat(),
        );
        return Ok(
            json!({"actor_ref":blake3::keyed_hash(&key, actor.as_bytes()).to_hex().to_string()}),
        );
    }
    match op {
        "fingerprint" => return fingerprint(value, secret, workspace),
        "production_fingerprint" => {
            let definition=if let Some(definition)=value.get("definition") {definition.clone()} else {
                definition_from(value["family"].as_str().ok_or("workflow_family_required")?, &value["body"])?
            };
            return fingerprint(&json!({"definition":without_volatile(&definition)}),secret,workspace);
        },
        "capture" => return capture(value, secret, workspace),
        "approval_rule" => return Ok(approval_rule(value)),
        "promotion_check" => return promotion_check(value),
        "fingerprint_diff" => {
            let a = value.get("a").ok_or("fingerprint_required")?;
            let b = value.get("b").ok_or("fingerprint_required")?;
            return Ok(fingerprint_diff(a, b));
        }
        _ => {}
    }
    let s = snapshot(
        value.get("snapshot").ok_or("snapshot_required")?,
        secret,
        workspace,
    )?;
    let key = blake3::derive_key(
        "cc-workflow-revision-v1",
        &[secret.as_slice(), workspace.as_bytes()].concat(),
    );
    let digest = blake3::keyed_hash(
        &key,
        &serde_json::to_vec(&canonical(&s)).expect("serializable"),
    )
    .to_hex()
    .to_string();
    match op {
        "prepare" => Ok(
            json!({"snapshot":s,"digest":digest,"message_count":s["messages"].as_array().unwrap().len(),"event_count":s["events"].as_array().unwrap().len(),"evidence":"operator_supplied"}),
        ),
        "compare" => {
            let other = snapshot(
                value.get("other").ok_or("other_required")?,
                secret,
                workspace,
            )?;
            let mut out = Vec::new();
            for field in ["messages", "events", "configuration", "case"] {
                changes(&s[field], &other[field], &format!("/{field}"), &mut out);
            }
            Ok(json!({"changed_paths":out,"limited":out.len() >= 256,"same":s==other}))
        }
        _ => Err("unknown_workflow_operation".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn sample() -> Value {
        json!({"schema":1,"messages":[{"role":"user","content":"private user prompt"}],"events":[],"configuration":{"policy_version":"v1"},"case":null})
    }
    #[test]
    fn prompt_and_configuration_changes_create_new_versions() {
        let a = sample();
        let mut b = a.clone();
        b["messages"][0]["content"] = json!("changed prompt");
        let run = |s: Value, ws: &str| {
            call("prepare", &json!({"workspace":ws,"snapshot":s}), &[7; 32]).unwrap()
        };
        assert_ne!(run(a.clone(), "a")["digest"], run(b.clone(), "a")["digest"]);
        assert_ne!(run(a.clone(), "a")["digest"], run(a.clone(), "b")["digest"]);
        let diff = call(
            "compare",
            &json!({"workspace":"a","snapshot":a,"other":b}),
            &[7; 32],
        )
        .unwrap();
        assert_eq!(diff["changed_paths"], json!(["/messages/0"]));
        assert!(!diff.to_string().contains("private user prompt"));
    }
    #[test]
    fn supplied_events_cannot_claim_observation() {
        let mut s = sample();
        s["events"] =
            json!([{"kind":"tool_result","evidence":"observed","payload":{"output":"private"}}]);
        assert_eq!(
            call("prepare", &json!({"workspace":"a","snapshot":s}), &[0; 32]).unwrap_err(),
            "invalid_workflow_event"
        );
    }

    fn fp(def: Value, ws: &str) -> Value {
        call("fingerprint", &json!({"workspace":ws,"definition":def}), &[7; 32]).unwrap()
    }
    fn agent() -> Value {
        json!({"system":"You are a helpful agent.
Be brief.","model":"claude-x",
            "settings":{"temperature":0.2,"tool_choice":{"type":"auto"}},
            "tools":[{"name":"read","description":"Read a file","schema":{"type":"object","properties":{"path":{"type":"string"}}}},
                     {"name":"write","description":"Write a file","schema":{"type":"object","properties":{"path":{"type":"string"},"text":{"type":"string"}}}}]})
    }
    #[test]
    fn same_definition_same_version_and_ws_scoped() {
        assert_eq!(fp(agent(), "a")["fingerprint"], fp(agent(), "a")["fingerprint"]);
        assert_ne!(fp(agent(), "a")["fingerprint"], fp(agent(), "b")["fingerprint"]);
        assert_eq!(fp(agent(), "a")["fingerprint"].as_str().unwrap().len(), 64);
    }
    #[test]
    fn whitespace_and_key_order_do_not_make_versions() {
        let mut b = agent();
        b["system"] = json!("  You are a helpful   agent. 

 Be brief.  ");
        b["tools"] = json!([{"schema":{"properties":{"text":{"type":"string"},"path":{"type":"string"}},"type":"object"},"description":"Write  a file ","name":"write"},
                            {"description":"Read a file","name":"read","schema":{"properties":{"path":{"type":"string"}},"type":"object"}}]);
        b["settings"] = json!({"tool_choice":{"type":"auto"},"temperature":0.2});
        assert_eq!(fp(agent(), "a")["fingerprint"], fp(b, "a")["fingerprint"]);
    }
    #[test]
    fn one_tool_or_system_change_is_one_new_version_and_diff_names_it() {
        let a = fp(agent(), "a");
        let mut t = agent();
        t["tools"][1]["schema"]["properties"]["mode"] = json!({"type":"string"});
        let t = fp(t, "a");
        let mut s = agent();
        s["system"] = json!("You are a careful agent.");
        let s = fp(s, "a");
        assert_ne!(a["fingerprint"], t["fingerprint"]);
        assert_ne!(a["fingerprint"], s["fingerprint"]);
        assert_ne!(t["fingerprint"], s["fingerprint"]);
        let d = |x: &Value, y: &Value| call("fingerprint_diff", &json!({"workspace":"a","a":x,"b":y}), &[7; 32]).unwrap();
        let dt = d(&a, &t);
        assert_eq!(dt["changed"], json!(["tools"]));
        assert_eq!(dt["tools_changed"], json!(["write"]));
        assert_eq!(d(&a, &s)["changed"], json!(["system"]));
        assert_eq!(d(&a, &a)["same"], json!(true));
        assert!(!dt.to_string().contains("helpful"));
        let mut r = agent();
        r["tools"].as_array_mut().unwrap().pop();
        let dr = d(&a, &fp(r, "a"));
        assert_eq!(dr["tools_removed"], json!(["write"]));
    }
    #[test]
    fn bodies_from_both_paths_ignore_message_content() {
        let anth = |user: &str| json!({"model":"claude-x","system":[{"type":"text","text":"Be brief."}],"max_tokens":100,
            "tools":[{"name":"read","description":"Read","input_schema":{"type":"object"}}],
            "messages":[{"role":"user","content":user}]});
        let f = |fam: &str, body: Value| call("fingerprint", &json!({"workspace":"a","family":fam,"body":body}), &[7; 32]).unwrap()["fingerprint"].clone();
        assert_eq!(f("anthropic", anth("one")), f("anthropic", anth("two")));
        let mut longer = anth("one");
        longer["max_tokens"] = json!(9000);
        assert_eq!(f("anthropic", anth("one")), f("anthropic", longer));
        let resp = |user: &str| json!({"model":"claude-x","instructions":"Be brief.","max_output_tokens":5,
            "tools":[{"type":"function","name":"read","description":"Read","parameters":{"type":"object"}}],
            "input":[{"role":"user","content":user}]});
        assert_eq!(f("openai_responses", resp("one")), f("openai_responses", resp("two")));
        // Same definition through either path gives the same fingerprint.
        assert_eq!(f("anthropic", anth("one")), f("openai_responses", resp("one")));
        let mut dev = resp("one");
        dev["input"] = json!([{"role":"developer","content":"extra rule"},{"role":"user","content":"x"}]);
        assert_ne!(f("openai_responses", resp("one")), f("openai_responses", dev));
        // A Codex `configuration_update` control item carries settings only (no definition text): same fingerprint.
        let mut cu = resp("one");
        cu["input"].as_array_mut().unwrap().push(json!({"type":"configuration_update","reasoning":{"effort":"high"}}));
        assert_eq!(f("openai_responses", resp("one")), f("openai_responses", cu));
        assert_eq!(call("fingerprint", &json!({"workspace":"a","family":"gemini","body":{}}), &[0; 32]).unwrap_err(), "unsupported_workflow_family");
    }
    fn cap(extra: Value) -> Value {
        let mut v = json!({"workspace":"a","family":"anthropic","mode":"metadata",
            "body":{"model":"claude-x","system":"Be brief. secret-user-text-free","max_tokens":10,
                "tools":[{"name":"read","input_schema":{"type":"object"}}],
                "messages":[{"role":"user","content":"PRIVATE USER TURN"}]}});
        for (k, x) in extra.as_object().unwrap() { v[k] = x.clone(); }
        call("capture", &v, &[7; 32]).unwrap()
    }
    #[test]
    fn capture_off_writes_nothing_and_metadata_holds_no_content() {
        assert_eq!(cap(json!({"mode":"off"})), json!({"capture":"skipped","reason":"off"}));
        let m = cap(json!({}));
        assert_eq!(m["capture"], "metadata");
        assert_eq!(m["new_version"], true);
        assert!(m.get("snapshot").is_none());
        let text = m.to_string();
        assert!(!text.contains("Be brief") && !text.contains("PRIVATE"));
        assert_eq!(m["fingerprint"].as_str().unwrap().len(), 64);
    }
    #[test]
    fn capture_versions_only_on_a_changed_definition() {
        let first = cap(json!({}));
        let again = cap(json!({"latest": first["fingerprint"]}));
        assert_eq!(again["new_version"], false);
        assert_eq!(again["fingerprint"], first["fingerprint"]);
        let body = json!({"model":"claude-x","system":"Be thorough.","tools":[{"name":"read","input_schema":{"type":"object"}}],"messages":[]});
        let changed = cap(json!({"latest": first["fingerprint"], "body": body}));
        assert_eq!(changed["new_version"], true);
        assert_ne!(changed["fingerprint"], first["fingerprint"]);
    }
    #[test]
    fn volatile_date_and_billing_lines_do_not_change_the_fingerprint() {
        let with = |sys: &str| {
            let body = json!({"model":"claude-x","system":sys,"tools":[{"name":"read","input_schema":{"type":"object"}}],"messages":[]});
            cap(json!({"body": body}))["fingerprint"].clone()
        };
        let base = with("Be brief.
Today's date is 2026-11-11.
Current date: Nov 11");
        assert_eq!(base, with("Be brief.
Today's date is 2026-11-12.
Current date: Nov 12"));
        assert_eq!(with("x-anthropic-billing-header: cc_version=1.2; cch=abc
Be brief."),
                   with("x-anthropic-billing-header: cc_version=1.3; cch=def
Be brief."));
        assert_ne!(base, with("Be thorough.
Today's date is 2026-11-11.
Current date: Nov 11"));
        assert_ne!(with("Today's date is tomorrow"), with("Today's date is today"));
        assert!(volatile_line("Today's date is 2026-11-11") && !volatile_line("Today's date is 2026-1-11"));
    }
    #[test]
    fn capture_content_returns_the_definition_only_and_stops_at_the_cap() {
        let c = cap(json!({"mode":"content"}));
        assert_eq!(c["capture"], "content");
        let snap = &c["snapshot"];
        assert_eq!(snap["messages"][0]["role"], "system");
        assert!(!snap.to_string().contains("PRIVATE"), "message turns are never captured");
        assert!(call("prepare", &json!({"workspace":"a","snapshot":snap}), &[7; 32]).is_ok(), "a valid revision snapshot");
        // same definition again: no new snapshot
        assert!(cap(json!({"mode":"content","latest":c["fingerprint"]})).get("snapshot").is_none());
        let full = cap(json!({"mode":"content","content_bytes":100,"content_cap":100}));
        assert_eq!((full["capture"].as_str(), full["notice"].as_str()), (Some("metadata"), Some("content_cap_reached")));
        assert!(full.get("snapshot").is_none());
    }
    #[test]
    fn capture_counts_are_content_free_metadata() {
        let body = json!({"model":"gpt-x","instructions":"Be brief.","tools":[],"input":[
            {"role":"developer","content":"CANARY-DEV"},{"role":"user","content":"CANARY-U1"},
            {"role":"assistant","content":"a"},{"type":"function_call","name":"read","arguments":"{}"},
            {"type":"function_call_output","output":"CANARY-OUT"},{"role":"user","content":"u2"},
            {"role":"weird-role-CANARY","content":"x"}]});
        let c = cap(json!({"family":"openai_responses","body":body,"request_bytes":1234,"response_bytes":99,"complete":false}));
        let k = &c["counts"];
        assert_eq!(k["message_count"], 7);
        assert_eq!(k["messages"], json!({"developer":1,"user":2,"assistant":2,"tool":1,"other":1}));
        assert_eq!(k["turns"], 2);
        assert_eq!((k["request_bytes"].as_u64(), k["response_bytes"].as_u64(), k["complete"].as_bool()), (Some(1234), Some(99), Some(false)));
        assert!(!k.to_string().contains("CANARY") && !k.to_string().contains("read"));
        let a = cap(json!({}))["counts"].clone();
        assert_eq!((a["message_count"].as_u64(), a["turns"].as_u64(), a["complete"].as_bool()), (Some(1), Some(1), Some(true)));
        let s = cap(json!({"family":"openai_responses","body":{"model":"m","input":"hi"}}))["counts"].clone();
        assert_eq!(s["messages"], json!({"user":1}));
    }
    #[test]
    fn capture_skips_responses_turns_that_inherit_their_definition() {
        let chained = json!({"model":"gpt-x","previous_response_id":"resp_1","input":[{"role":"user","content":"x"}]});
        let r = cap(json!({"family":"openai_responses","body":chained}));
        assert_eq!(r, json!({"capture":"skipped","reason":"inherited_definition"}));
        let full = json!({"model":"gpt-x","previous_response_id":"resp_1","instructions":"Be brief.","tools":[],"input":[]});
        assert_eq!(cap(json!({"family":"openai_responses","body":full}))["capture"], "metadata");
        let plain = json!({"model":"gpt-x","input":[]});
        assert_eq!(cap(json!({"family":"openai_responses","body":plain}))["capture"], "metadata");
        assert_eq!(call("capture", &json!({"workspace":"a","mode":"all"}), &[0; 32]).unwrap_err(), "invalid_capture_mode");
    }
    #[test]
    fn stored_record_holds_no_tool_names_and_diffs_name_the_changed_part() {
        let first = cap(json!({}));
        let rec = &first["record"];
        assert!(!rec.to_string().contains("read"), "tool names are not stored");
        assert_eq!(rec["fingerprint"], first["fingerprint"]);
        let body = json!({"model":"claude-x","system":"Be brief. secret-user-text-free",
            "tools":[{"name":"read","input_schema":{"type":"object"}},{"name":"write","input_schema":{"type":"object"}}],"messages":[]});
        let second = cap(json!({"body": body}));
        let d = call("fingerprint_diff", &json!({"workspace":"a","a":rec,"b":second["record"]}), &[7; 32]).unwrap();
        assert_eq!(d["changed"], json!(["tools"]));
        assert_eq!((d["tools_added_count"].as_u64(), d["tools_removed_count"].as_u64()), (Some(1), Some(0)));
        assert!(!d.to_string().contains("write"));
    }
    fn rec_for(tools: Value) -> Value {
        let body = json!({"model":"claude-x","system":"Be brief.","tools":tools,"messages":[]});
        cap(json!({"body": body}))["record"].clone()
    }
    fn rule(cand: Value, prev: Value) -> Value {
        let v = json!({"workspace":"a","candidate":{"workflow_id":"w1","record":cand},"approved":{"workflow_id":"w1","record":prev}});
        call("approval_rule", &v, &[7; 32]).unwrap()
    }
    #[test]
    fn rule_approves_same_agent_without_new_tools_and_refuses_new_tools_or_mcp_servers() {
        let base = rec_for(json!([{"name":"read"},{"name":"mcp__git__log"}]));
        assert!(!base.to_string().contains("git"), "MCP server names are not stored");
        assert_eq!(base["mcp_servers"].as_array().unwrap().len(), 1);
        let same = rec_for(json!([{"name":"read"},{"name":"mcp__git__log"}]));
        assert_eq!(rule(same, base.clone())["approve"], true);
        assert_eq!(rule(rec_for(json!([{"name":"read"}])), base.clone())["approve"], true, "a removed tool is not new");
        let added = rule(rec_for(json!([{"name":"read"},{"name":"write"},{"name":"mcp__git__log"}])), base.clone());
        assert_eq!((added["approve"].as_bool(), added["reason"].as_str()), (Some(false), Some("new_tools")));
        let mcp = rule(rec_for(json!([{"name":"read"},{"name":"mcp__git__log"},{"name":"mcp__web__get"}])), base.clone());
        assert_eq!(mcp["approve"], false);
        let mut only_server = base.clone();
        only_server["mcp_servers"].as_array_mut().unwrap().push(json!("f".repeat(64)));
        assert_eq!(rule(only_server, base.clone())["reason"], "new_mcp_servers");
        assert_eq!(rule(base.clone(), base.clone())["rule_id"], APPROVAL_RULE_ID);
    }
    #[test]
    fn rule_falls_back_to_a_person_when_it_cannot_prove_the_case() {
        let base = rec_for(json!([{"name":"read"}]));
        assert_eq!(rule(Value::Null, base.clone())["reason"], "definition_record_missing");
        let mut old = base.clone();
        old.as_object_mut().unwrap().remove("mcp_servers"); // a record stored before slice 4
        assert_eq!(rule(old.clone(), base.clone())["reason"], "definition_record_missing");
        assert_eq!(rule(base.clone(), old)["reason"], "approved_record_missing");
        let none = call("approval_rule", &json!({"workspace":"a","candidate":{"workflow_id":"w1","record":base},"approved":null}), &[0; 32]).unwrap();
        assert_eq!(none["reason"], "no_approved_version");
        let other = call("approval_rule", &json!({"workspace":"a","candidate":{"workflow_id":"w1","record":base},
            "approved":{"workflow_id":"w2","record":base}}), &[0; 32]).unwrap();
        assert_eq!(other["reason"], "different_agent");
    }
    #[test]
    fn responses_mcp_tools_count_as_mcp_servers() {
        let f = call("fingerprint", &json!({"workspace":"a","family":"openai_responses",
            "body":{"model":"m","tools":[{"type":"mcp","server_label":"deepwiki","server_url":"https://x"}]}}), &[0; 32]).unwrap();
        assert_eq!(f["mcp_servers"], json!(["deepwiki"]));
    }
    #[test]
    fn promotion_needs_an_approval_bound_to_the_same_digest() {
        let p = |a: Value, d: &str| call("promotion_check", &json!({"workspace":"a","target":"baseline","digest":d,"approval":a}), &[0; 32]).unwrap();
        assert_eq!(p(Value::Null, "d1")["reason"], "workflow_approval_required");
        assert_eq!(p(json!({"digest":"d1","approver_ref":"p"}), "d1")["allowed"], true);
        assert_eq!(p(json!({"digest":"d1","rule_id":APPROVAL_RULE_ID}), "d1")["allowed"], true);
        assert_eq!(p(json!({"digest":"d1","approver_ref":"p"}), "d2")["reason"], "workflow_approval_digest_mismatch");
        assert_eq!(p(json!({"digest":"d1"}), "d1")["reason"], "workflow_approval_invalid");
        assert_eq!(p(json!({"digest":"d1","rule_id":"other"}), "d1")["reason"], "workflow_approval_invalid");
        assert_eq!(call("promotion_check", &json!({"workspace":"a","target":"prod","digest":"d"}), &[0; 32]).unwrap_err(), "invalid_promotion_target");
    }
    #[test]
    fn production_promotion_needs_both_the_approval_and_the_certificate() {
        // Composition of main's approval gate with certificate-gated promotion: the stricter result wins.
        let p = |a: Value, c: Value| call("promotion_check", &json!({"workspace":"a","target":"production","digest":"d1","approval":a,"certificate":c}), &[0; 32]).unwrap();
        let cert = json!({"certified":true,"digest":"d1"});
        let approved = json!({"digest":"d1","approver_ref":"p"});
        assert_eq!(p(Value::Null, cert.clone())["reason"], "workflow_approval_required");
        assert_eq!(p(json!({"digest":"d2","approver_ref":"p"}), cert.clone())["reason"], "workflow_approval_digest_mismatch");
        assert_eq!(p(json!({"digest":"d1"}), cert.clone())["reason"], "workflow_approval_invalid");
        assert_eq!(p(approved.clone(), Value::Null)["reason"], "production_certificate_required");
        assert_eq!(p(approved.clone(), json!({"certified":false,"digest":"d1"}))["reason"], "production_certificate_required");
        assert_eq!(p(approved.clone(), json!({"certified":true,"digest":"d2"}))["reason"], "production_certificate_required");
        assert_eq!(p(approved, cert.clone())["allowed"], true);
        assert_eq!(p(json!({"digest":"d1","rule_id":APPROVAL_RULE_ID}), cert)["allowed"], true);
        // A certificate never matters for the other targets, and never replaces an approval there.
        assert_eq!(call("promotion_check", &json!({"workspace":"a","target":"baseline","digest":"d1","certificate":{"certified":true,"digest":"d1"}}), &[0; 32]).unwrap()["reason"], "workflow_approval_required");
    }
}
