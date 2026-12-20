"""Content protection slice 2: the three leaks the leakage harness confirmed (no database needed).

1. cc_cbe_evaluations.breakdown follows the privacy mode (PostgresSink.emit_cbe_evaluation).
2. cc_quality_goldens / cc_quality_results follow the privacy mode (quality_ab.PgStore).
3. SSN-shaped values outside the issued ranges are redacted by the Rust storage gate (title, prompt preview).
"""
from __future__ import annotations

import contextlib
import sys
import json

import pytest

from context_compiler import privacy_mode, quality_ab as qa

EMAIL, PHONE, SSN, MARK = "ccnry.abcd1234@example.org", "(415) 555-0123", "912-34-5678", "CCNRY:PROMPT:abcd1234"
KEY = "ab" * 32
BREAKDOWN = {"concepts": [MARK, f"mail {EMAIL}"], "entities": {SSN: {"text": PHONE}}, "score": 0.5}


class _Conn:
    """Records every execute; SELECTs return nothing (no settings row, no existing golden)."""

    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        return self

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def commit(self):
        pass


def _store(log):
    @contextlib.contextmanager
    def connection():
        yield _Conn(log)
    return qa.PgStore(connection)


def _sink(log):
    from context_compiler.metrics.postgres import PostgresSink

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            yield _Conn(log)
    s = PostgresSink.__new__(PostgresSink)
    s._pool = Pool()
    return s


def _written(log, needle):
    return " ".join(repr(p) for sql, p in log if needle in sql)


@pytest.fixture
def mode(monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY)
    privacy_mode.set_resolver(None)

    def set_mode(m):
        monkeypatch.setenv(privacy_mode.ENV_FLOOR, m)
        privacy_mode.set_resolver(None)
    yield set_mode
    privacy_mode.set_resolver(None)


def _no_canary(text):
    for c in (EMAIL, PHONE, SSN, MARK, MARK.lower()):
        assert c not in text, f"{c} stored: {text[:300]}"


# ── 1: CBE breakdown ──

@pytest.mark.parametrize("m", ["encrypted", "sealed"])
def test_cbe_breakdown_holds_no_text_outside_standard(mode, m):
    mode(m)
    log = []
    _sink(log).emit_cbe_evaluation({"overall_score": 0.5, "breakdown": BREAKDOWN}, None, None, "a", 1.0)
    _no_canary(_written(log, "cc_cbe_evaluations"))
    assert "0.5" in _written(log, "cc_cbe_evaluations")  # numbers kept


def test_cbe_breakdown_redacts_pii_under_standard(mode):
    mode("standard")
    log = []
    _sink(log).emit_cbe_evaluation({"overall_score": 0.5, "breakdown": BREAKDOWN}, None, None, "a", 1.0)
    out = _written(log, "cc_cbe_evaluations")
    for c in (EMAIL, PHONE, SSN):
        assert c not in out
    assert MARK in out  # plain text a redacting store may keep


def test_proxy_cbe_is_content_free_outside_standard(mode, monkeypatch):
    import importlib
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "proxy"))
    proxy = importlib.import_module("cc_proxy")
    seen = {}
    monkeypatch.setattr(proxy, "STORE_CONTENT", True)
    monkeypatch.setattr(proxy.cbe, "evaluate_for_storage", lambda **kw: seen.update(kw) or {"breakdown": {}})

    class S:
        def emit_cbe_evaluation(self, *a, **k):
            pass
    mode("encrypted")
    proxy._run_cbe_evaluation(S(), "c", "t", "r", "a", "", "[]", [], content_free=False)
    assert seen["content_free"] is True
    mode("standard")
    proxy._run_cbe_evaluation(S(), "c", "t", "r", "a", "", "[]", [], content_free=False)
    assert seen["content_free"] is False


# ── 2: quality A/B tables ──

def _golden():
    return qa.make_golden("t1", "extract", f"FACT key: {MARK}\nFACT o: {EMAIL} SSN {SSN}\nASK key",
                          check={"type": "exact", "expected": MARK}, reference=MARK, size_tag="s", source="workspace")


