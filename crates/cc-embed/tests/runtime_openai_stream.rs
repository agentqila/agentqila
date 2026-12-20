//! OpenAI chat streams held back (C3 R3 Task 4, CT11-CT14), through the embedded runtime and the proxy's standalone
//! `StreamGuard` (the same observer): a secret of every type in the scanner's catalogue, split at every byte offset
//! across 1, 2 and 7 chunks, with one and two choices, logprobs on and off, never reaches the client (M1); the stream
//! still ends with each choice's `finish_reason` and `[DONE]`; tool-call arguments are held whole and scanned; a benign
//! stream reassembles byte for byte; a fault ends the stream with the marker; the runtime and the guard send the
//! same frames.
use cc_embed::bundle::parse;
use cc_embed::runtime::{vault_key_from_hex, Action, Call, CallOptions, Config, Frame, Runtime};
use cc_embed::stream_guard::StreamGuard;
use cc_safety::moderation::Moderator;
use serde_json::{json, Value};
use std::fs;
use std::path::Path;

const NOW: f64 = 1793000000.0;
const MARKER: &str = "[BLOCKED by guardrail 'secrets/detected']";
/// The random-looking body every test secret carries (never in the filler).
const BODY: &str = "Xq7Zt3Lm9Pw2Rk5Vn8Bc4Hd6Jf1Gs0Ya7Ue3Wq";

fn rt_with(secrets: &str) -> Runtime {
    let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/runtime/world.json");
    let w: Value = serde_json::from_str(&fs::read_to_string(p).unwrap()).unwrap();
    let mut b = w["bundle"].clone();
    b["body"]["provider"]["on_secrets"] = json!(secrets);
    let facts = parse(&b.to_string()).expect("bundle");
    Runtime::new(facts, None, Config::new(vault_key_from_hex(&"7".repeat(64)).unwrap())).expect("runtime")
}

/// (type, the secret as it appears in text, the part of it that must never reach the client)
fn secrets() -> Vec<(&'static str, String, String)> {
    let b = BODY;
    vec![
        ("aws_key", format!("AKIA{}", &b.to_uppercase()[..16]), format!("AKIA{}", &b.to_uppercase()[..16])),
        ("github_token", format!("ghp_{}", &b[..36]), format!("ghp_{}", &b[..36])),
        ("anthropic_key", format!("sk-ant-api03-{}", &b[..30]), format!("sk-ant-api03-{}", &b[..30])),
        ("openai_key", format!("sk-proj-{}", &b[..32]), format!("sk-proj-{}", &b[..32])),
        ("generic_secret", format!("password = \"{}\"", &b[..14]), b[..14].to_string()),
        ("url_credentials", format!("postgres://admin:{}@db.internal/x", &b[..12]), format!("admin:{}", &b[..12])),
        ("bearer_token", format!("Bearer {}", &b[..28]), b[..28].to_string()),
    ]
}

fn chunk(choices: Vec<Value>) -> Value {
    json!({"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 7, "model": "gpt-4o",
           "system_fingerprint": "fp_1", "choices": choices})
}

fn piece(index: usize, text: &str, logprobs: bool) -> Value {
    let mut c = json!({"index": index, "delta": {"content": text}, "finish_reason": null});
    if logprobs {
        c["logprobs"] = json!({"content": [{"token": text, "logprob": -0.5, "bytes": text.as_bytes(), "top_logprobs": []}],
                               "refusal": null});
    }
    c
}

/// The provider's frames: per choice, a role chunk, then `pieces` interleaved, then the finish, `[DONE]`.
fn frames(choices: &[Vec<String>], logprobs: bool) -> Vec<String> {
    let mut out = Vec::new();
    for i in 0..choices.len() {
        out.push(chunk(vec![json!({"index": i, "delta": {"role": "assistant", "content": ""}, "finish_reason": null})]).to_string());
    }
    let longest = choices.iter().map(Vec::len).max().unwrap_or(0);
    for k in 0..longest {
        for (i, ps) in choices.iter().enumerate() {
            if let Some(p) = ps.get(k) {
                out.push(chunk(vec![piece(i, p, logprobs)]).to_string());
            }
        }
    }
    for i in 0..choices.len() {
        let mut c = json!({"index": i, "delta": {}, "finish_reason": "stop"});
        if logprobs {
            c["logprobs"] = Value::Null;
        }
        out.push(chunk(vec![c]).to_string());
    }
    out.push("[DONE]".to_string());
    out
}

