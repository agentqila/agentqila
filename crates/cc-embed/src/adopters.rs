//! The adopter registry: one adapter per framework or client that wires it to AgentQila (`application_config` actions
//! `adopter_*`).
//!
//! The host gathers facts (which modules import, which binaries and files exist, what the config files hold) and edits
//! files; every decision is here: the fixed list, the modes each adopter supports, whether it is installed and already
//! wired, the plan (what to write, as data), and whether a wiring still routes. No I/O, and errors never echo input.
//!
//! - `adopter_list` `{}` -> `{modes, adopters: [Adopter], ids: [id]}` (`detect` = the modules, binaries and files to look for); `framework` (modules, pip, adapter) is present on the
//!   adopters the embedded auto-instrumenter hooks by name.
//! - `adopter_detect` `{id, facts, mode?, proxy_url?, dashboard_url?}` -> `{id, installed, missing, pip, wired?}`.
//! - `adopter_plan` `{id, mode, facts, dashboard_url, proxy_url?}` -> `{id, mode, edits, code_line, notes}` where an edit
//!   is `{target: dotenv | claude_code_settings | codex_config, key | key_path, value | source, template?, secret?}`,
//!   or `{refused, reason, choices?}` (unknown id, mode not supported, queued, not installed).
//! - `adopter_verify` `{id, mode, applied, facts, ...}` -> `{id, mode, status: routed | not_routed | not_applied |
//!   not_installed, fix}`. A static check of what the files say; one governed call is `aq doctor` / `aq quickstart`.
//! - `adopter_doctor` `{verdict, results: [verify answer]}` -> `{verdict, rows}` merged into the wiring doctor.
//!
//! `facts` = `{modules: {name: bool}, binaries: {name: bool}, files: {claude_settings?, codex_config?: bool},
//! observed: {claude_base_url?, claude_has_token?, codex_base_url?, codex_has_token?, env?: {KEY: value | "<set>"}}}`. A secret value is
//! never sent here: the host replaces it with `"<set>"`.
use serde_json::{json, Map, Value};

/// VS Code's Custom Endpoint group (documented: code.visualstudio.com/docs/agent-customization/model-providers): the
/// group's name, the placeholder model id (the user changes it to a model their provider serves) and the path under the proxy.
const VSCODE_GROUP: &str = "AgentQila proxy";
const VSCODE_MODEL: &str = "gpt-4o";
const VSCODE_PATH: &str = "/v1/chat/completions";

const MODES: [&str; 3] = ["embedded", "proxy", "hybrid"];
const ALL: &[&str] = &["embedded", "proxy", "hybrid"];
const PROXIED: &[&str] = &["proxy", "hybrid"];

struct Adopter {
    id: &'static str,
    label: &'static str,
    kind: &'static str,
    mechanism: &'static str,
    modes: &'static [&'static str],
    status: &'static str,
    /// every one must import for the framework to count as installed
    modules: &'static [&'static str],
    /// any one on PATH (or any `files` entry present) counts a client as installed
    binaries: &'static [&'static str],
    files: &'static [&'static str],
    pip: &'static str,
    /// the `embedded_<x>` module the auto-instrumenter routes framework objects to ("" = none)
    adapter: &'static str,
    /// provider SDKs the proxy base URL goes to; empty = whichever of anthropic/openai the project has
    providers: &'static [&'static str],
}

const fn client(id: &'static str, label: &'static str, binary: &'static [&'static str], file: &'static [&'static str],
                status: &'static str, hint: &'static str) -> Adopter {
    Adopter { id, label, kind: "client", mechanism: "base_url", modes: PROXIED, status, modules: &[], binaries: binary,
              files: file, pip: hint, adapter: "", providers: &[] }
}

const fn sdk(id: &'static str, label: &'static str, module: &'static [&'static str], pip: &'static str,
             provider: &'static [&'static str]) -> Adopter {
    Adopter { id, label, kind: "sdk", mechanism: "sdk_patch", modes: ALL, status: "ga", modules: module, binaries: &[],
              files: &[], pip, adapter: "", providers: provider }
}

#[allow(clippy::too_many_arguments)]
const fn framework(id: &'static str, label: &'static str, mechanism: &'static str, status: &'static str,
                   modules: &'static [&'static str], pip: &'static str, adapter: &'static str,
                   providers: &'static [&'static str]) -> Adopter {
    Adopter { id, label, kind: "framework", mechanism, modes: ALL, status, modules, binaries: &[], files: &[], pip,
              adapter, providers }
}

