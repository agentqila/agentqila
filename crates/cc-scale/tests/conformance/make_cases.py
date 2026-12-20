"""Write the cc-scale conformance cases (tests/conformance/{window,gauge,freshness,single_use,quota}/*.json).

Counter, gate and quota expectations are written by hand from the rules (plan SO6-SO9, SO13, SO15). Digest
expectations are computed here, independently of the Rust code: a pure-Python BLAKE3 (single chunk, keyed and
unkeyed; checked against the published vectors) with the length framing written out by hand.

Each case is {name, op, in, out}; the answer must contain every key of out (nested objects the same way; arrays and
scalars exactly). Times that JSON cannot carry are written as the strings "nan", "inf" and "-inf". A `raw` field in a
step is sent to the binding as that exact text (to test refusals the typed shape cannot express).
Run: python -I crates/cc-scale/tests/conformance/make_cases.py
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


def keyed(key: bytes, *parts: bytes) -> bytes:
    return blake3_1chunk(b"".join(field(p) for p in parts), key)


def su_digest(key: bytes, kind: str, value: str) -> str:
    return keyed(key, b"single-use", kind.encode(), value.encode())[:16].hex()


KEY = bytes(range(32))
KEY_HEX = KEY.hex()
KEY2 = bytes([0x5A] * 32)

cases = {"window": [], "gauge": [], "freshness": [], "single_use": [], "quota": []}


def case(group, name, op, inp, out):
    cases[group].append({"name": name, "op": op, "in": inp, "out": out})


def hit(now, limit, key="w1", scope="ws_rpm", times=None):
    s = {"op": "hit", "scope": scope, "key": key, "limit": limit, "now": now}
    if times is not None:
        s["times"] = times
    return s


def view(now, limit, key="w1", scope="ws_rpm"):
    return {"op": "view", "scope": scope, "key": key, "limit": limit, "now": now}


def hit_in(now, limit, group, member, scope="rt_route", times=None):
    s = {"op": "hit_in", "scope": scope, "group": group, "member": member, "limit": limit, "now": now}
    if times is not None:
        s["times"] = times
    return s


def shared(read_at, live, totals):
    return {"op": "set_shared", "read_at": read_at,
            "shared": {"live": live, "totals": [{"scope": s, "key": k, "window_start": w, "total": t}
                                                for s, k, w, t in totals]}}


def d(key, window_start, delta, scope="ws_rpm"):
    return {"scope": scope, "key": key, "window_start": window_start, "delta": delta}


def window(name, steps, results):
    assert len(steps) == len(results), name
    case("window", name, "window", {"steps": steps}, {"results": results})


A = "admit"


def R(n):
    return {"retry_after": n}


def many(a, r):
    return {"admitted": a, "refused": r}


# ── window ───────────────────────────────────────────────────────────────────
window("local mode counts to the limit in the minute", [
    hit(0.0, 3), hit(1.0, 3), hit(2.0, 3), hit(30.0, 3), {"op": "status", "now": 30.0},
], [A, A, A, R(30), {"mode": "local", "age_s": None, "keys": 1}])
window("the window ends on the minute", [
    hit(59.9, 1), hit(59.95, 1), hit(60.0, 1), hit(61.0, 1),
], [A, R(1), A, R(59)])
window("retry-after is the floor of the time to the window end, at least 1", [
    hit(0.0, 0), hit(0.5, 0), hit(59.0, 0), hit(59.999, 0), hit(3600.25, 0),
], [R(60), R(59), R(1), R(1), R(59)])
window("scopes and keys count separately", [
    hit(0.0, 1, "w1", "ws_rpm"), hit(0.0, 1, "w1", "rt_route"), hit(0.0, 1, "w2", "ws_rpm"), hit(0.0, 1, "w1", "ws_rpm"),
], [A, A, A, R(60)])
window("take returns the unflushed deltas sorted, once", [
    hit(61.0, 9), hit(62.0, 9), hit(61.0, 9, "w2"), hit(125.0, 9), {"op": "take"}, {"op": "take"},
], [A, A, A, A, [d("w1", 60, 2), d("w1", 120, 1), d("w2", 60, 1)], []])
window("shared total plus unflushed decides", [
    hit(10.0, 10), shared(10.0, 2, [("ws_rpm", "w1", 0, 8)]), view(11.0, 10), hit(11.0, 10), hit(12.0, 10),
], [A, "ok", {"count": 9, "limit": 10, "mode": "shared"}, A, R(48)])
window("pending deltas count between the flush and the read, and the read absorbs them", [
    shared(0.0, 2, []), hit(1.0, 20, times=2), shared(1.0, 2, [("ws_rpm", "w1", 0, 5)]), view(1.0, 20),
    {"op": "take"}, view(2.0, 20), shared(2.0, 2, [("ws_rpm", "w1", 0, 7)]), view(2.0, 20),
], ["ok", many(2, 0), "ok", {"count": 7, "mode": "shared"},
    [d("w1", 0, 2)], {"count": 7}, "ok", {"count": 7}])
window("a failed flush restores its deltas", [
    hit(1.0, 9, times=2), {"op": "take"}, {"op": "restore", "deltas": [d("w1", 0, 2)]}, {"op": "take"},
], [many(2, 0), [d("w1", 0, 2)], "ok", [d("w1", 0, 2)]])
window("a restore after the read took the absorbed counts back out (no double count)", [
    shared(0.0, 1, []), hit(1.0, 9, times=2), {"op": "take"}, shared(1.5, 1, [("ws_rpm", "w1", 0, 2)]),
    {"op": "restore", "deltas": [d("w1", 0, 2)]}, view(2.0, 9), {"op": "take"},
], ["ok", many(2, 0), [d("w1", 0, 2)], "ok", "ok", {"count": 2, "mode": "shared"}, [d("w1", 0, 2)]])
window("a read 4.9 s old is still shared", [
    hit(100.0, 30), shared(100.0, 3, [("ws_rpm", "w1", 60, 10)]), view(104.9, 30),
], [A, "ok", {"count": 11, "limit": 30, "mode": "shared"}])
window("a read exactly 5 s old is still shared", [
    hit(100.0, 30), shared(100.0, 3, [("ws_rpm", "w1", 60, 10)]), view(105.0, 30),
], [A, "ok", {"count": 11, "limit": 30, "mode": "shared"}])
window("a read 5.1 s old falls to the local share", [
    hit(100.0, 30), shared(100.0, 3, [("ws_rpm", "w1", 60, 10)]), view(105.1, 30),
    {"op": "status", "now": 105.1},
], [A, "ok", {"count": 1, "limit": 10, "mode": "degraded"}, {"mode": "degraded", "live": 3}])
window("local share with 0 live replicas is the whole limit", [
    shared(0.0, 0, []), hit(10.0, 4, times=6),
], ["ok", many(4, 2)])
window("local share with 1 live replica is the whole limit", [
    shared(0.0, 1, []), hit(10.0, 4, times=6),
], ["ok", many(4, 2)])
window("local share with 3 live replicas is the limit divided by 3, rounded down", [
    shared(0.0, 3, []), hit(10.0, 10, times=5), hit(11.0, 10),
], ["ok", many(3, 2), R(49)])
window("a limit below the live count still leaves a share of 1", [
    shared(0.0, 3, []), hit(10.0, 2, times=2),
], ["ok", many(1, 1)])
window("a limit of 0 leaves a share of 0", [
    shared(0.0, 3, []), hit(10.0, 0),
], ["ok", R(50)])
window("the next successful read leaves the local share", [
    shared(0.0, 3, []), hit(10.0, 9, times=4), shared(11.0, 3, [("ws_rpm", "w1", 0, 3)]), view(11.0, 9), hit(11.0, 9),
], ["ok", many(3, 1), "ok", {"count": 6, "limit": 9, "mode": "shared"}, A])
window("a read of the previous minute does not count in the next", [
    hit(30.0, 50), shared(59.0, 1, [("ws_rpm", "w1", 0, 50)]), hit(59.5, 50), hit(61.0, 50),
], [A, "ok", R(1), A])
window("totals of keys the book does not hold are ignored", [
    hit(0.0, 5), shared(0.0, 2, [("ws_rpm", "w9", 0, 99)]), hit(1.0, 1, "w9"), {"op": "status", "now": 1.0},
], [A, "ok", A, {"mode": "shared", "keys": 2}])
window("deltas of windows older than 10 minutes are dropped", [
    hit(0.0, 9), hit(660.0, 9), {"op": "take"},
], [A, A, [d("w1", 660, 1)]])
window("invalid times and names refuse for a whole window", [
    hit("nan", 9), hit("inf", 9), hit(0.0, 9, "w1", ""), hit(0.0, 9, "a\nb"), hit(0.0, 9, "k", "s" * 33),
    hit(0.0, 9, "k" * 257),
], [R(60), R(60), R(60), R(60), R(60), R(60)])
window("invalid reads and deltas are refused and change nothing", [
    hit(0.0, 9), {"op": "restore", "deltas": [d("w1", 61, 1)]}, {"op": "restore", "deltas": [d("w1", -60, 1)]},
    {"op": "restore", "raw": '[{"scope":"ws_rpm","key":"w1","window_start":0,"delta":1,"extra":1}]'},
    {"op": "set_shared", "read_at": 0.0, "raw": '{"live":1,"totals":[],"x":0}'},
    {"op": "set_shared", "read_at": "nan", "shared": {"live": 1, "totals": []}},
    {"op": "set_shared", "read_at": 0.0, "raw": '{"live":-1,"totals":[]}'},
    view("inf", 9), view(0.0, 9, "w1", ""), {"op": "take"}, {"op": "status", "now": 0.0},
], [A, {"error": "bad_window"}, {"error": "bad_window"}, {"error": "bad_input"}, {"error": "bad_input"},
    {"error": "bad_time"}, {"error": "bad_input"}, {"error": "bad_time"}, {"error": "bad_scope"}, [d("w1", 0, 1)],
    {"mode": "local", "age_s": None}])
window("status reports the read's age and the unflushed count", [
    hit(10.0, 9, times=3), shared(10.0, 2, []), {"op": "take"}, hit(11.0, 9), {"op": "status", "now": 12.5},
], [many(3, 0), "ok", [d("w1", 0, 3)], A, {"mode": "shared", "age_s": 2.5, "live": 2, "keys": 1, "unflushed": 4}])
window("a group member is its own key <group>|<member>", [
    hit_in(0.0, 2, "cred", "h1", times=3), hit_in(1.0, 2, "cred", "h2"), view(1.0, 2, "cred|h1", "rt_route"),
    {"op": "take"},
], [many(2, 1), A, {"count": 2, "limit": 2, "mode": "local"},
    [d("cred|h1", 0, 2, "rt_route"), d("cred|h2", 0, 1, "rt_route")]])
window("a group keeps at most 64 members, the least recently hit evicted with its window", [
    hit_in(0.0, 1, "cred", "h0"), *[hit_in(1.0, 1, "cred", f"m{i}") for i in range(64)],
    view(2.0, 1, "cred|h0", "rt_route"), hit_in(2.0, 1, "cred", "h0"), {"op": "status", "now": 2.0},
], [A, *[A] * 64, {"count": 0}, A, {"keys": 64}])
window("hitting a member again keeps it among the newest", [
    hit_in(0.0, 5, "g", "a"), *[hit_in(1.0, 5, "g", f"m{i}") for i in range(63)], hit_in(2.0, 5, "g", "a"),
    hit_in(3.0, 5, "g", "new"), view(3.0, 5, "g|a", "rt_route"), view(3.0, 5, "g|m0", "rt_route"),
], [A, *[A] * 63, A, A, {"count": 2}, {"count": 0}])
window("groups are apart: another group's members never evict these", [
    hit_in(0.0, 5, "g1", "a"), *[hit_in(1.0, 5, "g2", f"m{i}") for i in range(70)], view(2.0, 5, "g1|a", "rt_route"),
], [A, *[A] * 70, {"count": 1}])
window("an invalid group or member refuses for a whole window", [
    hit_in(0.0, 5, "g", "a\u0001b"), hit_in(0.0, 5, "x" * 256, "a"), hit_in("nan", 5, "g", "a"),
    hit_in(0.0, 5, "g", "a", scope=""),
], [R(60), R(60), R(60), R(60)])


# ── gauge ────────────────────────────────────────────────────────────────────
def enter(now, limit, key="w1", scope="ws_streams", times=None):
    s = {"op": "enter", "scope": scope, "key": key, "limit": limit, "now": now}
    if times is not None:
        s["times"] = times
    return s


def leave(key="w1", scope="ws_streams"):
    return {"op": "leave", "scope": scope, "key": key}


def gview(now, limit, key="w1", scope="ws_streams"):
    return {"op": "view", "scope": scope, "key": key, "limit": limit, "now": now}


def gshared(read_at, replica, live, rows):
    return {"op": "set_shared", "read_at": read_at,
            "shared": {"replica": replica, "live": live,
                       "rows": [{"scope": s, "key": k, "replica": r, "value": v} for s, k, r, v in rows]}}


def lvl(key, value, scope="ws_streams"):
    return {"scope": scope, "key": key, "value": value}


def gauge(name, steps, results):
    assert len(steps) == len(results), name
    case("gauge", name, "gauge", {"steps": steps}, {"results": results})


gauge("local mode admits up to the limit and a leave frees a slot", [
    enter(0.0, 2, times=3), leave(), enter(1.0, 2), enter(1.0, 2), {"op": "status", "now": 1.0},
], [many(2, 1), True, A, R(1), {"mode": "local", "age_s": None, "level": 2}])
gauge("an entry without a limit is always counted", [
    enter(0.0, None, times=5), {"op": "current"},
], [many(5, 0), [lvl("w1", 5)]])
gauge("other live replicas' rows count with the own current level", [
    enter(0.0, 3), gshared(0.0, "a", ["a", "b"], [("ws_streams", "w1", "a", 1), ("ws_streams", "w1", "b", 1)]),
    gview(1.0, 3), enter(1.0, 3), enter(1.0, 3),
], [A, "ok", {"count": 2, "limit": 3, "mode": "shared"}, A, R(1)])
gauge("a dead replica's row does not count", [
    enter(0.0, 3), gshared(0.0, "a", ["a", "b"], [("ws_streams", "w1", "b", 1), ("ws_streams", "w1", "c", 5)]),
    gview(1.0, 3), enter(1.0, 3),
], [A, "ok", {"count": 2, "mode": "shared"}, A])
gauge("the own row is replaced by the own current level", [
    enter(0.0, 9), gshared(0.0, "a", ["a"], [("ws_streams", "w1", "a", 4)]), gview(0.5, 9), leave(), gview(0.6, 9),
], [A, "ok", {"count": 1}, True, {"count": 0}])
gauge("a read 4.9 s old is still shared", [
    enter(100.0, 9), gshared(100.0, "a", ["b", "c"], [("ws_streams", "w1", "b", 2)]), gview(104.9, 9),
], [A, "ok", {"count": 3, "limit": 9, "mode": "shared"}])
gauge("a read 5.1 s old falls to the local share of the live replicas, self included", [
    enter(100.0, 9), gshared(100.0, "a", ["b", "c"], [("ws_streams", "w1", "b", 2)]), gview(105.1, 9),
    enter(105.1, 9, times=3), {"op": "status", "now": 105.1},
], [A, "ok", {"count": 1, "limit": 3, "mode": "degraded"}, many(2, 1), {"mode": "degraded", "live": 3, "level": 3}])
gauge("local share with an empty live list is the whole limit", [
    gshared(0.0, "a", [], []), enter(10.0, 2, times=3),
], ["ok", many(2, 1)])
gauge("local share with only this replica live is the whole limit", [
    gshared(0.0, "a", ["a"], []), enter(10.0, 2, times=3),
], ["ok", many(2, 1)])
gauge("a limit below the live count still leaves a share of 1", [
    gshared(0.0, "a", ["a", "b", "c"], []), enter(10.0, 2, times=2),
], ["ok", many(1, 1)])
gauge("a viewed key is read by the next tick: the other replicas' levels count before any own stream", [
    gview(0.0, 2), gshared(0.5, "a", ["a", "b"], [("ws_streams", "w1", "b", 2)]), gview(1.0, 2), enter(1.0, 2),
    {"op": "current"},
], [{"count": 0, "limit": 2, "mode": "local"}, "ok", {"count": 2, "limit": 2, "mode": "shared"}, R(1),
    [lvl("w1", 0)]])
gauge("a watched key is dropped 60 s after its last view", [
    gview(0.0, 2), gshared(30.0, "a", ["a"], []), {"op": "current"}, gview(40.0, 2), gshared(100.0, "a", ["a"], []),
    {"op": "current"}, gshared(100.5, "a", ["a"], []), {"op": "current"},
], [{"count": 0}, "ok", [lvl("w1", 0)], {"count": 0}, "ok", [lvl("w1", 0)], "ok", []])
gauge("a leave below zero or of an unknown key changes nothing", [
    leave(), enter(0.0, None), leave(), leave(), leave("w9"), leave("w1", ""),
], [False, A, True, False, False, False])
gauge("a zero level stays reported until the own row is gone", [
    enter(0.0, None), leave(), {"op": "current"},
    gshared(1.0, "a", ["a"], [("ws_streams", "w1", "a", 1)]), {"op": "current"},
    gshared(2.0, "a", ["a"], []), {"op": "current"},
], [A, True, [lvl("w1", 0)], "ok", [lvl("w1", 0)], "ok", []])
gauge("rows of keys the book does not hold are ignored", [
    enter(0.0, 5), gshared(0.0, "a", ["a", "b"], [("ws_streams", "w9", "b", 7)]), gview(0.5, 5, "w9"),
], [A, "ok", {"count": 0, "mode": "shared"}])
gauge("levels are reported sorted by scope and key", [
    enter(0.0, None, "w2"), enter(0.0, None, "w1", "guard_subagents"), enter(0.0, None, "w1"), {"op": "current"},
], [A, A, A, [lvl("w1", 1, "guard_subagents"), lvl("w1", 1), lvl("w2", 1)]])
gauge("invalid inputs refuse and change nothing", [
    enter("nan", 5), enter(0.0, 5, "w1", ""), enter(0.0, 0),
    {"op": "set_shared", "read_at": 0.0, "shared": {"replica": "", "live": [], "rows": []}},
    {"op": "set_shared", "read_at": 0.0, "shared": {"replica": "a", "live": ["x\ny"], "rows": []}},
    {"op": "set_shared", "read_at": 0.0, "raw": '{"replica":"a","live":[],"rows":[],"extra":true}'},
    {"op": "set_shared", "read_at": "inf", "shared": {"replica": "a", "live": [], "rows": []}},
    gview("nan", 5), {"op": "status", "now": 0.0}, {"op": "current"},
], [R(1), R(1), R(1), {"error": "bad_replica"}, {"error": "bad_replica"}, {"error": "bad_input"},
    {"error": "bad_time"}, {"error": "bad_time"}, {"mode": "local", "keys": 0}, []])


# ── freshness ────────────────────────────────────────────────────────────────
def gate(name, out, built=True, healthy=True, invalidated=False, age=0.0, check="none", fail_open=None):
    i = {"built": built, "listener_healthy": healthy, "invalidated": invalidated, "confirm_age_s": age, "check": check}
    if fail_open is not None:
        i["fail_open"] = fail_open
    case("freshness", name, "freshness", i, out)


USE = {"action": "use", "stale": False}
STALE = {"action": "use", "stale": True}
CHECK = {"action": "check", "stale": False}
REBUILD = {"action": "rebuild", "stale": False}
DENY = {"action": "deny", "stale": False}
gate("healthy listener, no invalidation: use, however old", USE, age=30.0)
gate("healthy listener, invalidated: check", CHECK, invalidated=True, age=0.5)
gate("unhealthy listener, confirmed 0.9 s ago: use", USE, healthy=False, age=0.9)
gate("unhealthy listener, confirmed exactly 1 s ago: use", USE, healthy=False, age=1.0)
gate("unhealthy listener, confirmed 1.1 s ago: check", CHECK, healthy=False, age=1.1)
gate("unhealthy listener, never confirmed: check", CHECK, healthy=False, age=None)
gate("unhealthy listener, invalidated, confirmed 0.5 s ago: check", CHECK, healthy=False, invalidated=True, age=0.5)
gate("a negative confirmation age counts as never", CHECK, healthy=False, age=-0.5)
gate("nothing built: rebuild", REBUILD, built=False, age=None)
gate("the check matched: use", USE, healthy=False, age=7.0, check="match")
gate("the check matched but nothing is built: rebuild", REBUILD, built=False, check="match")
gate("the version moved: rebuild", REBUILD, check="moved", invalidated=True)
gate("check failed, healthy, confirmed 4.9 s ago: use stale", STALE, check="failed", age=4.9)
gate("check failed, healthy, confirmed exactly 5 s ago: use stale", STALE, check="failed", age=5.0)
gate("check failed, healthy, confirmed 5.1 s ago: deny", DENY, check="failed", age=5.1)
gate("check failed, unhealthy, confirmed 0.5 s ago: deny", DENY, check="failed", healthy=False, age=0.5)
gate("check failed after an invalidation: deny", DENY, check="failed", invalidated=True, age=1.0)
gate("check or rebuild failed with nothing built: deny", DENY, check="failed", built=False, age=None)
gate("guard: check failed, unhealthy: use stale (fail open)", STALE, check="failed", healthy=False, age=30.0,
     fail_open=True)
gate("guard: check failed with nothing built: use stale (fail open)", STALE, check="failed", built=False, age=None,
     fail_open=True)
gate("guard: fresh by push: use, not stale", USE, fail_open=True)
gate("guard: unhealthy and old: check first", CHECK, healthy=False, age=9.0, fail_open=True)
case("freshness", "an unknown field is refused", "freshness",
     {"built": True, "listener_healthy": True, "invalidated": False, "confirm_age_s": 0.0, "check": "none",
      "extra": 1}, {"error": "bad_input"})
case("freshness", "an unknown check result is refused", "freshness",
     {"built": True, "listener_healthy": True, "invalidated": False, "confirm_age_s": 0.0, "check": "maybe"},
     {"error": "bad_input"})

# ── single use ───────────────────────────────────────────────────────────────
TABLE = {"inserted": "admit", "conflict": "replay", "error": "unavailable", "timeout": "unavailable",
         "skipped": "admit"}
for sh, outcome in TABLE.items():
    case("single_use", f"no local hit, shared {sh}: {outcome}", "single_use", {"local_hit": False, "shared": sh},
         {"outcome": outcome})
    case("single_use", f"local hit, shared {sh}: replay", "single_use", {"local_hit": True, "shared": sh},
         {"outcome": "replay"})
case("single_use", "an unknown shared outcome is refused", "single_use", {"local_hit": False, "shared": "maybe"},
     {"error": "bad_input"})
case("single_use", "nonce digest vector", "single_use_digest", {"key": KEY_HEX, "kind": "nonce", "value": "n-0001"},
     {"digest": su_digest(KEY, "nonce", "n-0001")})
case("single_use", "hop digest of the same value differs", "single_use_digest",
     {"key": KEY_HEX, "kind": "hop", "value": "n-0001"}, {"digest": su_digest(KEY, "hop", "n-0001")})
case("single_use", "digest of an empty value", "single_use_digest", {"key": KEY_HEX, "kind": "nonce", "value": ""},
     {"digest": su_digest(KEY, "nonce", "")})
case("single_use", "digest under another key", "single_use_digest",
     {"key": KEY2.hex(), "kind": "nonce", "value": "n-0001"}, {"digest": su_digest(KEY2, "nonce", "n-0001")})
case("single_use", "digest of a non-ASCII value hashes its UTF-8 bytes", "single_use_digest",
     {"key": KEY_HEX, "kind": "nonce", "value": "né☃"}, {"digest": su_digest(KEY, "nonce", "né☃")})
case("single_use", "the key is case-insensitive and trimmed", "single_use_digest",
     {"key": "  " + KEY_HEX.upper() + "\n", "kind": "nonce", "value": "n-0001"},
     {"digest": su_digest(KEY, "nonce", "n-0001")})
case("single_use", "a short key is refused", "single_use_digest", {"key": KEY_HEX[:62], "kind": "nonce", "value": "x"},
     {"error": "bad_secret"})
case("single_use", "a non-hex key is refused", "single_use_digest",
     {"key": "zz" + KEY_HEX[2:], "kind": "nonce", "value": "x"}, {"error": "bad_secret"})
case("single_use", "an unknown kind is refused", "single_use_digest", {"key": KEY_HEX, "kind": "token", "value": "x"},
     {"error": "bad_kind"})
case("single_use", "the derived key", "single_use_derive_key", {"key": KEY_HEX},
     {"key": keyed(KEY, b"single-use-key").hex()})
case("single_use", "the key fingerprint", "single_use_fingerprint", {"key": KEY_HEX},
     {"fp": keyed(KEY, b"fp")[:4].hex()})
case("single_use", "the fingerprint of a bad key is refused", "single_use_fingerprint", {"key": "00"},
     {"error": "bad_secret"})
case("single_use", "the conversation id is keyed by workspace", "conversation_digest",
     {"key": KEY_HEX, "workspace": "ws_a", "conversation": "0123456789abcdef"},
     {"digest": keyed(KEY, b"trace-conversation", b"ws_a", b"0123456789abcdef")[:8].hex()})
case("single_use", "the conversation id under a bad key is refused", "conversation_digest",
     {"key": "00", "workspace": "ws_a", "conversation": "c"}, {"error": "bad_secret"})

# ── quota ────────────────────────────────────────────────────────────────────
case("quota", "facts name the window and gauge totals", "quota_facts", {"window_total": 41, "gauge_total": 2},
     {"workspace_requests_per_min": 41, "workspace_active_streams": 2})
case("quota", "negative totals count as 0", "quota_facts", {"window_total": -3, "gauge_total": -1},
     {"workspace_requests_per_min": 0, "workspace_active_streams": 0})


def qcheck(name, rpm_count, streams_count, limits, out, streaming=True, now=125.5):
    case("quota", name, "quota_check",
         {"facts": {"workspace_requests_per_min": rpm_count, "workspace_active_streams": streams_count},
          "limits": limits, "streaming": streaming, "now": now}, out)


ALLOW = {"decision": "allow"}
qcheck("under both quotas: allow", 10, 0, {"rpm": 60, "streams": 2}, ALLOW)
qcheck("the last request of the minute fits", 59, 1, {"rpm": 60, "streams": 2}, ALLOW)
qcheck("over the rpm quota: retry at the window end", 60, 0, {"rpm": 60, "streams": 2},
       {"decision": "over", "quota": "rpm", "retry_after": 54})
qcheck("over the streams quota: retry after 1 s", 0, 2, {"rpm": 60, "streams": 2},
       {"decision": "over", "quota": "streams", "retry_after": 1})
qcheck("a request that does not stream ignores the streams quota", 0, 5, {"rpm": 60, "streams": 2}, ALLOW,
       streaming=False)
qcheck("rpm is checked first", 60, 9, {"rpm": 60, "streams": 2}, {"decision": "over", "quota": "rpm"})
qcheck("no quotas: allow", 10**6, 10**6, {"rpm": None, "streams": None}, ALLOW)
qcheck("absent quotas: allow", 10**6, 10**6, {}, ALLOW)
qcheck("a quota of 0 refuses every request", 0, 0, {"rpm": 0}, {"decision": "over", "quota": "rpm"})
qcheck("a time that is not finite retries after a whole window", 60, 0, {"rpm": 60},
       {"decision": "over", "quota": "rpm", "retry_after": 60}, now="nan")
qcheck("an unknown quota field is refused", 0, 0, {"rpm": 1, "tokens": 5}, {"error": "bad_input"})

total = 0
for group, items in cases.items():
    dd = HERE / group
    dd.mkdir(exist_ok=True)
    for old in dd.glob("*.json"):
        old.unlink()
    for i, c in enumerate(items, 1):
        slug = "".join(ch if ch.isalnum() else "-" for ch in c["name"].lower()).strip("-")
        while "--" in slug:
            slug = slug.replace("--", "-")
        (dd / f"{i:02d}-{slug[:60].rstrip('-')}.json").write_text(
            json.dumps(c, indent=1, ensure_ascii=True) + "\n", encoding="utf-8")
    total += len(items)
print(f"{total} cases: " + ", ".join(f"{g} {len(v)}" for g, v in cases.items()))
