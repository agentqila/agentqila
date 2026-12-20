//! Node.js binding of the embedded SDK (`cc-embed`): glue only. JSON text and bytes cross the boundary and every
//! decision is made in Rust (`cc_embed::api` for the stateless ops, `cc_embed::json_host` for the runtime and its
//! per-call sequence); `sdk/nodejs/embedded-core.js` turns the text into objects.
//!
//! Fail closed: a panic inside a decision answers `{"ok": false, "error": "engine_error"}`; a call that panicked is
//! poisoned and answers it for every later method. A runtime that cannot start throws an Error whose message is the
//! error answer (JSON text).
use cc_embed::json_host::{JsonCall, JsonRuntime, Out, ENGINE_ERROR};
use cc_embed::stream_guard::StreamGuard as CoreStreamGuard;
use cc_safety::moderation::{Category, Moderator, ReplyModerator};
use cc_safety::restore::Restorer;
use std::collections::HashMap;
use cc_embed::runtime::Turns;
use napi::bindgen_prelude::Buffer;
use napi::{Error, Result, Status};
use napi_derive::napi;
use std::panic::{catch_unwind, AssertUnwindSafe};

/// The contract versions this core answers (`cc_embed::api::SUPPORTED_CONTRACTS`), e.g. `[1]`.
#[napi]
pub fn embed_contracts() -> Vec<u32> {
    cc_embed::api::SUPPORTED_CONTRACTS.iter().map(|&v| u32::from(v)).collect()
}

/// One stateless request (`cc_embed::api::handle`): bundle, ingest and lease ops. A JSON response string.
#[napi]
pub fn embed_handle(request: String) -> String {
    catch_unwind(AssertUnwindSafe(|| cc_embed::api::handle(&request))).unwrap_or_else(|_| ENGINE_ERROR.to_string())
}

/// The egress tripwire's decision (`cc_embed::egress::decide`): `not_provider`, `governed`, `record` or `block`.
/// A panic blocks (the same answer as the Python binding).
#[napi]
pub fn embed_egress_decide(host: String, governed: bool, strict: bool, extra: Vec<String>) -> String {
    catch_unwind(|| cc_embed::egress::decide(&host, governed, strict, &extra).as_str().to_string())
        .unwrap_or_else(|_| "block".to_string())
}

/// The content-free label of a recorded bypass (`cc_embed::egress::bypass_label`).
#[napi]
pub fn embed_egress_label(host: String, path: String, framework: String) -> String {
    catch_unwind(|| cc_embed::egress::bypass_label(&host, &path, &framework))
        .unwrap_or_else(|_| "bypass:unknown".to_string())
}

fn raise(answer: String) -> Error {
    Error::new(Status::InvalidArg, answer)
}

/// A call's answer: JSON text, and the body bytes when the runtime changed them (undefined: unchanged).
#[napi(object)]
pub struct EmbedOut {
    /// The answer JSON.
    pub meta: String,
    /// The changed body.
    pub body: Option<Buffer>,
}

fn out(o: Out) -> EmbedOut {
    EmbedOut { meta: o.meta, body: o.body.map(Buffer::from) }
}

/// A host runtime's turn book (`cc_embed::runtime::Turns`): pass it to every bundle runtime the host opens, so a run's
/// turn count survives bundle refreshes and person switches. Dropped with its last holder.
#[napi(js_name = "EmbedTurns")]
pub struct NodeEmbedTurns {
    inner: Turns,
}

#[napi]
impl NodeEmbedTurns {
    #[napi(constructor)]
    pub fn new(cap: Option<u32>) -> Self {
        Self { inner: Turns::new(cap.map_or(10_000, |c| c.max(1) as usize)) }
    }
}

/// The embedded runtime of one bundle (`cc_embed::json_host::JsonRuntime`).
// the Rust names equal the JS names: napi-rs v2 may register a class by its impl block (Rust name) first
#[napi(js_name = "EmbedRuntime")]
pub struct EmbedRuntime {
    inner: JsonRuntime,
    ttl_s: Option<u32>,
}

#[napi]
impl EmbedRuntime {
    /// From a verified bundle's canonical payload text, a config JSON and the current lease JSON (or undefined).
    #[napi(constructor)]
    pub fn new(payload: String, config: String, lease: Option<String>, turns: Option<&NodeEmbedTurns>) -> Result<Self> {
        JsonRuntime::from_payload(&payload, &config, lease.as_deref(), turns.map(|t| &t.inner)).map(|inner| Self { inner, ttl_s: None }).map_err(raise)
    }

