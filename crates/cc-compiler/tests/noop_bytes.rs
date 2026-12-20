//! A text the pipeline gains nothing on comes back as the exact input bytes (no trailing newline, no
//! whitespace normalisation, no re-rendered copy). The proxy's cache-miss guard compares prefixes byte for byte,
//! so a "compressed" text that differs from the original without being smaller costs a cache miss for nothing.

use cc_compiler::process::{process_uncached, ProcessRequest};

fn corpus() -> Vec<(String, &'static str, &'static str)> {
    let mut v: Vec<(String, &'static str, &'static str)> = Vec::new();
    let prose = [
        "Fix the failing test in the parser module.",
        "Please review the change.\n",
        "Tight prose: the cache holds the prefix. No filler. No repetition.",
        "Two sentences here. And a second one, exactly as short.\n\nNew paragraph with a list:\n- one\n- two\n",
        "Line one\r\nLine two\r\nLine three\r\n",
        "Tabs\tand   multiple   spaces stay when nothing shrinks.",
        "  leading indent and trailing space  ",
        "Unicode stays: caf\u{e9}, na\u{ef}ve, \u{4f60}\u{597d}, emoji \u{1f600}.",
        "ok",
        "",
    ];
    for p in prose {
        v.push((p.to_string(), "llm_call", "user"));
        v.push((p.to_string(), "llm_call", "assistant"));
        v.push((p.to_string(), "system", "system_prompt"));
        v.push((p.to_string(), "tool", "Bash"));
    }
    let code = "def add(a, b):\n    return a + b\n\n\nclass Box:\n    def __init__(self):\n        self.items = []\n";
    let json = "{\"a\":1,\"b\":[1,2,3],\"c\":{\"d\":\"e\"}}";
    let json_pretty = "{\n  \"a\": 1,\n  \"b\": [1, 2, 3]\n}\n";
    for t in [code, json, json_pretty, "fn main() {\n    println!(\"hi\");\n}\n"] {
        for (st, name) in [("llm_call", "user"), ("system", "system_prompt"), ("tool", "Read"), ("tool", "Bash")] {
            v.push((t.to_string(), st, name));
        }
    }
    v
}

#[test]
fn an_item_with_no_gain_is_byte_identical_at_every_level() {
    let mut failures = Vec::new();
    for (text, st, name) in corpus() {
        for level in ["O0", "O1", "O2"] {
            for (dict, short) in [(true, true), (false, false)] {
                let mut req = ProcessRequest::new(&text, st, name);
                req.level = level;
                req.dict_compress_enabled = dict;
                req.shorthand_enabled = short;
                let out = process_uncached(&req);
                if out.tokens_saved == 0 && out.output != text {
                    failures.push(format!("{level} {st}/{name} dict={dict}: {text:?} -> {:?}", out.output));
                }
            }
        }
    }
    assert!(failures.is_empty(), "{} no-gain items were altered:\n{}", failures.len(), failures.join("\n"));
}

/// Property: for generated texts (words, spacing, newlines, tabs, CRLF, unicode), a result that saved nothing is the
/// input byte for byte. A fixed-seed generator keeps the run reproducible.
#[test]
fn property_no_saving_means_same_bytes() {
    let words = ["the", "cache", "prefix", "fn", "let", "x", "=", "{", "}", "\"q\"", "caf\u{e9}", "1", "42", "ok.", "Yes,", "a-b", "\u{4f60}"];
    let seps = [" ", " ", " ", "  ", "\n", "\n\n", "\t", "\r\n", ". "];
    let mut state: u64 = 0x9E37_79B9_7F4A_7C15;
    let mut next = move || {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        state
    };
    let mut bad = Vec::new();
    for _ in 0..400 {
        let n = (next() % 40) as usize;
        let mut text = String::new();
        for _ in 0..n {
            text.push_str(words[(next() % words.len() as u64) as usize]);
            text.push_str(seps[(next() % seps.len() as u64) as usize]);
        }
        for (st, name) in [("llm_call", "user"), ("system", "system_prompt"), ("tool", "Bash")] {
            for level in ["O0", "O1", "O2"] {
                let mut req = ProcessRequest::new(&text, st, name);
                req.level = level;
                let out = process_uncached(&req);
                if out.tokens_saved == 0 && out.output != text {
                    bad.push(format!("{level} {st}: {text:?} -> {:?}", out.output));
                }
            }
        }
    }
    assert!(bad.is_empty(), "{} altered:\n{}", bad.len(), bad.iter().take(10).cloned().collect::<Vec<_>>().join("\n"));
}
