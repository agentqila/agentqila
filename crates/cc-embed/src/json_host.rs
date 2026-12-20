//! The runtime for the bindings: JSON text and bytes in, JSON text and bytes out, so Python and Node only convert
//! types ([`Runtime`] and [`Call`] decide everything).
//!
//! Every answer is `{"ok": true, ...}` or `{"ok": false, "error": "<code>"}`. A panic inside a call answers
//! `engine_error` and poisons that call (every later method answers `engine_error`: a half-run call is never
//! resumed, so nothing is forwarded on its say-so). A bad lease or config never starts a runtime.
use crate::api::facts_value;
use crate::bundle::{self, BundleFacts};
use crate::lease::Lease;
use crate::runtime::{vault_key_from_hex, Admission, Call, CallOptions, Config, Frame, Reply, Runtime, ToolExecute, Turns};
use cc_identity::runtime_sign::{VerifyKey, MAX_KEYS};
use serde::Deserialize;
use serde_json::{json, Value};
use std::panic::{catch_unwind, AssertUnwindSafe};

/// The answer for a binding that failed.
pub const ENGINE_ERROR: &str = r#"{"ok":false,"error":"engine_error"}"#;

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

fn ok(mut v: Value) -> String {
    if let Some(m) = v.as_object_mut() {
        m.insert("ok".into(), Value::Bool(true));
    }
    serde_json::to_string(&v).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

/// A call's answer: JSON text, and the body bytes when the runtime changed them.
#[derive(Debug, Clone, PartialEq)]
pub struct Out {
    /// The answer (`ok`, and `action`, `refuse`, `wait_ms`, `steps` for an admission; `refuse` for a reply).
    pub meta: String,
    /// The bytes to send on (admission) or to the client (reply) in place of the host's own; `None` when unchanged.
    pub body: Option<Vec<u8>>,
}

impl Out {
    fn error(code: &str) -> Out {
        Out { meta: err(code), body: None }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ConfigIn {
    vault_key: String,
    #[serde(default)]
    workspace_name: Option<String>,
    #[serde(default)]
    lexicon: Option<String>,
    #[serde(default)]
    max_tracked: Option<usize>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct KeyIn {
    kid: String,
    public: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct OpenIn {
    token: String,
    keys: Vec<KeyIn>,
    iss: String,
    aud: Vec<String>,
    #[serde(default)]
    now_server: Option<i64>,
}

fn config(json: &str) -> Result<Config, &'static str> {
    let c: ConfigIn = serde_json::from_str(json).map_err(|_| "invalid_config")?;
    let mut cfg = Config::new(vault_key_from_hex(&c.vault_key)?);
    cfg.workspace_name = c.workspace_name;
    cfg.lexicon = c.lexicon;
    if let Some(m) = c.max_tracked {
        cfg.max_tracked = m;
    }
    Ok(cfg)
}

fn lease(json: Option<&str>) -> Result<Option<Lease>, &'static str> {
    match json {
        None => Ok(None),
        Some(t) => serde_json::from_str::<Option<Lease>>(t).map_err(|_| "invalid_lease"),
    }
}

/// Why a runtime did not start: `{"ok": false, "error" | "refuse": code}`, as text.
pub type Failure = String;

fn shield<T>(f: impl FnOnce() -> T) -> Option<T> {
    catch_unwind(AssertUnwindSafe(f)).ok()
}

/// A [`Runtime`] behind JSON text.
#[derive(Clone)]
pub struct JsonRuntime {
    rt: Runtime,
    facts: Value,
}

impl JsonRuntime {
    /// A runtime from a verified bundle's canonical payload text, a config (`{vault_key (64 hex), workspace_name?,
    /// lexicon?, max_tracked?}`) and the current lease (`None`: no lease). The payload must already be verified
    /// (use [`JsonRuntime::open`] for a token). Failure: the error answer (`invalid_bundle`, `unsupported_contract`,
    /// `invalid_config`, `invalid_key`, `invalid_lease`, `invalid_lexicon`).
    pub fn from_payload(payload: &str, config_json: &str, lease_json: Option<&str>, turns: Option<&Turns>) -> Result<JsonRuntime, Failure> {
        shield(|| {
            let facts = bundle::parse(payload).map_err(err)?;
            Self::start(facts, config_json, lease_json, turns)
        })
        .unwrap_or_else(|| Err(ENGINE_ERROR.to_string()))
    }

    /// Verify a bundle token and start a runtime from it. `request` is `{token, keys: [{kid, public}], iss, aud,
    /// now_server?}`. Returns the runtime and the bundle's `ttl_s`. Failure: `{"ok": false, "refuse": code}` for a
    /// token that does not verify, else an error answer as in [`JsonRuntime::from_payload`] (and `invalid_request`,
    /// `invalid_key`).
    pub fn open(request: &str, config_json: &str, lease_json: Option<&str>, turns: Option<&Turns>) -> Result<(JsonRuntime, u64), Failure> {
        shield(|| {
            let r: OpenIn = serde_json::from_str(request).map_err(|_| err("invalid_request"))?;
            if r.keys.is_empty() || r.keys.len() > MAX_KEYS {
                return Err(err("invalid_request"));
            }
            let mut keys = Vec::with_capacity(r.keys.len());
            for k in &r.keys {
                keys.push(VerifyKey::from_b64(&k.kid, &k.public).ok_or_else(|| err("invalid_key"))?);
            }
            let (facts, ttl_s) = bundle::open(&r.token, &keys, &r.iss, &r.aud, r.now_server)
                .map_err(|c| json!({"ok": false, "refuse": c}).to_string())?;
            Ok((Self::start(facts, config_json, lease_json, turns)?, ttl_s))
        })
        .unwrap_or_else(|| Err(ENGINE_ERROR.to_string()))
    }

    fn start(facts: BundleFacts, config_json: &str, lease_json: Option<&str>, turns: Option<&Turns>) -> Result<JsonRuntime, Failure> {
        let mut cfg = config(config_json).map_err(err)?;
        cfg.turns = turns.cloned();
        let lease = lease(lease_json).map_err(err)?;
        let summary = facts_value(&facts);
        let rt = Runtime::new(facts, lease, cfg).map_err(err)?;
        Ok(JsonRuntime { rt, facts: summary })
    }

    /// A summary of the bundle's facts (`{"ok": true, "facts"}`; no tool digests, no rule text).
    pub fn facts(&self) -> String {
        ok(json!({"facts": self.facts}))
    }

    /// Replace the lease (`None`: it expired and could not be renewed). `{"ok": true}` or `invalid_lease`.
    pub fn set_lease(&self, lease_json: Option<&str>) -> String {
        shield(|| match lease(lease_json).and_then(|l| self.rt.set_lease(l)) {
            Ok(()) => ok(json!({})),
            Err(c) => err(c),
        })
        .unwrap_or_else(|| ENGINE_ERROR.to_string())
    }

    /// Take over `other`'s lease (a newer bundle replacing `other`, the same lease): one book, its debits carried over
    /// ([`Runtime::adopt_lease`]). `{"ok": true}` or `invalid_lease` (another workspace).
    pub fn adopt_lease(&self, other: &JsonRuntime) -> String {
        shield(|| match self.rt.adopt_lease(&other.rt) {
            Ok(()) => ok(json!({})),
            Err(c) => err(c),
        })
        .unwrap_or_else(|| ENGINE_ERROR.to_string())
    }

    /// The lease's verdict at `now` without spending: `{"ok": true, "verdict"}` (null without a lease).
    pub fn lease_status(&self, now: f64) -> String {
        if !now.is_finite() {
            return err("invalid_request");
        }
        shield(|| ok(json!({"verdict": self.rt.lease_status(now)}))).unwrap_or_else(|| ENGINE_ERROR.to_string())
    }

    /// [`Runtime::tool_execute`]: the verdict for running one tool now, from this runtime's bundle.
    /// `{"ok": true, "outcome": "allowed" | "withheld", "reason", "records"}` or `invalid_request`.
    pub fn tool_execute(&self, request_id: &str, now: f64, run_id: Option<&str>, key: &str, server: Option<&str>) -> String {
        self.tool_execute_as(request_id, now, run_id, key, server, None)
    }

    /// [`Self::tool_execute`] for one registered agent (its use-list narrowing in the bundle applies).
    pub fn tool_execute_as(
        &self,
        request_id: &str,
        now: f64,
        run_id: Option<&str>,
        key: &str,
        server: Option<&str>,
        agent: Option<&str>,
    ) -> String {
        let opts = ToolExecute {
            request_id: request_id.to_string(),
            run_id: run_id.map(str::to_string),
            key: key.to_string(),
            server: server.map(str::to_string),
            now,
            agent: agent.map(str::to_string),
        };
        shield(|| match self.rt.tool_execute(&opts) {
            Ok(x) => ok(json!({"outcome": x.outcome, "reason": x.reason, "records": x.records})),
            Err(c) => err(c),
        })
        .unwrap_or_else(|| ENGINE_ERROR.to_string())
    }

    /// [`Runtime::conversation_id`]: a framework thread id's conversation id under this runtime's vault key.
    /// `{"ok": true, "conversation"}` or `invalid_request`.
    pub fn conversation_id(&self, framework: &str, thread: &str) -> String {
        shield(|| match self.rt.conversation_id(framework, thread) {
            Ok(c) => ok(json!({"conversation": c})),
            Err(c) => err(c),
        })
        .unwrap_or_else(|| ENGINE_ERROR.to_string())
    }

    /// A new call. Failure: `invalid_request` (a request or run id that is not an id, a time that is not finite).
    pub fn call(&self, request_id: &str, now: f64, run_id: Option<&str>) -> Result<JsonCall, Failure> {
        let opts = CallOptions { request_id: request_id.to_string(), now, run_id: run_id.map(str::to_string) };
        match shield(|| self.rt.call(opts)) {
            Some(Ok(call)) => Ok(JsonCall { call: Some(call), hint: None }),
            Some(Err(c)) => Err(err(c)),
            None => Err(ENGINE_ERROR.to_string()),
        }
    }
}

/// A [`Call`] behind JSON text.
pub struct JsonCall {
    /// `None` once a panic poisoned it.
    call: Option<Call>,
    /// What an OpenAI chat or Responses stream needs to end after its last frame: what [`JsonCall::abort`] ends when
    /// a panic poisoned the call (CT13 / RA27).
    hint: Option<crate::runtime::stream::Hint>,
}

fn headers_of(json: &str) -> Option<Vec<(String, String)>> {
    let v: Value = serde_json::from_str(json).ok()?;
    v.as_array()?
        .iter()
        .map(|h| match h.as_array()?.as_slice() {
            [k, v] => Some((k.as_str()?.to_string(), v.as_str()?.to_string())),
            _ => None,
        })
        .collect()
}

fn admission(a: Admission) -> Out {
    let mut v = serde_json::to_value(&a).unwrap_or(Value::Null);
    if let Some(m) = v.as_object_mut() {
        m.remove("body");
    }
    Out { meta: ok(v), body: a.body }
}

fn reply(r: Reply) -> Out {
    Out { meta: ok(json!({"refuse": r.refuse})), body: r.body }
}

fn frames(fs: Vec<Frame>) -> String {
    ok(json!({"frames": fs}))
}

impl JsonCall {
    /// Run `f` on the call; a panic poisons it.
    fn run<T>(&mut self, f: impl FnOnce(&mut Call) -> Result<T, &'static str>) -> Result<T, &'static str> {
        let Some(call) = self.call.as_mut() else { return Err("engine_error") };
        match catch_unwind(AssertUnwindSafe(|| f(call))) {
            Ok(r) => r,
            Err(_) => {
                self.call = None;
                Err("engine_error")
            }
        }
    }

    /// [`Call::set_client`]: the run's client from a `client` argument or the wrapping adapter's id. Never fails (a
    /// poisoned call is left as it is).
    pub fn set_client(&mut self, explicit: Option<&str>, adapter: Option<&str>) {
        if let Some(c) = self.call.as_mut() {
            c.set_client(explicit, adapter);
        }
    }

    /// [`Call::set_framework`]: the agent framework that produced the run. Never fails.
    pub fn set_framework(&mut self, framework: Option<&str>) {
        if let Some(c) = self.call.as_mut() {
            c.set_framework(framework);
        }
    }

    /// [`Call::note_compression`]: the host compressor's answer (`compress_body`'s JSON). Never fails: an unreadable
    /// answer or a poisoned call notes nothing.
    pub fn note_compression(&mut self, stats_json: &str) {
        if let (Some(c), Ok(v)) = (self.call.as_mut(), serde_json::from_str::<Value>(stats_json)) {
            let _ = catch_unwind(AssertUnwindSafe(|| c.note_compression(&v)));
        }
    }

    /// [`Call::pre`]: `headers_json` is `[[name, value], ...]`.
    pub fn pre(&mut self, path: &str, headers_json: &str, body: &[u8]) -> Out {
        let Some(headers) = headers_of(headers_json) else { return Out::error("invalid_request") };
        self.run(|c| c.pre(path, &headers, body)).map_or_else(Out::error, admission)
    }

    /// [`Call::admit`].
    pub fn admit(&mut self, body: &[u8]) -> Out {
        self.run(|c| c.admit(body)).map_or_else(Out::error, admission)
    }

    /// [`Call::reply`].
    pub fn reply(&mut self, status: u16, body: &[u8]) -> Out {
        self.run(|c| c.reply(status, body)).map_or_else(Out::error, reply)
    }

    /// [`Call::event`]: one provider SSE frame (`event` name or none, `data` text); `{"ok": true, "frames"}`.
    pub fn event(&mut self, event: Option<&str>, data: &str) -> String {
        let f = Frame { event: event.map(str::to_string), data: data.to_string() };
        let out = self.run(|c| c.event(f));
        if let Some(c) = self.call.as_ref() {
            self.hint = c.stream_hint();
        }
        out.map_or_else(err, frames)
    }

    /// [`Call::abort`] (CT13): the frames that end an OpenAI chat stream whose frame the host could not run through
    /// the observer (an error answer, a raised binding): the marker for every open choice, `finish_reason: "stop"`,
    /// `[DONE]`. Answered even when a panic poisoned the call (from the open choices seen before it); `{"ok": true,
    /// "frames": []}` for an Anthropic stream or a second call.
    pub fn abort(&mut self) -> String {
        let hint = self.hint.take();
        if self.call.is_some() {
            if let Ok(fs) = self.run(Call::abort) {
                return frames(fs);
            }
        }
        let fs = hint.map(|h| Call::abort_frames(&h)).unwrap_or_default();
        frames(fs)
    }

    /// [`Call::finish`]: the frames still held at the end of the stream.
    pub fn finish(&mut self) -> String {
        self.run(Call::finish).map_or_else(err, frames)
    }

    /// [`Call::usage`]: `usage_json` is the provider's usage object; `{"ok": true, "debit_micros", "verdict", "recorded"}`.
    pub fn usage(&mut self, usage_json: &str, now: f64) -> String {
        let Ok(u) = serde_json::from_str::<Value>(usage_json) else { return err("invalid_request") };
        self.run(|c| c.usage(&u, now)).map_or_else(err, |a| ok(serde_json::to_value(&a).unwrap_or(Value::Null)))
    }

    /// [`Call::close`]: `{"ok": true, "decision_summary", "records", "steps"}`.
    pub fn close(&mut self) -> String {
        self.run(Call::close).map_or_else(err, |c| ok(serde_json::to_value(&c).unwrap_or(Value::Null)))
    }
}