const REGISTRY: &[Adopter] = &[
    client("claude-code", "Claude Code", &["claude"], &["claude_settings"], "ga", "install Claude Code"),
    client("codex", "Codex CLI", &["codex"], &["codex_config"], "ga", "install the Codex CLI"),
    sdk("anthropic-sdk", "Anthropic SDK (Python)", &["anthropic"], "pip install anthropic", &["anthropic"]),
    sdk("openai-sdk", "OpenAI SDK (Python)", &["openai"], "pip install openai", &["openai"]),
    framework("claude-agent", "Claude Agent SDK", "sdk_patch", "ga", &["claude_agent_sdk"], "pip install claude-agent-sdk",
              "context_compiler.embedded_claude_agent", &["anthropic"]),
    framework("openai-agents", "OpenAI Agents SDK", "hook", "ga", &["agents", "openai"], "pip install openai-agents",
              "context_compiler.embedded_openai_agents", &["openai"]),
    framework("langchain", "LangChain / LangGraph", "callback", "ga", &["langchain", "langgraph", "langchain_core"],
              "pip install langchain langgraph langchain-openai", "context_compiler.embedded_langchain", &[]),
    framework("crewai", "CrewAI", "hook", "ga", &["crewai"], "pip install crewai", "context_compiler.embedded_crewai", &[]),
    framework("llamaindex", "LlamaIndex", "hook", "ga", &["llama_index.core"],
              "pip install llama-index-core llama-index-llms-openai", "context_compiler.embedded_llamaindex", &[]),
    framework("strands", "Strands Agents", "hook", "ga", &["strands"], "pip install strands-agents",
              "context_compiler.embedded_strands", &[]),
    framework("pydantic-ai", "Pydantic AI", "hook", "ga", &["pydantic_ai"], "pip install pydantic-ai-slim",
              "context_compiler.embedded_pydantic_ai", &[]),
    framework("autogen", "AutoGen", "hook", "ga", &["autogen_agentchat"],
              "pip install autogen-agentchat autogen-ext[openai]", "context_compiler.embedded_autogen", &[]),
    framework("semantic-kernel", "Semantic Kernel (Python)", "callback", "ga", &["semantic_kernel"],
              "pip install semantic-kernel", "context_compiler.embedded_semantic_kernel", &[]),
    // wave 2 (queued): listed so the choices are complete and `plan` can say why it refuses
    framework("adk", "Google ADK", "hook", "preview", &["google.adk"], "pip install google-adk",
              "context_compiler.embedded_adk", &[]),
    framework("msaf", "Microsoft Agent Framework", "hook", "preview", &["agent_framework"], "pip install agent-framework",
              "context_compiler.embedded_msaf", &[]),
    framework("ag2", "AG2", "hook", "queued", &["ag2"], "pip install ag2", "", &[]),
    client("cursor", "Cursor", &["cursor"], &["cursor_user_dir"], "queued", "install Cursor"),
    client("vscode", "VS Code (BYO-key models)", &["code"], &["vscode_user_dir"], "preview", "install VS Code"),
    Adopter { id: "mcp-clients", label: "MCP clients (via the MCP gateway)", kind: "protocol", mechanism: "base_url",
              modes: PROXIED, status: "queued", modules: &[], binaries: &[], files: &[], pip: "", adapter: "",
              providers: &[] },
    Adopter { id: "otel-ingest", label: "OpenTelemetry span ingest (observe only)", kind: "protocol", mechanism: "otel",
              modes: ALL, status: "preview", modules: &["opentelemetry"], binaries: &[], files: &[], pip: "pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http",
              adapter: "", providers: &[] },
];

/// Why an adopter is not `ga` (shown by `aq adopt list`/`plan`; the vendor documentation it rests on is in its fixture README).
fn reason_of(id: &str) -> &'static str {
    match id {
        "cursor" => "Cursor documents the OpenAI base-URL override only as a field in its settings UI (it is not a settings.json key), so there is no file to edit safely; queued until Cursor documents a file-based setting",
        "vscode" => "VS Code documents no settings.json base-URL key; its documented BYO endpoint lives in chatLanguageModels.json (a Custom Endpoint group), which this adopter edits; preview until verified on a real install",
        "mcp-clients" => "queued: pointing an MCP client at the gateway needs the workspace's registered server names, which the registry cannot know without the dashboard",
        "ag2" => "queued: AG2 (ConversableAgent) has a different API from autogen-agentchat, so the AutoGen adapter does not apply and no AG2 adapter exists yet",
        "adk" => "preview: on a real install (google-adk 2.17.1 + LiteLlm, 2026-12-18) one model call was governed and a guard block refused through the patched OpenAI client; the native Gemini path and the adapter's agent hooks are not verified",
        "msaf" => "preview: on a real install (agent-framework 1.28.0, 2026-12-18) one OpenAIChatClient agent call was governed and a guard block refused through the patched OpenAI client; the adapter's workflow and agent hooks are not verified",
        "otel-ingest" => "preview: observe only. On a real install (opentelemetry-sdk 1.46.2, 2026-12-18) a plain span got 200 and no run: the importer keeps only traces with a GenAI span (gen_ai.operation.name), and the Python exporter sends protobuf whatever OTEL_EXPORTER_OTLP_PROTOCOL says (the plan now writes http/protobuf). A GenAI span from that exporter maps to a run in the importer; the full exporter -> dashboard -> run path has not been re-run",
        _ => "",
    }
}

fn ids() -> Vec<&'static str> {
    REGISTRY.iter().map(|a| a.id).collect()
}

