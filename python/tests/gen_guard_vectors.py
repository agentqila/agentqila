"""Golden vectors of the runaway guard (context_compiler.guard).

The committed vectors (and the perf baseline) record the behaviour of the Python guard before its logic moved to the
Rust rule engine (crates/cc-rules). The Rust port must reproduce them message for message. Once ``guard.py`` is
Rust-backed (it no longer defines ``_LIMIT_TEXT``), regenerating would record Rust's own output and turn the parity
check into a tautology, so this script refuses to write either file unless ``--force`` is given. ``collect()`` stays
importable: test_guard_vectors.py compares it in memory with the committed file (it never writes).

    cd python && python tests/gen_guard_vectors.py          # writes fixtures/guard_vectors.json
    cd python && python tests/gen_guard_vectors.py --perf   # writes fixtures/guard_perf_baseline.json

The vectors file is deterministic (sorted keys, no timestamps, process-independent fingerprints). The perf file holds
timings, so it is only written on request.

Vector format (all numbers are what the Python guard produced; nothing is hand-written):

    {"prices": {model: cost_tracker.get_pricing(model)},
     "cache_write_prices": {model: [5-minute $/M, 1-hour $/M]},
     "tz_offset_s": local UTC offset at T0 used for day keys (day = date of now + tz_offset_s),
     "defaults": {scope: [warn, block, enabled]},
     "scenarios": [{"name", "settings": {scope: [warn, block, enabled]} (merged over the defaults), "stops": [run ids],
                    "steps": [{"op", "args", "now", "expect"}]}]}

``settings``/``stops`` are applied before the first step (``apply_snapshot``); bases and the day base arrive through
``apply_snapshot`` steps (they only apply to runs the guard already knows). ``execute`` below is the one place that turns
a step into guard calls, so a replay (this module's, or the Rust port's) does exactly what the recorder did.
"""
from __future__ import annotations

import json
import platform
import statistics
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PY = _HERE.parent
for p in (str(_PY),):
    if p not in sys.path:
        sys.path.insert(0, p)

from context_compiler import guard  # noqa: E402
from context_compiler.cost_tracker import get_pricing  # noqa: E402
from context_compiler.guard import (DEFAULT_SETTINGS, GuardRequest, Limit, RunawayGuard, fingerprint,  # noqa: E402
                                    input_hash)
from context_compiler.llm_usage import cache_write_prices  # noqa: E402

FIXTURES = _HERE / "fixtures"
VECTORS_PATH = FIXTURES / "guard_vectors.json"
PERF_PATH = FIXTURES / "guard_perf_baseline.json"

ROOT = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
ROOT2 = "c4b3a291-8877-4655-a433-221100ffeedd"
OPUS, SONNET, HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5"
MODELS = (OPUS, SONNET, HAIKU)
#: A fixed instant (2026-10-12 04:30:00 UTC = 10:00 in UTC+5:30). The guard derives its day key from LOCAL time, so the
#: vectors are only reproducible on a machine whose UTC offset at T0 equals TZ_OFFSET_S (recorded in the file as
#: "tz_offset_s" so a port can derive the same day keys: day = date of (now + tz_offset_s)).
T0 = 1791779400.0
TZ_OFFSET_S = 19800


def local_offset_s() -> int:
    """This machine's UTC offset at T0 (what the guard's day keys use)."""
    return time.localtime(T0).tm_gmtoff


def next_midnight(t: float) -> float:
    """The first instant of the next local day after `t`, plus 30 s (offset taken at T0; no DST in the scenarios)."""
    return t + (86400 - (t + TZ_OFFSET_S) % 86400) + 30


# ---------------------------------------------------------------- executing steps

def python_backed() -> bool:
    """True when ``guard`` is the Python guard the committed vectors were recorded from."""
    return RunawayGuard.__module__ == "context_compiler.guard" and hasattr(guard, "_LIMIT_TEXT")


def _limits(settings: dict | None) -> dict:
    """Scenario settings as Limits. The vectors record the Python guard, which warned on every request: the spend
    and turn warnings replay with repeat every_request (their shipped default is now crossing / double)."""
    out = {k: Limit(v[0], v[1], bool(v[2])) for k, v in (settings or {}).items()}
    for k in ("session_usd", "subagent_usd", "day_usd", "session_turns"):
        lim = out.get(k, DEFAULT_SETTINGS[k])
        out[k] = Limit(lim.warn, lim.block, lim.enabled, repeat="every_request")
    return out


def _fp(spec: dict | None):
    """Rebuild a fingerprint from its recorded pieces (process-independent inputs)."""
    if spec is None:
        return None
    data = {"model": spec["model"], "system": spec["system"],
            "tools": [{"name": "tools", "description": spec["tools"]}] if spec["tools"] else []}
    return fingerprint(data, pieces=[(pos, text) for pos, text in spec["history"]])