@pytest.mark.parametrize("m", ["encrypted", "sealed"])
def test_quality_tables_hold_no_plaintext_outside_standard(mode, m):
    mode(m)
    log = []
    s = _store(log)
    s.add_golden(_golden())
    s.put_result("r1", "t1", "O0", 0, {"answer": f"{MARK} {EMAIL}", "score": 1.0})
    _no_canary(_written(log, "cc_quality_goldens") + _written(log, "cc_quality_results"))


def test_quality_tables_redact_pii_under_standard(mode):
    mode("standard")
    log = []
    s = _store(log)
    s.add_golden(_golden())
    s.put_result("r1", "t1", "O0", 0, {"answer": f"{MARK} {EMAIL}", "score": 1.0})
    out = _written(log, "cc_quality_goldens") + _written(log, "cc_quality_results")
    for c in (EMAIL, SSN):
        assert c not in out


def test_quality_encrypted_values_read_back(mode):
    mode("encrypted")
    stored = privacy_mode.protect_stored(f"answer {MARK}", column="quality.answer")
    assert stored.startswith("ccenc") and MARK not in stored
    assert privacy_mode.reveal_stored(stored, column="quality.answer") == f"answer {MARK}"


# ── 3: SSN-shaped values through the storage gate ──

@pytest.mark.parametrize("v", ["912-34-5678", "666-45-6789", "000-12-3456"])
def test_storage_gate_redacts_every_ssn_shape(v):
    from context_compiler import content_protect
    out = content_protect.protect_text(f"my SSN {v} please")
    assert v not in out


def test_run_title_drops_ssn_shape():
    from context_compiler.runs import title_of
    assert SSN not in title_of({"role": "user", "content": f"file taxes for SSN {SSN}"})


def test_proxy_cbe_breakdown_under_standard_holds_no_pii_fragments(mode, monkeypatch):
    """The breakdown splits text into tokens (an SSN's digit groups, a key's lower-cased body): redacting the stored
    leaves is not enough, so under Standard the breakdown comes from an evaluation of the protected inputs."""
    import importlib
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "proxy"))
    proxy = importlib.import_module("cc_proxy")
    monkeypatch.setattr(proxy, "STORE_CONTENT", True)
    key = "sk-ant-api03-" + "Qz7" * 31 + "AA"
    t = f"Mail {EMAIL} call {PHONE} SSN {SSN} key {key} {MARK}"
    calls = json.dumps([{"tool": "Bash", "args_json": json.dumps({"command": t}), "result_text": t,
                         "status": "Success", "timestamp": 1}])
    got = {}

    class S:
        def emit_cbe_evaluation(self, evaluation, *a, **k):
            got["b"] = json.dumps(evaluation["breakdown"])
    mode("standard")
    proxy._run_cbe_evaluation(S(), t, t, f"Sent to {EMAIL} and {PHONE} SSN {SSN}", "a", "", calls, ["Bash"],
                              content_free=False)
    b = got["b"]
    for frag in (EMAIL.split("@")[0], "555", "0123", "912", "5678", key[13:40].lower()):
        assert frag not in b.lower(), f"{frag} in breakdown"


# ── review round: goldens read back, run or refused; judge reason; mixed rows ──

class _RoundTrip:
    """A connection that keeps cc_quality_goldens rows (check_def parsed as psycopg returns JSONB) and records the
    rest; the privacy-settings read fails, so the env floor applies."""

    def __init__(self):
        self.goldens, self.log = [], []

    @contextlib.contextmanager
    def __call__(self):
        yield self

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        self._rows = []
        if "cc_privacy_settings" in sql:
            raise RuntimeError("no settings table")
        if sql.lstrip().startswith("INSERT INTO cc_quality_goldens"):
            tid, kind, size, h, prompt, check, ref, src = params
            self.goldens.append((tid, kind, size, h, prompt, json.loads(check) if check else None, ref, src))
        elif "FROM cc_quality_goldens ORDER BY" in sql:
            self._rows = list(self.goldens)
        return self

    def fetchone(self):
        return None

    def fetchall(self):
        return self._rows


