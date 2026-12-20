import json

from context_compiler._core import prompt_version
from context_compiler.prompt_scoring.config import PromptScoringConfig
from context_compiler.prompt_scoring.judges import JudgeTimeout, JudgeUnavailable
from context_compiler.prompt_scoring.service import (JUDGE_COOLDOWN_MAX_S, JUDGE_COOLDOWN_S, PromptScoring, _usd,
                                                     effectiveness_score)


class FakeStore:
    def __init__(self):
        self.usage, self.scores, self.asks = [], {}, []
        self.eff = []

    def record_usage(self, span_id, conversation_id, agent_id, parts):
        self.usage.append((span_id, conversation_id, agent_id, parts))

    def scored_hashes(self, hashes):
        return {h for h in hashes if h in self.scores}

    def clarity_scored(self, hashes):
        return {h for h in hashes if self.scores.get(h, {}).get("clarity", {}).get("score") is not None}

    def churn(self, hash):
        return 0

    def save_scores(self, hash, dims, judge_model):
        self.scores.setdefault(hash, {}).update({d["dimension"]: d for d in dims})

    def record_ask_first(self, e):
        self.asks.append(e)

    def effectiveness_rows(self, min_runs=5):
        return self.eff


class FakeJudge:
    model = "fake"

    def __init__(self, fail=False, exc=None):
        self.fail, self.calls, self.texts = fail, 0, []
        self.exc = exc  # raised instead of JudgeUnavailable("down") when set

    def clarity(self, text, timeout=60.0):
        self.calls += 1
        self.texts.append(text)
        if self.exc is not None:
            raise self.exc
        if self.fail:
            raise JudgeUnavailable("down")
        return {"score": 70, "issues": [{"type": "vague", "quote": text[:5], "fix": "be specific"}]}


def extracted(**texts):
    return {k: (json.loads(prompt_version(k, v)) if v else None) for k, v in
            {"system": texts.get("system"), "domain": texts.get("domain"), "user": texts.get("user")}.items()} | {
        "human_turn": True, "prev_assistant": ""}


def run_queued(ps):
    while not ps._queue.empty():
        ps._queue.get_nowait()()
        ps._queue.task_done()


def test_observe_records_usage_and_scores_each_version_once():
    store, judge = FakeStore(), FakeJudge()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, judge=judge)
    p = extracted(system="You are helpful.", domain="Contents of CLAUDE.md: use tabs", user="add a test")
    ps.observe(p, "span-1", "conv", "agent")
    ps.observe(p, "span-2", "conv", "agent")
    ps.drain()
    ps.close()
    assert len(store.usage) == 2
    assert len(store.scores) == 3
    for dims in store.scores.values():
        assert set(dims) == {"cost_cache", "compressibility", "clarity"}
    assert judge.calls == 3


def test_secrets_are_redacted_before_storage():
    store = FakeStore()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, judge=FakeJudge(), start=False)
    key = "sk-" + "ant-" + "oat01-" + "A" * 60
    ps.observe(extracted(user=f"use {key}"), "s", "c", "a")
    run_queued(ps)
    stored = store.usage[0][3]["user"]["text"]
    assert key not in stored and "[REDACTED" in stored


def test_judge_down_marks_clarity_unavailable_but_keeps_rule_findings():
    store = FakeStore()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, judge=FakeJudge(fail=True), start=False)
    para = "Always run the full test suite before committing any change to the repository."
    part = json.loads(prompt_version("domain", f"{para}\n\n{para}"))
    ps.score_version("domain", part, "", "system")
    clarity = store.scores[part["hash"]]["clarity"]
    assert clarity["score"] is None
    assert clarity["findings"][0]["kind"] == "duplicate"
    assert store.scores[part["hash"]]["cost_cache"]["score"] is not None


def test_no_judge_configured_still_scores_rules():
    store = FakeStore()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, judge=None, start=False)
    part = json.loads(prompt_version("system", "Be brief."))
    ps.score_version("system", part, "", "domain")
    assert store.scores[part["hash"]]["clarity"]["score"] is None


def test_effectiveness_formula_and_refresh():
    assert effectiveness_score(0.80, 0.80) == 50
    assert effectiveness_score(0.90, 0.80) == 75
    assert effectiveness_score(1.0, 0.5) == 100
    assert effectiveness_score(0.0, 0.9) == 0
    store = FakeStore()
    store.eff = [("h1", 6, 0.9, 0.8)]
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, start=False)
    assert ps.refresh_effectiveness() == 1
    d = store.scores["h1"]["effectiveness"]
    assert d["score"] == 75 and "6 runs" in d["findings"][0]["message"]