def _plain(value):
    """JSON round trip: tuples become lists, so a result equals what the file holds."""
    return json.loads(json.dumps(value))


def _decision(d) -> dict:
    return _plain({
        "findings": [{"kind": f.kind, "action": f.action, "message": f.message, "usd": round(float(f.usd), 6),
                      "key": f.key} for f in d.findings],
        "events": d.events,
        "block": d.block.kind if d.block is not None else None,
        "cache": d.cache, "runaway": d.runaway, "at": d.at})


def execute(g: RunawayGuard, op: str, args: dict, now: float) -> dict:
    """One step against `g`; returns the recorded expectation."""
    if op == "check":
        req = GuardRequest(run_id=args["run_id"], root_run_id=args["root_run_id"], turn_seq=args["turn_seq"],
                           conv=args["conv"], model=args["model"], body_bytes=args["body_bytes"],
                           request_id=args["request_id"], fingerprint=_fp(args["fingerprint"]), now=now,
                           tool_use_id=args["tool_use_id"])
        return _decision(g.check(req))
    if op == "record_usage":
        meta = dict(args["meta"])
        meta["guard_fp"] = _fp(meta.pop("fingerprint", None))
        g.record_usage(meta, args["usage"], now)
        return {}
    if op == "note_tool_call":
        g.note_tool_call(args["run_id"], args["tool_use_id"], args["name"], args["ihash"])
        return {}
    if op == "note_result":
        g.note_result(args["run_id"], args["tool_use_id"], args["is_error"])
        return {}
    if op == "apply_snapshot":
        g.apply_snapshot(settings=_limits(args["settings"]) if args.get("settings") is not None else None,
                         stops=args.get("stops"), bases=args.get("bases"),
                         day=tuple(args["day"]) if args.get("day") is not None else None)
        return _plain({"roots_needing_base": g.roots_needing_base(), "day_needs_base": g.day_needs_base()})
    if op == "status":
        return _plain(g.status(session=args.get("session"), now=now))
    if op == "active_conversations":
        return _plain(g.active_conversations(now))
    raise ValueError(f"unknown op {op}")


def recorded_prices():
    """The price table the vectors were recorded with ({model: price}, from the committed file), or None before the
    first recording. Replays price spend with it, not with today's cost_tracker table: the vectors are a frozen record
    of the guard's decisions, and a later price correction must not turn them into failures."""
    if not VECTORS_PATH.exists():
        return None
    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))["prices"]


def pin_recorded_prices(g: RunawayGuard) -> RunawayGuard:
    """Give a guard the recorded price table (models not in it fall back to the guard's default price)."""
    prices = recorded_prices()
    if prices is not None:
        g.engine.set_prices(json.dumps({"models": [[m, v] for m, v in prices.items()],
                                        "default": json.loads(guard._PRICES_JSON)["default"]}))
    return g


def new_guard(scn: dict, clock) -> RunawayGuard:
    """A fresh guard for a recorded scenario (its settings, stops and bases applied), on the recorded prices."""
    g = pin_recorded_prices(RunawayGuard(settings=_limits(scn["settings"]), clock=clock))
    if scn["stops"]:
        g.apply_snapshot(stops=scn["stops"])
    return g


def replay(scn: dict) -> list:
    """Run a recorded scenario's steps on a fresh guard; the list of expectations produced."""
    clock = [scn["steps"][0]["now"] if scn["steps"] else T0]
    g = new_guard(scn, lambda: clock[0])
    out = []
    for st in scn["steps"]:
        clock[0] = st["now"]
        out.append(execute(g, st["op"], st["args"], st["now"]))
    return out


# ---------------------------------------------------------------- recording

def _usage(inp=1000, out=100, cr=0, cw=0, cw1h=0) -> dict:
    """An Anthropic response usage object (cw = all cache writes, cw1h = the 1-hour part of them)."""
    return {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cr,
            "cache_creation_input_tokens": cw,
            "cache_creation": {"ephemeral_1h_input_tokens": cw1h, "ephemeral_5m_input_tokens": cw - cw1h}}


def hist(n: int, edit: dict | None = None) -> list:
    """n history pieces [position, text]; `edit` replaces some pieces' text (position -> text)."""
    edit = edit or {}
    return [[i, edit.get(i, f"message {i}: " + "lorem ipsum dolor sit amet " * 8)] for i in range(n)]


def FP(model=OPUS, system="You are Claude Code, an agent.", tools="Bash Read Edit Grep", history=None) -> dict:
    return {"model": model, "system": system, "tools": tools, "history": history if history is not None else hist(4)}