class _CountingModel(qa.StubModel):
    calls = 0

    def complete(self, text, **kw):
        type(self).calls += 1
        return super().complete(text, **kw)


def _run(store, goldens):
    _CountingModel.calls = 0
    cfg = qa.RunConfig(model=_CountingModel(), k=1, spend_cap_usd=1.0, judge=None, compress=qa.compile_prompt)
    rid = qa.start_run(store, cfg)
    return qa.run_harness(store, rid, goldens, cfg)


def _plain_golden(tid="p1"):
    return qa.make_golden(tid, "extract", "FACT key: 42\nASK key", check={"type": "exact", "expected": "42"},
                          reference="42", size_tag="s", source="workspace")


# Encrypted also replaces PII and secrets one-way before encrypting (the Rust core), so a task holding PII is not
# reversible there either; a task with nothing to redact decrypts to its exact text and runs.
@pytest.mark.parametrize("m,pii,runnable", [("standard", True, False), ("standard", False, True),
                                            ("encrypted", True, False), ("encrypted", False, True),
                                            ("sealed", True, False), ("sealed", False, False)])
def test_golden_reads_back_and_runs_or_is_refused(mode, m, pii, runnable):
    mode(m)
    conn = _RoundTrip()
    store = qa.PgStore(conn)
    store.add_golden(_golden() if pii else _plain_golden())
    [g] = store.list_goldens()
    if runnable:
        assert not g.unusable and g.verify() and g.check == {"type": "exact", "expected": "42"}
        _run(store, [g])
        assert _CountingModel.calls > 0
    else:
        assert g.unusable
        with pytest.raises(qa.GoldenRefused, match="cannot run"):
            _run(store, [g])
        assert _CountingModel.calls == 0  # the protected text never went upstream


def test_standard_golden_whose_check_alone_is_redacted_is_unusable(mode):
    mode("standard")
    store = qa.PgStore(_RoundTrip())
    store.add_golden(qa.make_golden("c1", "extract", "FACT key: 42\nASK key", check={"type": "exact", "expected": EMAIL},
                                    source="workspace"))
    [g] = store.list_goldens()
    assert "check" in g.unusable


def test_encrypted_without_key_refuses_the_write_and_old_rows_read_back_unusable(mode, monkeypatch):
    mode("encrypted")
    conn = _RoundTrip()
    store = qa.PgStore(conn)
    store.add_golden(_plain_golden())  # written with the key
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    with pytest.raises(qa.GoldenRefused, match="CC_ENCRYPTION_KEY"):
        store.add_golden(_plain_golden("p2"))
    [g] = store.list_goldens()
    assert "decrypted" in g.unusable and "42" not in g.prompt
    with pytest.raises(qa.GoldenRefused):
        _run(store, [g])
    assert _CountingModel.calls == 0


def test_mixed_plaintext_and_encrypted_rows_read_back(mode):
    mode("encrypted")
    conn = _RoundTrip()
    store = qa.PgStore(conn)
    store.add_golden(_plain_golden("t1"))
    old = _plain_golden("a0")  # a row written before slice 2: plaintext
    conn.goldens.append((old.task_id, old.kind, old.size_tag, old.prompt_hash, old.prompt, old.check, old.reference,
                         old.source))
    by = {g.task_id: g for g in store.list_goldens()}
    assert not by["a0"].unusable and by["a0"].prompt == old.prompt
    assert conn.goldens[0][4].startswith("ccenc")  # the new row is ciphertext
    assert not by["t1"].unusable and by["t1"].prompt == old.prompt


@pytest.mark.parametrize("m", ["standard", "encrypted", "sealed"])
def test_judge_reason_follows_the_mode(mode, m):
    mode(m)
    log = []
    _store(log).put_judgement("r1", "t1", "O1", 0, {"original_is_a": True, "verdict": "same",
                                                   "reason": f"both say {MARK} and {EMAIL}"})
    out = _written(log, "cc_quality_judgements")
    assert EMAIL not in out
    if m != "standard":
        assert MARK not in out


