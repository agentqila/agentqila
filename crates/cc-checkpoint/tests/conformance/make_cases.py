"""Write the cc-checkpoint conformance cases (tests/conformance/{digest,pin,book}/*.json).

Digest and pin-encoding expectations are computed here, independently of the Rust code: a pure-Python BLAKE3
(single chunk, keyed and unkeyed; checked against the published vectors below) with the framing written out by hand,
and a hand-written pin encoder. Book expectations are written by hand from the rules in src/book.rs.

Each case is {name, op, in, out}. Run: python -I crates/cc-checkpoint/tests/conformance/make_cases.py
"""
import json
import pathlib

HERE = pathlib.Path(__file__).resolve().parent

# ── BLAKE3, one chunk (inputs here are < 1024 bytes) ─────────────────────────
_IV = (0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A, 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19)
_PERM = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
_START, _END, _ROOT, _KEYED = 1, 2, 8, 16
_M = 0xFFFFFFFF


def _compress(cv, m, block_len, flags):
    s = list(cv) + list(_IV[:4]) + [0, 0, block_len, flags]
    m = list(m)

    def g(a, b, c, d, x, y):
        s[a] = (s[a] + s[b] + x) & _M
        v = s[d] ^ s[a]
        s[d] = ((v >> 16) | (v << 16)) & _M
        s[c] = (s[c] + s[d]) & _M
        v = s[b] ^ s[c]
        s[b] = ((v >> 12) | (v << 20)) & _M
        s[a] = (s[a] + s[b] + y) & _M
        v = s[d] ^ s[a]
        s[d] = ((v >> 8) | (v << 24)) & _M
        s[c] = (s[c] + s[d]) & _M
        v = s[b] ^ s[c]
        s[b] = ((v >> 7) | (v << 25)) & _M

    for r in range(7):
        g(0, 4, 8, 12, m[0], m[1]); g(1, 5, 9, 13, m[2], m[3])
        g(2, 6, 10, 14, m[4], m[5]); g(3, 7, 11, 15, m[6], m[7])
        g(0, 5, 10, 15, m[8], m[9]); g(1, 6, 11, 12, m[10], m[11])
        g(2, 7, 8, 13, m[12], m[13]); g(3, 4, 9, 14, m[14], m[15])
        if r < 6:
            m = [m[i] for i in _PERM]
    return [s[i] ^ s[i + 8] for i in range(8)]


def blake3_1chunk(msg: bytes, key: bytes = None) -> bytes:
    assert len(msg) <= 1024
    cv = list(_IV) if key is None else [int.from_bytes(key[i:i + 4], "little") for i in range(0, 32, 4)]
    extra = 0 if key is None else _KEYED
    blocks = [msg[i:i + 64] for i in range(0, len(msg), 64)] or [b""]
    for i, b in enumerate(blocks):
        fl = extra | (_START if i == 0 else 0) | ((_END | _ROOT) if i == len(blocks) - 1 else 0)
        words = [int.from_bytes(b.ljust(64, b"\0")[j:j + 4], "little") for j in range(0, 64, 4)]
        cv = _compress(cv, words, len(b), fl)
    return b"".join(w.to_bytes(4, "little") for w in cv)


assert blake3_1chunk(b"").hex() == "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"
assert blake3_1chunk(b"abc").hex() == "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"


def field(x: bytes) -> bytes:
    return len(x).to_bytes(8, "little") + x


def keyed(key: bytes, domain: str, *parts: bytes) -> bytes:
    return blake3_1chunk(field(domain.encode()) + b"".join(field(p) for p in parts), key)[:16]


KEY = bytes(range(32))
KEY_HEX = KEY.hex()
KEY2 = bytes([0x5a] * 32)
US = "\x1f"


def scope_id(key, scope):
    return keyed(key, "scope", scope.encode())


def item(key, sid, text, st="tool", sn="Read", d=True, sh=True, sa=True, pii=False):
    flags = int(d) | int(sh) << 1 | int(sa) << 2 | int(pii) << 3
    return keyed(key, "item", sid, st.encode(), sn.encode(), bytes([flags]), text.encode())


def varint(v):
    out = b""
    while v >= 0x80:
        out += bytes([(v & 0x7F) | 0x80])
        v >>= 7
    return out + bytes([v])