class Sc:
    """Records one scenario while replaying it on a live guard."""

    def __init__(self, name, settings=None, stops=None):
        self.name = name
        self.settings = {k: list(v) for k, v in (settings or {}).items()}
        self.stops = sorted(stops or [])
        self.steps: list = []
        self.t = T0
        self._seq = 0
        self.last_at: dict = {}
        self.g = new_guard(self.as_dict(), lambda: self.t)

    def as_dict(self) -> dict:
        return {"name": self.name, "settings": self.settings, "stops": self.stops, "steps": self.steps}

    def step(self, op, args, now):
        self.t = now
        expect = execute(self.g, op, args, now)
        self.steps.append({"op": op, "args": args, "now": now, "expect": expect})
        return expect

    def check(self, now, run=ROOT, root=ROOT, turn=1, conv="c1", model=OPUS, body=4000, fp=None, rid=None,
              tool_use_id=""):
        self._seq += 1
        e = self.step("check", {"run_id": run, "root_run_id": root, "turn_seq": turn, "conv": conv, "model": model,
                                "body_bytes": body, "request_id": rid or f"req-{self._seq}", "tool_use_id": tool_use_id,
                                "fingerprint": fp}, now)
        self.last_at[(run, conv)] = e["at"]
        return e

    def usage(self, now, usage, run=ROOT, root=ROOT, conv="c1", model=OPUS, body=4000, fp=None, client=None,
              at=None, with_conv=True):
        """record_usage; guard_at defaults to the start of the latest check of (run, conv)."""
        meta = {"run_id": run, "root_run_id": root, "model": model, "request_bytes_sent": body, "fingerprint": fp,
                "guard_at": self.last_at.get((run, conv), now) if at is None else at}
        if with_conv:
            meta["conv"] = conv
        if client:
            meta["client"] = client
        return self.step("record_usage", {"meta": meta, "usage": usage}, now)

    def tool_call(self, now, tool_use_id, name, tool_input, run=ROOT):
        return self.step("note_tool_call", {"run_id": run, "tool_use_id": tool_use_id, "name": name,
                                            "input": tool_input, "ihash": input_hash(tool_input)}, now)

    def result(self, now, tool_use_id, is_error=False, run=ROOT):
        return self.step("note_result", {"run_id": run, "tool_use_id": tool_use_id, "is_error": is_error}, now)

    def snapshot(self, now, settings=None, stops=None, bases=None, day=None):
        return self.step("apply_snapshot", {"settings": settings, "stops": stops, "bases": bases,
                                            "day": list(day) if day is not None else None}, now)

    def status(self, now, session=None, **kw):
        args = {} if session is None else {"session": session}
        return self.step("status", args, now)

    def active(self, now):
        return self.step("active_conversations", {}, now)


def _day_key(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(t))


# ---------------------------------------------------------------- scenarios

def s_session_spend() -> Sc:
    sc = Sc("session_spend_warn_then_block", {"session_usd": (0.5, 2.0, True)})
    sc.check(T0, body=4000)                                       # ~$0.001: passed
    sc.usage(T0 + 1, _usage(inp=50_000, out=1000))                # $0.22 recorded; the next estimate ~$0.2
    sc.check(T0 + 10, turn=2, body=4000)                          # ~$0.42: passed
    sc.usage(T0 + 11, _usage(inp=60_000, out=1000))               # $0.26 more
    sc.check(T0 + 20, turn=3, body=4000)                          # ~$0.72: warn
    sc.check(T0 + 21, turn=3, body=4000, rid="retry-1")           # same request again: no second event
    sc.usage(T0 + 22, _usage(inp=200_000, out=5000))              # $0.9 more
    sc.check(T0 + 30, turn=4, body=4000)                          # ~$2.3 with the estimate: block
    sc.check(T0 + 31, turn=4, body=4000, rid="retry-2")           # blocked again: reported again
    sc.status(T0 + 32, ROOT)
    return sc


def s_subagent() -> Sc:
    sc = Sc("subagent_spend_warn_and_result_ends_run", {"subagent_usd": (0.5, None, True)})
    sc.check(T0, body=4000)
    sc.tool_call(T0 + 1, "toolu_task1", "Task", {"prompt": "explore the repo", "subagent_type": "explorer"})
    sc.check(T0 + 2, run=CHILD, turn=1, conv="s1", tool_use_id="toolu_task1", body=4000)
    sc.usage(T0 + 3, _usage(inp=20000, out=500), run=CHILD, conv="s1", fp=FP(history=hist(2)))
    sc.check(T0 + 4, run=CHILD, turn=2, conv="s1", tool_use_id="toolu_task1", body=400_000,
             fp=FP(history=hist(3)))                               # child spend + estimate >= $0.5 -> warn
    sc.check(T0 + 5, run=CHILD, turn=2, conv="s1", tool_use_id="toolu_task1", body=400_000,
             fp=FP(history=hist(3)), rid="again")                  # deduped
    sc.status(T0 + 6, CHILD)
    sc.result(T0 + 10, "toolu_task1", False)                       # the subagent's result went back: its run is done
    sc.status(T0 + 11)
    sc.status(T0 + 12, CHILD)
    sc.check(T0 + 20, run=CHILD, turn=3, conv="s1", tool_use_id="toolu_task1", body=400_000,
             fp=FP(history=hist(4)))                               # the child runs again: not done any more
    sc.status(T0 + 21)
    return sc