def test_full_queue_drops_instead_of_blocking():
    ps = PromptScoring(PromptScoringConfig(enabled=True), FakeStore(), start=False)
    ok = [ps.submit(lambda: None) for _ in range(1001)]
    assert ok.count(False) == 1


def test_queue_full_drops_and_version_is_retried_later():
    store = FakeStore()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, judge=FakeJudge(), start=False)
    for _ in range(1000):
        ps.submit(lambda: None)
    p = extracted(user="add a test")
    ps.observe(p, "s1", "c", "a")  # dropped
    assert not store.usage and not ps._seen
    run_queued(ps)
    ps.observe(p, "s2", "c", "a")
    run_queued(ps)
    assert len(store.usage) == 1 and p["user"]["hash"] in store.scores


def test_observe_never_raises():
    class Boom(FakeStore):
        def record_usage(self, *a):
            raise RuntimeError("db")

    ps = PromptScoring(PromptScoringConfig(enabled=True), Boom(), judge=FakeJudge(), start=False)
    ps.observe(extracted(user="x"), "s", "c", "a")
    run_queued(ps)
    ps.observe({"user": {"hash": "h"}}, "s", "c", "a")  # missing text
    ps.observe(None, "s", "c", "a")
    run_queued(ps)


def test_judge_never_sees_secrets():
    store, judge = FakeStore(), FakeJudge()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, judge=judge, start=False)
    key = "sk-" + "ant-" + "oat01-" + "A" * 60
    ps.observe(extracted(user=f"use {key}"), "s", "c", "a")
    run_queued(ps)
    assert judge.texts and all(key not in t for t in judge.texts)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def clocked(store, judge):
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, judge=judge, start=False)
    ps._now = clock = Clock()
    return ps, clock


def test_judge_down_then_up_gets_real_clarity_later():
    store, judge = FakeStore(), FakeJudge(fail=True)
    ps, clock = clocked(store, judge)
    p = extracted(user="add a test")
    h = p["user"]["hash"]
    ps.observe(p, "s1", "c", "a")
    run_queued(ps)
    assert store.scores[h]["clarity"]["score"] is None and h in ps._seen and h in ps._retry
    judge.fail = False
    clock.t += JUDGE_COOLDOWN_S
    ps.observe(p, "s2", "c", "a")
    run_queued(ps)
    assert store.scores[h]["clarity"]["score"] == 70 and not ps._retry


def test_request_inside_cooldown_makes_no_judge_call():
    store, judge = FakeStore(), FakeJudge(fail=True)
    ps, clock = clocked(store, judge)
    ps.observe(extracted(user="add a test"), "s1", "c", "a")
    run_queued(ps)
    assert judge.calls == 1
    clock.t += JUDGE_COOLDOWN_S - 1
    ps.observe(extracted(user="add a test"), "s2", "c", "a")  # already seen, waiting for retry
    p2 = extracted(user="a brand new request")
    ps.observe(p2, "s3", "c", "a")  # new version: rules saved, judge skipped
    run_queued(ps)
    assert judge.calls == 1
    assert store.scores[p2["user"]["hash"]]["clarity"]["score"] is None
    assert store.scores[p2["user"]["hash"]]["cost_cache"]["score"] is not None
    assert len(store.usage) == 3


def test_after_cooldown_judge_is_called_again():
    store, judge = FakeStore(), FakeJudge(fail=True)
    ps, clock = clocked(store, judge)
    p = extracted(user="add a test")
    ps.observe(p, "s1", "c", "a")
    run_queued(ps)
    clock.t += JUDGE_COOLDOWN_S
    ps.observe(p, "s2", "c", "a")
    run_queued(ps)
    assert judge.calls == 2


def test_cooldown_doubles_on_consecutive_failures_up_to_max():
    store, judge = FakeStore(), FakeJudge(fail=True)
    ps, clock = clocked(store, judge)
    p = extracted(user="add a test")
    pauses = []
    for i in range(6):
        ps.observe(p, f"s{i}", "c", "a")
        run_queued(ps)
        pauses.append(ps._cooldown_until - clock.t)
        clock.t = ps._cooldown_until
    assert judge.calls == 6
    assert pauses == [600, 1200, 2400, 4800, 7200, 7200]
    assert JUDGE_COOLDOWN_MAX_S == 7200