    /// Verify a bundle token (`{token, keys, iss, aud, now_server?}` JSON) and start from it; `ttlS()` is its lifetime.
    #[napi(factory)]
    pub fn open(request: String, config: String, lease: Option<String>, turns: Option<&NodeEmbedTurns>) -> Result<Self> {
        JsonRuntime::open(&request, &config, lease.as_deref(), turns.map(|t| &t.inner))
            .map(|(inner, ttl)| Self { inner, ttl_s: Some(u32::try_from(ttl).unwrap_or(u32::MAX)) })
            .map_err(raise)
    }

    /// The verified token's lifetime in seconds (undefined when built from a payload).
    #[napi]
    pub fn ttl_s(&self) -> Option<u32> {
        self.ttl_s
    }

    /// A summary of the bundle's facts (JSON).
    #[napi]
    pub fn facts(&self) -> String {
        self.inner.facts()
    }

    /// Replace the lease (undefined: none). A JSON answer.
    #[napi]
    pub fn set_lease(&self, lease: Option<String>) -> String {
        self.inner.set_lease(lease.as_deref())
    }

    /// Take over `other`'s lease (a newer bundle replacing `other`; one book, its debits carried over). A JSON answer.
    #[napi]
    pub fn adopt_lease(&self, other: &EmbedRuntime) -> String {
        self.inner.adopt_lease(&other.inner)
    }

    /// The lease's verdict at `now` without spending (JSON).
    #[napi]
    pub fn lease_status(&self, now: f64) -> String {
        self.inner.lease_status(now)
    }

    /// The verdict for running one tool now, from this bundle (JSON: `outcome`, `reason`, `records`). No lease needed.
    #[napi]
    pub fn tool_execute(&self, request_id: String, now: f64, key: String, run_id: Option<String>, server: Option<String>, agent: Option<String>) -> String {
        self.inner.tool_execute_as(&request_id, now, run_id.as_deref(), &key, server.as_deref(), agent.as_deref())
    }

    /// A framework thread id's conversation id under this runtime's vault key (JSON: `conversation`).
    #[napi]
    pub fn conversation_id(&self, framework: String, thread: String) -> String {
        self.inner.conversation_id(&framework, &thread)
    }

    /// A new call (throws the error answer for a bad request id).
    #[napi]
    pub fn call(&self, request_id: String, now: f64, run_id: Option<String>) -> Result<EmbedCall> {
        self.inner.call(&request_id, now, run_id.as_deref()).map(|inner| EmbedCall { inner }).map_err(raise)
    }
}

/// One call's per-call sequence (`pre -> admit -> reply | event.. finish -> usage -> close`).
// The Rust name is the JS name: an impl without a constructor registers under the Rust name, so a different
// `js_name` on the struct could lose to it (napi-derive registration order) and export the class as the Rust name.
#[napi]
pub struct EmbedCall {
    inner: JsonCall,
}

#[napi]
impl EmbedCall {
    /// Not constructible from JS: `EmbedRuntime.call` makes one (napi-rs registers a class only when it has a constructor).
    #[napi(constructor)]
    pub fn new() -> Result<Self> {
        Err(Error::new(Status::GenericFailure, "EmbedCall is made by EmbedRuntime.call"))
    }

    /// The run's client: an explicit `client` wins over the wrapping adapter's id (validated in Rust; invalid is empty).
    #[napi]
    pub fn set_client(&mut self, client: Option<String>, adapter: Option<String>) {
        self.inner.set_client(client.as_deref(), adapter.as_deref())
    }

    /// What the host's body compressor did (its JSON answer): one trace step per compression stage and the totals.
    #[napi]
    pub fn note_compression(&mut self, stats: String) {
        self.inner.note_compression(&stats)
    }

    /// Attribution, provider policy, tool filter, budget, moderation and the vault. `headers` is a JSON list of
    /// `[name, value]`.
    #[napi]
    pub fn pre(&mut self, path: String, headers: String, body: Buffer) -> EmbedOut {
        out(self.inner.pre(&path, &headers, &body))
    }

    /// The guard, after the host's compression.
    #[napi]
    pub fn admit(&mut self, body: Buffer) -> EmbedOut {
        out(self.inner.admit(&body))
    }