def encode_pin(item_b, level, mask, out_b, at):
    b = bytes([1, 1 if mask is not None else 0, level]) + item_b + out_b + at.to_bytes(4, "little")
    if mask is not None:
        b += varint(len(mask))
        prev = 0
        for i, p in enumerate(mask):
            b += varint(p if i == 0 else p - prev)
            prev = p
    return b


cases = {"digest": [], "pin": [], "book": []}


def case(group, name, op, inp, out):
    cases[group].append({"name": name, "op": op, "in": inp, "out": out})


# ── digest ────────────────────────────────────────────────────────────────────
fp = keyed(KEY, "fp")[:4].hex()
case("digest", "fingerprint is the first 4 bytes of keyed(fp)", "fingerprint", {"key": KEY_HEX}, {"fp": fp})
case("digest", "fingerprint of another key", "fingerprint", {"key": KEY2.hex()}, {"fp": keyed(KEY2, "fp")[:4].hex()})
case("digest", "key hex is case-insensitive and trimmed", "fingerprint", {"key": "  " + KEY_HEX.upper() + "\n"}, {"fp": fp})
case("digest", "a short key is refused", "fingerprint", {"key": KEY_HEX[:62]}, {"error": "bad_key"})
case("digest", "a non-hex key is refused", "fingerprint", {"key": KEY_HEX[:62] + "zz"}, {"error": "bad_key"})
case("digest", "local scope", "scope", {"ns": "proxy", "ws": "", "conv": "c1"}, {"scope": "proxy" + US + US + "c1"})
case("digest", "workspace scope", "scope", {"ns": "proxy", "ws": "ws_1", "conv": "c1"}, {"scope": "proxy" + US + "ws_1" + US + "c1"})
case("digest", "separator inside the workspace is refused", "scope", {"ns": "proxy", "ws": "a" + US + "b", "conv": "c"}, {"error": "bad_scope"})
case("digest", "separator inside the conversation is refused", "scope", {"ns": "proxy", "ws": "", "conv": "c" + US}, {"error": "bad_scope"})
case("digest", "separator inside the namespace is refused", "scope", {"ns": US, "ws": "", "conv": "c"}, {"error": "bad_scope"})
case("digest", "an empty conversation is refused", "scope", {"ns": "proxy", "ws": "w", "conv": ""}, {"error": "bad_scope"})
case("digest", "an empty namespace is refused", "scope", {"ns": "", "ws": "w", "conv": "c"}, {"error": "bad_scope"})
S_LOCAL = "proxy" + US + US + "c1"
S_W1 = "proxy" + US + "ws_1" + US + "c1"
S_W2 = "proxy" + US + "ws_2" + US + "c1"
SID = scope_id(KEY, S_LOCAL)
SID1, SID2 = scope_id(KEY, S_W1), scope_id(KEY, S_W2)
case("digest", "scope id vector", "scope_id", {"key": KEY_HEX, "scope": S_LOCAL}, {"digest": SID.hex()})
case("digest", "scope id of workspace 1", "scope_id", {"key": KEY_HEX, "scope": S_W1}, {"digest": SID1.hex()})
case("digest", "scope id of workspace 2 differs", "scope_id", {"key": KEY_HEX, "scope": S_W2}, {"digest": SID2.hex()})
case("digest", "scope id under another key differs", "scope_id", {"key": KEY2.hex(), "scope": S_LOCAL}, {"digest": scope_id(KEY2, S_LOCAL).hex()})
base_item = {"key": KEY_HEX, "text": "hello world", "source_type": "tool", "source_name": "Read",
             "dict": True, "shorthand": True, "safety": True, "pii": False}
ITEM = item(KEY, SID, "hello world")
case("digest", "item digest vector", "item_digest", {**base_item, "scope_id": SID.hex()}, {"digest": ITEM.hex()})
case("digest", "item digest binds the PII switch", "item_digest", {**base_item, "scope_id": SID.hex(), "pii": True},
     {"digest": item(KEY, SID, "hello world", pii=True).hex()})
case("digest", "item digest binds the scope (workspace 1 vs 2)", "item_digest", {**base_item, "scope_id": SID2.hex()},
     {"digest": item(KEY, SID2, "hello world").hex()})
case("digest", "item digest frames fields (toolR/ead is not tool/Read)", "item_digest",
     {**base_item, "scope_id": SID.hex(), "source_type": "toolR", "source_name": "ead"},
     {"digest": item(KEY, SID, "hello world", st="toolR", sn="ead").hex()})