fn describe(a: &Adopter) -> Value {
    let mut v = json!({"id": a.id, "label": a.label, "kind": a.kind, "mechanism": a.mechanism, "modes": a.modes,
                       "status": a.status, "install": a.pip, "reason": reason_of(a.id),
                       "detect": {"modules": a.modules, "binaries": a.binaries, "files": a.files}});
    if a.kind == "framework" && !a.adapter.is_empty() {
        v["framework"] = json!({"modules": a.modules, "pip": a.pip, "adapter": a.adapter});
    }
    v
}

fn refused(code: &str, reason: &str) -> Value {
    json!({"refused": code, "reason": reason, "choices": ids()})
}

fn find(input: &Value) -> Result<&'static Adopter, Value> {
    let id = input.get("id").and_then(Value::as_str).unwrap_or("");
    REGISTRY.iter().find(|a| a.id == id).ok_or_else(|| {
        refused("unknown_adopter", "that adopter is not in the list; choose one of the listed ids")
    })
}

fn mode_of(input: &Value) -> Result<&'static str, &'static str> {
    let m = input.get("mode").and_then(Value::as_str).ok_or("invalid_mode")?;
    MODES.iter().copied().find(|x| *x == m).ok_or("invalid_mode")
}

fn flag(map: Option<&Value>, key: &str) -> bool {
    map.and_then(|m| m.get(key)).and_then(Value::as_bool).unwrap_or(false)
}

fn norm(v: Option<&Value>) -> String {
    v.and_then(Value::as_str).unwrap_or("").trim().trim_end_matches('/').to_string()
}

fn env_value(facts: &Value, key: &str) -> String {
    norm(facts.pointer("/observed/env").and_then(|e| e.get(key)))
}

/// `(installed, missing modules)` from the facts, by the adopter's detection rules.
fn installed(a: &Adopter, facts: &Value) -> (bool, Vec<&'static str>) {
    if !a.modules.is_empty() {
        let missing: Vec<&str> = a.modules.iter().copied().filter(|m| !flag(facts.get("modules"), m)).collect();
        return (missing.is_empty(), missing);
    }
    let found = a.binaries.iter().any(|b| flag(facts.get("binaries"), b)) || a.files.iter().any(|f| flag(facts.get("files"), f));
    (found, Vec::new())
}

/// The provider SDKs whose base URL a proxy-mode plan sets: the adopter's own, else those the project has.
fn providers(a: &Adopter, facts: &Value) -> Vec<&'static str> {
    if !a.providers.is_empty() {
        return a.providers.to_vec();
    }
    ["anthropic", "openai"].into_iter().filter(|p| flag(facts.get("modules"), p)).collect()
}

fn proxy_url(input: &Value) -> String {
    let u = norm(input.get("proxy_url"));
    if u.is_empty() { "http://127.0.0.1:8760".to_string() } else { u }
}

/// Whether the files say this adopter routes through AgentQila in `mode`.
fn wired(a: &Adopter, mode: &str, input: &Value) -> bool {
    let facts = input.get("facts").cloned().unwrap_or(Value::Null);
    let proxy = proxy_url(input);
    if !a.modes.contains(&mode) {
        return false;
    }
    match a.id {
        "claude-code" => {
            norm(facts.pointer("/observed/claude_base_url")) == proxy
                && facts.pointer("/observed/claude_has_token").and_then(Value::as_bool).unwrap_or(false)
        }
        // the custom provider is selected, points at the proxy and carries the proxy token (both are needed: without the
        // token the proxy answers 401)
        "codex" => {
            norm(facts.pointer("/observed/codex_base_url")) == format!("{proxy}/v1")
                && facts.pointer("/observed/codex_has_token").and_then(Value::as_bool).unwrap_or(false)
        }
        "otel-ingest" => {
            let dash = norm(input.get("dashboard_url"));
            let ep = env_value(&facts, "OTEL_EXPORTER_OTLP_ENDPOINT");
            !ep.is_empty() && (dash.is_empty() || ep == dash) && !env_value(&facts, "OTEL_EXPORTER_OTLP_HEADERS").is_empty()
        }
        "vscode" => {
            norm(facts.pointer("/observed/vscode_model_url")) == format!("{proxy}{VSCODE_PATH}")
                && facts.pointer("/observed/vscode_has_token").and_then(Value::as_bool).unwrap_or(false)
        }
        _ if a.kind == "client" || a.kind == "protocol" => false,
        _ if mode == "proxy" => {
            let ps = providers(a, &facts);
            !ps.is_empty()
                && ps.iter().all(|p| match *p {
                    "anthropic" => env_value(&facts, "ANTHROPIC_BASE_URL") == proxy,
                    _ => env_value(&facts, "OPENAI_BASE_URL") == format!("{proxy}/v1"),
                })
        }
        _ => {
            let dash = norm(input.get("dashboard_url"));
            !env_value(&facts, "CC_URL").is_empty()
                && (dash.is_empty() || env_value(&facts, "CC_URL") == dash)
                && !env_value(&facts, "CC_CLIENT_ID").is_empty()
                && !env_value(&facts, "CC_CLIENT_SECRET").is_empty()
        }
    }
}