def test_cbe_breakdown_carries_the_redaction_token(mode):
    mode("standard")
    log = []
    _sink(log).emit_cbe_evaluation({"overall_score": 0.5, "breakdown": BREAKDOWN}, None, None, "a", 1.0)
    assert "[EMAIL_" in _written(log, "cc_cbe_evaluations")


@pytest.mark.parametrize("ws_mode,workspace", [("sealed", "default"), ("encrypted", None)])
def test_proxy_cbe_content_free_for_sealed_and_unattributed(mode, monkeypatch, ws_mode, workspace):
    """Sealed: content-free. An unattributed request (workspace None) takes the strictest mode in force anywhere."""
    import importlib
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "proxy"))
    proxy = importlib.import_module("cc_proxy")
    seen = {}
    monkeypatch.setattr(proxy, "STORE_CONTENT", True)
    monkeypatch.setattr(proxy.cbe, "evaluate_for_storage", lambda **kw: seen.update(kw) or {"breakdown": {}})
    mode("standard")

    class R(privacy_mode.PrivacyResolver):
        def settings(self):
            return ("standard", {"ws-strict": ws_mode}) if workspace is None else (ws_mode, {})
    privacy_mode.set_resolver(R())

    class S:
        def emit_cbe_evaluation(self, *a, **k):
            pass
    proxy._run_cbe_evaluation(S(), "c", "t", "r", "a", "", "[]", [], content_free=False, workspace=workspace)
    assert seen["content_free"] is True


def test_missing_key_under_encrypted_is_visible_on_the_status(mode, monkeypatch):
    import importlib
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "proxy"))
    proxy = importlib.import_module("cc_proxy")
    mode("encrypted")
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    before = privacy_mode.withheld_writes()
    assert privacy_mode.protect_stored("an answer", column="quality.answer") == privacy_mode.UNAVAILABLE
    assert privacy_mode.withheld_writes() == before + 1
    st = proxy._recording_status()
    assert st["encryption_key_missing"] is True and st["content_withheld_since_start"] >= 1


# ── backfill of rows written before slice 2 ──

class _Tables:
    """cc_quality_results / cc_quality_judgements / cc_cbe_evaluations / cc_quality_goldens rows in memory."""

    def __init__(self):
        self.rows = {
            "cc_quality_results": {("r1", "t1", "O0", 0): f"answer {MARK} {EMAIL}"},
            "cc_quality_judgements": {("r1", "t1", "O1", 0): f"both quote {EMAIL}"},
            "cc_cbe_evaluations": {7: json.dumps(BREAKDOWN)},
        }
        self.goldens = [("g-ws", "workspace", f"FACT {EMAIL}"), ("g-syn", "synthetic", f"FACT {EMAIL}")]
        self.updates = 0

    @contextlib.contextmanager
    def __call__(self):
        yield self

    def execute(self, sql, params=None):
        self._rows = []
        if "cc_privacy_settings" in sql:
            raise RuntimeError("no settings table")
        if sql.startswith("SELECT run_id, task_id, level, sample, answer FROM cc_quality_results"):
            self._rows = [(*k, v) for k, v in self.rows["cc_quality_results"].items()]
        elif sql.startswith("SELECT run_id, task_id, level, sample, reason FROM cc_quality_judgements"):
            self._rows = [(*k, v) for k, v in self.rows["cc_quality_judgements"].items()]
        elif sql.startswith("SELECT id, breakdown FROM cc_cbe_evaluations"):
            self._rows = [(k, json.loads(v)) for k, v in self.rows["cc_cbe_evaluations"].items()]
        elif sql.startswith("SELECT task_id, source, prompt_text FROM cc_quality_goldens"):
            self._rows = list(self.goldens)
        elif sql.startswith("UPDATE cc_quality_results"):
            self.rows["cc_quality_results"][tuple(params[1:])] = params[0]
            self.updates += 1
        elif sql.startswith("UPDATE cc_quality_judgements"):
            self.rows["cc_quality_judgements"][tuple(params[1:])] = params[0]
            self.updates += 1
        elif sql.startswith("UPDATE cc_cbe_evaluations"):
            self.rows["cc_cbe_evaluations"][params[1]] = params[0]
            self.updates += 1
        elif sql.startswith("UPDATE") or sql.startswith("DELETE"):
            raise AssertionError(f"unexpected write: {sql}")
        return self

    def fetchall(self):
        return self._rows

    def commit(self):
        pass