def s_day() -> Sc:
    sc = Sc("day_spend_base_and_midnight_rollover", {"day_usd": (0.3, 1.0, True)})
    sc.check(T0, body=4000)
    sc.step("apply_snapshot", {"settings": None, "stops": None, "bases": None, "day": [_day_key(T0), 0.25]}, T0 + 1)
    sc.check(T0 + 2, turn=2, body=80_000)                          # 0.25 base + ~$0.08 estimate -> warn
    sc.usage(T0 + 3, _usage(inp=50_000, out=1000))
    sc.check(T0 + 4, turn=3, body=120_000)                         # more spend -> block at >= $1.0?
    sc.step("apply_snapshot", {"settings": None, "stops": None, "bases": None, "day": [_day_key(T0), 9.0]}, T0 + 5)
    sc.check(T0 + 6, turn=3, body=120_000, rid="after-second-base")  # base applies once: unchanged
    midnight = next_midnight(T0)
    sc.check(midnight, turn=4, body=4000)                          # next day: live and base reset
    sc.step("apply_snapshot", {"settings": None, "stops": None, "bases": None, "day": [_day_key(midnight), 0.4]},
            midnight + 1)
    sc.check(midnight + 2, turn=5, body=4000)                      # new day base 0.4 -> warn for the new day key
    sc.step("apply_snapshot", {"settings": None, "stops": None, "bases": None, "day": [_day_key(T0), 5.0]},
            midnight + 3)                                          # yesterday's base: ignored
    sc.check(midnight + 4, turn=5, body=4000, rid="stale-day-base")
    return sc


def s_turns_bases() -> Sc:
    sc = Sc("turns_and_spend_with_preboot_bases",
            {"session_turns": (5.0, 8.0, True), "session_usd": (1.0, None, True), "subagent_usd": (0.4, None, True)})
    sc.check(T0, turn=1, body=4000)
    sc.snapshot(T0 + 1, bases={ROOT: {"family_cost": 1.5, "turns": 4, "runs": {ROOT: 1.0, CHILD: 0.5}}})
    sc.check(T0 + 2, turn=1, body=4000)                            # turns floor 4; spend 1.5 + estimate -> warn
    sc.check(T0 + 3, turn=5, body=4000)                            # turn 5: turns warn
    sc.check(T0 + 4, run=CHILD, turn=5, conv="s1", body=4000)      # child base 0.5 -> subagent warn
    sc.snapshot(T0 + 5, bases={ROOT: {"family_cost": 99.0, "turns": 99, "runs": {ROOT: 99.0}}})  # applied once: ignored
    sc.check(T0 + 6, turn=8, body=4000)                            # turn 8: block
    sc.check(T0 + 7, turn=9, body=4000)
    sc.status(T0 + 8, ROOT)
    sc.status(T0 + 9, CHILD)
    return sc


def s_loop() -> Sc:
    sc = Sc("loop_three_in_ten_then_again", {"loop": (3.0, None, True)})
    sc.check(T0)                                                   # creates the run
    t = T0 + 1
    same = {"command": "pytest -x tests/test_a.py"}
    for i in range(3):
        sc.tool_call(t, f"toolu_a{i}", "Bash", same)
        t += 1
    sc.check(t, turn=2)                                            # 3 identical in the window -> warn (occurrence 0)
    t += 1
    sc.check(t, turn=2, rid="retry")                               # deduped
    t += 1
    for i in range(7):
        sc.tool_call(t, f"toolu_b{i}", "Read", {"file_path": f"/src/mod{i}.py"})
        t += 1
    sc.check(t, turn=3)                                            # window full: 3 same + 7 different; still 3 -> warn
    t += 1
    sc.tool_call(t, "toolu_c0", "Grep", {"pattern": "def main"})   # a different call: the oldest of the three leaves
    t += 1
    sc.check(t, turn=4)
    t += 1
    for i, ext in enumerate(("py", "rs", "md")):
        sc.tool_call(t, f"toolu_c{i + 1}", "Grep", {"pattern": f"TODO.*{ext}"})
        t += 1
    sc.check(t, turn=5)                                            # all three same calls left the window: no loop
    t += 1
    for i in range(3):
        sc.tool_call(t, f"toolu_d{i}", "Bash", same)               # the loop again
        t += 1
    sc.check(t, turn=6)                                            # new occurrence -> new key -> new warning
    t += 1
    sc.check(t, turn=6, rid="retry2")
    return sc