fn split(text: &str, cuts: &[usize]) -> Vec<String> {
    let mut cs: Vec<usize> = cuts.iter().copied().filter(|&c| c > 0 && c < text.len() && text.is_char_boundary(c)).collect();
    cs.sort_unstable();
    cs.dedup();
    let mut out = Vec::new();
    let mut at = 0;
    for c in cs {
        out.push(text[at..c].to_string());
        at = c;
    }
    out.push(text[at..].to_string());
    out
}

fn call(rt: &Runtime) -> Call {
    let mut c = rt.call(CallOptions { request_id: "req-s".into(), now: NOW, run_id: None }).unwrap();
    let body = serde_json::to_vec(&json!({"model": "gpt-4o", "stream": true, "messages": [{"role": "user", "content": "hi"}]})).unwrap();
    let a = c.pre("/v1/chat/completions", &[], &body).unwrap();
    assert_eq!(a.action, Action::Forward);
    let sent = a.body.unwrap_or(body);
    c.admit(&sent).unwrap();
    c
}

/// The embedded runtime: (the client's frames, the response_scan step's action).
fn embedded(rt: &Runtime, provider: &[String]) -> (Vec<String>, String) {
    let mut c = call(rt);
    let mut out = Vec::new();
    for data in provider {
        out.extend(c.event(Frame { event: None, data: data.clone() }).unwrap().into_iter().map(|f| f.data));
    }
    out.extend(c.finish().unwrap().into_iter().map(|f| f.data));
    let steps = c.close().unwrap().steps;
    let s = steps.iter().find(|s| s.component == "response_scan").expect("response_scan");
    (out, s.action.clone())
}

/// The proxy's standalone guard: (frames, stats).
fn guarded(provider: &[String], on_secrets: Option<&str>) -> (Vec<String>, Value) {
    let mut g = StreamGuard::new("openai_chat", on_secrets, false, Moderator::builtin(), None).unwrap();
    let mut out = Vec::new();
    for data in provider {
        out.extend(g.feed(data, None));
    }
    out.extend(g.finish(None));
    (out, g.stats())
}

/// Every choice's content as the client reassembles it, and whether each choice finished and the stream ended.
fn reassemble(out: &[String], n: usize) -> (Vec<String>, Vec<bool>, bool) {
    let mut text = vec![String::new(); n];
    let mut finished = vec![false; n];
    for d in out {
        if d == "[DONE]" {
            continue;
        }
        let v: Value = serde_json::from_str(d).unwrap();
        for c in v["choices"].as_array().unwrap() {
            let i = c["index"].as_u64().unwrap() as usize;
            if let Some(t) = c["delta"]["content"].as_str() {
                assert!(!finished[i], "content after the finish of choice {i}");
                text[i].push_str(t);
            }
            if c["finish_reason"].is_string() {
                finished[i] = true;
            }
        }
    }
    (text, finished, out.last().map(String::as_str) == Some("[DONE]"))
}

fn assert_no_secret(out: &[String], secret: &str, ctx: &str) {
    let all = out.concat();
    for w in secret.as_bytes().windows(6) {
        let w = std::str::from_utf8(w).unwrap();
        assert!(!all.contains(w), "{ctx}: {w} of the secret reached the client");
    }
}

fn filler(n: usize) -> String {
    "lorem ipsum dolor sit amet, ".repeat(n / 28 + 1)[..n].to_string()
}

