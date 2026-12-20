//! The conformance cases (`tests/conformance/{digest,pin,book}/*.json`, written by `make_cases.py`): each case is
//! `{name, op, in, out}`; the answer for `in` must contain every key of `out` with the same value (objects compared
//! the same way, nested; arrays and scalars exactly). Digest and encoding expectations come from an independent
//! Python implementation, book expectations from the rules.
//!
//! In book cases a 2-hex-character digest stands for that byte repeated 16 times (`"01"` → sixteen `0x01`), and
//! digests are printed back the same way when all their bytes are equal.
use cc_checkpoint::digest::{digest_from_hex, to_hex};
use cc_checkpoint::{
    item_digest, out_digest, record_mac, scope, scope_id, seen_digest, BookConfig, Compat, Digest,
    ItemFields, Key, Pin, PinBook, ScopeHeader,
};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::fs;
use std::path::Path;

fn contains(got: &Value, want: &Value) -> bool {
    match (got, want) {
        (Value::Object(g), Value::Object(w)) => w
            .iter()
            .all(|(k, v)| g.get(k).is_some_and(|gv| contains(gv, v))),
        (Value::Array(g), Value::Array(w)) => {
            g.len() == w.len() && g.iter().zip(w).all(|(a, b)| contains(a, b))
        }
        _ => got == want,
    }
}

fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v[k].as_str()
        .unwrap_or_else(|| panic!("missing string {k} in {v}"))
}

fn dg(v: &str) -> Digest {
    if v.len() == 2 {
        let b = u8::from_str_radix(v, 16).expect("hex byte");
        [b; 16]
    } else {
        digest_from_hex(v).expect("32 hex")
    }
}

fn short(d: &Digest) -> String {
    if d.iter().all(|b| *b == d[0]) {
        format!("{:02x}", d[0])
    } else {
        to_hex(d)
    }
}

fn hex_bytes(h: &str) -> Vec<u8> {
    (0..h.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&h[i..i + 2], 16).expect("hex"))
        .collect()
}

fn pin_in(v: &Value) -> Pin {
    Pin {
        item: dg(s(v, "item")),
        level: v["level"].as_u64().expect("level") as u8,
        mask: v["mask"].as_array().map(|m| {
            m.iter()
                .map(|x| x.as_u64().expect("position") as u32)
                .collect()
        }),
        out: dg(s(v, "out")),
        at: v["at"].as_u64().expect("at") as u32,
    }
}

fn pin_out(p: &Pin) -> Value {
    json!({"item": short(&p.item), "level": p.level, "mask": p.mask, "out": short(&p.out), "at": p.at})
}

fn err(e: cc_checkpoint::Error) -> Value {
    json!({"error": e.code()})
}

fn key(v: &Value) -> Result<Key, cc_checkpoint::Error> {
    Key::from_hex(s(v, "key"))
}

fn book_compat() -> Compat {
    Compat::from_parts(&[b"conformance"])
}

fn run_book(input: &Value) -> Value {
    let cfg: BookConfig = serde_json::from_value(input["config"].clone()).expect("config");
    let book = PinBook::new(book_compat(), cfg);
    let now = |st: &Value| st["now"].as_u64().expect("now") as u32;
    let mut results = Vec::new();
    for st in input["steps"].as_array().expect("steps") {
        let r = match s(st, "op") {
            "touch" => match book.touch(&dg(s(st, "scope")), s(st, "ws"), now(st)) {
                Ok(new) => json!({"new": new}),
                Err(e) => err(e),
            },
            "insert" => match book.insert_if_absent(&dg(s(st, "scope")), s(st, "ws"), pin_in(&st["pin"]), now(st)) {
                Ok(o) => json!(o.code()),
                Err(e) => err(e),
            },
            "replace" => match book.replace(&dg(s(st, "scope")), pin_in(&st["pin"]), now(st)) {
                Ok(b) => json!(b),
                Err(e) => err(e),
            },
            "get" => book.get(&dg(s(st, "scope")), &dg(s(st, "item")), now(st)).map_or(Value::Null, |p| pin_out(&p)),
            "load" => {
                let h = &st["header"];
                let header = ScopeHeader {
                    scope_id: dg(s(h, "scope")),
                    workspace: s(h, "ws").to_owned(),
                    compat: match h["compat"].as_str() {
                        Some("other") => Compat::from_parts(&[b"other"]),
                        _ => book_compat(),
                    },
                    last_used: h["last_used"].as_u64().expect("last_used") as u32,
                    expires: h["expires"].as_u64().expect("expires") as u32,
                };
                let pins = st["pins"].as_array().expect("pins").iter().map(pin_in).collect();
                serde_json::to_value(book.load(&header, pins, now(st))).expect("report")
            }
            "drain" => Value::Array(
                book.drain_dirty(st["max"].as_u64().expect("max") as usize)
                    .iter()
                    .map(|(h, pins)| {
                        assert_eq!(h.compat, book_compat());
                        json!({
                            "scope": short(&h.scope_id), "ws": h.workspace, "last_used": h.last_used,
                            "expires": h.expires, "pins": pins.iter().map(pin_out).collect::<Vec<_>>(),
                        })
                    })
                    .collect(),
            ),
            "missing" => {
                let items: Vec<Digest> = st["items"].as_array().expect("items").iter().map(|i| dg(i.as_str().expect("item"))).collect();
                Value::Array(book.missing(&dg(s(st, "scope")), &items, now(st)).iter().map(|d| json!(short(d))).collect())
            }
            "drain_scope" => book.drain_scope(&dg(s(st, "scope"))).map_or(Value::Null, |(h, pins)| {
                json!({
                    "scope": short(&h.scope_id), "ws": h.workspace, "last_used": h.last_used, "expires": h.expires,
                    "pins": pins.iter().map(|d| {
                        let mut v = pin_out(&d.pin);
                        v["replaces"] = d.replaces.as_ref().map_or(Value::Null, |r| json!(short(r)));
                        v
                    }).collect::<Vec<_>>(),
                })
            }),
            "sweep" => json!(book.sweep(now(st))),
            "stats" => serde_json::to_value(book.stats()).expect("stats"),
            other => panic!("unknown book step {other}"),
        };
        results.push(r);
    }
    json!({"results": results})
}

