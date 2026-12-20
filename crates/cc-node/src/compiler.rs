//! Node.js binding of the request body compressor (`cc_compiler::request`, C3 R3 CT21): glue only. The same surface as
//! the Python binding (`crates/cc-python/src/compiler.rs`), so both embedded SDKs forward the same bytes.
use napi::{Error, Result, Status};
use napi_derive::napi;

/// Compresses every compression slot of a request body. `family`: `anthropic` or `openai_chat`; `opts`: JSON `{level,
/// reuse_scope, workspace, model, dict, safety}` (all optional). Answers JSON `{body, slots, changed, tokens_before,
/// tokens_after, error}`; `body` null means forward the original bytes. Throws `bad_family` / `bad_opts`.
#[napi]
pub fn compress_body(family: String, body: String, opts: Option<String>) -> Result<String> {
    cc_compiler::request::compress_body_json(&family, &body, opts.as_deref().unwrap_or(""))
        .map_err(|e| Error::new(Status::InvalidArg, e))
}

/// The compression slots of a request body in the proxy loop's order, with the interceptor's names. Throws
/// `bad_family` / `bad_body`.
#[napi]
pub fn compress_items(family: String, body: String) -> Result<String> {
    cc_compiler::request::items_json(&family, &body).map_err(|e| Error::new(Status::InvalidArg, e))
}
