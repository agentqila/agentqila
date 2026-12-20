"""Run Advisor rules, ranking and aggregation (pure; spec 2026-10-12-run-advisor-design.md)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from context_compiler.advisor import (analyze, blended_input_price, claude_md_snippet, CLAUDE_MD_LINES, finding,
                                      evidence, rank, rule_cache_loss, rule_redone_agents, rule_retried_turns,
                                      rule_strong_subagents, severity_for, add_repeated_reads,
                                      rule_cache_write_heavy, rule_repeated_reads, rule_slow_tools, SLOW_FIX,
                                      parse_advisor_action, totals, aggregate, before_after)
from context_compiler.llm_usage import cost_of

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
C1 = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
C2 = "1a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
C3 = "2a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
C4 = "3a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
T0 = datetime(2026, 10, 12, 9, 0, 0, tzinfo=timezone.utc)


def at(s):
    return T0 + timedelta(seconds=s)


def run(rid=RUN, parent=None, start=0, end=600, **kw):
    d = {"run_id": rid, "parent_run_id": parent, "tool_use_id": "", "session_id": "", "title": "t",
         "model": "claude-opus-5-5", "started_at": at(start).isoformat(), "ended_at": at(end).isoformat(),
         "duration_s": float(end - start), "requests": 1, "cost_usd": 0.0, "input_tokens": 0,
         "cache_read_tokens": 0, "cache_write_tokens": 0, "cache_write_1h_tokens": 0, "output_tokens": 0,
         "agent_name": "", "agent_type": ""}
    d.update(kw)
    return d


def req(rid, s, run_id=RUN, turn=1, model="claude-opus-5-5", inp=10, cr=0, cw=0, cw1h=0, out=100, **kw):
    cost = cost_of(model, inp, out, cr, cw, cw1h)["cost"]
    d = {"request_id": rid, "run_id": run_id, "turn_seq": turn, "created_at": at(s).isoformat(), "model": model,
         "traced": True, "has_usage": True, "input_tokens": inp, "cache_read_tokens": cr, "cache_write_tokens": cw,
         "cache_write_1h_tokens": cw1h, "output_tokens": out, "cost_usd": round(cost, 6), "miss": cw > cr,
         "retry": False}
    d.update(kw)
    return d


def inputs(**kw):
    d = {"run": run(), "children": [], "requests": [], "restarts": [], "tool_names": {}, "agent_status": {},
         "prompts": {}, "tool_stats": [], "slowest": [], "truncated": False}
    d.update(kw)
    return d


# ── core ──

def test_severity_thresholds():
    assert severity_for(5.0) == "high" and severity_for(1.0) == "medium" and severity_for(0.99) == "low"
    assert severity_for(None, 600) == "high" and severity_for(None, 120) == "medium" and severity_for(None, 5) == "low"


def test_rank_by_severity_then_dollars_then_time():
    a = finding("cache_loss", "x", "A", occurrences=1, evidence_items=[], fix="", usd=0.5)
    b = finding("cache_loss", "y", "B", occurrences=1, evidence_items=[], fix="", usd=7.0)
    c = finding("slow_tools", "slow:Bash", "C", occurrences=1, evidence_items=[], fix="", time_lost_s=900)
    d = finding("cache_loss", "z", "D", occurrences=1, evidence_items=[], fix="", usd=3.0)
    assert [f["title"] for f in rank([a, b, c, d])] == ["B", "C", "D", "A"]


def test_finding_caps_evidence_and_keeps_the_total():
    evs = [evidence("turn", RUN, f"turn {i}", turn_seq=i) for i in range(30)]
    f = finding("cache_loss", "x", "A", occurrences=30, evidence_items=evs, fix="", usd=1.5)
    assert len(f["evidence"]) == 20 and f["evidence_total"] == 30
    assert f["usd_per_occurrence"] == pytest.approx(0.05) and f["key"] == "cache_loss:x"


# ── rule 1: cache loss ──

def test_cache_expired_after_an_idle_pause_is_priced_as_write_minus_read():
    reqs = [req("a", 0, cw=50_000, cw1h=50_000), req("b", 70 * 60, turn=2, cw=52_000, cw1h=52_000)]
    [f] = rule_cache_loss(RUN, reqs, [])
    assert f["key"] == "cache_loss:cache expired" and f["occurrences"] == 1
    # 1-hour write = 2 x $4 input = $8/M, read $0.20/M; prefix = min(52k, 0 + 50k) = 50k
    assert f["usd_saved_est"] == pytest.approx(50_000 * (8.0 - 0.20) / 1e6)
    assert "70 min" in f["fix"] and "turn 2" in f["fix"] and "60 min" in f["fix"]
    ev = f["evidence"][0]
    assert (ev["kind"], ev["run_id"], ev["request_id"], ev["turn_seq"]) == ("request", RUN, "b", 2)


def test_model_switch_is_its_own_cause():
    reqs = [req("a", 0, cw=50_000, cw1h=50_000), req("b", 60, turn=2, cr=50_000, cw=2_000, cw1h=2_000),
            req("c", 120, turn=3, model="claude-sonnet-5-5", cw=60_000)]
    [f] = rule_cache_loss(RUN, reqs, [])
    assert f["key"] == "cache_loss:model changed"
    # prefix = min(60k, 50k + 2k); Sonnet 5-minute write $2.50/M, read $0.10/M
    assert f["usd_saved_est"] == pytest.approx(52_000 * (2.50 - 0.10) / 1e6)
    assert "turn 3" in f["fix"]


def test_cold_start_and_hits_are_not_misses_and_runs_are_separate_conversations():
    reqs = [req("a", 0, cw=50_000), req("b", 30, cr=50_000, cw=1_000),
            req("k", 40, run_id=C1, cw=30_000)]  # a subagent's own first call: warm-up, not a miss
    assert rule_cache_loss(RUN, reqs, []) == []


def test_proxy_restart_cause():
    reqs = [req("a", 0, cw=50_000), req("b", 200, turn=2, cw=51_000)]
    [f] = rule_cache_loss(RUN, reqs, [at(100)])
    assert f["key"] == "cache_loss:proxy restarted"


def test_restart_before_a_runs_first_call_is_not_an_occurrence():
    # nothing was cached earlier in this run, so there is no saving to price; it would only dilute $/occurrence
    assert rule_cache_loss(RUN, [req("a", 200, cw=50_000)], [at(100)]) == []


def test_requests_without_usage_are_noted_as_a_gap():
    d = analyze(inputs(requests=[req("a", 0, cw=50_000), req("b", 30, has_usage=False),
                                 req("c", 40, has_usage=False)]))
    assert {"rule": "cache_loss", "reason": "2 requests without usage not analysed."} in d["gaps"]


def test_no_usage_is_a_gap_not_a_finding():
    d = analyze(inputs(requests=[req("a", 0, has_usage=False, cw=0)]))
    assert d["findings"] == []
    assert any(g["rule"] == "cache_loss" for g in d["gaps"])


# ── rule 4: retried turns ──

VAGUE = {"severity": "warn", "kind": "vague", "message": "Vague", "quote": "fix it",
         "fix": "Name the file and the failing test."}


def test_retried_requests_are_priced_and_explained_by_prompt_gaps():
    reqs = [req("a", 0, turn=3, cw=10_000), req("b", 30, turn=3, cr=10_000, cw=500, retry=True)]
    prompts = {3: {"text": "fix it", "score": 40, "findings": [VAGUE]},
               4: {"text": "do it", "score": 45, "findings": [VAGUE]},
               5: {"text": "again", "score": 50, "findings": [VAGUE]}}
    [f] = rule_retried_turns(RUN, reqs, prompts)
    assert f["key"] == "retried_turns:retry" and f["occurrences"] == 1
    assert f["usd_saved_est"] == pytest.approx(reqs[1]["cost_usd"])
    assert "turn 3: Vague" in f["fix"] and "Name the file" in f["fix"]
    assert f["gaps"] == {"vague": 3}
    assert f["snippet"]["path"] == "CLAUDE.md" and CLAUDE_MD_LINES["vague"] in f["snippet"]["content"]
    kinds = [e["kind"] for e in f["evidence"]]
    assert kinds == ["turn", "request"] and "clarity 40" in f["evidence"][0]["label"]


def test_a_retry_that_also_missed_the_cache_is_counted_once():
    reqs = [req("a", 0, cw=50_000, cw1h=50_000), req("b", 70 * 60, turn=2, cw=52_000, cw1h=52_000, retry=True)]
    d = analyze(inputs(requests=reqs))
    assert [f["key"] for f in d["findings"]] == ["retried_turns:retry"]
    assert d["totals"]["usd_saved_est"] == pytest.approx(reqs[1]["cost_usd"])


def test_prompt_text_is_redacted_before_it_is_cut():
    key = "sk-ant-" "api03-" + "A" * 30
    text = "x" * 45 + key  # a 60-char cut would keep "sk-ant-api03-AA", too short for the pattern
    reqs = [req("b", 30, turn=3, cw=500, retry=True)]
    [f] = rule_retried_turns(RUN, reqs, {3: {"text": text, "score": 40, "findings": []}})
    assert "sk-ant" not in json.dumps(f)


def test_gaps_below_three_turns_give_no_claude_md_line():
    assert claude_md_snippet({"vague": 2, "missing": 1}) is None
    assert claude_md_snippet({"duplicate": 5}) is None  # no line for duplicates


def test_untraced_run_is_a_retry_gap():
    d = analyze(inputs(requests=[req("a", 0, cw=1000, traced=False)]))
    assert any(g["rule"] == "retried_turns" for g in d["gaps"])


# ── analyze ──

def test_truncated_inputs_mark_partial():
    assert analyze(inputs(truncated=True))["partial"] is True
    assert analyze(inputs())["partial"] is False


def test_analyze_ranks_drops_sub_cent_findings_and_reports_the_session():
    reqs = [req("a", 0, cw=50_000, cw1h=50_000), req("b", 70 * 60, turn=2, cw=52_000, cw1h=52_000),
            req("c", 70 * 60 + 5, turn=2, cr=20_000, cw=10, retry=True, out=1)]  # retry worth < $0.01
    kid = run(C1, RUN, tool_use_id="toolu_1")
    d = analyze(inputs(run=run(session_id="5b0c6f3e-8a51-4c1e-9d4e-0f6f0d1b2c3a"), children=[kid], requests=reqs))
    assert [f["key"] for f in d["findings"]] == ["cache_loss:cache expired"]
    assert d["totals"]["findings"] == 1 and d["totals"]["usd_saved_est"] == pytest.approx(0.39)
    assert d["session"] == {"session_id": "5b0c6f3e-8a51-4c1e-9d4e-0f6f0d1b2c3a", "is_subagent": False,
                            "window": None, "tool_runs": {"toolu_1": C1}}
    json.dumps(d)


def test_blended_input_price_mixes_input_and_cache_prices():
    assert blended_input_price([req("a", 0, inp=1_000_000, out=0)]) == pytest.approx(4.0)
    assert blended_input_price([req("a", 0, inp=1_000_000, cr=1_000_000, out=0)]) == pytest.approx(2.1)
    assert blended_input_price([]) is None


# ── rule 2: costly subagents on a strong model ──

def kid(rid, name="", agent_type="", model="claude-opus-5-5", start=0, end=300, cost_usd=None, **kw):
    toks = dict(input_tokens=1000, cache_read_tokens=100_000, cache_write_tokens=10_000, output_tokens=2000)
    toks.update(kw)
    cost = cost_usd if cost_usd is not None else cost_of(model, toks["input_tokens"], toks["output_tokens"],
                                                         toks["cache_read_tokens"], toks["cache_write_tokens"])["cost"]
    return run(rid, RUN, start=start, end=end, tool_use_id="toolu_" + rid[:4], agent_name=name, agent_type=agent_type,
               model=model, cost_usd=round(cost, 6), **toks)


def test_read_only_explore_subagents_on_opus_could_run_on_sonnet():
    kids = [kid(C1, "Find callers", "Explore"), kid(C2, "Find tests", "Explore")]
    names = {C1: {"Read": 5, "Grep": 2, "Glob": 1}, C2: {"Read": 1}}
    [f], gaps = rule_strong_subagents(kids, names)
    assert gaps == []
    assert f["key"] == "strong_subagents:explore" and f["occurrences"] == 2 and f["if_estimate"] is True
    # opus: 1000x$4 + 100kx$0.20 + 10kx$5 + 2000x$20 = $0.114; sonnet: $0.002 + $0.01 + $0.025 + $0.02 = $0.057
    assert f["usd_saved_est"] == pytest.approx(2 * (0.114 - 0.057))
    sn = f["snippet"]
    assert sn["kind"] == "agent_definition" and sn["path"] == ".claude/agents/explore-sonnet.md"
    assert sn["content"].startswith("---\nname: explore-sonnet\n")
    assert "\ntools: Glob, Grep, Read\n" in sn["content"] and "\nmodel: sonnet\n---\n" in sn["content"]
    assert "explore-sonnet" in sn["note"]
    assert {e["run_id"] for e in f["evidence"]} == {C1, C2}


def test_review_named_subagent_with_bash_is_flagged_by_name_without_a_tools_line():
    [f], _ = rule_strong_subagents([kid(C1, "Review the diff", "general-purpose")], {C1: {"Bash": 3, "Read": 2}})
    assert f["key"] == "strong_subagents:review"
    assert "tools:" not in f["snippet"]["content"] and f["snippet"]["path"] == ".claude/agents/review-sonnet.md"


def test_writers_and_cheaper_models_are_not_flagged():
    kids = [kid(C1, "Review and fix", "code-reviewer"), kid(C2, "Find callers", "Explore", model="claude-sonnet-5-5")]
    findings, gaps = rule_strong_subagents(kids, {C1: {"Read": 1, "Edit": 1}, C2: {"Read": 1}})
    assert findings == [] and gaps == []


def test_unclassifiable_strong_subagents_are_a_gap():
    findings, gaps = rule_strong_subagents([kid(C1, "Implement step 3")], {})
    assert findings == [] and gaps[0]["rule"] == "strong_subagents" and gaps[0]["reason"].startswith("1 subagent")


def test_fable_subagents_are_offered_opus_one_step_down():
    kids = [kid(C1, "Find callers", "Explore", model="claude-fable-5-1")]
    [f], _ = rule_strong_subagents(kids, {C1: {"Read": 2}})
    fable = cost_of("claude-fable-5-1", 1000, 2000, 100_000, 10_000)["cost"]
    opus = cost_of("claude-opus-5-5", 1000, 2000, 100_000, 10_000)["cost"]
    assert f["usd_saved_est"] == pytest.approx(fable - opus, abs=1e-6)
    sn = f["snippet"]
    assert sn["path"] == ".claude/agents/explore-opus.md" and "\nmodel: opus\n---\n" in sn["content"]
    assert "claude-opus-5-5" in f["assumption"]


def test_name_only_match_with_unknown_tools_is_a_gap_not_a_finding():
    findings, gaps = rule_strong_subagents([kid(C1, "Review the diff", "general-purpose")], {})
    assert findings == [] and "tools not recorded" in gaps[0]["reason"]


def test_light_words_match_whole_words_only():
    kids = [kid(C1, "Refine the finding logic", "general-purpose")]
    assert rule_strong_subagents(kids, {C1: {"Bash": 1, "Read": 1}}) == ([], [])


def test_read_only_untyped_subagent_gets_fix_text_but_no_snippet():
    [f], _ = rule_strong_subagents([kid(C1, "Port module")], {C1: {"Read": 2}})
    assert f["key"] == "strong_subagents:untyped" and f["snippet"] is None


def test_agent_types_differing_in_case_share_one_finding():
    kids = [kid(C1, "a", "Explore"), kid(C2, "b", "explore")]
    [f], _ = rule_strong_subagents(kids, {C1: {"Read": 1}, C2: {"Grep": 1}})
    assert f["key"] == "strong_subagents:explore" and f["occurrences"] == 2


def test_redone_attempt_is_not_also_counted_as_a_strong_subagent():
    kids = [kid(C1, "Find callers", "Explore", start=0, end=10),
            kid(C2, "Find callers", "Explore", start=60, end=600)]
    d = analyze(inputs(children=kids, tool_names={C1: {"Read": 1}, C2: {"Read": 1}}, agent_status={C1: "failed"}))
    by = {f["rule"]: f for f in d["findings"]}
    assert by["redone_agents"]["occurrences"] == 1
    assert by["strong_subagents"]["occurrences"] == 1
    assert [e["run_id"] for e in by["strong_subagents"]["evidence"]] == [C2]


def test_secret_agent_type_never_reaches_the_snippet():
    secret = "sk-ant-" "api03-" + "A" * 30
    [f], _ = rule_strong_subagents([kid(C1, "x", f"review {secret}")], {C1: {"Read": 1}})
    assert "api03-aaaa" not in json.dumps(f).lower()


# ── rule 3: redone agents ──

def test_failed_short_and_edit_less_attempts_are_redone_but_parallel_ones_are_not():
    kids = [
        kid(C1, "Fix the parser", start=0, end=30, cost_usd=0.5), kid(C2, "Fix the parser", start=60, end=600, cost_usd=2.0),
        kid(C3, "Run the tests", start=0, end=300), kid(C4, "run   the TESTS", start=10, end=310),  # parallel
    ]
    status = {C1: "failed", C2: "ok"}
    [f], gaps = rule_redone_agents(kids, status, {})
    assert gaps == []
    assert f["key"] == "redone_agents:fix the parser" and f["occurrences"] == 1
    assert f["usd_saved_est"] == pytest.approx(0.5) and "failed" in f["fix"]
    assert [e["run_id"] for e in f["evidence"]] == [C1, C2]


def test_short_attempt_and_no_edit_attempt_reasons():
    short = [kid(C1, "Write docs", start=0, end=20), kid(C2, "Write docs", start=30, end=230)]
    [f], _ = rule_redone_agents(short, {}, {})
    assert "ended early" in f["fix"]
    noedit = [kid(C1, "Port module", start=0, end=200), kid(C2, "Port module", start=300, end=500)]
    [g], _ = rule_redone_agents(noedit, {}, {C1: {"Read": 3}, C2: {"Read": 2, "Edit": 4}})
    assert "made no edits" in g["fix"]
    assert rule_redone_agents(noedit, {}, {C1: {"Read": 3}, C2: {"Read": 2}}) == ([], [])


def test_edits_unknown_for_the_earlier_attempt_is_a_gap_not_a_redo():
    noedit = [kid(C1, "Port module", start=0, end=200), kid(C2, "Port module", start=300, end=500)]
    findings, gaps = rule_redone_agents(noedit, {}, {C2: {"Read": 2, "Edit": 4}})
    assert findings == [] and gaps[0]["rule"] == "redone_agents" and "tools not recorded" in gaps[0]["reason"]


def test_attempts_without_timestamps_are_a_gap_not_a_redo():
    a = kid(C1, "Fix the parser", start=0, end=30)
    a["ended_at"] = None
    kids = [a, kid(C2, "Fix the parser", start=60, end=600)]
    findings, gaps = rule_redone_agents(kids, {C1: "failed"}, {})
    assert findings == [] and gaps[0]["rule"] == "redone_agents" and "start or end time" in gaps[0]["reason"]


def test_attempt_overlapping_any_later_attempt_is_parallel():
    kids = [kid(C1, "Fix", start=0, end=100), kid(C2, "Fix", start=50, end=150), kid(C3, "Fix", start=200, end=1000)]
    [f], _ = rule_redone_agents(kids, {C1: "failed"}, {})
    assert f["occurrences"] == 1 and [e["run_id"] for e in f["evidence"]] == [C2, C3]


def test_unnamed_subagents_are_a_redo_gap():
    findings, gaps = rule_redone_agents([kid(C1), kid(C2)], {}, {})
    assert findings == [] and gaps[0]["rule"] == "redone_agents"


def test_secrets_are_redacted_everywhere():
    secret = "sk-ant-" "api03-" + "A" * 30
    kids = [kid(C1, f"Deploy with {secret}", "Explore", start=0, end=10),
            kid(C2, f"Deploy with {secret}", "Explore", start=60, end=600)]
    d = analyze(inputs(children=kids, tool_names={C1: {"Read": 1}, C2: {"Read": 1}}, agent_status={C1: "failed"}))
    assert {f["rule"] for f in d["findings"]} >= {"strong_subagents", "redone_agents"}
    assert "api03-AAAA" not in json.dumps(d)


# ── rule 5: slow or failing tools ──

def test_slow_tool_time_lost_is_beyond_the_median_of_the_slowest_calls():
    stats = [("Bash", 10, 0, 1000.0, 45_000.0, 60_000.0, 0, 10)]
    slowest = [("Bash", "s1", 2, 60_000.0, at(5), RUN), ("Bash", "s2", None, 50_000.0, at(9), RUN),
               ("Bash", "s3", 3, 2_000.0, at(20), RUN)]
    [f], gaps = rule_slow_tools(RUN, stats, slowest)
    assert gaps == [] and f["key"] == "slow_tools:slow:Bash" and f["usd_saved_est"] is None
    assert f["time_lost_s"] == pytest.approx(109.0) and f["severity"] == "low"
    assert (f["evidence"][0]["kind"], f["evidence"][0]["span_id"], f["evidence"][0]["turn_seq"]) == ("span", "s1", 2)
    assert "not recorded" in f["fix"] and "generic" in f["fix"]


_BASH_STATS = [("Bash", 10, 0, 1000.0, 45_000.0, 60_000.0, 0, 10)]
_BASH_SLOWEST = [("Bash", "s1", 2, 60_000.0, at(5), RUN)]


def test_slow_bash_names_the_top_heads_by_p95():
    heads = [("Bash", "pytest", 3, 20_000.0, 41_000.0, 0), ("Bash", "cargo test", 6, 50_000.0, 104_000.0, 1),
             ("Bash", "ls", 9, 10.0, 20.0, 0), ("Bash", "git", 4, 100.0, 9_000.0, 0),
             ("Bash", "npm", 2, 90_000.0, 200_000.0, 0), ("Read", "x", 5, 1.0, 999_000.0, 0)]
    [f], _ = rule_slow_tools(RUN, _BASH_STATS, _BASH_SLOWEST, tool_head_stats=heads)
    assert f["fix"] == ("Slowest Bash commands: cargo test (p95 104s, 6 calls), pytest (p95 41s, 3 calls), "
                        "git (p95 9s, 4 calls). Scope them to the part you changed, add timeouts, and run long "
                        "jobs in the background.")


def test_slow_bash_omits_rare_heads_and_joined_values():
    heads = [("Bash", "npm", 2, 1.0, 200_000.0, 0), ("Bash", "make ; pytest", 5, 1.0, 90_000.0, 0)]
    [f], _ = rule_slow_tools(RUN, _BASH_STATS, _BASH_SLOWEST, tool_head_stats=heads)
    assert "not recorded" in f["fix"] and "generic" in f["fix"]


def test_slow_bash_without_heads_keeps_generic_text():
    [a], _ = rule_slow_tools(RUN, _BASH_STATS, _BASH_SLOWEST)
    [b], _ = rule_slow_tools(RUN, _BASH_STATS, _BASH_SLOWEST, tool_head_stats=[])
    assert a["fix"] == b["fix"] == SLOW_FIX["Bash"].format(p95=45.0)


@pytest.mark.parametrize("head", ["cargo test --token=sk-x /path", "cargo test=1", "cargo /tmp", "cargo --x",
                                  "Cargo Test", "a b c", "x" * 41])
def test_slow_bash_never_echoes_argument_like_heads(head):
    d = analyze(inputs(tool_stats=_BASH_STATS, slowest=_BASH_SLOWEST,
                       tool_head_stats=[("Bash", head, 6, 1.0, 104_000.0, 0)]))
    [f] = [f for f in d["findings"] if f["key"] == "slow_tools:slow:Bash"]
    assert head not in f["fix"] and "sk-x" not in f["fix"] and "not recorded" in f["fix"]
    from context_compiler.advisor import _slow_heads_fix
    assert _slow_heads_fix("Bash", [("Bash", head, 6, 1.0, 104_000.0, 0)]) is None


def test_slow_bash_fallback_covers_every_reason_heads_are_missing():
    text = SLOW_FIX["Bash"].lower()
    for reason in ("allow-list", "chain", "older", "fewer than 3"):
        assert reason in text, reason


def test_analyze_passes_tool_head_stats_to_slow_tools():
    d = analyze(inputs(tool_stats=_BASH_STATS, slowest=_BASH_SLOWEST,
                       tool_head_stats=[("Bash", "cargo test", 6, 1.0, 104_000.0, 0)]))
    [f] = [f for f in d["findings"] if f["key"] == "slow_tools:slow:Bash"]
    assert "cargo test (p95 104s, 6 calls)" in f["fix"]


def test_failing_tool_over_twenty_percent_of_tracked_calls():
    [f], _ = rule_slow_tools(RUN, [("Read", 10, 0, 50.0, 90.0, 100.0, 3, 10)], [])
    assert f["key"] == "slow_tools:errors:Read" and f["occurrences"] == 3
    assert f["time_lost_s"] == pytest.approx(0.15)
    assert rule_slow_tools(RUN, [("Read", 10, 0, 50.0, 90.0, 100.0, 2, 10)], []) == ([], [])  # exactly 20%: no


def test_untracked_tool_errors_are_a_gap():
    findings, gaps = rule_slow_tools(RUN, [("Read", 10, 0, 50.0, 90.0, 100.0, 0, 0)], [])
    assert findings == [] and gaps[0]["rule"] == "slow_tools"


# ── rule 7: long sessions dominated by cache writes ──

def test_cache_write_heavy_session_points_to_the_compact_turn():
    reqs = [req("a", 0, turn=1, cw=50_000), req("b", 60, turn=5, cr=50_000, cw=110_000),
            req("c", 120, turn=6, cr=160_000, cw=40_000), req("d", 180, turn=7, cr=200_000, cw=30_000)]
    [f] = rule_cache_write_heavy(RUN, reqs)
    assert f["key"] == "cache_write_heavy:session"
    # later writes 70k x $5/M = $0.35; compacted to 20k of the 160,010-token context at the pivot
    assert f["usd_saved_est"] == pytest.approx(0.35 * (1 - 20_000 / 160_010))
    assert "turn 5" in f["fix"] and "/compact" in f["fix"] and f["evidence"][0]["turn_seq"] == 5


def test_read_heavy_or_small_sessions_are_not_flagged():
    reads = [req("a", 0, cw=1_000), req("b", 60, turn=2, cr=1_000_000, cw=1_000),
             req("c", 120, turn=3, cr=1_000_000, cw=1_000)]
    assert rule_cache_write_heavy(RUN, reads) == []
    small = [req("a", 0, cw=50_000), req("b", 60, turn=2, cr=50_000, cw=40_000)]
    assert rule_cache_write_heavy(RUN, small) == []


# ── rule 6: repeated large reads across agents ──

def _report(file="/repo/docs/plan.md", readers=("a1", "a2", "a3")):
    hs = [{"writer": "main", "reader": r, "file": file, "read_time": f"2026-10-12T09:0{i + 1}:00Z", "tokens": 4000}
          for i, r in enumerate(readers)]
    hs.append({"writer": "main", "reader": readers[0], "file": file, "read_time": "2026-10-12T09:09:00Z", "tokens": 4000})
    return {"session": {"agents": [{"id": "main", "label": "main"}] + [{"id": r, "label": f"Review {r}"} for r in readers]},
            "report": {"handoffs": hs}}


def test_file_loaded_by_three_agents_prices_the_repeat_loads():
    [f] = rule_repeated_reads(RUN, _report(), {"main": RUN, "a1": C1}, 2.0)
    assert f["key"] == "repeated_reads:/repo/docs/plan.md" and f["occurrences"] == 2
    assert f["usd_saved_est"] == pytest.approx(8000 * 2.0 / 1e6)
    assert f["evidence"][0]["run_id"] == C1 and f["evidence"][0]["label"] == "Review a1 read it · 4,000 tokens"
    assert f["evidence"][1]["run_id"] == RUN  # unlinked agent: the session's run
    assert rule_repeated_reads(RUN, _report(readers=("a1", "a2")), {}, 2.0) == []


def test_repeated_reads_redact_paths():
    secret = "sk-ant-" "api03-" + "A" * 30
    [f] = rule_repeated_reads(RUN, _report(file=f"/tmp/{secret}/x.md"), {}, 2.0)
    assert "api03-AAAA" not in json.dumps(f)


def test_add_repeated_reads_copies_and_reports_a_missing_transcript():
    base = analyze(inputs(requests=[req("a", 0, cw=1000)]))
    n = len(base["findings"])
    out = add_repeated_reads(base, None, {}, "Transcript not found.")
    assert len(base["findings"]) == n and out is not base
    assert {"rule": "repeated_reads", "reason": "Transcript not found."} in out["gaps"]
    out2 = add_repeated_reads({**base, "blended_input_usd_per_mtok": 1000.0}, _report(), {}, "")
    assert any(f["rule"] == "repeated_reads" for f in out2["findings"]) and out2["totals"]["findings"] == len(out2["findings"])


def test_cache_write_heavy_leaves_out_misses_and_retries_priced_by_rules_1_and_4():
    base = [req("a", 0, turn=1, cw=50_000), req("b", 60, turn=5, cr=50_000, cw=110_000),
            req("c", 120, turn=6, cr=160_000, cw=40_000), req("d", 180, turn=7, cr=200_000, cw=30_000)]
    extra = [req("e", 240, turn=8, cr=10_000, cw=230_000),  # a miss: rule 1 prices it
             req("f", 300, turn=9, cr=240_000, cw=20_000, retry=True)]  # a retry: rule 4 prices it
    [f] = rule_cache_write_heavy(RUN, base + extra)
    assert f["usd_saved_est"] == pytest.approx(0.35 * (1 - 20_000 / 160_010)) and f["occurrences"] == 2


# ── Task 5 review follow-ups ──

def test_slow_tool_without_evidence_spans_is_not_a_finding():
    assert rule_slow_tools(RUN, [("Bash", 10, 0, 1000.0, 45_000.0, 60_000.0, 0, 10)], []) == ([], [])
    other = [("Grep", "s1", 2, 60_000.0, at(5), RUN)]
    assert rule_slow_tools(RUN, [("Bash", 10, 0, 1000.0, 45_000.0, 60_000.0, 0, 10)], other) == ([], [])


def test_cache_write_heavy_tolerates_missing_token_keys():
    reqs = [req("a", 0, turn=1, cw=50_000), req("b", 60, turn=5, cr=50_000, cw=110_000),
            req("c", 120, turn=6, cr=160_000, cw=40_000), req("d", 180, turn=7, cr=200_000, cw=30_000)]
    reqs.append({k: v for k, v in req("e", 240, turn=8, cw=0).items()
                 if k not in ("cache_read_tokens", "cache_write_tokens", "input_tokens")})
    [f] = rule_cache_write_heavy(RUN, reqs)
    assert f["usd_saved_est"] == pytest.approx(0.35 * (1 - 20_000 / 160_010)) and f["occurrences"] == 3


def test_repeated_reads_without_a_blended_price_is_a_gap():
    base = analyze(inputs(requests=[req("a", 0, cw=1000)]))
    out = add_repeated_reads({**base, "blended_input_usd_per_mtok": None}, _report(), {}, "")
    assert not any(f["rule"] == "repeated_reads" for f in out["findings"])
    assert any(g["rule"] == "repeated_reads" and "priced" in g["reason"] for g in out["gaps"])


def test_totals_round_time_lost_to_two_decimals():
    fs = [finding("slow_tools", "x", "t", occurrences=1, evidence_items=[], fix="f", time_lost_s=0.123),
          finding("slow_tools", "y", "t", occurrences=1, evidence_items=[], fix="f", time_lost_s=0.111)]
    assert totals(fs)["time_lost_s"] == 0.23


# ── applied fixes ──

def test_parse_advisor_action():
    ok = parse_advisor_action({"finding_key": "strong_subagents:explore", "applied": True, "run_id": RUN.upper(),
                               "note": "added explore-sonnet"})
    assert ok == {"finding_key": "strong_subagents:explore", "rule": "strong_subagents", "discriminator": "explore",
                  "applied": True, "run_id": RUN, "note": "added explore-sonnet"}
    assert parse_advisor_action({"finding_key": "cache_loss:cache expired"})["applied"] is True
    for bad in ([], {"finding_key": "nope:x"}, {"finding_key": "cache_loss:"}, {"finding_key": "cache_loss:a\nb"},
                {"finding_key": "cache_loss:x", "applied": "yes"}, {"finding_key": "cache_loss:x", "run_id": "x"},
                {"finding_key": "cache_loss:x", "note": "n" * 501}):
        assert isinstance(parse_advisor_action(bad), str)
    secret = "sk-ant-" "api03-" + "A" * 30
    assert "api03-AAAA" not in parse_advisor_action({"finding_key": "cache_loss:x", "note": secret})["note"]


# ── weekly aggregate ──

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)


def _scanned(run_id, days_ago, *fs):
    return {"run_id": run_id, "title": f"run {run_id[:4]}", "started_at": (NOW - timedelta(days=days_ago)).isoformat(),
            "findings": list(fs)}


def _f(key, usd=None, time_s=None, occ=1, gaps=None):
    rule, disc = key.split(":", 1)
    return finding(rule, disc, f"title {disc}", occurrences=occ, evidence_items=[], fix="do x", usd=usd,
                   time_lost_s=time_s, gaps=gaps)


def test_aggregate_groups_this_weeks_findings_across_runs():
    scanned = [_scanned(C1, 1, _f("strong_subagents:explore", usd=4.0, occ=3)),
               _scanned(C2, 2, _f("strong_subagents:explore", usd=3.0, occ=2), _f("slow_tools:slow:Bash", time_s=700)),
               _scanned(C3, 10, _f("strong_subagents:explore", usd=50.0))]  # older than a week: not in the fixes
    d = aggregate(scanned, {}, NOW)
    top = d["fixes"][0]
    assert top["key"] == "strong_subagents:explore" and top["usd_saved_est"] == pytest.approx(7.0)
    assert top["occurrences"] == 5 and top["runs_total"] == 2 and top["severity"] == "high"
    assert [r["run_id"] for r in top["runs"]] == [C1, C2] and top["applied"] is None
    assert d["fixes"][1]["key"] == "slow_tools:slow:Bash" and len(d["fixes"]) == 2


def test_aggregate_suggests_claude_md_when_a_gap_recurs_across_runs():
    scanned = [_scanned(C1, 1, _f("retried_turns:retry", usd=1.0, gaps={"vague": 2})),
               _scanned(C2, 2, _f("retried_turns:retry", usd=1.0, gaps={"vague": 1}))]
    [g] = aggregate(scanned, {}, NOW)["fixes"]
    assert g["gaps"] == {"vague": 3} and g["snippet"]["path"] == "CLAUDE.md"


def test_before_after_per_week_for_an_applied_fix():
    scanned = [_scanned(C1, 10, _f("strong_subagents:explore", usd=7.0)),
               _scanned(C2, 1, _f("strong_subagents:explore", usd=1.0))]
    applied_at = NOW - timedelta(days=3)
    ba = before_after("strong_subagents:explore", applied_at, scanned, NOW)
    assert ba["unit"] == "usd" and ba["before_per_week"] == pytest.approx(7.0)
    assert ba["after_per_week"] == pytest.approx(round(1.0 / 3 * 7, 2)) and ba["label"] == "before/after, not controlled"
    d = aggregate(scanned, {"strong_subagents:explore": {"applied_at": applied_at.isoformat(), "note": ""}}, NOW)
    assert d["applied"][0]["before_after"] == ba and d["applied"][0]["title"] == "title explore"
    assert d["fixes"][0]["applied"]["applied_at"] == applied_at.isoformat()
    # applied before any scanned run: nothing to compare against
    early = before_after("strong_subagents:explore", NOW - timedelta(days=40), scanned, NOW)
    assert early["before_per_week"] is None


def test_parse_action_rejects_keys_that_redaction_would_change():
    secret = "sk-ant-" "api03-" + "A" * 30
    assert parse_advisor_action({"finding_key": f"cache_loss:{secret}"}) == "invalid finding_key"
    assert parse_advisor_action({"finding_key": "cache_loss:cache expired"})["discriminator"] == "cache expired"


def test_before_after_unit_comes_from_the_rule():
    scanned = [_scanned(C1, 10, _f("slow_tools:slow:Bash", time_s=1400)),
               _scanned(C2, 1, _f("slow_tools:slow:Bash", time_s=300))]
    ba = before_after("slow_tools:slow:Bash", NOW - timedelta(days=3), scanned, NOW)
    assert ba["unit"] == "seconds" and ba["before_per_week"] == pytest.approx(1400.0)
    assert ba["after_per_week"] == pytest.approx(round(300 / 3 * 7, 2))


def test_before_after_with_no_matching_findings_is_honest():
    scanned = [_scanned(C1, 10, _f("cache_loss:cache expired", usd=2.0)), _scanned(C2, 1)]
    at = NOW - timedelta(days=3)
    ba = before_after("slow_tools:errors:Bash", at, scanned, NOW)
    assert ba["unit"] == "seconds" and ba["before_per_week"] is None and ba["after_per_week"] is None
    ba = before_after("strong_subagents:explore", at, scanned, NOW)
    assert ba["unit"] == "usd" and ba["before_per_week"] is None and ba["after_per_week"] is None
    assert before_after("strong_subagents:explore", at, [], NOW)["unit"] == "usd"


def test_before_after_unpriced_findings_are_missing_not_zero():
    scanned = [_scanned(C1, 10, _f("strong_subagents:explore", usd=None, time_s=50)),
               _scanned(C2, 1, _f("strong_subagents:explore", usd=2.0))]
    ba = before_after("strong_subagents:explore", NOW - timedelta(days=3), scanned, NOW)
    assert ba["unit"] == "usd" and ba["before_per_week"] is None and ba["missing_before"] == 1
    assert ba["after_per_week"] == pytest.approx(round(2.0 / 3 * 7, 2)) and ba["missing_after"] == 0


def test_before_after_needs_a_day_after_applying():
    scanned = [_scanned(C1, 10, _f("strong_subagents:explore", usd=7.0))]
    recent = before_after("strong_subagents:explore", NOW - timedelta(hours=5), scanned, NOW)
    assert recent["after_per_week"] is None and recent["before_per_week"] is not None
    future = before_after("strong_subagents:explore", NOW + timedelta(days=2), scanned, NOW)
    assert future["after_per_week"] is None and future["before_days"] == pytest.approx(10.0)


# ── Task 8: shapes found in the real data ──

def test_system_prompt_change_has_its_canonical_key_title_and_advice():
    # miss_cause's text for this cause has no ":" (it ends with an "(e.g. ...)" note)
    reqs = [req("a", 0, cw=50_000), req("b", 60, turn=2, cw=52_000)]
    [f] = rule_cache_loss(RUN, reqs, [])
    assert f["key"] == "cache_loss:system prompt or tools changed"
    assert f["title"] == "System prompt or tools changed mid-session"
    assert "between sessions" in f["fix"]


def test_interleaved_conversations_of_one_run_are_sequenced_apart():
    # The root run carries two proxy conversations: a side one (A) and the main one (B), interleaved.
    reqs = [req("a1", 0, cw=60_000, conversation="A"),
            req("b1", 10, cr=5_000, cw=300_000, conversation="B"),  # B's first call: a cold start, not a miss
            req("a2", 20, cr=60_000, cw=500, conversation="A"),
            req("b2", 30, turn=2, cr=300_000, cw=800, conversation="B"),
            req("b3", 40, turn=2, cr=5_000, cw=301_000, conversation="B")]  # a real miss in B
    [f] = rule_cache_loss(RUN, reqs, [])
    assert f["key"] == "cache_loss:conversation history changed" and f["occurrences"] == 1
    assert f["evidence"][0]["request_id"] == "b3"
    # priced against b2 (B's previous call), not a2
    from context_compiler.cost_tracker import get_pricing
    from context_compiler.llm_usage import cache_write_prices
    w5 = cache_write_prices("claude-opus-5-5")[0]
    assert f["usd_saved_est"] == pytest.approx(300_800 * (w5 - get_pricing("claude-opus-5-5")["cached_input"]) / 1e6)


def test_cache_write_heavy_uses_the_main_conversation_of_the_root_run():
    side = [req("s1", 1, turn=0, cw=170_000, conversation="side")]  # past 150k, but not the main conversation
    main = [req("a", 0, turn=1, cw=50_000, conversation="m"), req("b", 60, turn=5, cr=50_000, cw=110_000, conversation="m"),
            req("c", 120, turn=6, cr=160_000, cw=40_000, conversation="m"),
            req("d", 180, turn=7, cr=200_000, cw=30_000, conversation="m")]
    [f] = rule_cache_write_heavy(RUN, side + main)
    assert f["evidence"][1]["request_id"] == "b" and "turn 5" in f["fix"]


def test_usage_without_a_request_id_is_analysed_with_turn_evidence():
    reqs = [req(None, 0, cw=50_000, cw1h=50_000), req(None, 70 * 60, turn=2, cw=52_000, cw1h=52_000)]
    [f] = rule_cache_loss(RUN, reqs, [])
    ev = f["evidence"][0]
    assert (ev["kind"], ev["request_id"], ev["turn_seq"]) == ("turn", None, 2)


def test_redo_needs_the_next_attempt_soon_after():
    # same Task description days apart: a different task with a reused name, not a redo
    apart = [kid(C1, "Re-review final fix wave", start=0, end=20),
             kid(C2, "Re-review final fix wave", start=2 * 86400, end=2 * 86400 + 200)]
    assert rule_redone_agents(apart, {}, {}) == ([], [])
    soon = [kid(C1, "Implement Task 3", start=0, end=10, cost_usd=0.08),
            kid(C2, "Implement Task 3", start=11, end=600),
            kid(C3, "Implement Task 3", start=3 * 86400, end=3 * 86400 + 5, cost_usd=0.07),
            kid(C4, "Implement Task 3", start=3 * 86400 + 6, end=3 * 86400 + 500)]
    [f], _ = rule_redone_agents(soon, {}, {})
    assert f["occurrences"] == 2 and f["usd_saved_est"] == pytest.approx(0.15)
    assert [e["run_id"] for e in f["evidence"]] == [C1, C2, C3, C4]


def test_repeated_reads_outside_the_run_window_are_not_counted():
    # The same transcript (one Claude Code session id) spans several runs: reads outside this run's time window
    # belong to the other runs.
    rep = _report(readers=("a1", "a2", "a3", "a4"))
    window = ("2026-10-12T09:00:30+00:00", "2026-10-12T09:03:30+00:00")  # a1..a3 read inside, a4 at 09:04 outside
    [f] = rule_repeated_reads(RUN, rep, {"main": RUN}, 2.0, window)
    assert f["occurrences"] == 2
    late = ("2026-10-12T09:02:30+00:00", "2026-10-12T09:10:00+00:00")  # a3, a4 (and a1's later read) only
    [g] = rule_repeated_reads(RUN, rep, {"main": RUN}, 2.0, late)
    assert g["occurrences"] == 2


def test_turnless_tool_spans_are_a_slow_tools_gap():
    findings, gaps = rule_slow_tools(RUN, [], [], untimed=3488)
    assert findings == [] and gaps[0]["rule"] == "slow_tools" and "3488" in gaps[0]["reason"]


def test_turn_zero_text_reads_naturally_and_retry_gaps_are_listed_once():
    reqs = [req("a", 0, turn=0, cw=50_000), req("b", 30, turn=0, cr=5_000, cw=51_000)]
    [f] = rule_cache_loss(RUN, reqs, [])
    assert f["fix"].startswith("First before the first turn.") is False and "at before" not in f["fix"]
    big = [req("a", 0, turn=0, cw=200_000), req("b", 60, turn=0, cr=200_000, cw=150_000),
           req("c", 120, turn=1, cr=350_000, cw=100_000)]
    [g] = rule_cache_write_heavy(RUN, big)
    assert "at before" not in g["fix"] and "before the first turn" in g["fix"]
    dup = {"kind": "duplicate", "message": "The same passage appears 2 times", "fix": "Keep one copy."}
    [r] = rule_retried_turns(RUN, [req("x", 0, turn=2, retry=True)], {2: {"findings": [dup, dup, dup]}})
    assert r["fix"].count("The same passage appears 2 times") == 1


# ── final review fix wave ──

def test_redone_attempt_costs_are_counted_once_by_rule_3():
    # C1 was redone by C2 (it failed); its own cache miss and retry are part of the cost rule 3 already prices
    kids = [kid(C1, "Fix the parser", "general-purpose", start=0, end=30, cost_usd=0.5),
            kid(C2, "Fix the parser", "general-purpose", start=60, end=600, cost_usd=2.0)]
    reqs = [req("k1", 0, run_id=C1, cw=50_000), req("k2", 20, run_id=C1, cw=52_000),  # miss: system prompt changed
            req("k3", 25, run_id=C1, cr=52_000, cw=10_000, retry=True)]
    d = analyze(inputs(children=kids, requests=reqs, agent_status={C1: "failed"},
                       tool_names={C1: {"Edit": 1}, C2: {"Edit": 2}}))
    assert [f["rule"] for f in d["findings"]] == ["redone_agents"]
    assert d["totals"]["usd_saved_est"] == pytest.approx(0.5)


def test_flagged_strong_child_requests_are_not_also_cache_misses():
    kids = [kid(C1, "Find callers", "Explore", start=0, end=300)]
    reqs = [req("k1", 0, run_id=C1, cw=50_000), req("k2", 20, run_id=C1, cw=52_000)]
    d = analyze(inputs(children=kids, requests=reqs, tool_names={C1: {"Read": 3}}))
    assert {f["rule"] for f in d["findings"]} == {"strong_subagents"}


def test_retried_child_request_is_its_own_turn_with_its_own_run():
    reqs = [req("r1", 0, turn=2, retry=True, cw=10_000), req("c1", 5, run_id=C1, turn=2, retry=True, cw=20_000)]
    prompts = {2: {"text": "fix the root bug", "score": 40, "findings": []}}
    [f] = rule_retried_turns(RUN, reqs, prompts)
    turns = [e for e in f["evidence"] if e["kind"] == "turn"]
    assert [(e["run_id"], e["turn_seq"]) for e in turns] == [(RUN, 2), (C1, 2)]
    assert "fix the root bug" in turns[0]["label"] and "fix the root bug" not in turns[1]["label"]
    assert "before Oct 12, 2026" in f["assumption"]


def test_cache_assumption_notes_per_conversation_counting():
    [f] = rule_cache_loss(RUN, [req("a", 0, cw=50_000), req("b", 60, turn=2, cw=52_000)], [])
    assert "Health tab" in f["assumption"]


def test_unnamed_subagent_gap_wording():
    _, gaps = rule_redone_agents([kid(C1), kid(C2)], {}, {})
    assert "names not recorded for these subagents" in gaps[0]["reason"]


def test_suspiciously_short_tool_durations_are_a_gap():
    stats = [("Bash", 30, 0, 800.0, 2_500.0, 3_000.0, 0, 30)]
    findings, gaps = rule_slow_tools(RUN, stats, [])
    assert findings == [] and any("may not be recorded correctly" in g["reason"] for g in gaps)
    few = [("Bash", 3, 0, 800.0, 2_500.0, 3_000.0, 0, 3)]
    assert not any("may not be recorded" in g["reason"] for g in rule_slow_tools(RUN, few, [])[1])


def test_retried_evidence_lists_the_newest_turn_and_request_first():
    reqs = [req("a", 0, turn=2, cw=500, retry=True), req("b", 60, turn=5, cw=500, retry=True),
            req("c", 120, turn=9, cw=500, retry=True)]
    [f] = rule_retried_turns(RUN, reqs, {})
    ev = f["evidence"]
    assert [e["turn_seq"] for e in ev if e["kind"] == "turn"] == [9, 5, 2]
    assert [e["request_id"] for e in ev if e["kind"] == "request"] == ["c", "b", "a"]


# ── planning and prompt-outcome rules (thresholds are Rust; these tests pin the wording and the gaps) ──

def _plan(recorded=True, parent=None, divergence=(), rid=RUN):
    return {"run_id": rid, "parent_run_id": parent, "recorded": recorded, "metrics": {}, "snapshots": [],
            "divergence": [{"code": c, "detail": d} for c, d in divergence]}


def _planning(plans=None, serial=(), types=(), rework=(), low=(), low_clarity=(), known=False):
    return {"available": True, "plans": plans if plans is not None else [_plan()], "types": list(types),
            "signals": {"serial": list(serial), "rework_turns": list(rework), "low_score_waste_turns": list(low),
                        "low_clarity_turns": list(low_clarity), "waste_index_known": known}}


def _rules(d):
    return {f["rule"]: f for f in d["findings"]}


def test_new_rule_ids_are_registered():
    from context_compiler.advisor import RULE_IDS, READ_ONLY_TOOLS
    assert {"plan_churn", "plan_abandoned", "ran_past_plan", "serial_subagents", "costly_subagent_type",
            "prompt_rework", "low_score_waste"} <= set(RULE_IDS)
    assert "TodoWrite" in READ_ONLY_TOOLS


def test_plan_rules_fire_on_the_divergence_codes_and_say_nothing_otherwise():
    d = analyze(inputs(planning=_planning([_plan(divergence=[("replan_churn", "4 re-plans"), ("abandoned", "2 of 5 done"),
                                                              ("ran_past_plan", "40% of cost after")]),
                                           _plan(parent=RUN, rid=C1, divergence=[("abandoned", "1 of 3 done")])])))
    f = _rules(d)
    assert f["plan_churn"]["occurrences"] == 1 and "plan mode" in f["plan_churn"]["fix"]
    assert f["plan_abandoned"]["occurrences"] == 2 and f["ran_past_plan"]["occurrences"] == 1
    assert all(x["usd_saved_est"] is None for x in f.values())
    quiet = analyze(inputs(planning=_planning([_plan(divergence=[("stuck", "x"), ("no_plan", "y")])])))
    assert not {"plan_churn", "plan_abandoned", "ran_past_plan"} & set(_rules(quiet))


def test_plan_rules_give_a_gap_when_the_plan_is_not_recorded():
    d = analyze(inputs(planning=_planning([_plan(recorded=False), _plan(recorded=False, parent=RUN, rid=C1)])))
    assert not d["findings"]
    gap = [g for g in d["gaps"] if g["rule"] == "plan_churn"]
    assert len(gap) == 1 and "not recorded" in gap[0]["reason"]


def test_serial_subagents_report_the_time_a_parallel_spawn_would_save():
    g = {"parent_run_id": RUN, "siblings": 4, "serial_children": 3, "serial_ms": 90_000, "longest_ms": 40_000}
    f = _rules(analyze(inputs(planning=_planning(serial=[g]))))["serial_subagents"]
    assert f["time_lost_s"] == 50.0 and f["occurrences"] == 1 and "in one turn" in f["fix"]
    flat = {"parent_run_id": RUN, "siblings": 3, "serial_children": 3, "serial_ms": 30_000, "longest_ms": 30_000}
    assert "serial_subagents" not in _rules(analyze(inputs(planning=_planning(serial=[flat]))))


def test_costly_type_links_the_agent_definition_writer_only_for_a_safe_type_name():
    t = {"label": "explore", "runs": 7, "total_cost": 3.5, "flag": "costly_for_results"}
    f = _rules(analyze(inputs(planning=_planning(types=[t]))))["costly_subagent_type"]
    assert f["snippet"]["kind"] == "agent_definition" and f["snippet"]["path"].startswith(".claude/agents/explore")
    leaky = {"label": "Fix the login bug in auth.py please", "runs": 7, "total_cost": 3.5, "flag": "costly_for_results"}
    g = _rules(analyze(inputs(planning=_planning(types=[leaky]))))["costly_subagent_type"]
    assert g["snippet"] is None and "login" not in json.dumps(g)
    ok = {"label": "explore", "runs": 7, "total_cost": 3.5, "flag": None}
    assert "costly_subagent_type" not in _rules(analyze(inputs(planning=_planning(types=[ok]))))


def test_prompt_rework_and_low_score_waste_findings_and_the_waste_index_gap():
    f = _rules(analyze(inputs(planning=_planning(rework=[2, 5], low=[3], known=True))))
    assert f["prompt_rework"]["occurrences"] == 2 and "what done looks like" in f["prompt_rework"]["fix"]
    assert f["low_score_waste"]["evidence"][0]["turn_seq"] == 3
    none = analyze(inputs(planning=_planning(low_clarity=[3], known=False)))
    assert "low_score_waste" not in _rules(none)
    assert any(g["rule"] == "low_score_waste" for g in none["gaps"])
    assert not [g for g in analyze(inputs(planning=_planning()))["gaps"] if g["rule"] == "low_score_waste"]


def test_no_planning_input_is_no_rule_output():
    d = analyze(inputs())
    assert not d["findings"] and not [g for g in d["gaps"] if g["rule"] in ("plan_churn", "low_score_waste")]
    assert not analyze(inputs(planning={"available": False}))["findings"]


def test_planning_findings_carry_no_title_or_text():
    secret = "sk-live-ROTATE1234567890abcdef"
    plan = _plan(divergence=[("replan_churn", f"{secret} 4 re-plans"), ("abandoned", f"{secret} 2 of 5"),
                             ("ran_past_plan", secret)])
    plan["title"] = secret  # a plan item or title field the API does not send; it must never be copied
    plan["snapshots"] = [{"kind": "todo", "items": 5, "completed": 2, "title": secret, "items_text": [secret]}]
    plan["metrics"] = {"replans": 4}
    types = [{"label": secret, "runs": 7, "total_cost": 3.5, "flag": "costly_for_results"},
             {"label": "Fix the login bug " + secret, "runs": 6, "total_cost": 2.0, "flag": "costly_for_results"}]
    d = analyze(inputs(planning=_planning(
        [plan], rework=[1, 2], low=[1], known=True, types=types,
        serial=[{"parent_run_id": RUN, "siblings": 3, "serial_children": 3, "serial_ms": 9000, "longest_ms": 3000}])))
    assert "ROTATE1234567890" not in json.dumps(d)
    assert secret not in json.dumps(d)
    rules = {f["rule"] for f in d["findings"]}
    assert {"plan_churn", "plan_abandoned", "ran_past_plan", "prompt_rework", "low_score_waste",
            "serial_subagents", "costly_subagent_type"} <= rules
    churn = _rules(d)["plan_churn"]["evidence"][0]["label"]
    assert churn == "main run: 4 re-plans"  # fixed words and an integer from the metrics
    assert _rules(d)["plan_abandoned"]["evidence"][0]["label"] == "main run: 2 of 5 done at the end"
    assert _rules(d)["low_score_waste"]["title"] == "Low-clarity prompts were followed by the most waste"


def test_credential_shaped_type_labels_are_never_shown():
    for label in ("sk-proj-abcd", "ghp-abcdefghijkl", "ghp_abcdefghijkl", "github_pat-abc", "xoxb-abc", "AKIAabcd",
                  "Bearer-abcd", "secret-agent", "token-writer"):
        t = {"label": label, "runs": 6, "total_cost": 2.0, "flag": "costly_for_results"}
        d = analyze(inputs(planning=_planning(types=[t])))
        f = _rules(d)["costly_subagent_type"]
        assert f["snippet"] is None and label not in json.dumps(d), label
    ok = {"label": "code-reviewer", "runs": 6, "total_cost": 2.0, "flag": "costly_for_results"}
    assert _rules(analyze(inputs(planning=_planning(types=[ok]))))["costly_subagent_type"]["snippet"] is not None