fn run(op: &str, i: &Value) -> Value {
    match op {
        "fingerprint" => key(i).map_or_else(err, |k| json!({"fp": k.fingerprint()})),
        "scope" => scope(s(i, "ns"), s(i, "ws"), s(i, "conv")).map_or_else(err, |sc| json!({"scope": sc})),
        "scope_id" => key(i).map_or_else(err, |k| json!({"digest": to_hex(&scope_id(&k, s(i, "scope")))})),
        "item_digest" => key(i).map_or_else(err, |k| {
            let f = ItemFields {
                text: s(i, "text"),
                source_type: s(i, "source_type"),
                source_name: s(i, "source_name"),
                dict_compress_enabled: i["dict"].as_bool().expect("dict"),
                shorthand_enabled: i["shorthand"].as_bool().expect("shorthand"),
                safety_enabled: i["safety"].as_bool().expect("safety"),
                redact_pii: i["pii"].as_bool().expect("pii"),
            };
            json!({"digest": to_hex(&item_digest(&k, &dg(s(i, "scope_id")), &f))})
        }),
        "out_digest" => key(i).map_or_else(err, |k| {
            json!({"digest": to_hex(&out_digest(&k, &dg(s(i, "scope_id")), &dg(s(i, "item")), s(i, "output")))})
        }),
        "seen_digest" => key(i).map_or_else(err, |k| {
            json!({"digest": to_hex(&seen_digest(&k, &dg(s(i, "scope_id")), s(i, "position"), s(i, "text")))})
        }),
        "record_mac" => {
            key(i).map_or_else(err, |k| json!({"digest": to_hex(&record_mac(&k, &hex_bytes(s(i, "record"))))}))
        }
        "domains" => key(i).map_or_else(err, |k| {
            let x = s(i, "x");
            let sid = scope_id(&k, x);
            let f = ItemFields {
                text: x,
                source_type: x,
                source_name: x,
                dict_compress_enabled: false,
                shorthand_enabled: false,
                safety_enabled: false,
                redact_pii: false,
            };
            let it = item_digest(&k, &sid, &f);
            let fp = hex_bytes(&k.fingerprint());
            let all: HashSet<Vec<u8>> = [
                sid.to_vec(),
                it.to_vec(),
                out_digest(&k, &sid, &sid, x).to_vec(),
                seen_digest(&k, &sid, x, x).to_vec(),
                record_mac(&k, x.as_bytes()).to_vec(),
                fp,
            ]
            .into_iter()
            .map(|d| d[..4].to_vec())
            .collect();
            json!({"distinct": all.len()})
        }),
        "compat" => {
            let parts: Vec<&[u8]> =
                i["parts"].as_array().expect("parts").iter().map(|p| p.as_str().expect("part").as_bytes()).collect();
            json!({"compat": Compat::from_parts(&parts).to_hex()})
        }
        "pin_encode" => pin_in(&i["pin"]).encode().map_or_else(err, |b| json!({"hex": to_hex(&b)})),
        "pin_decode" => Pin::decode(&hex_bytes(s(i, "hex"))).map_or_else(err, |p| {
            json!({"pin": {"item": to_hex(&p.item), "level": p.level, "mask": p.mask, "out": to_hex(&p.out), "at": p.at}})
        }),
        "book" => run_book(i),
        other => panic!("unknown op {other}"),
    }
}

#[test]
fn every_conformance_case_holds() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/conformance");
    let mut total = 0;
    let mut failures = Vec::new();
    for group in ["digest", "pin", "book"] {
        let mut files: Vec<_> = fs::read_dir(root.join(group))
            .expect("case dir")
            .map(|e| e.expect("entry").path())
            .filter(|p| p.extension().is_some_and(|x| x == "json"))
            .collect();
        files.sort();
        assert!(!files.is_empty(), "no {group} cases");
        for f in files {
            let case: Value =
                serde_json::from_str(&fs::read_to_string(&f).expect("read")).expect("json");
            let got = run(s(&case, "op"), &case["in"]);
            if !contains(&got, &case["out"]) {
                failures.push(format!(
                    "{}: {}\n  want {}\n  got  {got}",
                    f.display(),
                    case["name"],
                    case["out"]
                ));
            }
            total += 1;
        }
    }
    assert!(total >= 40, "only {total} conformance cases");
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}