case("digest", "output digest vector", "out_digest", {"key": KEY_HEX, "scope_id": SID.hex(), "item": ITEM.hex(), "output": "hello world"},
     {"digest": keyed(KEY, "out", SID, ITEM, b"hello world").hex()})
case("digest", "output digest binds the scope", "out_digest", {"key": KEY_HEX, "scope_id": SID1.hex(), "item": ITEM.hex(), "output": "hello world"},
     {"digest": keyed(KEY, "out", SID1, ITEM, b"hello world").hex()})
case("digest", "seen digest vector", "seen_digest", {"key": KEY_HEX, "scope_id": SID.hex(), "position": "3", "text": "ok"},
     {"digest": keyed(KEY, "seen", SID, b"3", b"ok").hex()})
case("digest", "record MAC vector", "record_mac", {"key": KEY_HEX, "record": b"record".hex()},
     {"digest": keyed(KEY, "mac", b"record").hex()})
case("digest", "the six domains never collide on the same input", "domains", {"key": KEY_HEX, "x": "x"}, {"distinct": 6})
case("digest", "compat fingerprint vector (unkeyed)", "compat", {"parts": ["0.2.0-alpha.1", "1"]},
     {"compat": blake3_1chunk(field(b"cc-checkpoint/1") + field(b"0.2.0-alpha.1") + field(b"1"))[:16].hex()})

# ── pin ───────────────────────────────────────────────────────────────────────
IA, OB = bytes([0xAA] * 16), bytes([0xBB] * 16)
P0 = {"item": IA.hex(), "level": 2, "mask": None, "out": OB.hex(), "at": 1790000000}
PM = {**P0, "mask": [0, 7, 300, 70000]}
case("pin", "encode without a mask", "pin_encode", {"pin": P0}, {"hex": encode_pin(IA, 2, None, OB, 1790000000).hex()})
case("pin", "encode with a delta-varint mask", "pin_encode", {"pin": PM}, {"hex": encode_pin(IA, 2, [0, 7, 300, 70000], OB, 1790000000).hex()})
case("pin", "encode an empty mask", "pin_encode", {"pin": {**P0, "mask": []}}, {"hex": encode_pin(IA, 2, [], OB, 1790000000).hex()})
case("pin", "encode refuses level 4", "pin_encode", {"pin": {**P0, "level": 4}}, {"error": "bad_level"})
case("pin", "encode refuses a repeated position", "pin_encode", {"pin": {**P0, "mask": [3, 3]}}, {"error": "bad_mask"})
case("pin", "encode refuses a decreasing mask", "pin_encode", {"pin": {**P0, "mask": [5, 2]}}, {"error": "bad_mask"})
GOOD = encode_pin(IA, 2, [0, 7, 300, 70000], OB, 1790000000)
NOMASK = encode_pin(IA, 2, None, OB, 1790000000)
case("pin", "decode round-trips", "pin_decode", {"hex": GOOD.hex()}, {"pin": PM})
case("pin", "decode u32::MAX positions", "pin_decode", {"hex": encode_pin(IA, 0, [0, 4294967295], OB, 0).hex()},
     {"pin": {**P0, "level": 0, "at": 0, "mask": [0, 4294967295]}})