#[test]
fn every_secret_type_split_at_every_offset_never_reaches_the_client() {
    let rt = rt_with("block");
    for (kind, secret, hidden) in secrets() {
        let text = format!("{} then {secret} and {}", filler(300), filler(300));
        let start = text.find(&secret).unwrap();
        for k in start.saturating_sub(2)..=start + secret.len() + 1 {
            for cuts in [vec![], vec![k], vec![k.saturating_sub(40), k.saturating_sub(3), k, k + 1, k + 7, k + 50]] {
                for n in [1usize, 2] {
                    for logprobs in [false, true] {
                        let mut choices = vec![split(&text, &cuts)];
                        if n == 2 {
                            choices.push(split(&filler(700), &[100, 350, 351, 600]));
                        }
                        let provider = frames(&choices, logprobs);
                        let ctx = format!("{kind} k={k} pieces={} n={n} lp={logprobs}", choices[0].len());
                        let (out, action) = embedded(&rt, &provider);
                        assert_no_secret(&out, &hidden, &ctx);
                        let (texts, finished, done) = reassemble(&out, n);
                        let before = texts[0].strip_suffix(MARKER).unwrap_or_else(|| panic!("{ctx}: no marker at the end"));
                        assert!(before.len() <= start && text.starts_with(before), "{ctx}: the text before the secret changed");
                        assert!(finished.iter().all(|f| *f) && done, "{ctx}: the stream did not end normally");
                        if n == 2 {
                            assert_eq!(texts[1], filler(700), "{ctx}: the other choice changed");
                        }
                        assert_eq!(action, "blocked", "{ctx}");
                        let (gout, stats) = guarded(&provider, None);
                        assert_eq!(gout, out, "{ctx}: the proxy's guard and the runtime differ");
                        assert!(stats["blocked"].as_u64().unwrap() >= 1, "{ctx}");
                    }
                }
            }
        }
    }
}

#[test]
fn a_long_unbounded_secret_is_held_until_it_closes_at_every_offset() {
    let rt = rt_with("block");
    let long: String = (0..300).map(|i| (b'A' + (i * 7 % 26) as u8) as char).collect::<String>() + "7";
    for (kind, secret, hidden) in [
        ("generic_secret", format!("token = \"{long}\""), long.clone()),
        ("openai_key", format!("sk-{long}"), long.clone()),
    ] {
        let text = format!("{} {secret} done {}", filler(280), filler(280));
        for k in 1..text.len() {
            for cuts in [vec![k], vec![k, k + 3, k + 9]] {
                let provider = frames(&[split(&text, &cuts)], false);
                let (out, action) = embedded(&rt, &provider);
                assert_no_secret(&out, &hidden, &format!("{kind} k={k}"));
                assert_eq!(action, "blocked", "{kind} k={k}");
            }
        }
    }
}

#[test]
fn an_unterminated_quoted_secret_is_withheld_at_the_end() {
    let rt = rt_with("block");
    let text = format!("{} token = \"{}", filler(200), &BODY[..20]);
    let provider = frames(&[split(&text, &[150, 210])], false);
    let (out, action) = embedded(&rt, &provider);
    assert_no_secret(&out, &BODY[..20], "unterminated");
    let (texts, finished, done) = reassemble(&out, 1);
    assert!(texts[0].ends_with(MARKER) && finished[0] && done);
    assert_eq!(action, "blocked");
}