fn detect(input: &Value) -> Result<Value, &'static str> {
    let a = match find(input) { Ok(a) => a, Err(r) => return Ok(r) };
    let facts = input.get("facts").cloned().unwrap_or(Value::Null);
    let (inst, missing) = installed(a, &facts);
    let mut out = json!({"id": a.id, "installed": inst, "missing": missing, "status": a.status, "pip": a.pip});
    out["wired"] = match input.get("mode").and_then(Value::as_str) {
        Some(m) if MODES.contains(&m) && inst => json!(wired(a, m, input)),
        _ => Value::Null,
    };
    Ok(out)
}

/// The VS Code plan, or a `skipped` answer saying why the user's file is left alone (never rewritten lossy).
fn vscode_plan(mode: &str, facts: &Value, input: &Value) -> Value {
    let state = facts.pointer("/editor_files/vscode_models").and_then(Value::as_str).unwrap_or("absent");
    let why = match state {
        "absent" | "ok" => None,
        "jsonc" => Some("chatLanguageModels.json has comments: rewriting it would drop them, so it was left alone; add the AgentQila group by hand (see `aq adopt plan vscode` once the comments are removed)"),
        "locked" => Some("chatLanguageModels.json is read-only (locked), so it was left alone"),
        "not_a_list" => Some("chatLanguageModels.json is not a list of provider groups, so it was left alone"),
        _ => Some("chatLanguageModels.json is not valid JSON, so it was left alone"),
    };
    if let Some(r) = why {
        return json!({"refused": "skipped", "reason": r, "choices": ids()});
    }
    let proxy = proxy_url(input);
    json!({"id": "vscode", "mode": mode, "code_line": Value::Null, "notes": ["vscode_model_id", "vscode_reload"],
           "edits": [{"target": "vscode_language_models", "group": VSCODE_GROUP, "model_id": VSCODE_MODEL,
                      "url": format!("{proxy}{VSCODE_PATH}"), "header": "X-CC-Token", "source": "proxy_token", "secret": true}]})
}

/// OTLP span ingest, observe only: the standard OpenTelemetry exporter variables point at the dashboard's
/// `/v1/traces` route (the exporter appends the path) with an application token as the bearer; `http/protobuf`: the route
/// takes protobuf or JSON over HTTP, never gRPC, and the Python OTLP/HTTP exporter only sends protobuf (it ignored the
/// `http/json` this plan wrote before, 2026-12-18). Only a trace with a GenAI span (`gen_ai.operation.name`) becomes a run;
/// the importer drops the others by design (note `otel_genai_spans_only`). Nothing is governed: spans are recorded after the fact.
fn otel_plan(mode: &str, input: &Value) -> Value {
    let dash = norm(input.get("dashboard_url"));
    if dash.is_empty() {
        return json!({"refused": "dashboard_required", "reason": "OTLP ingest needs the dashboard URL (pass --dashboard)", "choices": ids()});
    }
    json!({"id": "otel-ingest", "mode": mode, "code_line": Value::Null, "notes": ["otel_observe_only", "otel_genai_spans_only"], "edits": [
        {"target": "dotenv", "key": "OTEL_EXPORTER_OTLP_ENDPOINT", "value": dash},
        {"target": "dotenv", "key": "OTEL_EXPORTER_OTLP_PROTOCOL", "value": "http/protobuf"},
        {"target": "dotenv", "key": "OTEL_EXPORTER_OTLP_HEADERS", "source": "proxy_token", "template": "Authorization=Bearer {}", "secret": true}]})
}