def s_no_progress() -> Sc:
    sc = Sc("no_progress_streak_block_release_reset", {"no_progress": (3.0, 5.0, True)})
    sc.check(T0)
    t = T0 + 1

    def fail(i):
        nonlocal t
        sc.tool_call(t, f"toolu_e{i}", "Bash", {"command": f"make {i}"})
        sc.result(t + 1, f"toolu_e{i}", True)
        t += 2

    for i in range(2):
        fail(i)
    sc.check(t, turn=2)                                            # 2 errors: nothing
    t += 1
    fail(2)
    sc.check(t, turn=3)                                            # 3: warn
    t += 1
    for i in (3, 4):
        fail(i)
    sc.check(t, turn=4)                                            # 5: block (one-shot)
    t += 1
    sc.check(t, turn=4, rid="continue")                            # the user retried: released, downgraded to warn
    t += 1
    sc.check(t, turn=4, rid="continue-2")
    t += 1
    sc.tool_call(t, "toolu_ok", "Bash", {"command": "echo ok"})
    sc.result(t + 1, "toolu_ok", False)                            # a success resets the streak
    t += 2
    sc.check(t, turn=5)
    t += 1
    for i in range(10, 15):
        fail(i)
    sc.check(t, turn=6)                                            # a new streak: a new key, blocks again
    t += 1
    sc.result(t, "toolu_unknown", True)                            # a result for a call never seen: not counted
    sc.check(t + 1, turn=6, rid="after-unknown")
    return sc


def s_cache_loss() -> Sc:
    sc = Sc("cache_loss_causes_and_expiry", {"cache_loss_usd": (0.05, None, True)})
    base = FP()
    # first request of the conversation: no fingerprint of a previous request yet
    sc.check(T0, fp=base)
    sc.usage(T0 + 5, _usage(inp=50, out=300, cr=0, cw=200_000), fp=base)           # 5-minute cache write
    sc.check(T0 + 60, turn=2, fp=FP(history=hist(5)), rid="warm")                  # append-only: predicted hit
    sc.usage(T0 + 65, _usage(inp=40, out=300, cr=200_000, cw=2_000), fp=FP(history=hist(5)))
    cur = FP(history=hist(5))
    # model change (warn): re-caches ~202k tokens at the sonnet write price
    sc.check(T0 + 120, turn=3, model=SONNET, fp=FP(model=SONNET, history=hist(6)), rid="switch")
    sc.check(T0 + 121, turn=3, model=SONNET, fp=FP(model=SONNET, history=hist(6)), rid="switch-again")  # deduped
    # the same switch with a block setting: blocked once (one-shot)
    sc.snapshot(T0 + 130, settings={"cache_loss_usd": [0.05, 0.4, True]})
    sc.check(T0 + 131, turn=3, model=SONNET, fp=FP(model=SONNET, history=hist(6)), rid="switch-block")
    sc.check(T0 + 132, turn=3, model=SONNET, fp=FP(model=SONNET, history=hist(6)), rid="switch-block-2")  # released
    sc.check(T0 + 133, turn=3, model=HAIKU, fp=FP(model=HAIKU, history=hist(6)), rid="switch-haiku")   # under block
    # the model change goes through: commit that conversation state, then change history
    sc.usage(T0 + 140, _usage(inp=40, out=300, cr=0, cw=202_000), model=SONNET,
             fp=FP(model=SONNET, history=hist(6)), at=T0 + 133)
    sc.snapshot(T0 + 141, settings={"cache_loss_usd": [0.05, None, True]})
    edited = hist(6, {2: "message 2: edited by the client"})
    sc.check(T0 + 150, turn=4, model=SONNET, fp=FP(model=SONNET, history=edited), rid="history")
    sc.usage(T0 + 151, _usage(inp=40, out=300, cr=100, cw=202_000), model=SONNET,
             fp=FP(model=SONNET, history=edited))
    sc.check(T0 + 160, turn=5, model=SONNET, fp=FP(model=SONNET, system="You are Claude Code. New CLAUDE.md.",
                                                    history=hist(7, {2: "message 2: edited by the client"})),
             rid="system")
    sc.usage(T0 + 161, _usage(inp=40, out=300, cr=0, cw=202_000), model=SONNET,
             fp=FP(model=SONNET, system="You are Claude Code. New CLAUDE.md.",
                   history=hist(7, {2: "message 2: edited by the client"})))
    sc.check(T0 + 170, turn=6, model=SONNET, fp=FP(model=SONNET, system="You are Claude Code. New CLAUDE.md.",
                                                    tools="Bash Read Edit Grep Mcp", history=hist(7, {2: "message 2: edited by the client"})),
             rid="tools")
    fp_sys = FP(model=SONNET, system="You are Claude Code. New CLAUDE.md.", tools="Bash Read Edit Grep Mcp",
                history=hist(7, {2: "message 2: edited by the client"}))
    sc.usage(T0 + 171, _usage(inp=40, out=300, cr=0, cw=202_000), model=SONNET, fp=fp_sys)
    # 5-minute cache expires after 6 minutes: warning shown
    sc.check(T0 + 171 + 360, turn=7, model=SONNET, fp=fp_sys, rid="expired-1")
    sc.usage(T0 + 171 + 361, _usage(inp=40, out=300, cr=0, cw=202_000), model=SONNET, fp=fp_sys)
    # a second expiry within 30 minutes of the shown one: kept as a passed note, not shown
    sc.check(T0 + 171 + 361 + 400, turn=8, model=SONNET, fp=fp_sys, rid="expired-2")
    sc.usage(T0 + 171 + 361 + 401, _usage(inp=40, out=300, cr=0, cw=202_000), model=SONNET, fp=fp_sys)
    # more than 30 minutes after the shown one: shown again (and a gap inside the limit before it)
    late = T0 + 171 + 360 + 1900
    sc.check(late, turn=9, model=SONNET, fp=fp_sys, rid="expired-3")
    # a warm check shortly after a usage keeps the cache warm
    sc.usage(late + 1, _usage(inp=40, out=300, cr=0, cw=202_000, cw1h=202_000), model=SONNET, fp=fp_sys)  # 1-hour write
    sc.check(late + 400, turn=10, model=SONNET, fp=fp_sys, rid="1h-warm")          # 6.7 min later: still warm (1-hour)
    sc.check(late + 61 * 60 + 1, turn=11, model=SONNET, fp=fp_sys, rid="1h-expired")  # 61 min: expired
    # a small prefix: predicted miss under the warning threshold
    small = FP(history=hist(2))
    sc.check(T0, run=CHILD, conv="small", fp=small, rid="small-1", tool_use_id="toolu_small")
    sc.usage(T0 + 1, _usage(inp=30, out=50, cr=0, cw=1000), run=CHILD, conv="small", fp=small)
    sc.check(T0 + 30, run=CHILD, conv="small", fp=FP(history=hist(2, {0: "message 0: rewritten"})), rid="small-2")
    return sc