def test_successful_judge_call_resets_cooldown():
    store, judge = FakeStore(), FakeJudge(fail=True)
    ps, clock = clocked(store, judge)
    p = extracted(user="add a test")
    for i in range(2):  # two failures: next pause would be 2400
        ps.observe(p, f"s{i}", "c", "a")
        run_queued(ps)
        clock.t = ps._cooldown_until
    judge.fail = False
    ps.observe(p, "ok", "c", "a")
    run_queued(ps)
    assert store.scores[p["user"]["hash"]]["clarity"]["score"] == 70
    judge.fail = True
    ps.observe(extracted(user="another one"), "s9", "c", "a")
    run_queued(ps)
    assert ps._cooldown_until - clock.t == JUDGE_COOLDOWN_S


def test_unavailable_warning_logged_once_per_cooldown(caplog):
    store, judge = FakeStore(), FakeJudge(fail=True)
    ps, clock = clocked(store, judge)
    with caplog.at_level("WARNING", logger="context_compiler.prompt_scoring"):
        for i in range(5):
            ps.observe(extracted(user=f"request {i}"), f"s{i}", "c", "a")
            run_queued(ps)
    assert sum("judge unavailable" in r.getMessage() for r in caplog.records) == 1


def test_no_span_records_versions_and_scores_without_usage():
    class NoEmptySpan(FakeStore):
        def __init__(self):
            super().__init__()
            self.versions = []

        def record_usage(self, span_id, *a):
            if not span_id:
                raise AssertionError("span_id must be a UUID")
            super().record_usage(span_id, *a)

        def record_versions(self, agent_id, parts):
            self.versions.append((agent_id, parts))

    store, judge = NoEmptySpan(), FakeJudge()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, judge=judge, start=False)
    p = extracted(system="You are helpful.", user="assess claim 42")
    ps.observe(p, "", "conv", "agent")
    run_queued(ps)
    assert store.usage == [] and len(store.versions) == 1
    assert set(store.versions[0][1]) == {"system", "user"}
    assert p["user"]["hash"] in store.scores and judge.calls == 2


def _cost_lines(dims):
    return [f["message"] for f in dims["cost_cache"]["findings"] if f.get("kind") == "cost"]


def test_cost_per_turn_uses_cache_read_price_for_system_and_input_for_user():
    from context_compiler.cost_tracker import get_pricing
    store = FakeStore()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, start=False)
    sys_part = json.loads(prompt_version("system", "You are helpful. " * 200))
    user_part = json.loads(prompt_version("user", "add a test for the parser"))
    ps.score_version("system", sys_part, "", "domain", model="claude-sonnet-5-5")
    ps.score_version("user", user_part, "", "", model="claude-sonnet-5-5")
    price = get_pricing("claude-sonnet-5-5")
    sys_cost = sys_part["tokens"] * price["cached_input"] / 1e6
    user_cost = user_part["tokens"] * price["input"] / 1e6
    [sys_line] = _cost_lines(store.scores[sys_part["hash"]])
    [user_line] = _cost_lines(store.scores[user_part["hash"]])
    assert _usd(sys_cost) + " per turn" in sys_line and "cache read" in sys_line
    assert _usd(user_cost) + " per turn" in user_line and "input" in user_line
    finding = [f for f in store.scores[sys_part["hash"]]["cost_cache"]["findings"] if f["kind"] == "cost"][0]
    assert finding["severity"] == "info"


def test_cost_defaults_to_opus_pricing_and_score_is_unchanged():
    from context_compiler.cost_tracker import get_pricing
    from context_compiler._core import prompt_score_rules
    store = FakeStore()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, start=False)
    part = json.loads(prompt_version("domain", "Contents of CLAUDE.md: use tabs. " * 100))
    ps.score_version("domain", part, "", "system")
    expected = part["tokens"] * get_pricing("claude-opus")["cached_input"] / 1e6
    assert _usd(expected) + " per turn" in _cost_lines(store.scores[part["hash"]])[0]
    rules = json.loads(prompt_score_rules("domain", part["text"], "", "system", 1_000_000, 0))
    assert store.scores[part["hash"]]["cost_cache"]["score"] == rules["dimensions"][0]["score"]


def test_churn_adds_recache_cost_at_cache_write_price():
    from context_compiler.cost_tracker import get_pricing

    class Churny(FakeStore):
        def churn(self, hash):
            return 3

    store = Churny()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, start=False)
    part = json.loads(prompt_version("system", "You are helpful. " * 200))
    ps.score_version("system", part, "", "domain", model="claude-haiku-4-5")
    lines = _cost_lines(store.scores[part["hash"]])
    assert len(lines) == 2
    p = get_pricing("claude-haiku-4-5")
    each = part["tokens"] * p["cache_write"] / 1e6
    assert _usd(each) in lines[1] and _usd(each * 3) in lines[1]