case("pin", "decode refuses an unknown version", "pin_decode", {"hex": (b"\x02" + GOOD[1:]).hex()}, {"error": "bad_version"})
case("pin", "decode refuses unknown flags", "pin_decode", {"hex": (GOOD[:1] + b"\x03" + GOOD[2:]).hex()}, {"error": "bad_flags"})
case("pin", "decode refuses level 4", "pin_decode", {"hex": (GOOD[:2] + b"\x04" + GOOD[3:]).hex()}, {"error": "bad_level"})
case("pin", "decode refuses an empty record", "pin_decode", {"hex": ""}, {"error": "truncated"})
case("pin", "decode refuses a truncated mask", "pin_decode", {"hex": GOOD[:-1].hex()}, {"error": "truncated"})
case("pin", "decode refuses a truncated digest", "pin_decode", {"hex": GOOD[:20].hex()}, {"error": "truncated"})
case("pin", "decode refuses trailing bytes", "pin_decode", {"hex": (GOOD + b"\x00").hex()}, {"error": "trailing_bytes"})
case("pin", "decode refuses mask bytes without the mask flag", "pin_decode", {"hex": (GOOD[:1] + b"\x00" + GOOD[2:]).hex()}, {"error": "trailing_bytes"})
WITH_MASK = NOMASK[:1] + b"\x01" + NOMASK[2:]
case("pin", "decode refuses a zero delta (non-increasing)", "pin_decode", {"hex": (WITH_MASK + b"\x02\x05\x00").hex()}, {"error": "bad_mask"})
case("pin", "decode refuses a mask that overflows u32", "pin_decode", {"hex": (WITH_MASK + b"\x02\xff\xff\xff\xff\x0f\x01").hex()}, {"error": "bad_mask"})
case("pin", "decode refuses an overlong varint", "pin_decode", {"hex": (WITH_MASK + b"\x81\x00\x01").hex()}, {"error": "bad_varint"})
case("pin", "decode refuses a varint above u32", "pin_decode", {"hex": (WITH_MASK + b"\x01\xff\xff\xff\xff\x1f").hex()}, {"error": "bad_varint"})
case("pin", "decode refuses a mask longer than 65,536", "pin_decode", {"hex": (WITH_MASK + b"\x81\x80\x04").hex()}, {"error": "mask_too_long"})
case("pin", "decode refuses a count larger than the input", "pin_decode", {"hex": (WITH_MASK + b"\xff\xff\x03\x00").hex()}, {"error": "truncated"})

# ── book (expectations by hand; scope/item "01" means sixteen 0x01 bytes) ───────
T = 1000000


def pin(i, level=0, mask=None, out=None):
    return {"item": i, "level": level, "mask": mask, "out": out or ("f" + i[1]), "at": T}


def book(name, steps, out, config=None):
    case("book", name, "book", {"config": config or {}, "steps": steps}, {"results": out})


book("first writer wins", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1", 0), "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1", 2), "now": T},
    {"op": "get", "scope": "01", "item": "a1", "now": T},
], ["inserted", "exists", pin("a1", 0)])
book("replace after a verified mismatch overwrites; replace of an absent item does nothing", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1", 0), "now": T},
    {"op": "replace", "scope": "01", "pin": pin("a1", 3, out="cc"), "now": T},
    {"op": "replace", "scope": "01", "pin": pin("a2", 3), "now": T},
    {"op": "get", "scope": "01", "item": "a1", "now": T},
    {"op": "stats"},
], ["inserted", True, False, pin("a1", 3, out="cc"), {"pins": 1, "pins_replaced": 1}])
book("another scope's pin is never returned", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1"), "now": T},
    {"op": "get", "scope": "02", "item": "a1", "now": T},
    {"op": "get", "scope": "01", "item": "a1", "now": T},
], ["inserted", None, pin("a1")])
book("TTL counts from the last use", [
    {"op": "touch", "scope": "01", "ws": "", "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1"), "now": T + 500},
    {"op": "get", "scope": "01", "item": "a1", "now": T + 1099},
    {"op": "get", "scope": "01", "item": "a1", "now": T + 1100},
    {"op": "touch", "scope": "01", "ws": "", "now": T + 1100},
    {"op": "stats"},
], [{"new": True}, "inserted", pin("a1"), None, {"new": True}, {"conversations_expired": 1, "pins": 0}], {"ttl_s": 600})
book("TTL is clamped to at least 600 s", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1"), "now": T},
    {"op": "get", "scope": "01", "item": "a1", "now": T + 599},
], ["inserted", pin("a1")], {"ttl_s": 1})
book("sweep drops expired conversations", [
    {"op": "touch", "scope": "01", "ws": "", "now": T},
    {"op": "touch", "scope": "02", "ws": "", "now": T + 300},
    {"op": "sweep", "now": T + 600},
    {"op": "stats"},
], [{"new": True}, {"new": True}, 1, {"conversations": 1}], {"ttl_s": 600})
book("per-conversation cap: further pins are not recorded and are counted", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1"), "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a2"), "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a3"), "now": T},
    {"op": "insert", "scope": "02", "ws": "", "pin": pin("a3"), "now": T},
    {"op": "stats"},
], ["inserted", "inserted", "capped", "inserted", {"pins": 3, "pins_capped": 1}], {"max_pins_per_conversation": 2})
book("global cap evicts the least recently used conversation (reads count as use)", [
    {"op": "touch", "scope": "01", "ws": "", "now": T},
    {"op": "touch", "scope": "02", "ws": "", "now": T},
    {"op": "touch", "scope": "03", "ws": "", "now": T},
    {"op": "get", "scope": "01", "item": "a1", "now": T},
    {"op": "touch", "scope": "04", "ws": "", "now": T},
    {"op": "touch", "scope": "01", "ws": "", "now": T},
    {"op": "touch", "scope": "03", "ws": "", "now": T},
    {"op": "touch", "scope": "02", "ws": "", "now": T},
    {"op": "stats"},
], [{"new": True}, {"new": True}, {"new": True}, None, {"new": True}, {"new": False}, {"new": False}, {"new": True},
    {"conversations": 3, "conversations_evicted": 2}], {"max_conversations": 3})