def s_stops() -> Sc:
    sc = Sc("stop_requests", {})
    sc.check(T0)
    sc.check(T0 + 1, run=CHILD, conv="s1", tool_use_id="toolu_t")
    sc.snapshot(T0 + 2, stops=[ROOT])
    sc.check(T0 + 3, turn=2)                                       # stopped root
    sc.check(T0 + 4, run=CHILD, turn=2, conv="s1", tool_use_id="toolu_t")  # its subagent is stopped with it
    sc.check(T0 + 5, turn=2, rid="retry")                          # stop block reported again
    sc.snapshot(T0 + 6, stops=[])                                  # un-stop
    sc.check(T0 + 7, turn=3)
    sc.check(T0 + 8, run=CHILD, turn=3, conv="s1", tool_use_id="toolu_t")
    sc.snapshot(T0 + 9, stops=[CHILD])                             # only the subagent
    sc.check(T0 + 10, turn=4)
    sc.check(T0 + 11, run=CHILD, turn=4, conv="s1", tool_use_id="toolu_t")
    sc.snapshot(T0 + 12, stops=[CHILD, ROOT])
    sc.check(T0 + 13, run=CHILD, turn=5, conv="s1", tool_use_id="toolu_t")  # both: the first match is reported
    sc.snapshot(T0 + 14, stops=None)                               # stops None: unchanged
    sc.check(T0 + 15, run=CHILD, turn=5, conv="s1", tool_use_id="toolu_t")
    sc.snapshot(T0 + 16, stops=[])
    sc.check(T0 + 17, run=CHILD, turn=6, conv="s1", tool_use_id="toolu_t")
    return sc


_ALL_BLOCK = {
    "session_usd": [0.0001, 0.0002, True], "subagent_usd": [0.0001, 0.0002, True], "day_usd": [0.0001, 0.0002, True],
    "session_turns": [1.0, 2.0, True], "loop": [2.0, 3.0, True], "no_progress": [1.0, 2.0, True],
    "cache_loss_usd": [0.01, 0.02, True]}