def test_recache_falls_back_to_input_times_1_25_without_cache_write_price():
    class Churny(FakeStore):
        def churn(self, hash):
            return 1

    store = Churny()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, start=False)
    part = json.loads(prompt_version("system", "You are helpful. " * 200))
    ps.score_version("system", part, "", "domain", model="gpt-4o")  # no cache_write in its pricing
    each = part["tokens"] * 2.50 * 1.25 / 1e6
    assert _usd(each) in _cost_lines(store.scores[part["hash"]])[1]


def test_observe_carries_model_to_scoring():
    store = FakeStore()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, start=False)
    p = extracted(user="add a test for the parser")
    ps.observe(p, "s", "c", "a", model="claude-haiku-4-5")
    run_queued(ps)
    [line] = _cost_lines(store.scores[p["user"]["hash"]])
    expected = p["user"]["tokens"] * 1.00 / 1e6
    assert _usd(expected) + " per turn" in line


def test_usd_formatting_keeps_small_amounts_readable():
    assert _usd(0.0) == "$0"
    assert _usd(1.23456) == "$1.2346"
    assert _usd(0.000006) == "$0.000006"
    assert _usd(0.0001234567) == "$0.0001235"


BIG = ("Follow the coding rules in this section carefully. " * 20 + "\n\n") * 40  # several judge chunks


def test_timeout_on_multi_chunk_prompt_marks_it_too_large_without_cooldown():
    store, judge = FakeStore(), FakeJudge(exc=JudgeTimeout("slow"))
    ps, clock = clocked(store, judge)
    big = extracted(domain=BIG)
    h = big["domain"]["hash"]
    ps.observe(big, "s1", "c", "a")
    run_queued(ps)
    assert judge.calls == 1 and not ps._cooling_down() and h in ps._too_large and h not in ps._retry
    clarity = store.scores[h]["clarity"]
    assert clarity["score"] is None
    assert any(f["severity"] == "info" and f["message"] == "Too large for the local judge" for f in clarity["findings"])
    # other prompts are still judged right away
    judge.exc = None
    small = extracted(user="add a test")
    ps.observe(small, "s2", "c", "a")
    run_queued(ps)
    assert judge.calls == 2 and store.scores[small["user"]["hash"]]["clarity"]["score"] == 70
    # the too-large version is never sent to the judge again
    ps.score_version("domain", big["domain"], "", "system")
    assert judge.calls == 2
    assert store.scores[h]["clarity"]["findings"][-1]["message"] == "Too large for the local judge"


def test_timeout_on_single_chunk_prompt_starts_cooldown():
    store, judge = FakeStore(), FakeJudge(exc=JudgeTimeout("slow"))
    ps, clock = clocked(store, judge)
    p = extracted(user="add a test")
    ps.observe(p, "s1", "c", "a")
    run_queued(ps)
    assert ps._cooling_down() and p["user"]["hash"] not in ps._too_large


def test_connection_error_on_multi_chunk_prompt_starts_cooldown():
    store, judge = FakeStore(), FakeJudge(exc=JudgeUnavailable("connection refused"))
    ps, clock = clocked(store, judge)
    big = extracted(domain=BIG)
    ps.observe(big, "s1", "c", "a")
    run_queued(ps)
    assert ps._cooling_down() and big["domain"]["hash"] not in ps._too_large
    assert big["domain"]["hash"] in ps._retry


def test_user_prompt_with_churn_gets_only_the_per_turn_line():
    class Churny(FakeStore):
        def churn(self, hash):
            return 5

    store = Churny()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, start=False)
    part = json.loads(prompt_version("user", "add a test for the parser"))
    ps.score_version("user", part, "", "", model="claude-haiku-4-5")
    lines = _cost_lines(store.scores[part["hash"]])
    assert len(lines) == 1 and "per turn" in lines[0]


def test_too_large_is_cleared_with_seen_and_findings_are_copies():
    from context_compiler.prompt_scoring import service
    store, judge = FakeStore(), FakeJudge(exc=JudgeTimeout("slow"))
    ps, clock = clocked(store, judge)
    big = extracted(domain=BIG)
    ps.observe(big, "s1", "c", "a")
    run_queued(ps)
    finding = [f for f in store.scores[big["domain"]["hash"]]["clarity"]["findings"]
               if f["message"] == "Too large for the local judge"][0]
    assert finding == service.TOO_LARGE and finding is not service.TOO_LARGE
    ps._seen.update(f"h{i}" for i in range(service.SEEN_MAX + 1))
    ps.observe(extracted(user="trigger the cap"), "s2", "c", "a")
    run_queued(ps)
    assert not ps._too_large
