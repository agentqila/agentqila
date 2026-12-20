//! The conformance suite an extension author runs against their server (`cc ext test`). Pure: [`plan_value`] lists the calls
//! (already signed), [`grade_value`] grades one answer; [`run_suite`] drives both through a caller (a closure in tests,
//! an HTTP client in the CLI). The same cases run in the extensions index CI.
use crate::manifest::CONTRACT;
use crate::remote::{headers_value, path_for, response_value, DEFAULT_TIMEOUT_MS};
use serde_json::{json, Value};

/// One call to make.
#[derive(Debug, Clone)]
pub struct Call {
    /// Case name.
    pub name: &'static str,
    /// `GET` or `POST`.
    pub method: &'static str,
    /// Path under the endpoint.
    pub path: &'static str,
    /// Headers to send (a case may send none or wrong ones on purpose).
    pub headers: Vec<(String, String)>,
    /// Request body ("" for GET).
    pub body: String,
}

/// One answer.
#[derive(Debug, Clone)]
pub struct Reply {
    /// HTTP status (0 = no answer).
    pub status: u64,
    /// Body text.
    pub body: String,
    /// Elapsed milliseconds.
    pub elapsed_ms: u64,
}

fn hdrs(v: Value) -> Vec<(String, String)> {
    v.as_object().map(|o| o.iter().map(|(k, x)| (k.clone(), x.as_str().unwrap_or("").to_string())).collect()).unwrap_or_default()
}

/// The calls for an extension of `kind` (`connector`, `judge`, `enrichment`).
pub fn plan(kind: &str, secret: &str, ext_id: &str, now: u64) -> Vec<Call> {
    let Some(main) = path_for(kind) else { return vec![] };
    let body = |ts: u64, id: &str, contract: u64| {
        json!({"contract": contract, "kind": kind, "call_id": id, "ts": ts, "extension": ext_id, "group": "runs_metadata",
               "data": {"run_id": "conformance-run", "model": "example-model", "input_tokens": 120, "output_tokens": 40, "cost_usd": 0.0012}}).to_string()
    };
    let signed = |ts: u64, id: &str, b: &str| hdrs(headers_value(secret, ts, id, b));
    let valid = body(now, "conf-valid", CONTRACT);
    let mut bad_sig = signed(now, "conf-badsig", &valid);
    for h in bad_sig.iter_mut() {
        if h.0 == "X-CC-Signature" {
            h.1 = format!("v1={}", "0".repeat(64));
        }
    }
    let old = now.saturating_sub(3600);
    let stale_body = body(old, "conf-stale", CONTRACT);
    let broken = "{not json".to_string();
    let wrong = body(now, "conf-contract", 99);
    vec![
        Call { name: "health", method: "GET", path: "/v1/health", headers: signed(now, "conf-health", ""), body: String::new() },
        Call { name: "valid_call", method: "POST", path: main, headers: signed(now, "conf-valid", &valid), body: valid.clone() },
        Call { name: "bad_signature", method: "POST", path: main, headers: bad_sig, body: valid.clone() },
        Call { name: "missing_signature", method: "POST", path: main, headers: vec![], body: valid },
        Call { name: "stale_timestamp", method: "POST", path: main, headers: signed(old, "conf-stale", &stale_body), body: stale_body },
        Call { name: "malformed_json", method: "POST", path: main, headers: signed(now, "conf-broken", &broken), body: broken },
        Call { name: "wrong_contract", method: "POST", path: main, headers: signed(now, "conf-contract", &wrong), body: wrong },
    ]
}

/// The calls as JSON for a host that does the HTTP.
pub fn plan_value(kind: &str, secret: &str, ext_id: &str, now: u64) -> Value {
    json!(plan(kind, secret, ext_id, now).iter().map(|c| json!({"name": c.name, "method": c.method, "path": c.path,
        "headers": c.headers.iter().cloned().collect::<std::collections::BTreeMap<_, _>>(), "body": c.body})).collect::<Vec<_>>())
}

/// Grade one answer: `{ok, detail}`.
pub fn grade_value(kind: &str, ext_id: &str, case: &str, status: u64, body: &str, elapsed_ms: u64, timeout_ms: u64) -> Value {
    let res = |ok: bool, d: &str| json!({"name": case, "ok": ok, "detail": d});
    if status == 0 {
        return res(false, "no answer (connection refused or timed out)");
    }
    match case {
        "health" => {
            let r = response_value("health", status, body, ext_id);
            res(r["ok"] == json!(true), if r["ok"] == json!(true) { "ok" } else { "GET /v1/health must answer 200 {\"ok\": true, \"contract\": 1}" })
        }
        "valid_call" => {
            let r = response_value(kind, status, body, ext_id);
            if r["ok"] != json!(true) {
                let first = r["errors"].get(0).and_then(|e| e["message"].as_str()).unwrap_or("the call was not accepted");
                return res(false, &format!("a correctly signed call must succeed: {first}"));
            }
            if elapsed_ms > timeout_ms {
                return res(false, &format!("answered in {elapsed_ms} ms, over the {timeout_ms} ms timeout"));
            }
            res(true, "ok")
        }
        "bad_signature" | "missing_signature" | "stale_timestamp" => {
            let ok = status == 401 || status == 403;
            res(ok, if ok { "rejected" } else { "must answer 401 or 403 and do no work (the signature or timestamp was invalid)" })
        }
        "malformed_json" => {
            let ok = (400..500).contains(&status);
            res(ok, if ok { "rejected" } else { "must answer a 4xx for a body that is not JSON, never a 5xx or success" })
        }
        "wrong_contract" => {
            let rejected = (400..500).contains(&status);
            let declined = (200..300).contains(&status) && serde_json::from_str::<Value>(body).ok().and_then(|v| v.get("ok").and_then(Value::as_bool)) == Some(false);
            res(rejected || declined, if rejected || declined { "rejected" } else { "an unknown contract version must be refused (4xx, or ok:false)" })
        }
        _ => res(false, "unknown case"),
    }
}

/// Run the whole suite through `caller`: `{ok, passed, failed, results[]}`.
pub fn run_suite(kind: &str, secret: &str, ext_id: &str, now: u64, timeout_ms: u64, caller: &mut dyn FnMut(&Call) -> Reply) -> Value {
    let results: Vec<Value> = plan(kind, secret, ext_id, now).iter().map(|c| {
        let r = caller(c);
        grade_value(kind, ext_id, c.name, r.status, &r.body, r.elapsed_ms, timeout_ms)
    }).collect();
    report_value(&results)
}

/// Summarise graded results.
pub fn report_value(results: &[Value]) -> Value {
    let failed = results.iter().filter(|r| r["ok"] != json!(true)).count();
    json!({"ok": failed == 0 && !results.is_empty(), "passed": results.len() - failed, "failed": failed, "timeout_ms": DEFAULT_TIMEOUT_MS, "results": results})
}