@pytest.mark.parametrize("m", ["standard", "encrypted", "sealed"])
def test_backfill_is_dry_run_by_default_then_idempotent(mode, m):
    from context_compiler import content_backfill as cb
    mode(m)
    t = _Tables()
    rep = cb.rewrite(t, mode=m)  # dry run
    assert t.updates == 0 and rep["would_change"]["cc_quality_results.answer"] == 1
    assert rep["goldens_plaintext"] == ["g-ws"]  # append-only: reported, never rewritten
    cb.rewrite(t, apply=True, mode=m)
    assert t.updates == 3
    for table in t.rows.values():
        for v in table.values():
            assert EMAIL not in v
    t.updates = 0
    rep = cb.rewrite(t, apply=True, mode=m)
    assert t.updates == 0 and not any(rep["would_change"].values())


# ── re-review: the backfill never overwrites with the marker, never guesses the mode ──

def test_backfill_under_encrypted_without_key_refuses_and_changes_nothing(mode, monkeypatch):
    from context_compiler import content_backfill as cb
    mode("encrypted")
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    t = _Tables()
    before = repr(t.rows)
    with pytest.raises(cb.BackfillRefused, match="CC_ENCRYPTION_KEY"):
        cb.rewrite(t, apply=True, mode="encrypted")
    assert t.updates == 0 and repr(t.rows) == before


def test_backfill_skips_and_counts_a_row_that_would_become_the_marker(mode, monkeypatch):
    from context_compiler import content_backfill as cb
    mode("standard")
    monkeypatch.setattr(privacy_mode, "protect_stored",
                        lambda text, mode=None, *, column="": privacy_mode.UNAVAILABLE if text else text)
    t = _Tables()
    rep = cb.rewrite(t, apply=True, mode="standard")
    assert rep["errors"]["cc_quality_results.answer"] == 1
    assert EMAIL in t.rows["cc_quality_results"][("r1", "t1", "O0", 0)]  # untouched, never the marker


def test_backfill_mode_read_failure_is_loud():
    from context_compiler import content_backfill as cb
    t = _Tables()  # its settings read raises
    with pytest.raises(cb.BackfillRefused, match="privacy settings"):
        cb.rewrite(t)


def test_backfill_cli_needs_apply_and_yes(monkeypatch, capsys):
    from context_compiler import content_backfill as cb
    calls = []
    monkeypatch.setattr(cb, "rewrite", lambda conn, **kw: calls.append(kw) or {
        "mode": "sealed", "applied": kw["apply"], "would_change": {"x": 2}, "errors": {}, "goldens_plaintext": []})
    monkeypatch.setitem(sys.modules, "psycopg", type(sys)("psycopg"))
    assert cb.main(["--dsn", "postgresql://x", "--apply"]) == 2  # no --yes: refused, nothing written
    assert calls == [{"apply": False, "mode": None}]
    out = capsys.readouterr().out
    assert "sealed" in out and "irreversible" in out.lower()
    calls.clear()
    assert cb.main(["--dsn", "postgresql://x", "--apply", "--yes"]) == 0
    assert calls[-1]["apply"] is True


def test_standard_golden_whose_reference_alone_is_redacted_is_unusable(mode):
    mode("standard")
    store = qa.PgStore(_RoundTrip())
    store.add_golden(qa.make_golden("r1", "extract", "FACT key: 42\nASK key", check={"type": "exact", "expected": "42"},
                                    reference=f"42 per {EMAIL}", source="workspace"))
    [g] = store.list_goldens()
    assert "reference" in g.unusable