book("a pin loaded under another compat is ignored", [
    {"op": "load", "header": {"scope": "01", "ws": "", "compat": "other", "last_used": T, "expires": T + 7200},
     "pins": [pin("a1")], "now": T},
    {"op": "get", "scope": "01", "item": "a1", "now": T},
    {"op": "stats"},
], [{"loaded": 0, "ignored": "compat"}, None, {"conversations": 0, "loads_ignored_compat": 1}])
book("an expired stored conversation is ignored", [
    {"op": "load", "header": {"scope": "01", "ws": "", "last_used": T - 7200, "expires": T + 10}, "pins": [pin("a1")], "now": T},
    {"op": "load", "header": {"scope": "02", "ws": "", "last_used": T, "expires": T}, "pins": [pin("a1")], "now": T},
], [{"loaded": 0, "ignored": "expired"}, {"loaded": 0, "ignored": "expired"}])
book("loading keeps what this process already sent and skips invalid pins; loaded pins are not dirty", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1", 2), "now": T},
    {"op": "load", "header": {"scope": "01", "ws": "", "last_used": T, "expires": T + 7200},
     "pins": [pin("a1", 0), pin("a2", 1), pin("a3", 7), pin("a4", 1, mask=[4, 2])], "now": T},
    {"op": "get", "scope": "01", "item": "a1", "now": T},
    {"op": "get", "scope": "01", "item": "a2", "now": T},
    {"op": "drain", "max": 100},
], ["inserted", {"loaded": 1, "kept_existing": 1, "invalid": 2, "ignored": None}, pin("a1", 2), pin("a2", 1),
    [{"scope": "01", "ws": "", "last_used": T, "expires": T + 7200, "pins": [pin("a1", 2)]}]])
book("a stored conversation under another workspace is ignored", [
    {"op": "touch", "scope": "01", "ws": "ws_1", "now": T},
    {"op": "load", "header": {"scope": "01", "ws": "ws_2", "last_used": T, "expires": T + 7200}, "pins": [pin("a1")], "now": T},
    {"op": "get", "scope": "01", "item": "a1", "now": T},
], [{"new": True}, {"loaded": 0, "ignored": "workspace"}, None])
book("a conversation's workspace cannot change", [
    {"op": "touch", "scope": "01", "ws": "ws_1", "now": T},
    {"op": "touch", "scope": "01", "ws": "ws_2", "now": T},
    {"op": "insert", "scope": "01", "ws": "ws_2", "pin": pin("a1"), "now": T},
    {"op": "insert", "scope": "01", "ws": "bad\nws", "pin": pin("a1"), "now": T},
    {"op": "insert", "scope": "01", "ws": "ws_1", "pin": pin("a1", 9), "now": T},
], [{"new": True}, {"error": "bad_workspace"}, {"error": "bad_workspace"}, {"error": "bad_workspace"},
    {"error": "bad_level"}])