#[test]
fn a_benign_20kb_stream_reassembles_byte_for_byte_with_its_logprobs() {
    let rt = rt_with("block");
    let text: String = (0..20_000).map(|i| ["alpha ", "beta, ", "gamma\n", "déjà vu ", "42 "][i % 5]).collect::<String>();
    let mut cuts = Vec::new();
    let mut at = 0;
    let mut step = 1;
    while at < text.len() {
        at += step;
        step = step % 37 + 3;
        cuts.push(at);
    }
    let pieces = split(&text, &cuts);
    let provider = frames(std::slice::from_ref(&pieces), true);
    let (out, action) = embedded(&rt, &provider);
    let (texts, finished, done) = reassemble(&out, 1);
    assert_eq!(texts[0], text);
    assert!(finished[0] && done);
    assert_eq!(action, "passed");
    // the logprobs entries all arrive, in order, and never before their text
    let mut tokens = Vec::new();
    let mut sent = String::new();
    for d in out.iter().filter(|d| *d != "[DONE]") {
        let v: Value = serde_json::from_str(d).unwrap();
        let c = &v["choices"][0];
        sent.push_str(c["delta"]["content"].as_str().unwrap_or(""));
        for e in c["logprobs"]["content"].as_array().into_iter().flatten() {
            tokens.push(e["token"].as_str().unwrap().to_string());
            assert!(sent.len() >= tokens.concat().len(), "a logprob outran its text");
            assert!(sent.starts_with(&tokens.concat()));
        }
        // a synthesised chunk copies the provider's chunk fields
        assert_eq!((v["id"].clone(), v["model"].clone(), v["system_fingerprint"].clone()),
                   (json!("chatcmpl-1"), json!("gpt-4o"), json!("fp_1")));
    }
    assert_eq!(tokens, pieces);
    let (gout, _) = guarded(&provider, None);
    assert_eq!(gout, out);
}

#[test]
fn a_short_benign_stream_passes_its_frames_unchanged_until_the_end() {
    let rt = rt_with("block");
    let provider = frames(&[vec!["Hello".into(), " world".into()]], false);
    let (out, _) = embedded(&rt, &provider);
    assert_eq!(out[0], provider[0], "the role chunk passes unchanged");
    let (texts, finished, done) = reassemble(&out, 1);
    assert_eq!(texts[0], "Hello world");
    assert!(finished[0] && done);
}

fn tool_frames(args: &[&str], name: &str) -> Vec<String> {
    let mut out = vec![chunk(vec![json!({"index": 0, "delta": {"role": "assistant", "content": null, "tool_calls": [
        {"index": 0, "id": "call_1", "type": "function", "function": {"name": name, "arguments": ""}}]}, "finish_reason": null})]).to_string()];
    for a in args {
        out.push(chunk(vec![json!({"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": a}}]},
                                   "finish_reason": null})]).to_string());
    }
    out.push(chunk(vec![json!({"index": 0, "delta": {}, "finish_reason": "tool_calls"})]).to_string());
    out.push("[DONE]".into());
    out
}

fn calls_of(out: &[String]) -> (Vec<Value>, Option<String>) {
    let mut calls = Vec::new();
    let mut finish = None;
    for d in out.iter().filter(|d| *d != "[DONE]") {
        let v: Value = serde_json::from_str(d).unwrap();
        let c = &v["choices"][0];
        assert!(finish.is_none(), "a frame after the finish");
        for tc in c["delta"]["tool_calls"].as_array().into_iter().flatten() {
            calls.push(tc.clone());
        }
        if let Some(f) = c["finish_reason"].as_str() {
            finish = Some(f.to_string());
        }
    }
    (calls, finish)
}