fn plan(input: &Value) -> Result<Value, &'static str> {
    let a = match find(input) { Ok(a) => a, Err(r) => return Ok(r) };
    let mode = mode_of(input)?;
    if a.status == "queued" {
        let why = reason_of(a.id);
        return Ok(refused("queued", if why.is_empty() { "this adopter is queued (wave 2) and is not available yet" } else { why }));
    }
    if !a.modes.contains(&mode) {
        let why = if a.kind == "client" {
            "a desktop client is routed by the proxy; embedded mode has no proxy to point it at: use proxy or hybrid"
        } else {
            "this adopter does not support that mode"
        };
        return Ok(refused("mode_not_supported", why));
    }
    let facts = input.get("facts").cloned().unwrap_or(Value::Null);
    let (inst, _) = installed(a, &facts);
    if !inst {
        return Ok(refused("not_installed", &format!("not found on this machine: {}", a.pip)));
    }
    if a.id == "vscode" {
        return Ok(vscode_plan(mode, &facts, input));
    }
    if a.id == "otel-ingest" {
        return Ok(otel_plan(mode, input));
    }
    let provs = providers(a, &facts);
    let detected = json!({"claude_code": a.id == "claude-code", "codex": a.id == "codex", "python_sdks": provs,
                          "wsl": flag(Some(&facts), "wsl")});
    let mut ask = Map::new();
    ask.insert("mode".into(), json!(mode));
    ask.insert("dashboard_url".into(), input.get("dashboard_url").cloned().unwrap_or(Value::Null));
    ask.insert("proxy_url".into(), input.get("proxy_url").cloned().unwrap_or(Value::Null));
    ask.insert("detected".into(), detected);
    let base = crate::autowire::call("autowire_plan", &Value::Object(ask))?;
    let mut edits: Vec<Value> = Vec::new();
    let mut notes: Vec<&str> = Vec::new();
    let is_client = a.kind == "client";
    if is_client {
        edits.extend(base["client_edits"].as_array().cloned().unwrap_or_default());
    } else {
        for e in base["dotenv"].as_array().cloned().unwrap_or_default() {
            let mut e = e;
            e["target"] = json!("dotenv");
            edits.push(e);
        }
        if mode == "proxy" && provs.is_empty() {
            notes.push("no_provider_sdk_detected");
        }
    }
    for n in base["notes"].as_array().cloned().unwrap_or_default() {
        match n.as_str().unwrap_or("") {
            "wsl_loopback" => notes.push("wsl_loopback"),
            "set_sdk_key_to_proxy_token" if !is_client => notes.push("set_sdk_key_to_proxy_token"),
            "load_dotenv_in_program" if !is_client => notes.push("load_dotenv_in_program"),
            "one_application_two_credentials" if !is_client => notes.push("one_application_two_credentials"),
            _ => {}
        }
    }
    if a.id == "claude-agent" && mode != "proxy" {
        notes.push("claude_agent_governed_query");
    }
    let code_line = if is_client || mode == "proxy" {
        Value::Null
    } else if a.kind == "framework" {
        json!(format!("from context_compiler.autowire import autowire; cc = autowire(framework=\"{}\")", a.id))
    } else {
        json!("from context_compiler.autowire import autowire; cc = autowire()")
    };
    Ok(json!({"id": a.id, "mode": mode, "edits": edits, "code_line": code_line, "notes": notes}))
}

fn verify(input: &Value) -> Result<Value, &'static str> {
    let a = match find(input) { Ok(a) => a, Err(r) => return Ok(r) };
    let mode = mode_of(input)?;
    let facts = input.get("facts").cloned().unwrap_or(Value::Null);
    let (inst, _) = installed(a, &facts);
    let applied = input.get("applied").and_then(Value::as_bool).unwrap_or(false);
    let (status, fix) = if !inst {
        ("not_installed", format!("{} is not found here: {}", a.label, a.pip))
    } else if !applied {
        ("not_applied", format!("not wired by `aq adopt`: run `aq adopt apply {} --yes`", a.id))
    } else if wired(a, mode, input) {
        ("routed", String::new())
    } else {
        ("not_routed", format!("the wiring `aq adopt apply {}` wrote is gone or changed: run `aq adopt apply {} --yes` again", a.id, a.id))
    };
    Ok(json!({"id": a.id, "mode": mode, "status": status, "fix": fix}))
}

fn doctor(input: &Value) -> Result<Value, &'static str> {
    let results = input.get("results").and_then(Value::as_array).ok_or("invalid_results")?;
    let mut verdict = match input.get("verdict").and_then(Value::as_str) {
        Some("ok") => 0,
        Some("warn") => 1,
        Some("fail") => 2,
        _ => return Err("invalid_verdict"),
    };
    let mut rows = Vec::new();
    for r in results {
        let id = r.get("id").and_then(Value::as_str).ok_or("invalid_results")?;
        let status = r.get("status").and_then(Value::as_str).unwrap_or("");
        let (row, level) = match status {
            "routed" => ("ok", 0),
            "not_routed" => ("not_routed", 2),
            "not_installed" => ("not_installed", 1),
            _ => ("skip", 0),
        };
        verdict = verdict.max(level);
        rows.push(json!({"id": format!("adopter:{id}"), "status": row, "fix": r.get("fix").cloned().unwrap_or(json!(""))}));
    }
    let verdict = ["ok", "warn", "fail"][verdict];
    Ok(json!({"verdict": verdict, "rows": rows}))
}

