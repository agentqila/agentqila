import json

import httpx
import pytest

from context_compiler.prompt_scoring.config import PromptScoringConfig
from context_compiler.prompt_scoring.judges import DeciderGate, JudgeTimeout, JudgeUnavailable, OllamaJudge, chunk_count


def ollama(replies):
    """Client whose /api/chat returns the given message contents in order; records requests."""
    seen = []
    it = iter(replies)

    def handler(req):
        seen.append(json.loads(req.content))
        content = next(it)
        if isinstance(content, Exception):
            raise content
        return httpx.Response(200, json={"message": {"content": content}})

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def test_clarity_keeps_only_verbatim_quotes():
    text = "Never commit.\n\nAlways commit after each task."
    reply = json.dumps({"score": 40, "issues": [
        {"type": "contradiction", "quote": "Always commit after each task.", "fix": "Pick one rule."},
        {"type": "vague", "quote": "made-up text not in the prompt", "fix": "x"},
        {"type": "bogus", "quote": "Never commit.", "fix": "x"}]})
    client, _ = ollama([reply])
    out = OllamaJudge("http://o", "m", client).clarity(text)
    assert out["score"] == 40
    assert [i["type"] for i in out["issues"]] == ["contradiction"]


def test_clarity_retries_once_on_invalid_json_then_gives_up():
    client, seen = ollama(["not json", "still not json"])
    with pytest.raises(JudgeUnavailable):
        OllamaJudge("http://o", "m", client).clarity("text")
    assert len(seen) == 2


def test_clarity_rejects_out_of_range_score():
    client, _ = ollama([json.dumps({"score": 400, "issues": []})] * 2)
    with pytest.raises(JudgeUnavailable):
        OllamaJudge("http://o", "m", client).clarity("text")


def test_clarity_on_long_prompt_is_length_weighted_over_chunks():
    big = ("A" * 1000 + "\n\n") * 30  # ~30K chars -> 2 chunks
    client, seen = ollama([json.dumps({"score": 80, "issues": []}), json.dumps({"score": 20, "issues": []})])
    out = OllamaJudge("http://o", "m", client).clarity(big)
    assert len(seen) == 2
    assert 20 < out["score"] < 80


def test_questions_sends_previous_reply_and_caps_at_three():
    reply = json.dumps({"clarity": 10, "missing": ["which page"], "questions": ["a?", "b?", "c?", "d?"]})
    client, seen = ollama([reply])
    out = OllamaJudge("http://o", "m", client).questions("fix it", "I can fix the model field.")
    assert out["questions"] == ["a?", "b?", "c?"]
    assert "I can fix the model field." in seen[0]["messages"][1]["content"]


def test_unreachable_ollama_is_unavailable():
    client, seen = ollama([httpx.ConnectError("down")])
    with pytest.raises(JudgeUnavailable):
        OllamaJudge("http://o", "m", client).questions("x", "")
    assert len(seen) == 1  # No retry on HTTP errors


def test_decider_returns_probability_and_sends_context():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"answers": {"ambiguous": {"type": "noul", "noul": 0.91}}})

    gate = DeciderGate("http://d", httpx.Client(transport=httpx.MockTransport(handler)))
    assert gate.p_ambiguous("fix it", "prev reply") == pytest.approx(0.91)
    assert "prev reply" in seen[0]["state"] and "fix it" in seen[0]["state"]
    assert seen[0]["questions"]["ambiguous"]["type"] == "noul"