book("drain groups by conversation, oldest first, at most max pins", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1"), "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a2"), "now": T},
    {"op": "insert", "scope": "02", "ws": "w", "pin": pin("a3"), "now": T + 5},
    {"op": "drain", "max": 2},
    {"op": "drain", "max": 2},
    {"op": "drain", "max": 2},
], [
    "inserted", "inserted", "inserted",
    [{"scope": "01", "ws": "", "last_used": T, "expires": T + 7200, "pins": [pin("a1"), pin("a2")]}],
    [{"scope": "02", "ws": "w", "last_used": T + 5, "expires": T + 7205, "pins": [pin("a3")]}],
    [],
], {"shards": 1})
book("touch alone flushes the header (last use) with no pins", [
    {"op": "touch", "scope": "01", "ws": "", "now": T},
    {"op": "touch", "scope": "01", "ws": "", "now": T + 60},
    {"op": "drain", "max": 0},
], [{"new": True}, {"new": False}, [{"scope": "01", "ws": "", "last_used": T + 60, "expires": T + 60 + 7200, "pins": []}]])
book("the dirty cap drops the oldest pins, which stay usable in memory", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1"), "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a2"), "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a3"), "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a4"), "now": T},
    {"op": "drain", "max": 100},
    {"op": "get", "scope": "01", "item": "a1", "now": T},
    {"op": "stats"},
], ["inserted", "inserted", "inserted", "inserted",
    [{"scope": "01", "ws": "", "last_used": T, "expires": T + 7200, "pins": [pin("a2"), pin("a3"), pin("a4")]}],
    pin("a1"), {"pins": 4, "pins_dropped": 1, "dirty": 0}], {"shards": 1, "max_dirty": 3})
book("an evicted conversation leaves nothing to flush", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1"), "now": T},
    {"op": "insert", "scope": "02", "ws": "", "pin": pin("a2"), "now": T},
    {"op": "drain", "max": 100},
], ["inserted", "inserted", [{"scope": "02", "ws": "", "last_used": T, "expires": T + 7200, "pins": [pin("a2")]}]],
    {"max_conversations": 1})
book("a pin whose mask exceeds the byte cap is not recorded", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1", 1, mask=list(range(0, 600))), "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a2", 1, mask=[1, 2, 3]), "now": T},
    {"op": "stats"},
], ["capped", "inserted", {"pins": 1, "pins_capped": 1}], {"max_bytes": 2048})

# C3 R3 scale-out (SO16): read-through asks which items have no pin; write-through takes one conversation's entries.
book("missing names the items without a pin, once each, in order, and reads only", [
    {"op": "missing", "scope": "01", "items": ["a1", "a2"], "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a2"), "now": T},
    {"op": "missing", "scope": "01", "items": ["a3", "a2", "a1", "a3"], "now": T},
    {"op": "missing", "scope": "02", "items": ["a2"], "now": T},
    {"op": "missing", "scope": "01", "items": ["a2"], "now": T + 7200},
    {"op": "stats"},
], [["a1", "a2"], "inserted", ["a3", "a1"], ["a2"], ["a2"], {"pins": 1, "dirty": 2}])
book("drain_scope takes one conversation's header and pins with replace marks; others stay queued", [
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a1"), "now": T},
    {"op": "insert", "scope": "02", "ws": "", "pin": pin("a2"), "now": T},
    {"op": "insert", "scope": "01", "ws": "", "pin": pin("a3", 1), "now": T},
    {"op": "replace", "scope": "01", "pin": pin("a1", 2, out="cc"), "now": T},
    {"op": "drain_scope", "scope": "01"},
    {"op": "drain_scope", "scope": "01"},
    {"op": "drain_scope", "scope": "09"},
    {"op": "drain", "max": 100},
], ["inserted", "inserted", "inserted", True,
    {"scope": "01", "ws": "", "last_used": T, "expires": T + 7200,
     "pins": [dict(pin("a1", 2, out="cc"), replaces="f1"), dict(pin("a3", 1), replaces=None)]},
    None, None,
    [{"scope": "02", "ws": "", "last_used": T, "expires": T + 7200, "pins": [pin("a2")]}]], {"shards": 1})

total = 0
for group, items in cases.items():
    d = HERE / group
    d.mkdir(exist_ok=True)
    for old in d.glob("*.json"):
        old.unlink()
    for i, c in enumerate(items, 1):
        slug = "".join(ch if ch.isalnum() else "-" for ch in c["name"].lower()).strip("-")
        while "--" in slug:
            slug = slug.replace("--", "-")
        (d / f"{i:02d}-{slug[:60].rstrip('-')}.json").write_text(json.dumps(c, indent=1, ensure_ascii=True) + "\n", encoding="utf-8")
    total += len(items)
print(f"{total} cases: " + ", ".join(f"{g} {len(v)}" for g, v in cases.items()))