/// The `adopter_*` actions of `application_config`.
pub fn call(action: &str, input: &Value) -> Result<Value, &'static str> {
    match action {
        "adopter_list" => Ok(json!({"modes": MODES, "adopters": REGISTRY.iter().map(describe).collect::<Vec<_>>(), "ids": ids()})),
        "adopter_detect" => detect(input),
        "adopter_plan" => plan(input),
        "adopter_verify" => verify(input),
        "adopter_doctor" => doctor(input),
        _ => Err("unknown_action"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn facts_with(modules: &[&str]) -> Value {
        let m: Map<String, Value> = modules.iter().map(|k| (k.to_string(), json!(true))).collect();
        json!({"modules": m, "binaries": {}, "files": {}, "observed": {}})
    }

    fn plan_of(id: &str, mode: &str, facts: Value) -> Value {
        call("adopter_plan", &json!({"id": id, "mode": mode, "facts": facts, "dashboard_url": "http://127.0.0.1:8741",
                                     "proxy_url": "http://127.0.0.1:8760"})).unwrap()
    }

    #[test]
    fn the_list_is_fixed_and_every_adopter_has_modes_and_a_mechanism() {
        let v = call("adopter_list", &json!({})).unwrap();
        let ids: Vec<&str> = v["ids"].as_array().unwrap().iter().map(|i| i.as_str().unwrap()).collect();
        for want in ["claude-code", "codex", "anthropic-sdk", "openai-sdk", "claude-agent", "openai-agents", "langchain",
                     "crewai", "llamaindex", "strands", "pydantic-ai", "autogen", "semantic-kernel"] {
            assert!(ids.contains(&want), "{want}");
        }
        let mut unique = ids.clone();
        unique.sort();
        unique.dedup();
        assert_eq!(unique.len(), ids.len(), "ids are unique");
        for a in v["adopters"].as_array().unwrap() {
            assert!(!a["modes"].as_array().unwrap().is_empty(), "{}", a["id"]);
            assert!(["base_url", "hook", "sdk_patch", "callback", "otel"].contains(&a["mechanism"].as_str().unwrap()));
            assert!(["client", "framework", "sdk", "protocol"].contains(&a["kind"].as_str().unwrap()));
            assert!(["ga", "preview", "queued"].contains(&a["status"].as_str().unwrap()));
            for m in a["modes"].as_array().unwrap() {
                assert!(MODES.contains(&m.as_str().unwrap()));
            }
        }
    }

    #[test]
    fn a_client_adopter_is_refused_in_embedded_mode_and_unknown_ids_list_the_choices() {
        let v = plan_of("claude-code", "embedded", json!({"binaries": {"claude": true}}));
        assert_eq!(v["refused"], "mode_not_supported");
        let u = call("adopter_plan", &json!({"id": "nope", "mode": "proxy", "facts": {}})).unwrap();
        assert_eq!(u["refused"], "unknown_adopter");
        assert!(u["choices"].as_array().unwrap().iter().any(|c| c == "langchain"));
        let q = plan_of("cursor", "proxy", json!({}));
        assert_eq!(q["refused"], "queued");
        let n = plan_of("langchain", "embedded", facts_with(&["langchain"]));
        assert_eq!(n["refused"], "not_installed");
        assert!(call("adopter_plan", &json!({"id": "codex", "mode": "x", "facts": {}})).is_err());
    }

    #[test]
    fn a_framework_plan_is_the_embedded_env_plus_the_one_code_line() {
        let v = plan_of("langchain", "embedded", facts_with(&["langchain", "langgraph", "langchain_core"]));
        let keys: Vec<&str> = v["edits"].as_array().unwrap().iter().map(|e| e["key"].as_str().unwrap()).collect();
        assert_eq!(keys, ["CC_URL", "CC_WORKSPACE", "CC_CLIENT_ID", "CC_CLIENT_SECRET", "CC_APPLICATION",
                          "CC_RUNTIME_ALLOW_LOOPBACK_HTTP"]);
        assert!(v["edits"].as_array().unwrap().iter().all(|e| e["target"] == "dotenv"));
        // autowire() reads the .env this plan writes; auto_instrument() reads only the process environment, so with it the
        // program ran ungoverned (local mode) on a real install (2026-12-18)
        assert_eq!(v["code_line"], "from context_compiler.autowire import autowire; cc = autowire(framework=\"langchain\")");
        assert_eq!(plan_of("anthropic-sdk", "embedded", facts_with(&["anthropic"]))["code_line"],
                   "from context_compiler.autowire import autowire; cc = autowire()");
    }

    #[test]
    fn real_install_findings_2026_12_18_are_in_the_plan_and_the_status() {
        // Claude Agent SDK: the agent loop runs in the CLI subprocess; autowire patches query() / ClaudeSDKClient (2026-12-19)
        // and the note says to call it first (a query saved before is not governed)
        let v = plan_of("claude-agent", "embedded", facts_with(&["claude_agent_sdk"]));
        assert!(v["notes"].as_array().unwrap().iter().any(|n| n == "claude_agent_governed_query"));
        assert!(!plan_of("langchain", "embedded", facts_with(&["langchain", "langgraph", "langchain_core"]))["notes"].as_array().unwrap()
            .iter().any(|n| n == "claude_agent_governed_query"));
        // Codex 0.179: the top-level openai_base_url uses the Responses WebSocket (the proxy refuses it) and no token is written;
        // the plan now writes the custom provider; the file it writes drove the real Codex CLI 0.179.0 over HTTP + SSE with
        // the token header (2026-12-19), so it is ga again
        let c = call("adopter_list", &json!({})).unwrap();
        let codex = c["adopters"].as_array().unwrap().iter().find(|a| a["id"] == "codex").unwrap().clone();
        assert_eq!(codex["status"], "ga");
        let p = plan_of("codex", "proxy", json!({"binaries": {"codex": true}}));
        let e = p["edits"].as_array().unwrap();
        assert!(e.iter().all(|x| x["target"] == "codex_config"));
        assert!(e.iter().any(|x| x["key_path"] == json!(["model_provider"]) && x["value"] == "agentqila"));
        assert!(e.iter().any(|x| x["source"] == "proxy_token" && x["secret"] == true));
        let ver = |obs: Value| call("adopter_verify", &json!({"id": "codex", "mode": "proxy", "applied": true,
            "proxy_url": "http://127.0.0.1:8760", "facts": {"binaries": {"codex": true}, "observed": obs}})).unwrap()["status"].clone();
        assert_eq!(ver(json!({"codex_base_url": "http://127.0.0.1:8760/v1", "codex_has_token": true})), "routed");
        assert_eq!(ver(json!({"codex_base_url": "http://127.0.0.1:8760/v1", "codex_has_token": false})), "not_routed");
    }

    #[test]
    fn a_proxy_plan_points_the_project_providers_at_the_proxy() {
        let v = plan_of("crewai", "proxy", facts_with(&["crewai", "openai"]));
        let e = v["edits"].as_array().unwrap();
        assert!(e.iter().any(|x| x["key"] == "OPENAI_BASE_URL" && x["value"] == "http://127.0.0.1:8760/v1"));
        assert!(e.iter().any(|x| x["key"] == "CC_PROXY_TOKEN" && x["secret"] == true));
        // the program must load .env itself and pass CC_PROXY_TOKEN as the API key: the plan says both
        let notes = v["notes"].as_array().unwrap();
        assert!(notes.iter().any(|n| n == "set_sdk_key_to_proxy_token") && notes.iter().any(|n| n == "load_dotenv_in_program"));
        assert!(!e.iter().any(|x| x["key"] == "ANTHROPIC_BASE_URL"));
        let none = plan_of("crewai", "proxy", facts_with(&["crewai"]));
        assert!(none["notes"].as_array().unwrap().iter().any(|n| n == "no_provider_sdk_detected"));
        assert!(none["edits"].as_array().unwrap().is_empty());
    }

    #[test]
    fn claude_code_plan_is_the_two_settings_edits_and_verify_follows_the_files() {
        let facts = json!({"binaries": {"claude": true}, "files": {}, "observed": {}});
        let v = plan_of("claude-code", "proxy", facts.clone());
        let e = v["edits"].as_array().unwrap();
        assert_eq!(e.len(), 2);
        assert!(e.iter().all(|x| x["target"] == "claude_code_settings"));
        let ver = |obs: Value, applied: bool| {
            call("adopter_verify", &json!({"id": "claude-code", "mode": "proxy", "applied": applied, "proxy_url": "http://127.0.0.1:8760",
                                          "facts": {"binaries": {"claude": true}, "observed": obs}})).unwrap()
        };
        let routed = ver(json!({"claude_base_url": "http://127.0.0.1:8760/", "claude_has_token": true}), true);
        assert_eq!(routed["status"], "routed");
        let gone = ver(json!({"claude_base_url": "", "claude_has_token": false}), true);
        assert_eq!(gone["status"], "not_routed");
        assert!(gone["fix"].as_str().unwrap().contains("aq adopt apply claude-code"));
        assert_eq!(ver(json!({}), false)["status"], "not_applied");
    }

    #[test]
    fn detect_reports_installed_and_missing_modules() {
        let d = call("adopter_detect", &json!({"id": "openai-agents", "facts": facts_with(&["agents"])})).unwrap();
        assert_eq!(d["installed"], false);
        assert_eq!(d["missing"][0], "openai");
        let ok = call("adopter_detect", &json!({"id": "openai-sdk", "facts": facts_with(&["openai"]), "mode": "embedded"})).unwrap();
        assert_eq!(ok["installed"], true);
        assert_eq!(ok["wired"], false);
    }

    /// Every recorded fixture (python/tests/fixtures/adopters/<id>/): the plan the core makes from the scenario's facts is
    /// exactly the recorded `expected_plan.json`.
    #[test]
    fn the_plan_from_each_recorded_fixture_matches_the_recorded_plan() {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../python/tests/fixtures/adopters");
        let mut seen = 0;
        for entry in std::fs::read_dir(&root).expect("fixtures dir") {
            let dir = entry.unwrap().path();
            let Ok(sc) = std::fs::read_to_string(dir.join("scenario.json")) else { continue };
            let sc: Value = serde_json::from_str(&sc).unwrap();
            let want: Value = serde_json::from_str(&std::fs::read_to_string(dir.join("expected_plan.json")).unwrap()).unwrap();
            let on = |names: &Value| -> Map<String, Value> {
                names.as_array().unwrap().iter().map(|n| (n.as_str().unwrap().to_string(), json!(true))).collect()
            };
            let facts = json!({"modules": on(&sc["modules"]), "binaries": on(&sc["binaries"]),
                               "files": {"claude_settings": dir.join("before/home/.claude/settings.json").is_file(),
                                         "codex_config": dir.join("before/home/.codex/config.toml").is_file()},
                               "wsl": false, "observed": {}});
            let id = dir.file_name().unwrap().to_str().unwrap().to_string();
            let mut got = call("adopter_plan", &json!({"id": id, "mode": sc["mode"], "facts": facts,
                                                       "dashboard_url": sc["dashboard_url"], "proxy_url": sc["proxy_url"]})).unwrap();
            assert!(got.get("refused").is_none(), "{id}: {got}");
            got.as_object_mut().unwrap().remove("ok");
            assert_eq!(got, want, "{id}");
            seen += 1;
        }
        assert!(seen >= 1, "no fixtures found under {}", root.display());
    }

    #[test]
    fn vscode_edits_the_documented_custom_endpoint_file_and_skips_what_it_cannot_edit_losslessly() {
        let facts = |state: &str| json!({"binaries": {"code": true}, "files": {}, "observed": {}, "editor_files": {"vscode_models": state}});
        let v = plan_of("vscode", "proxy", facts("ok"));
        let e = &v["edits"][0];
        assert_eq!(e["target"], "vscode_language_models");
        assert_eq!(e["url"], "http://127.0.0.1:8760/v1/chat/completions");
        assert_eq!(e["secret"], true);
        assert_eq!(plan_of("vscode", "proxy", facts("absent"))["edits"].as_array().unwrap().len(), 1);
        for (state, word) in [("jsonc", "comments"), ("locked", "read-only"), ("not_a_list", "list"), ("invalid", "valid JSON")] {
            let r = plan_of("vscode", "proxy", facts(state));
            assert_eq!(r["refused"], "skipped", "{state}");
            assert!(r["reason"].as_str().unwrap().contains(word), "{state}");
        }
        assert_eq!(plan_of("vscode", "embedded", facts("ok"))["refused"], "mode_not_supported");
        assert_eq!(plan_of("vscode", "proxy", json!({"binaries": {}, "files": {}}))["refused"], "not_installed");
        let obs = |url: &str, tok: bool| call("adopter_verify", &json!({"id": "vscode", "mode": "proxy", "applied": true,
            "proxy_url": "http://127.0.0.1:8760", "facts": {"binaries": {"code": true},
            "observed": {"vscode_model_url": url, "vscode_has_token": tok}}})).unwrap()["status"].clone();
        assert_eq!(obs("http://127.0.0.1:8760/v1/chat/completions", true), "routed");
        assert_eq!(obs("", false), "not_routed");
    }

    #[test]
    fn cursor_stays_queued_and_says_why_and_the_list_carries_each_reason() {
        let q = plan_of("cursor", "proxy", json!({"binaries": {"cursor": true}}));
        assert_eq!(q["refused"], "queued");
        assert!(q["reason"].as_str().unwrap().contains("settings UI"));
        let v = call("adopter_list", &json!({})).unwrap();
        let by = |id: &str| v["adopters"].as_array().unwrap().iter().find(|a| a["id"] == id).unwrap().clone();
        assert_eq!(by("vscode")["status"], "preview");
        for id in ["cursor", "vscode", "mcp-clients", "ag2"] {
            assert!(!by(id)["reason"].as_str().unwrap().is_empty(), "{id}");
        }
    }

    #[test]
    fn otel_ingest_points_the_standard_exporter_variables_at_the_dashboard_observe_only() {
        let v = plan_of("otel-ingest", "embedded", facts_with(&["opentelemetry"]));
        let e = v["edits"].as_array().unwrap();
        assert_eq!(e[0]["value"], "http://127.0.0.1:8741");
        // the Python OTLP/HTTP exporter sends protobuf whatever this says; http/json was ignored on a real install
        assert_eq!(e[1]["value"], "http/protobuf");
        assert!(v["notes"].as_array().unwrap().iter().any(|n| n == "otel_genai_spans_only"));
        assert!(e[2]["secret"] == true && e[2]["template"] == "Authorization=Bearer {}");
        assert!(v["notes"].as_array().unwrap().iter().any(|n| n == "otel_observe_only"));
        assert_eq!(plan_of("otel-ingest", "embedded", json!({}))["refused"], "not_installed");
        let ver = |ep: &str, h: &str| call("adopter_verify", &json!({"id": "otel-ingest", "mode": "embedded", "applied": true,
            "dashboard_url": "http://127.0.0.1:8741", "facts": {"modules": {"opentelemetry": true},
            "observed": {"env": {"OTEL_EXPORTER_OTLP_ENDPOINT": ep, "OTEL_EXPORTER_OTLP_HEADERS": h}}}})).unwrap()["status"].clone();
        assert_eq!(ver("http://127.0.0.1:8741/", "<set>"), "routed");
        assert_eq!(ver("", ""), "not_routed");
    }

    #[test]
    fn doctor_merges_a_not_routed_adopter_into_the_verdict() {
        let r = call("adopter_doctor", &json!({"verdict": "ok", "results": [
            {"id": "langchain", "status": "routed", "fix": ""},
            {"id": "codex", "status": "not_routed", "fix": "run it again"}]})).unwrap();
        assert_eq!(r["verdict"], "fail");
        assert_eq!(r["rows"][1]["status"], "not_routed");
        assert_eq!(r["rows"][1]["id"], "adopter:codex");
    }
}
