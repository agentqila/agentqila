"""Guard parity through the Python wrapper: every scenario recorded from the old Python runaway guard
(fixtures/guard_vectors.json) replayed through `guard.RunawayGuard`, which now wraps the Rust rule engine. Every
step's result must equal the recorded one; all mismatches are reported at once.

Day keys use the machine's local UTC offset, so the replay only runs where it equals the vectors' `tz_offset_s`
(as in test_guard_vectors.py)."""
import json
import time
from pathlib import Path

import pytest

from context_compiler import _core
from context_compiler.guard import DEFAULT_SETTINGS, GuardRequest, Limit, RunawayGuard, fingerprint

import gen_guard_vectors as gen  # noqa: E402  (the recorded price table for replays)

VECTORS = Path(__file__).resolve().parent / "fixtures" / "guard_vectors.json"
T0 = 1791779400.0


def _vectors() -> dict:
    return json.loads(VECTORS.read_text(encoding="utf-8"))


def _limits(settings):
    """Scenario settings as Limits. The vectors record the Python guard, which warned on every request: the spend
    and turn warnings replay with repeat every_request (their shipped default is now crossing / double)."""
    out = {k: Limit(v[0], v[1], bool(v[2])) for k, v in (settings or {}).items()}
    for k in ("session_usd", "subagent_usd", "day_usd", "session_turns"):
        lim = out.get(k, DEFAULT_SETTINGS[k])
        out[k] = Limit(lim.warn, lim.block, lim.enabled, repeat="every_request")
    return out


def _fp(spec):
    if spec is None:
        return None
    data = {"model": spec["model"], "system": spec["system"],
            "tools": [{"name": "tools", "description": spec["tools"]}] if spec["tools"] else []}
    return fingerprint(data, pieces=[(pos, text) for pos, text in spec["history"]])


def _plain(value):
    return json.loads(json.dumps(value))


def _step(g: RunawayGuard, op: str, args: dict, now: float):
    if op == "check":
        d = g.check(GuardRequest(run_id=args["run_id"], root_run_id=args["root_run_id"], turn_seq=args["turn_seq"],
                                 conv=args["conv"], model=args["model"], body_bytes=args["body_bytes"],
                                 request_id=args["request_id"], fingerprint=_fp(args["fingerprint"]), now=now,
                                 tool_use_id=args["tool_use_id"]))
        return _plain({"findings": [{"kind": f.kind, "action": f.action, "message": f.message,
                                     "usd": round(float(f.usd), 6), "key": f.key} for f in d.findings],
                       "events": d.events, "block": d.block.kind if d.block is not None else None,
                       "cache": d.cache, "runaway": d.runaway, "at": d.at})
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


def _diff(path, want, got, out):
    if isinstance(want, dict) and isinstance(got, dict):
        for k in want.keys() | got.keys():
            if k not in got:
                out.append(f"{path}.{k}: expected {want[k]!r}, missing")
            elif k not in want:
                out.append(f"{path}.{k}: unexpected {got[k]!r}")
            else:
                _diff(f"{path}.{k}", want[k], got[k], out)
    elif isinstance(want, list) and isinstance(got, list) and len(want) == len(got):
        for i, (a, b) in enumerate(zip(want, got)):
            _diff(f"{path}[{i}]", a, b, out)
    elif want != got:
        out.append(f"{path}: expected {want!r}, got {got!r}")


def test_the_wrapper_runs_on_the_rust_engine():
    g = RunawayGuard()
    assert isinstance(g.engine, _core.RuleEngine)
    assert isinstance(fingerprint({"model": "m"}), _core.RuleFingerprint)


def test_every_recorded_scenario_replays_exactly_through_the_python_wrapper():
    v = _vectors()
    here = time.localtime(T0).tm_gmtoff
    if here != v["tz_offset_s"]:
        pytest.skip(f"vectors were recorded at UTC offset {v['tz_offset_s']} s; this machine's is {here} s "
                    "(the guard's day keys use local time)")
    mismatches, steps = [], 0
    for scn in v["scenarios"]:
        clock = [scn["steps"][0]["now"] if scn["steps"] else T0]
        g = gen.pin_recorded_prices(RunawayGuard(settings=_limits(scn["settings"]), clock=lambda: clock[0]))
        if scn["stops"]:
            g.apply_snapshot(stops=scn["stops"])
        for i, st in enumerate(scn["steps"]):
            clock[0] = st["now"]
            got = _step(g, st["op"], st["args"], st["now"])
            _diff(f"{scn['name']} step {i} ({st['op']})", st["expect"], got, mismatches)
            steps += 1
    assert steps > 200, steps
    assert not mismatches, f"{len(mismatches)} mismatches:\n" + "\n".join(mismatches[:80])


def test_the_engine_prices_and_defaults_are_the_recorded_ones():
    v = _vectors()
    g = RunawayGuard()
    for model, want in v["cache_write_prices"].items():
        assert list(g.engine.cache_write_prices(model)) == want, model
    assert {k: [x.warn, x.block, x.enabled] for k, x in g.settings.items()} == v["defaults"]


@pytest.mark.perf
def test_guard_check_p50_stays_within_the_python_baseline_plus_0_3_ms():
    """The vectors' benchmark (a 3 MB, 1500-piece history, fingerprint taken outside the timing) through the wrapper:
    p50 of RunawayGuard.check must stay ≤ the recorded Python guard's p50 + 0.3 ms. Min of 3 runs (machine load)."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import gen_guard_vectors as gen
    base = json.loads(gen.PERF_PATH.read_text(encoding="utf-8"))["p50_ms"]
    runs = [gen.measure_perf()["p50_ms"] for _ in range(3)]
    print(f"guard check p50 (ms): engine {runs} vs Python baseline {base}")
    assert min(runs) <= base + 0.3, (runs, base)