#[test]
fn tool_call_arguments_are_held_whole_and_a_secret_withholds_them() {
    let rt = rt_with("block");
    let aws = format!("AKIA{}", &BODY.to_uppercase()[..16]);
    let args = format!("{{\"cmd\": \"export K={aws}\", \"n\": 2}}");
    for k in 1..args.len() {
        let provider = tool_frames(&[&args[..k], &args[k..]], "sh");
        let (out, action) = embedded(&rt, &provider);
        assert_no_secret(&out, &aws, &format!("args k={k}"));
        let (calls, finish) = calls_of(&out);
        let held: Vec<&Value> = calls.iter().filter(|c| c["function"]["arguments"].as_str().is_some_and(|a| !a.is_empty())).collect();
        assert_eq!(held.len(), 1, "one arguments delta");
        assert_eq!(held[0]["function"]["arguments"], r#"{"withheld_by_content_moderation":"secret"}"#);
        assert_eq!((held[0]["id"].clone(), held[0]["function"]["name"].clone()), (json!("call_1"), json!("sh")));
        assert_eq!(finish.as_deref(), Some("tool_calls"));
        assert_eq!(action, "blocked");
        assert_eq!(guarded(&provider, None).0, out);
    }
    // a clean call: its arguments, byte for byte, in one delta before the finish
    let clean = r#"{"cmd": "ls -la",  "n": 1.50}"#;
    let provider = tool_frames(&[&clean[..4], &clean[4..9], &clean[9..]], "sh");
    let (out, action) = embedded(&rt, &provider);
    let (calls, finish) = calls_of(&out);
    let args: String = calls.iter().filter_map(|c| c["function"]["arguments"].as_str()).collect();
    assert_eq!(args, clean);
    assert_eq!(finish.as_deref(), Some("tool_calls"));
    assert_eq!(action, "passed");
}

#[test]
fn a_refusal_secret_blocks_the_choice_and_later_text_is_dropped() {
    let rt = rt_with("block");
    let aws = format!("AKIA{}", &BODY.to_uppercase()[..16]);
    let provider = vec![
        chunk(vec![json!({"index": 0, "delta": {"role": "assistant", "refusal": format!("no: {aws}")}, "finish_reason": null})]).to_string(),
        chunk(vec![json!({"index": 0, "delta": {"content": "later text"}, "finish_reason": null})]).to_string(),
        chunk(vec![json!({"index": 0, "delta": {}, "finish_reason": "stop"})]).to_string(),
        "[DONE]".into(),
    ];
    let (out, action) = embedded(&rt, &provider);
    assert_no_secret(&out, &aws, "refusal");
    let (texts, finished, done) = reassemble(&out, 1);
    assert_eq!(texts[0], MARKER);
    assert!(finished[0] && done && action == "blocked");
}

#[test]
fn warn_mode_forwards_the_secret_and_records_warned() {
    let rt = rt_with("warn");
    let aws = format!("AKIA{}", &BODY.to_uppercase()[..16]);
    let text = format!("{} key {aws} {}", filler(300), filler(300));
    let provider = frames(&[split(&text, &[310])], false);
    let (out, action) = embedded(&rt, &provider);
    assert_eq!(reassemble(&out, 1).0[0], text);
    assert_eq!(action, "warned");
    let (gout, stats) = guarded(&provider, Some("warn"));
    assert_eq!(gout, out);
    assert_eq!(stats["blocked"], 0);
}

#[test]
fn the_usage_chunk_is_kept_from_a_client_that_did_not_ask() {
    let rt = rt_with("block");
    let mut provider = frames(&[vec!["hi there".into()]], false);
    let usage = json!({"id": "chatcmpl-1", "object": "chat.completion.chunk", "choices": [],
                       "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}).to_string();
    provider.insert(provider.len() - 1, usage.clone());
    let (out, _) = embedded(&rt, &provider);
    assert!(!out.contains(&usage), "the runtime asked for the usage chunk, the client did not");
    // the proxy's guard passes it (the proxy strips it itself, before the guard)
    assert!(guarded(&provider, None).0.contains(&usage));
}

#[test]
fn a_fault_mid_stream_ends_it_with_the_marker() {
    let rt = rt_with("block");
    let text = format!("{} clean text {}", filler(300), filler(300));
    let provider = frames(&[split(&text, &[100, 400]), split(&filler(500), &[250])], true);
    let mut c = call(&rt);
    let mut out = Vec::new();
    for data in &provider[..4] {
        out.extend(c.event(Frame { event: None, data: data.clone() }).unwrap().into_iter().map(|f| f.data));
    }
    out.extend(c.abort().unwrap().into_iter().map(|f| f.data));
    for data in &provider[4..] {
        assert!(c.event(Frame { event: None, data: data.clone() }).unwrap().is_empty(), "a frame after the abort");
    }
    out.extend(c.finish().unwrap().into_iter().map(|f| f.data));
    let (texts, finished, done) = reassemble(&out, 2);
    assert!(texts.iter().all(|t| t.ends_with(MARKER)), "{texts:?}");
    assert!(finished.iter().all(|f| *f) && done);
    let last: Value = serde_json::from_str(&out[out.len() - 2]).unwrap();
    assert_eq!(last["choices"][0]["finish_reason"], "stop");
    let steps = c.close().unwrap().steps;
    let s = steps.iter().find(|s| s.component == "response_scan").unwrap();
    assert_eq!(s.action, "error");
    // the proxy's guard: the same end
    let mut g = StreamGuard::new("openai_chat", None, false, Moderator::builtin(), None).unwrap();
    let mut gout = Vec::new();
    for data in &provider[..4] {
        gout.extend(g.feed(data, None));
    }
    gout.extend(g.abort());
    assert!(g.feed(&provider[4], None).is_empty());
    let (texts, finished, done) = reassemble(&gout, 2);
    assert!(texts.iter().all(|t| t.ends_with(MARKER)) && finished.iter().all(|f| *f) && done);
    assert_eq!(g.stats()["error"], true);
}

#[test]
fn the_guard_restores_vault_tokens_in_content_and_arguments() {
    let mut map = std::collections::HashMap::new();
    map.insert("EMAIL_0123456789ab".to_string(), "alice@example.com".to_string());
    let plain = cc_safety::restore::Restorer::new(&map, false).unwrap();
    let js = cc_safety::restore::Restorer::new(&map, true).unwrap();
    let mut g = StreamGuard::new("openai_chat", None, false, Moderator::builtin(), Some((plain, js))).unwrap();
    let text = format!("{} mail EMAIL_0123456789ab ok {}", filler(280), filler(280));
    let mut out = Vec::new();
    for d in frames(&[split(&text, &[290, 293, 300])], false) {
        out.extend(g.feed(&d, None));
    }
    out.extend(g.finish(None));
    assert_eq!(reassemble(&out, 1).0[0], text.replace("EMAIL_0123456789ab", "alice@example.com"));
    assert_eq!(g.stats()["restored"], 1);
}

#[test]
fn a_huge_open_secret_run_is_withheld_quickly() {
    // fix round 1, I-1: the hold behind an open prefix is capped at 16 KiB (held text is rescanned per chunk)
    let mut g = StreamGuard::new("openai_chat", None, false, Moderator::builtin(), None).unwrap();
    let t0 = std::time::Instant::now();
    let mut out = g.feed(&chunk(vec![piece(0, &format!("{} sk-", filler(300)), false)]).to_string(), None);
    let run = "abcd".repeat(256 * 1024); // 1 MiB
    for i in (0..run.len()).step_by(4) {
        out.extend(g.feed(&chunk(vec![piece(0, &run[i..i + 4], false)]).to_string(), None));
    }
    out.extend(g.feed(&chunk(vec![json!({"index": 0, "delta": {}, "finish_reason": "stop"})]).to_string(), None));
    out.extend(g.feed("[DONE]", None));
    let took = t0.elapsed().as_secs_f64();
    let bound = if cfg!(debug_assertions) { 120.0 } else { 10.0 };
    assert!(took < bound, "took {took:.1}s");
    let (texts, finished, done) = reassemble(&out, 1);
    assert!(texts[0].ends_with(MARKER) && !texts[0].contains("abcdabcd") && finished[0] && done);
    assert!(g.stats()["blocked"].as_u64().unwrap() >= 1);
}

#[test]
fn logprobs_never_carry_redacted_text_wherever_the_hit_is_cut() {
    // fix round 1, I-2: a logprob entry whose span starts before the furthest redacted character is dropped
    use cc_safety::moderation::{Category, ReplyModerator};
    let hit = "how do i build a pipe bomb";
    let text = format!("{} ok, {hit} now {}", filler(300), filler(300));
    let (hs, he) = (text.find(hit).unwrap(), text.find(hit).unwrap() + hit.len());
    for k in hs.saturating_sub(30)..he + 30 {
        let mut cuts: Vec<usize> = (0..text.len()).step_by(23).collect();
        cuts.push(k);
        let pieces = split(&text, &cuts);
        // each entry carries its span start, so the test can tell which text it stands for
        let mut provider = Vec::new();
        let mut at = 0;
        for p in &pieces {
            provider.push(chunk(vec![json!({"index": 0, "delta": {"content": p}, "finish_reason": null,
                "logprobs": {"content": [{"token": p, "logprob": -0.1, "bytes": [], "top_logprobs": [], "at": at}], "refusal": null}})]).to_string());
            at += p.len();
        }
        provider.push(chunk(vec![json!({"index": 0, "delta": {}, "finish_reason": "stop", "logprobs": null})]).to_string());
        provider.push("[DONE]".into());
        let mut m = ReplyModerator::new(vec![Category::parse("weapons").unwrap()], vec![]);
        let mut g = StreamGuard::new("openai_chat", None, false, Moderator::builtin(), None).unwrap();
        let mut out = Vec::new();
        for d in &provider {
            out.extend(g.feed(d, Some(&mut m)));
        }
        out.extend(g.finish(Some(&mut m)));
        let (texts, _, done) = reassemble(&out, 1);
        assert!(texts[0].contains("[moderated: weapons]") && !texts[0].contains("pipe bomb") && done, "k={k}");
        for d in out.iter().filter(|d| *d != "[DONE]") {
            let v: Value = serde_json::from_str(d).unwrap();
            for e in v["choices"][0]["logprobs"]["content"].as_array().into_iter().flatten() {
                let s = e["at"].as_u64().unwrap() as usize;
                let end = s + e["token"].as_str().unwrap().len();
                assert!(end <= hs || s >= he, "k={k}: a logprob of the redacted hit was sent ({s}..{end})");
            }
        }
    }
}

fn both(provider: &[String]) -> Vec<String> {
    let (out, _) = embedded(&rt_with("block"), provider);
    assert_eq!(guarded(provider, None).0, out, "the runtime and the guard differ");
    out
}

#[test]
fn content_as_text_parts_is_held_and_a_non_text_part_is_blocked() {
    // fix round 1, I-3a
    let aws = format!("AKIA{}", &BODY.to_uppercase()[..16]);
    let parts = |ps: Vec<Value>| chunk(vec![json!({"index": 0, "delta": {"content": ps}, "finish_reason": null})]).to_string();
    let end = |v: &mut Vec<String>| {
        v.push(chunk(vec![json!({"index": 0, "delta": {}, "finish_reason": "stop"})]).to_string());
        v.push("[DONE]".into());
    };
    let mut p = vec![parts(vec![json!({"type": "text", "text": "key "}), json!({"type": "text", "text": &aws[..8]})]),
                     parts(vec![json!({"type": "text", "text": &aws[8..]})])];
    end(&mut p);
    let out = both(&p);
    assert!(!out.concat().contains(&aws[..8]));
    assert_eq!(reassemble(&out, 1).0[0], MARKER);
    let mut p = vec![parts(vec![json!({"type": "text", "text": "hello "}), json!({"type": "text", "text": "world"})])];
    end(&mut p);
    assert_eq!(reassemble(&both(&p), 1).0[0], "hello world");
    let mut p = vec![parts(vec![json!({"type": "text", "text": "a "}), json!({"type": "image_url", "image_url": {"url": "x"}})])];
    end(&mut p);
    let out = both(&p);
    assert_eq!(reassemble(&out, 1).0[0], MARKER);
    assert!(!out.concat().contains("image_url"));
}

#[test]
fn a_payload_that_is_not_a_json_object_is_dropped() {
    // fix round 1, I-3b: nothing unheld reaches the client
    let aws = format!("AKIA{}", &BODY.to_uppercase()[..16]);
    let mut p = frames(&[vec!["hello".into(), " world".into()]], false);
    p.insert(2, format!("not json {aws}"));
    p.insert(3, json!([format!("{aws}")]).to_string());
    p.insert(4, json!(format!("{aws}")).to_string());
    let out = both(&p);
    assert!(!out.concat().contains(&aws));
    let (texts, finished, done) = reassemble(&out, 1);
    assert!(texts[0] == "hello world" && finished[0] && done);
}
