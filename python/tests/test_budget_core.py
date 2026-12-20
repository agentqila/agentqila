"""The budget book binding (`_core.BudgetBook`, slice 4): every B-fixture of crates/cc-rules/tests/budget through the
binding, a panic is an engine error that poisons the book, the GIL is released, and the wrapper (`budgets.py`) falls
to the loaded fail mode without ever raising."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from context_compiler import _build, _core, budgets

FIXTURES = sorted((Path(__file__).resolve().parents[2] / "crates" / "cc-rules" / "tests" / "budget").glob("B*.json"))
T = 1_791_779_400.0  # 2026-10-12 04:30 UTC
BOOK = {"version": 1, "fail": "open", "budgets": [{"workspace": "ws_a", "limit_usd": "10.00", "warn_pct": 80,
                                                   "enforce": "block"}]}
OPUS_4USD = {"input_tokens": 1_000_000, "output_tokens": 0}


def _check(want, got, path, errs):
    """The fixture matcher (crates/cc-rules/tests/budget.rs `check`)."""
    if isinstance(want, dict):
        if "$prefix" in want:
            if not (isinstance(got, str) and got.startswith(want["$prefix"])):
                errs.append(f"{path}: want a string starting with {want['$prefix']!r}, got {got!r}")
        elif "$gt" in want or "$gte" in want:
            ok = isinstance(got, (int, float)) and not isinstance(got, bool) and (
                got > want["$gt"] if "$gt" in want else got >= want["$gte"])
            if not ok:
                errs.append(f"{path}: want {want!r}, got {got!r}")
        elif "$contains" in want:
            if not (isinstance(got, list) and any(not _errs(want["$contains"], g) for g in got)):
                errs.append(f"{path}: no element matches {want['$contains']!r}; got {got!r}")
        elif "$absent" in want:
            if got is not None:
                errs.append(f"{path}: want absent, got {got!r}")
        elif not isinstance(got, dict):
            errs.append(f"{path}: want an object, got {got!r}")
        else:
            for k, w in want.items():
                _check(w, got.get(k), f"{path}.{k}", errs)
    elif isinstance(want, list):
        if isinstance(got, list) and len(got) == len(want):
            for i, (w, g) in enumerate(zip(want, got)):
                _check(w, g, f"{path}[{i}]", errs)
        else:
            errs.append(f"{path}: want {want!r}, got {got!r}")
    elif (isinstance(want, (int, float)) and not isinstance(want, bool) and isinstance(got, (int, float))
          and not isinstance(got, bool)):
        if abs(want - got) > 1e-9 * max(1.0, abs(want)):
            errs.append(f"{path}: want {want!r}, got {got!r}")
    elif want != got or isinstance(want, bool) != isinstance(got, bool):
        errs.append(f"{path}: want {want!r}, got {got!r}")


def _errs(want, got):
    e: list = []
    _check(want, got, "$", e)
    return e


#: A step's `now` given as text: JSON has no NaN or infinity (crates/cc-rules/tests/budget.rs `fixture_now`).
NON_FINITE = {"NaN": float("nan"), "Infinity": float("inf"), "-Infinity": float("-inf")}


def _call(b, name, a):
    j = json.dumps
    if isinstance(a.get("now"), str):
        a = {**a, "now": NON_FINITE[a["now"]]}
    if name == "load":
        return b.load(j(a["book"]))
    if name == "set_prices":
        return b.set_prices(j(a["prices"]))
    if name == "charge":
        return b.charge(a["workspace"], a["model"], j(a["usage"]), a["now"])
    if name == "take_deltas":
        return json.loads(b.take_deltas())
    if name == "restore_deltas":
        return b.restore_deltas(j(a["deltas"]))
    if name == "set_shared":
        return b.set_shared(j(a["shared"]), a["now"])
    if name == "check":
        return json.loads(b.check(a["workspace"], a["now"]))
    if name == "status":
        return json.loads(b.status(a["workspace"], a["now"]))
    if name == "forecast_of":
        return _core.budget_forecast_of(a["spent_micros"], a["now"])
    if name == "period_of":
        return json.loads(_core.budget_period_of(a["now"]))
    if name == "status_of":
        return json.loads(_core.budget_status_of(j(a.get("def")), a["spent_micros"], a["now"], a.get("fail", "open"),
                                                  bool(a.get("stale", False))))
    raise AssertionError(f"unknown call {name}")


def _run(path: Path) -> list:
    f = json.loads(path.read_text())
    b = _core.BudgetBook()
    if f.get("prices") is not None:
        b.set_prices(json.dumps(f["prices"]))
    if f.get("book") is not None:
        b.load(json.dumps(f["book"]))
    errs: list = []
    for i, s in enumerate(f["steps"]):
        at = f"{path.name} step {i + 1} ({s['call']})"
        try:
            got = _call(b, s["call"], s.get("args") or {})
        except ValueError as e:
            if not s.get("expect_error"):
                errs.append(f"{at}: {e}")
            continue
        if s.get("expect_error"):
            errs.append(f"{at}: expected an error")
        elif "expect" in s:
            _check(s["expect"], got, at, errs)
    return errs


def test_every_b_file_runs():
    assert len(FIXTURES) == len(list(FIXTURES[0].parent.glob("*.json"))) >= 16


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_b_fixture_through_the_binding(path):
    assert _run(path) == []


def test_core_api_handshake():
    assert _build.CORE_API == _core.CORE_API == 6


def test_a_panic_is_an_engine_error():
    b = _core.BudgetBook()
    assert b.load(json.dumps(BOOK)) == 1
    with pytest.raises(ValueError):
        b._arm_test_panic("wrong token")
    b._arm_test_panic(_core.BUDGET_TEST_PANIC_TOKEN)
    assert json.loads(b.check("ws_a", T)) == {"ok": False, "error": "engine_error"}
    # The book is poisoned: every later call answers engine_error too.
    assert json.loads(b.check("ws_a", T)) == {"ok": False, "error": "engine_error"}
    assert json.loads(b.status("ws_a", T)) == {"ok": False, "error": "engine_error"}
    assert json.loads(b.take_deltas()) == {"ok": False, "error": "engine_error"}
    for call in (lambda: b.load(json.dumps(BOOK)), lambda: b.charge("ws_a", "m", "{}", T),
                 lambda: b.set_shared('{"periods": [], "totals": []}', T), lambda: b.restore_deltas("[]"),
                 lambda: b.set_prices(budgets.prices_json())):
        with pytest.raises(RuntimeError, match="^engine_error$"):
            call()
    # A fresh book is unaffected (never loaded: the default fail mode, B18).
    assert json.loads(_core.BudgetBook().check("ws_a", T))["reason"] == "budget_unknown"


def test_binding_errors_are_fixed_and_never_echo():
    b = _core.BudgetBook()
    with pytest.raises(ValueError) as e:
        b.charge("ws_a", "m", "sk-secret-not-json", T)
    assert "sk-secret" not in str(e.value)
    with pytest.raises(ValueError):
        _core.budget_status_of("null", 0, T, "sideways", False)
    with pytest.raises(ValueError, match="^invalid verdict$"):
        _core.budget_refusal_message('{"action": "block", "reason": "sk-secret"}', "Finance")
    assert _core.budget_usd_to_micros("500.00") == 500_000_000
    with pytest.raises(ValueError) as e:
        _core.budget_usd_to_micros("sk-secret")
    assert "sk-secret" not in str(e.value)


def test_the_book_releases_the_gil():
    b = _core.BudgetBook()
    # A load big enough to take a while (parse and validate), grown until one call is long enough to tell.
    n = 20_000
    while True:
        doc = json.dumps({"fail": "open", "budgets": [{"workspace": f"ws_{i}", "limit_usd": "10.00"} for i in range(n)]})
        t = time.perf_counter()
        b.load(doc)
        if time.perf_counter() - t > 0.06 or n >= 2_000_000:
            break
        n *= 2
    ticks: list[float] = []
    done = threading.Event()

    def spin():
        while not done.is_set():
            ticks.append(time.perf_counter())

    th = threading.Thread(target=spin, daemon=True)
    th.start()
    time.sleep(0.02)
    t0 = time.perf_counter()
    assert b.load(doc) == n
    t1 = time.perf_counter()
    done.set()
    th.join()
    assert t1 - t0 > 0.03, "load too short to tell"
    inside = [t for t in ticks if t0 + 0.005 < t < t1 - 0.005]
    assert len(inside) > 100, (len(inside), t1 - t0)


def test_one_book_is_safe_between_threads():
    b = _core.BudgetBook()
    b.load(json.dumps({"fail": "open", "budgets": [{"workspace": "ws_a", "limit_usd": "1000.00"}]}))
    b.set_prices(budgets.prices_json())
    errors: list = []

    def hammer():
        try:
            for _ in range(500):
                b.charge("ws_a", "claude-opus-5-5", json.dumps({"input_tokens": 10, "output_tokens": 0}), T)
                json.loads(b.check("ws_a", T))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=hammer) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sum(d["requests"] for d in json.loads(b.take_deltas())) == 2_000


# --- the wrapper -------------------------------------------------------------------------------------------------


def _shared(micros, now=T):
    return {"periods": ["2026-10"], "totals": [{"workspace": "ws_a", "period": "2026-10", "micros": micros}]}


def test_wrapper_round_trip():
    book = budgets.Book()
    assert book.set_prices(budgets.prices_json()) == {"ok": True}
    assert book.load(BOOK) == {"ok": True, "count": 1}
    assert book.set_shared(_shared(0), T) == {"ok": True}
    assert book.check("ws_a", T)["reason"] == "within"
    c = book.charge("ws_a", "claude-opus-5-5", OPUS_4USD, T)
    assert c["ok"] is True and c["micros"] > 0
    deltas = book.take_deltas()
    assert deltas and deltas[0]["workspace"] == "ws_a"
    assert book.restore_deltas(deltas) == {"ok": True}
    st = book.status("ws_a", T)
    assert st["unflushed_micros"] == c["micros"] and st["enforce"] == "block"
    assert book.load({"budgets": [{"workspace": "ws_a", "limit_usd": 5}]}) == {"ok": False, "error": "invalid"}
    assert book.charge("ws_a", "m", object(), T) == {"ok": False, "error": "invalid"}
    assert book.broken is False


def test_wrapper_fails_to_the_loaded_mode():
    # Before any load: open.
    book = budgets.Book()
    book._core._arm_test_panic(_core.BUDGET_TEST_PANIC_TOKEN)
    v = book.check("ws_a", T)
    assert (v["action"], v["reason"], v["first"]) == ("allow", "budget_unknown", True)
    assert book.check("ws_a", T)["first"] is False
    assert book.broken is True
    assert book.take_deltas() == []
    assert book.load(BOOK) == {"ok": False, "error": "engine_error"}

    # Loaded closed: unavailable for a budgeted workspace, no_budget for one without.
    book = budgets.Book()
    assert book.load(dict(BOOK, fail="closed"))["ok"] is True
    book._core._arm_test_panic(_core.BUDGET_TEST_PANIC_TOKEN)
    v = book.check("ws_a", T)
    assert (v["action"], v["reason"]) == ("unavailable", "budget_unavailable")
    assert book.check("ws_other", T)["reason"] == "no_budget"
    st = book.status("ws_a", T)
    assert st["reason"] == "budget_unavailable" and st["forecast_micros"] is None
    assert v["period"] == "2026-10" and v["resets_at_s"] == budgets.period_of(T)["end_s"]


def test_first_is_once_per_reason_across_an_engine_error_and_a_rebuild():
    # The core answers `first` for a stale book; an engine error's fallback gives the same reason: not first again.
    book = budgets.Book()
    book.set_prices(budgets.prices_json())
    book.load(BOOK)
    book.set_shared(_shared(0), T)
    v = book.check("ws_a", T + 10)  # past STALE_S
    assert (v["reason"], v["first"]) == ("budget_unknown", True)
    book._core._arm_test_panic(_core.BUDGET_TEST_PANIC_TOKEN)
    v = book.check("ws_a", T + 11)
    assert (v["reason"], v["first"]) == ("budget_unknown", False)
    # A warning the old book reported is not reported again by the book that replaces it.
    old = budgets.Book()
    old.set_prices(budgets.prices_json())
    old.load(BOOK)
    old.set_shared(_shared(8_500_000), T)
    assert (old.check("ws_a", T)["reason"], old.check("ws_a", T)["first"]) == ("budget_warning", False)
    new = budgets.Book()
    new.set_prices(budgets.prices_json())
    new.load(BOOK)
    new.set_shared(_shared(8_500_000), T)
    new.carry_reported(old)
    v = new.check("ws_a", T)
    assert (v["reason"], v["first"]) == ("budget_warning", False)
    # another reason (or period) is still reported once
    new.set_shared(_shared(10_000_000), T)
    assert new.check("ws_a", T)["first"] is True and new.check("ws_a", T)["first"] is False


def test_wrapper_keeps_known_exhaustion_through_an_engine_error():
    book = budgets.Book()
    book.set_prices(budgets.prices_json())
    book.load(BOOK)  # fail open
    book.set_shared(_shared(10_000_000), T)
    v = book.check("ws_a", T)
    assert (v["action"], v["reason"]) == ("block", "budget_exhausted")
    book._core._arm_test_panic(_core.BUDGET_TEST_PANIC_TOKEN)
    for now in (T, T + 60):
        v = book.check("ws_a", now)
        assert (v["action"], v["reason"], v["spent_micros"]) == ("block", "budget_exhausted", 10_000_000)
    # A new period is not known exhausted: the fail mode applies.
    assert book.check("ws_a", 1_793_491_200.0)["reason"] == "budget_unknown"


def test_wrapper_forgets_exhaustion_the_core_lifted():
    book = budgets.Book()
    book.set_prices(budgets.prices_json())
    book.load(BOOK)
    book.set_shared(_shared(10_000_000), T)
    assert book.check("ws_a", T)["reason"] == "budget_exhausted"
    # An admin raises the limit: the core unblocks, and the wrapper's memory follows the core's latest answer.
    raised = {**BOOK, "budgets": [{**BOOK["budgets"][0], "limit_usd": "20.00"}]}
    assert book.load(raised)["ok"] is True
    assert book.check("ws_a", T)["action"] == "allow"
    book._core._arm_test_panic(_core.BUDGET_TEST_PANIC_TOKEN)
    assert book.check("ws_a", T)["reason"] == "budget_unknown"


def test_load_errors_never_echo_the_input():
    b = _core.BudgetBook()
    for bad in ('{"budgets": [{"workspace": "a", "limit_usd": "1.00", "sk-secret": 1}]}',
                '{"budgets": [{"workspace": "a", "limit_usd": "1.00", "enforce": "sk-secret"}]}',
                '{"fail": "sk-secret"}', "sk-secret"):
        with pytest.raises(ValueError) as e:
            b.load(bad)
        assert "sk-secret" not in str(e.value)
    with pytest.raises(ValueError, match="^invalid price table$"):
        b.set_prices('{"models": {"sk-secret": "free"}}')


def test_wrapper_rejects_a_malformed_answer():
    class Odd:
        def check(self, ws, now):
            return json.dumps({"action": "allow", "reason": "budget_exhausted", "workspace": ws, "period": "2026-10",
                               "spent_micros": 0, "limit_micros": 0, "pct": 0, "resets_at_s": 0, "stale_s": None,
                               "first": False})

        def status(self, ws, now):
            return "not json"

    book = budgets.Book()
    book._core = Odd()
    assert book.check("ws_a", T)["reason"] == "budget_unknown"
    assert book.status("ws_a", T)["reason"] == "budget_unknown"


def test_wrapper_free_functions():
    assert budgets.period_of(T) == {"key": "2026-10", "start_s": 1_790_812_800.0, "end_s": 1_793_491_200.0}
    assert budgets._period_fallback(T) == budgets.period_of(T)
    assert budgets._period_fallback(1_798_761_599.0)["key"] == "2026-12"
    assert budgets.forecast_of(3_100_000, 1_791_676_800.0) == 9_610_000
    assert budgets.usd_to_micros("500.00") == 500_000_000
    assert budgets.usd_to_micros("1.001") is None and budgets.usd_to_micros(5) is None
    st = budgets.status_of({"workspace": "ws_a", "limit_usd": "10.00", "warn_pct": 80, "enforce": "block"},
                           3_100_000, 1_791_676_800.0)
    assert st["reason"] == "within" and st["forecast_micros"] == 9_610_000
    assert budgets.status_of(None, 0, T)["reason"] == "no_budget"
    bad = budgets.status_of({"workspace": "ws_a", "limit_usd": "-1"}, 0, T, fail="closed")
    assert bad["reason"] == "budget_unavailable" and bad["workspace"] == "ws_a"
    book = budgets.Book()
    book.load(BOOK)
    book.set_shared(_shared(10_000_000), T)
    msg = budgets.refusal_message(book.check("ws_a", T), 'Fin"ance\n')
    assert msg.startswith("AgentQila: budget_exhausted") and "$10.00" in msg and '"Finance"' in msg
    assert budgets.refusal_message({"reason": "nonsense"}, "x") == "AgentQila: budget_unknown."
    assert budgets.refusal_message(None, "x") == "AgentQila: budget_unknown."


@pytest.mark.parametrize("now", [float("nan"), float("inf"), None, "", "soon", True, []])
def test_a_time_that_is_not_a_finite_number_is_decided_in_the_core(now):
    """budget.rs refuses a time that is not a finite number (B17): check and status answer the fail mode or a known
    exhaustion, charge and set_shared are errors. The wrapper passes a non-number as NaN, never raises, and a refused
    time does not mark the book broken (the twin of rules.js)."""
    raw = _core.BudgetBook()
    raw.load(json.dumps(BOOK))
    raw.set_shared(json.dumps(_shared(10_000_000)), T)
    assert json.loads(raw.check("ws_a", float("nan")))["action"] == "block"
    with pytest.raises(ValueError, match="^invalid time$"):
        raw.charge("ws_a", "m", "{}", float("nan"))

    book = budgets.Book()
    book.load(BOOK)  # fail open
    book.set_shared(_shared(10_000_000), T)
    v = book.check("ws_a", now)
    assert (v["action"], v["reason"], v["spent_micros"]) == ("block", "budget_exhausted", 10_000_000)
    st = book.status("ws_a", now)
    assert st["reason"] == "budget_exhausted" and st["forecast_micros"] == 10_000_000
    assert book.charge("ws_a", "m", {}, now) == {"ok": False, "error": "invalid"}
    assert book.set_shared(_shared(0), now) == {"ok": False, "error": "invalid"}
    assert book.broken is False and book.take_deltas() == []
    assert book.check("ws_b", now)["reason"] == "no_budget"
    closed = budgets.Book()
    closed.load({**BOOK, "fail": "closed"})
    assert closed.check("ws_a", now)["action"] == "unavailable"
    assert closed.status("ws_a", now)["forecast_micros"] is None and closed.broken is False
    d = {"workspace": "ws_a", "limit_usd": "10.00", "enforce": "block"}
    assert budgets.status_of(d, 20_000_000, T)["reason"] == "budget_exhausted"
    assert budgets.status_of(d, 20_000_000, now)["reason"] == "budget_exhausted"  # a known exhaustion keeps blocking
    assert budgets.status_of(d, 1, now)["reason"] == "budget_unknown"
    assert budgets.status_of(d, now, T, "closed")["reason"] == "budget_unavailable"
    assert budgets.forecast_of(1, now) is None and budgets.forecast_of(now, T) is None


def test_a_book_never_loaded_answers_the_fail_mode_from_the_core():
    book = budgets.Book()
    v = book.check("ws_a", T)
    assert (v["action"], v["reason"], v["first"]) == ("allow", "budget_unknown", True)
    assert book.check("ws_a", T)["first"] is False and book.broken is False
    assert book.load({"version": 1, "budgets": []}) == {"ok": True, "count": 0}
    assert book.check("ws_a", T)["reason"] == "no_budget"