def s_priority() -> Sc:
    sc = Sc("multiple_blocks_follow_priority", dict(_ALL_BLOCK))
    prev = FP(history=hist(3))
    sc.check(T0, turn=1)
    sc.check(T0 + 1, run=CHILD, turn=1, conv="s1", tool_use_id="toolu_t", fp=prev)
    sc.usage(T0 + 2, _usage(inp=20_000, out=500, cr=0, cw=60_000), run=CHILD, conv="s1", fp=prev)
    for i in range(3):                                             # 3 identical calls and 3 failures in the child
        sc.tool_call(T0 + 3 + i, f"toolu_l{i}", "Bash", {"command": "false"}, run=CHILD)
        sc.result(T0 + 10 + i, f"toolu_l{i}", True, run=CHILD)
    t = T0 + 20
    req = dict(run=CHILD, turn=3, conv="s1", model=SONNET, body=40_000, tool_use_id="toolu_t",
               fp=FP(model=SONNET, history=hist(4)))
    sc.snapshot(t, stops=[CHILD])
    sc.check(t + 1, rid="p-stopped", **req)                       # stopped wins over everything
    sc.snapshot(t + 2, stops=[])
    order = ["session_usd", "subagent_usd", "day_usd", "session_turns", "loop", "no_progress", "cache_loss_usd"]
    for n, kind in enumerate(order):
        enabled = {k: v for k, v in _ALL_BLOCK.items() if k in order[n:]}
        disabled = {k: [v[0], v[1], False] for k, v in _ALL_BLOCK.items() if k not in order[n:]}
        sc.snapshot(t + 3 + n * 3, settings={**disabled, **enabled})
        sc.check(t + 4 + n * 3, rid=f"p-{kind}", **req)           # the highest-priority enabled block is reported
    sc.snapshot(t + 40, settings={k: [v[0], None, True] for k, v in _ALL_BLOCK.items()})
    sc.check(t + 41, rid="p-warn-only", **req)
    return sc


def s_limit_variants() -> Sc:
    sc = Sc("disabled_none_warn_none_block", {
        "session_usd": (0.0001, 0.0002, False),                    # disabled: nothing even over both limits
        "subagent_usd": (None, 0.0002, True),                      # no warning level, block only
        "day_usd": (0.0001, None, True),                           # warning only
        "session_turns": (None, 3.0, True),                        # block at 3, no warning before
        "loop": (None, None, True),                                # no thresholds at all
        "no_progress": (2.0, None, False),                         # disabled with a warn value
        "cache_loss_usd": (None, None, True)})
    prev = FP()
    sc.check(T0, turn=1)
    sc.check(T0 + 1, run=CHILD, turn=1, conv="s1", tool_use_id="toolu_t", fp=prev)
    sc.usage(T0 + 2, _usage(inp=20_000, out=500, cr=0, cw=10_000), run=CHILD, conv="s1", fp=prev)
    for i in range(4):
        sc.tool_call(T0 + 3 + i, f"toolu_x{i}", "Bash", {"command": "false"}, run=CHILD)
        sc.result(T0 + 10 + i, f"toolu_x{i}", True, run=CHILD)
    for turn in (1, 2, 3, 4):
        sc.check(T0 + 20 + turn, run=CHILD, turn=turn, conv="s1", model=SONNET, body=40_000, tool_use_id="toolu_t",
                 fp=FP(model=SONNET, history=hist(3)), rid=f"v-{turn}")
    sc.snapshot(T0 + 30, settings={"cache_loss_usd": [0.01, None, False]})
    sc.check(T0 + 31, run=CHILD, turn=5, conv="s1", model=SONNET, body=40_000, tool_use_id="toolu_t",
             fp=FP(model=SONNET, history=hist(3)), rid="v-cache-disabled")
    sc.snapshot(T0 + 32, settings={"cache_loss_usd": [0.01, None, True], "loop": [2.0, None, True]})
    sc.check(T0 + 33, run=CHILD, turn=5, conv="s1", model=SONNET, body=40_000, tool_use_id="toolu_t",
             fp=FP(model=SONNET, history=hist(3)), rid="v-cache-enabled")
    return sc