def test_decider_bad_response_is_unavailable():
    gate = DeciderGate("http://d", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    with pytest.raises(JudgeUnavailable):
        gate.p_ambiguous("x", "")


def test_timeout_attempted_once_not_retried():
    """HTTP errors (including timeouts) are not retried."""
    client, seen = ollama([httpx.ConnectError("timeout")])
    with pytest.raises(JudgeUnavailable):
        OllamaJudge("http://o", "m", client).clarity("text")
    assert len(seen) == 1


def test_malformed_first_reply_retries_then_succeeds():
    """Parsing errors are retried once; second valid reply succeeds."""
    client, seen = ollama([
        "not json",
        json.dumps({"score": 50, "issues": []})
    ])
    out = OllamaJudge("http://o", "m", client).clarity("text")
    assert out["score"] == 50
    assert len(seen) == 2


def test_clarity_sends_num_predict_1024_and_num_ctx_8192():
    """Clarity requests must include num_predict=1024 and num_ctx=8192."""
    client, seen = ollama([json.dumps({"score": 70, "issues": []})])
    OllamaJudge("http://o", "m", client).clarity("test prompt")
    assert seen[0]["options"]["num_predict"] == 1024
    assert seen[0]["options"]["num_ctx"] == 8192


def test_questions_sends_num_predict_300_and_num_ctx_8192():
    """Questions requests must include num_predict=300 and num_ctx=8192."""
    client, seen = ollama([json.dumps({"clarity": 80, "missing": [], "questions": []})])
    OllamaJudge("http://o", "m", client).questions("fix it", "OK")
    assert seen[0]["options"]["num_predict"] == 300
    assert seen[0]["options"]["num_ctx"] == 8192


def test_questions_string_instead_of_list_raises_unavailable():
    """If questions is a string instead of list, _str_list raises ValueError."""
    # Provide two identical responses; both will fail validation
    client, _ = ollama([
        json.dumps({"clarity": 50, "missing": [], "questions": "which page?"}),
        json.dumps({"clarity": 50, "missing": [], "questions": "which page?"})
    ])
    with pytest.raises(JudgeUnavailable):
        OllamaJudge("http://o", "m", client).questions("fix it", "OK")


def test_config_defaults_and_load(tmp_path):
    assert PromptScoringConfig().ask_first == "off"
    p = tmp_path / "cc.config.json"
    p.write_text(json.dumps({"prompt_scoring": {"enabled": True, "ask_first": "shadow", "domain_prompts": {"a": "b"}}}))
    c = PromptScoringConfig.load(p)
    assert c.enabled and c.ask_first == "shadow" and c.domain_prompts == {"a": "b"}
    p.write_text(json.dumps({"prompt_scoring": {"ask_first": "yes please"}}))
    assert PromptScoringConfig.load(p).ask_first == "off"
    assert PromptScoringConfig.load(tmp_path / "missing.json").enabled is False


@pytest.mark.parametrize("doc", [[], "x", 3, {"prompt_scoring": []}, {"prompt_scoring": "on"}, {"prompt_scoring": None}])
def test_config_non_dict_falls_back_to_defaults(tmp_path, doc):
    p = tmp_path / "cc.config.json"
    p.write_text(json.dumps(doc))
    assert PromptScoringConfig.load(p) == PromptScoringConfig()


def test_config_wrong_types_fall_back_per_field(tmp_path):
    p = tmp_path / "cc.config.json"
    p.write_text(json.dumps({"prompt_scoring": {
        "enabled": "false", "judge_url": 5, "ask_first": ["block"], "ask_first_gate_threshold": "0.9",
        "ask_first_threshold": True, "domain_prompts": {"a": 1}, "judge_model": "m"}}))
    c = PromptScoringConfig.load(p)
    d = PromptScoringConfig()
    assert c.enabled is False and c.judge_url == d.judge_url and c.ask_first == "off"
    assert c.ask_first_gate_threshold == d.ask_first_gate_threshold and c.ask_first_threshold == d.ask_first_threshold
    assert c.domain_prompts == {} and c.judge_model == "m"
    p.write_text(json.dumps({"prompt_scoring": {"enabled": 1, "domain_prompts": ["x"], "ask_first_threshold": 30}}))
    c = PromptScoringConfig.load(p)
    assert c.enabled is False and c.domain_prompts == {} and c.ask_first_threshold == 30


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _timed_judge(clock, seconds_per_call, seen):
    def handler(req):
        seen.append(req.extensions["timeout"]["read"])
        clock.t += seconds_per_call
        return httpx.Response(200, json={"message": {"content": json.dumps({"score": 80, "issues": []})}})

    judge = OllamaJudge("http://o", "m", httpx.Client(transport=httpx.MockTransport(handler)))
    judge._now = clock
    return judge


def test_clarity_budget_is_timeout_times_chunks():
    big = ("A" * 1000 + "\n\n") * 30  # 2 chunks -> 120 s budget
    assert chunk_count(big) == 2
    seen = []
    out = _timed_judge(Clock(), 50.0, seen).clarity(big, timeout=60.0)  # 100 s total: within budget
    assert out["score"] == 80 and seen == [120.0, 70.0]


def test_clarity_deadline_spans_all_chunks():
    big = ("A" * 1000 + "\n\n") * 30  # 2 chunks -> 120 s budget
    seen = []
    with pytest.raises(JudgeTimeout):  # each chunk takes 70 s: the second ends past 120 s
        _timed_judge(Clock(), 70.0, seen).clarity(big, timeout=60.0)
    assert len(seen) == 2


def test_clarity_no_time_left_makes_no_further_call():
    big = ("A" * 1000 + "\n\n") * 60  # 3 chunks -> 180 s budget
    assert chunk_count(big) == 3
    seen = []
    with pytest.raises(JudgeTimeout):
        _timed_judge(Clock(), 90.0, seen).clarity(big, timeout=60.0)
    assert seen == [180.0, 90.0]  # the remaining budget is passed as the per-call timeout


def test_clarity_budget_is_capped_at_600_s():
    from context_compiler.prompt_scoring.judges import CLARITY_BUDGET_MAX_S
    assert CLARITY_BUDGET_MAX_S == 600.0
    big = ("A" * 1000 + "\n\n") * 300  # more than 10 chunks: over 600 s uncapped at 60 s a chunk
    assert chunk_count(big) * 60.0 > 600.0
    seen = []
    _timed_judge(Clock(), 1.0, seen).clarity(big, timeout=60.0)
    assert seen[0] == 600.0


def test_http_timeout_raises_judge_timeout():
    client, _ = ollama([httpx.ReadTimeout("slow")])
    with pytest.raises(JudgeTimeout):
        OllamaJudge("http://o", "m", client).clarity("text")


def test_connection_error_is_unavailable_but_not_a_timeout():
    client, _ = ollama([httpx.ConnectError("down")])
    with pytest.raises(JudgeUnavailable) as e:
        OllamaJudge("http://o", "m", client).clarity("text")
    assert not isinstance(e.value, JudgeTimeout)
    assert issubclass(JudgeTimeout, JudgeUnavailable)


def test_default_clients_ignore_proxy_env():
    assert OllamaJudge("http://o", "m")._client._trust_env is False
    assert DeciderGate("http://d")._client._trust_env is False


@pytest.mark.parametrize("exc", [httpx.ConnectTimeout("no route"), httpx.PoolTimeout("pool")])
def test_connect_and_pool_timeouts_are_unavailable_not_judge_timeout(exc):
    client, _ = ollama([exc])
    with pytest.raises(JudgeUnavailable) as e:
        OllamaJudge("http://o", "m", client).clarity("text")
    assert not isinstance(e.value, JudgeTimeout)