    /// A whole provider reply.
    #[napi]
    pub fn reply(&mut self, status: u32, body: Buffer) -> EmbedOut {
        match u16::try_from(status) {
            Ok(s) => out(self.inner.reply(s, &body)),
            Err(_) => EmbedOut { meta: r#"{"ok":false,"error":"invalid_request"}"#.to_string(), body: None },
        }
    }

    /// One provider SSE frame; the frames to send on (JSON).
    #[napi]
    pub fn event(&mut self, event: Option<String>, data: String) -> String {
        self.inner.event(event.as_deref(), &data)
    }

    /// The end of a stream; the frames still held (JSON).
    #[napi]
    pub fn finish(&mut self) -> String {
        self.inner.finish()
    }

    /// CT13: the frames that end an OpenAI chat stream the host could not run through `event` (JSON); answered even
    /// after a panic poisoned the call.
    #[napi]
    pub fn abort(&mut self) -> String {
        self.inner.abort()
    }

    /// The host's usage report (JSON); the provider's own figure takes precedence.
    #[napi]
    pub fn usage(&mut self, usage: String, now: f64) -> String {
        self.inner.usage(&usage, now)
    }

    /// The decision summary, the content-free records and the steps (JSON).
    #[napi]
    pub fn close(&mut self) -> String {
        self.inner.close()
    }
}

fn categories(v: Option<&serde_json::Value>) -> Result<Vec<Category>> {
    v.and_then(serde_json::Value::as_array)
        .map(|a| a.iter().map(|c| c.as_str().and_then(Category::parse).ok_or_else(|| raise("bad_moderation".into()))).collect())
        .unwrap_or_else(|| Ok(vec![]))
}

/// The OpenAI chat stream observer for a host that runs its own pipeline (`cc_embed::stream_guard::StreamGuard`,
/// C3 R3 CT11-CT13). Glue only. Any failure throws `stream_guard_error`; the host then calls `abort()`.
#[napi(js_name = "StreamGuard")]
pub struct StreamGuard {
    inner: CoreStreamGuard,
    moderation: Option<ReplyModerator>,
}

fn guarded(f: impl FnOnce() -> Vec<String>) -> Result<Vec<String>> {
    catch_unwind(AssertUnwindSafe(f)).map_err(|_| Error::new(Status::GenericFailure, "stream_guard_error"))
}

#[napi]
impl StreamGuard {
    /// `family`: `openai_chat` or `openai_responses` (C3 R4 RA22-RA27); `onSecrets`: the request's secrets action (undefined: block); `moderation`:
    /// `{"redact": [..], "block": [..]}` JSON (undefined: off); `vaultPairs`: `[[token, value], ..]` JSON of the
    /// request vault (undefined: nothing to restore).
    #[napi(constructor)]
    pub fn new(family: String, on_secrets: Option<String>, moderation: Option<String>, vault_pairs: Option<String>,
               redact_pii: Option<bool>) -> Result<Self> {
        let moderation = match moderation {
            Some(m) => {
                let v: serde_json::Value = serde_json::from_str(&m).map_err(|_| raise("bad_moderation".into()))?;
                Some(ReplyModerator::new(categories(v.get("redact"))?, categories(v.get("block"))?))
            }
            None => None,
        };
        let restorers = match vault_pairs {
            Some(p) => {
                let pairs: Vec<(String, String)> = serde_json::from_str(&p).map_err(|_| raise("bad_vault".into()))?;
                let map: HashMap<String, String> = pairs.into_iter().collect();
                if map.is_empty() {
                    None
                } else {
                    let plain = Restorer::new(&map, false).map_err(|_| raise("bad_vault".into()))?;
                    let json = Restorer::new(&map, true).map_err(|_| raise("bad_vault".into()))?;
                    Some((plain, json))
                }
            }
            None => None,
        };
        let inner = CoreStreamGuard::new(&family, on_secrets.as_deref(), redact_pii.unwrap_or(false), Moderator::builtin(), restorers)
            .map_err(|e| raise(e.to_string()))?;
        Ok(Self { inner, moderation })
    }

    /// One `data:` payload: the payloads to send instead (`[data]`: the frame unchanged).
    #[napi]
    pub fn feed(&mut self, data: String) -> Result<Vec<String>> {
        let (g, m) = (&mut self.inner, self.moderation.as_mut());
        guarded(move || g.feed(&data, m))
    }

    /// The end of the stream: the payloads still held.
    #[napi]
    pub fn finish(&mut self) -> Result<Vec<String>> {
        let (g, m) = (&mut self.inner, self.moderation.as_mut());
        guarded(move || g.finish(m))
    }

    /// The payloads that end the stream (the marker for every open choice, finish "stop", `[DONE]`).
    #[napi]
    pub fn abort(&mut self) -> Result<Vec<String>> {
        let g = &mut self.inner;
        guarded(move || g.abort())
    }

    /// `{scans, blocked, warned, error, moderation_blocked, restored, unresolved, blocks}` (JSON).
    #[napi]
    pub fn stats(&self) -> String {
        self.inner.stats().to_string()
    }
}