def s_status() -> Sc:
    sc = Sc("status_and_active_conversations", {"session_usd": (0.001, None, True)})
    fp1, fp2, fp3 = FP(history=hist(3)), FP(history=hist(2)), FP(history=hist(5))
    sc.status(T0)                                                  # nothing yet: safe to restart
    sc.check(T0, run=ROOT, conv="c1", fp=fp1, body=40_000)
    sc.usage(T0 + 2, _usage(inp=100, out=400, cr=0, cw=50_000), run=ROOT, conv="c1", fp=fp1, body=40_000)
    sc.check(T0 + 3, run=ROOT, conv="title", fp=FP(history=hist(1)), body=800)   # a side call (title)
    sc.usage(T0 + 4, _usage(inp=100, out=20, cr=0, cw=600), run=ROOT, conv="title", body=800, fp=FP(history=hist(1)))
    sc.tool_call(T0 + 5, "toolu_a", "Task", {"prompt": "dig"}, run=ROOT)
    sc.check(T0 + 6, run=CHILD, root=ROOT, conv="s1", fp=fp2, tool_use_id="toolu_a", body=20_000)
    sc.usage(T0 + 7, _usage(inp=100, out=300, cr=0, cw=20_000), run=CHILD, conv="s1", fp=fp2, body=20_000)
    sc.check(T0 + 8, run=ROOT2, root=ROOT2, conv="c1", fp=fp3, body=60_000)
    sc.usage(T0 + 9, _usage(inp=100, out=300, cr=0, cw=30_000, cw1h=30_000), run=ROOT2, root=ROOT2, conv="c1", fp=fp3,
             body=60_000, client="claude_code")
    sc.check(T0 + 10, run=ROOT, turn=2, conv="c1", fp=FP(history=hist(4)), body=40_000)   # a warning for ROOT
    sc.status(T0 + 100)
    sc.status(T0 + 101, ROOT)
    sc.status(T0 + 102, CHILD)
    sc.status(T0 + 103, ROOT2)
    sc.status(T0 + 104, "no-such-run")
    sc.active(T0 + 105)
    sc.result(T0 + 110, "toolu_a", False, run=ROOT)                # the subagent is done
    sc.status(T0 + 111)
    sc.status(T0 + 112, CHILD)
    sc.check(T0 + 120, run=CHILD, root=ROOT, conv="s1", fp=fp2, tool_use_id="toolu_a", body=20_000, turn=2)  # not done
    sc.status(T0 + 121)
    sc.status(T0 + 400)                                            # 5-minute caches are cold, the 1-hour one warm
    sc.status(T0 + 401, ROOT)
    sc.status(T0 + 3700)                                           # all cold: safe to restart
    sc.active(T0 + 3700)
    return sc


def _scenarios() -> list:
    makers = (s_session_spend, s_subagent, s_day, s_turns_bases, s_loop, s_no_progress, s_cache_loss, s_stops,
              s_priority, s_limit_variants, s_status)
    return [m().as_dict() for m in makers]


def collect() -> dict:
    """Everything the vectors file holds, as plain JSON-able data."""
    return _plain({
        "prices": recorded_prices() or {m: get_pricing(m) for m in MODELS},
        "cache_write_prices": {m: list(cache_write_prices(m)) for m in MODELS},
        "tz_offset_s": local_offset_s(),
        "defaults": {k: [v.warn, v.block, v.enabled] for k, v in DEFAULT_SETTINGS.items()},
        "scenarios": _scenarios()})


def dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, indent=1, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------- perf

def build_perf_request():
    """A 3 MB fingerprinted history (1500 pieces of 2 KB), the previous request's state committed on the guard."""
    pieces = [(i, f"{i:05d} " + "x" * 2043) for i in range(1500)]
    data = {"model": OPUS, "system": "s" * 20_000, "tools": [{"name": "t", "description": "d" * 20_000}]}
    return data, pieces


def measure_perf(calls: int = 500, warmup: int = 5) -> dict:
    data, pieces = build_perf_request()
    fp = fingerprint(data, pieces=pieces)
    g = RunawayGuard(clock=lambda: T0 + 30)
    meta = {"run_id": ROOT, "root_run_id": ROOT, "conv": "c1", "model": OPUS, "request_bytes_sent": 3_000_000,
            "guard_fp": fp, "guard_at": T0}
    g.record_usage(meta, _usage(inp=100, out=400, cr=0, cw=750_000), T0)

    def req():
        # a fresh, equal fingerprint per request, as the proxy takes one: the history comparison cannot short-circuit
        return GuardRequest(run_id=ROOT, root_run_id=ROOT, turn_seq=2, conv="c1", model=OPUS, body_bytes=3_000_000,
                            request_id="perf", fingerprint=fingerprint(data, pieces=pieces), now=T0 + 30)

    for _ in range(warmup):
        g.check(req())
    times = []
    for _ in range(calls):
        r = req()
        t0 = time.perf_counter()
        g.check(r)
        times.append((time.perf_counter() - t0) * 1000.0)
    times.sort()
    return {"history_pieces": len(pieces), "history_bytes": sum(len(t) for _, t in pieces), "calls": calls,
            "warmup": warmup, "p50_ms": round(statistics.median(times), 4),
            "p95_ms": round(times[int(len(times) * 0.95) - 1], 4), "python": platform.python_version()}


def main(argv: list) -> int:
    print("guard module:", guard.__file__)
    if not python_backed() and "--force" not in argv:
        print("refusing to write: context_compiler.guard is no longer the Python guard (no _LIMIT_TEXT), and the "
              "committed files record the Python guard (pass --force to overwrite them anyway)", file=sys.stderr)
        return 2
    FIXTURES.mkdir(parents=True, exist_ok=True)
    if "--perf" in argv:
        res = measure_perf()
        PERF_PATH.write_text(dumps(res), encoding="utf-8", newline="\n")
        print("perf:", res)
    else:
        data = collect()
        VECTORS_PATH.write_text(dumps(data), encoding="utf-8", newline="\n")
        print("scenarios:", {s["name"]: len(s["steps"]) for s in data["scenarios"]})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
