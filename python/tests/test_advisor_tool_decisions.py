"""Advisor findings from tool decisions (spec Phase B Insights): thresholds at their edges, never-suggest list."""
import itertools
import json
from datetime import datetime, timedelta, timezone

from context_compiler import _core, advisor
from context_compiler import advisor_tool_decisions as atd
from context_compiler.advisor_tool_decisions import (allow_entry, allow_rule_suggestions, approval_drag, run_findings,
                                                     repeated_rejections_across_runs, repeated_rejections_in_runs,
                                                     to_top_fix, weekly_findings)

NOW = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)
RUN_A, RUN_B, RUN_C = (f"aaaaaaaa-0000-4000-8000-00000000000{i}" for i in (1, 2, 3))
_ids = itertools.count(1)


def _row(tool="Bash", cls="git status", outcome="approved", days_ago=0, run=RUN_A, gap=30_000, client="claude_code",
         usd=None, request_id=None):
    i = next(_ids)
    return {"created_at": NOW - timedelta(days=days_ago, minutes=i % 50), "client": client,
            "request_id": request_id or f"00000000-0000-4000-8000-{i:012d}", "run_id": run, "tool": tool,
            "command_class": cls, "outcome": outcome, "interrupted": False, "gap_ms": gap, "proposal_usd": usd}


def _approvals(n, days=3, **kw):
    return [_row(days_ago=i % days, **kw) for i in range(n)]


def test_allow_rule_at_threshold_with_time_and_snippet():
    (f,) = allow_rule_suggestions(_approvals(20), NOW)
    assert f["key"] == "tool_allow_rule:Bash(git status:*)" and f["occurrences"] == 20
    assert f["time_lost_s"] == 600.0 and f["severity"] == "high"
    assert json.loads(f["snippet"]["content"]) == {"permissions": {"allow": ["Bash(git status:*)"]}}
    assert "suggestion" in f["fix"] and "never changes your settings" in f["fix"]
    # The rule's reach, said plainly: any arguments, and Claude Code's own matching decides.
    assert "any arguments" in f["fix"] and "Claude Code's matching" in f["fix"]
    assert "redirection" in f["fix"] and "environment-variable prefixes" in f["fix"]


def test_allow_rule_edges():
    assert allow_rule_suggestions(_approvals(19), NOW) == []
    assert allow_rule_suggestions(_approvals(20, days=2), NOW) == []
    assert allow_rule_suggestions(_approvals(20) + [_row(outcome="rejected_user")], NOW) == []
    assert allow_rule_suggestions([_row(days_ago=8 + i % 3) for i in range(20)], NOW) == []  # older than a week
    assert allow_rule_suggestions(_approvals(20, client="codex"), NOW) == []
    failures_do_not_block = _approvals(20) + [_row(outcome="failed")]
    assert len(allow_rule_suggestions(failures_do_not_block, NOW)) == 1


def test_never_suggest_list_is_enforced():
    for cls in ("rm", "mv", "curl", "docker", "kubectl", "git push", "git reset", "git clean", "git checkout", "gh",
                "other", "git other", "python", "node", "npx", "bash", "powershell", "rg", "pytest", "git diff",
                "git log", "git show", "find", "sudo", ""):
        assert allow_entry("Bash", cls) is None, cls
        assert allow_rule_suggestions(_approvals(20, cls=cls), NOW) == [], cls
    for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit", "Read", "Grep", "mcp__github__create_issue",
                 "mcp__x", "SomethingUnknown", "WebFetch", "shell", "apply_patch"):
        assert allow_entry(tool, "") is None, tool
    assert allow_entry("mcp__github__get_issue", "") == "mcp__github__get_issue"
    assert allow_entry("WebSearch", "") == "WebSearch"
    assert allow_entry(None, None) is None


def test_allow_entry_is_only_rusts_decision(monkeypatch):
    """The Advisor never builds an allow entry itself: Rust's answer is used as is, None included."""
    calls = []
    monkeypatch.setattr(atd._core, "telemetry_allow_entry", lambda t, c: calls.append((t, c)) or None)
    assert allow_rule_suggestions(_approvals(20), NOW) == []  # git status is suggestible, but Rust said no
    assert calls == [("Bash", "git status")]
    monkeypatch.setattr(atd._core, "telemetry_allow_entry", lambda t, c: "Bash(from-rust:*)")
    (f,) = allow_rule_suggestions(_approvals(20), NOW)
    assert f["key"] == "tool_allow_rule:Bash(from-rust:*)" and "Bash(from-rust:*)" in f["snippet"]["content"]


def test_never_suggested_classes_and_tools_end_to_end():
    """Heavily approved, never refused, many days: still no allow suggestion for anything off Rust's allowlists."""
    risky = [("Bash", "rm"), ("Bash", "sudo"), ("Bash", "curl"), ("Bash", "git push"), ("Bash", "pytest"),
             ("Bash", "rg"), ("shell", ""), ("apply_patch", ""), ("WebFetch", "")]
    rows = [r for tool, cls in risky for r in _approvals(60, days=6, tool=tool, cls=cls, gap=60_000)]
    assert allow_rule_suggestions(rows, NOW) == []
    weekly = weekly_findings(rows, NOW)
    assert not [f for f in weekly if f["rule"] == "tool_allow_rule"]
    assert not [f for f in weekly if (f.get("snippet") or {}).get("kind") == "settings_allow"]
    assert "permissions.allow" not in json.dumps([f.get("snippet") for f in weekly])
    # The approval wait is still reported, but it points at no allow rule (none is safe here).
    (drag,) = [f for f in weekly if f["rule"] == "approval_drag"]
    assert drag["snippet"] is None and "no allow rule is suggested" in drag["fix"].lower()
    # Codex sessions never get a suggestion either.
    codex = [r for tool, cls in risky for r in _approvals(60, days=6, tool=tool, cls=cls, client="codex")]
    assert allow_rule_suggestions(codex, NOW) == []


def test_no_rows_no_findings():
    """Tool decisions switched off (CC_PROXY_TOOL_DECISIONS=0) or never recorded: nothing, no error."""
    assert weekly_findings([], NOW) == [] and weekly_findings(None, NOW) == []
    assert run_findings(RUN_A, []) == [] and run_findings(RUN_A, None) == []
    assert approval_drag([], NOW) == [] and repeated_rejections_across_runs([], NOW) == []


def test_wait_is_split_across_a_request_and_capped():
    rows = []
    for i in range(20):
        rid = f"10000000-0000-4000-8000-{i:012d}"
        rows += [_row(days_ago=i % 3, request_id=rid, gap=60_000), _row(days_ago=i % 3, request_id=rid, gap=60_000,
                                                                       cls="git blame")]
    by_key = {f["key"]: f for f in allow_rule_suggestions(rows, NOW)}
    assert by_key["tool_allow_rule:Bash(git status:*)"]["time_lost_s"] == 600.0  # 20 x 60 s / 2 calls each
    assert by_key["tool_allow_rule:Bash(git blame:*)"]["time_lost_s"] == 600.0
    capped = allow_rule_suggestions(_approvals(20, gap=3_600_000), NOW)
    assert capped[0]["time_lost_s"] == 20 * 900.0
    no_gap = allow_rule_suggestions(_approvals(20, gap=None), NOW)
    assert no_gap[0]["time_lost_s"] == 0.0


def test_repeated_rejection_in_one_run():
    rows = [_row(cls="rm", outcome="rejected_user", usd=0.5) for _ in range(3)]
    (f,) = repeated_rejections_in_runs(rows)
    assert f["key"] == "tool_repeated_rejection:Bash:rm" and f["occurrences"] == 3
    assert f["usd_saved_est"] == 1.5 and f["severity"] == "medium"
    assert f["snippet"]["content"] == "- Do not run `rm`; ask first.\n" and "Bash(rm:*)" in f["fix"]
    assert repeated_rejections_in_runs(rows[:2]) == []
    denied = [_row(cls="rm", outcome="denied_rule", run=RUN_B) for _ in range(3)]
    assert repeated_rejections_in_runs(denied)[0]["usd_saved_est"] is None


def test_repeated_rejection_across_runs():
    rows = ([_row(cls="git push", outcome="rejected_user", run=RUN_A) for _ in range(2)]
            + [_row(cls="git push", outcome="rejected_user", run=RUN_B) for _ in range(2)]
            + [_row(cls="git push", outcome="rejected_user", run=RUN_C)])
    (f,) = repeated_rejections_across_runs(rows, NOW)
    assert f["occurrences"] == 5 and f["key"] == "tool_repeated_rejection_week:Bash:git push"
    assert repeated_rejections_across_runs(rows[:4], NOW) == []
    old = [{**r, "created_at": NOW - timedelta(days=8)} for r in rows]
    assert repeated_rejections_across_runs(old, NOW) == []


def test_repeated_rejection_of_a_non_bash_tool():
    rows = [_row(tool="WebFetch", cls="", outcome="rejected_user") for _ in range(3)]
    (f,) = repeated_rejections_in_runs(rows)
    assert f["key"] == "tool_repeated_rejection:WebFetch" and "\"WebFetch\"" in f["fix"]


def test_approval_drag_above_ten_minutes_a_day():
    (f,) = approval_drag([_row(gap=30_000) for _ in range(21)], NOW)  # 630 s on one day
    assert f["key"] == "approval_drag:daily" and f["occurrences"] == 1 and f["time_lost_s"] == 630.0
    assert "no allow rule is suggested" in f["fix"].lower()  # 21 approvals on one day: no suggestion is shown
    assert approval_drag([_row(gap=30_000) for _ in range(20)], NOW) == []  # 600 s is not above 10 min
    mixed = [_row(cls="pytest", gap=30_000) for _ in range(21)] + [_row(cls="pytest", outcome="rejected_user")
                                                                    for _ in range(3)]
    assert approval_drag(mixed, NOW) == []  # pytest approved 87.5 % of the time: not "always approved"


def test_run_findings_and_weekly_findings():
    rej = [_row(cls="rm", outcome="rejected_user", usd=0.5) for _ in range(3)]
    assert [f["rule"] for f in run_findings(RUN_A, rej)] == ["tool_repeated_rejection"]
    weekly = weekly_findings(_approvals(63, gap=30_000) + rej, NOW)  # 21 a day x 30 s > 10 min
    assert {f["rule"] for f in weekly} == {"tool_allow_rule", "tool_repeated_rejection_week", "approval_drag"}
    (drag,) = [f for f in weekly if f["rule"] == "approval_drag"]
    assert "Allow ... without asking" in drag["fix"]  # the git status suggestion is shown beside it


def test_top_fix_shape_matches_the_overview_panel():
    g = to_top_fix(allow_rule_suggestions(_approvals(20), NOW)[0])
    assert {"key", "rule", "title", "fix", "snippet", "severity", "occurrences", "time_lost_s", "usd_saved_est",
            "runs", "runs_total", "applied", "gaps"} <= set(g)
    assert g["runs"][0]["run_id"] == RUN_A and g["runs_total"] == 1


def test_only_the_per_run_rule_can_be_marked_applied():  # decision 12
    assert "tool_repeated_rejection" in advisor.RULE_IDS
    assert not {"tool_allow_rule", "approval_drag"} & set(advisor.RULE_IDS)
    assert advisor.value_unit("tool_repeated_rejection:Bash:rm") == ("usd_saved_est", "usd")
    parsed = advisor.parse_advisor_action({"finding_key": "tool_repeated_rejection:Bash:rm"})
    assert isinstance(parsed, dict) and parsed["rule"] == "tool_repeated_rejection"
    assert advisor.parse_advisor_action({"finding_key": "tool_allow_rule:Bash(ls:*)"}) == "invalid finding_key"
    assert to_top_fix(allow_rule_suggestions(_approvals(20), NOW)[0])["applied"] is None


def test_run_advisor_includes_repeated_rejections():
    rej = [_row(cls="rm", outcome="rejected_user", usd=0.5) for _ in range(3)]
    out = advisor.analyze({"run": {"run_id": RUN_A, "session_id": ""}, "children": [], "requests": [],
                           "tool_decisions": rej})
    assert "tool_repeated_rejection:Bash:rm" in [f["key"] for f in out["findings"]]
    empty = advisor.analyze({"run": {"run_id": RUN_A, "session_id": ""}, "children": [], "requests": []})
    assert not [f for f in empty["findings"] if f["rule"].startswith("tool_")]


def test_binding_is_the_rust_policy():
    assert _core.telemetry_allow_entry("Bash", "git status") == "Bash(git status:*)"


# ── fix round 1: refusals per turn, catch-all classes, per-client advice ──

def _refused_together(n, run=RUN_A, usd=0.5, **kw):
    rid = f"20000000-0000-4000-8000-{next(_ids):012d}"
    return [_row(outcome="rejected_user", run=run, usd=usd, request_id=rid, **kw) for _ in range(n)]


def test_calls_refused_in_one_request_are_one_refusal_priced_once():
    one_turn = _refused_together(3, cls="rm")
    assert repeated_rejections_in_runs(one_turn) == []  # one click, not three
    assert repeated_rejections_across_runs(one_turn, NOW) == []
    rows = one_turn + _refused_together(2, cls="rm") + _refused_together(1, cls="rm")
    (f,) = repeated_rejections_in_runs(rows)
    assert f["occurrences"] == 3 and f["usd_saved_est"] == 1.5  # three turns at $0.50, each counted once
    (g,) = repeated_rejections_across_runs(rows, NOW)
    assert g["occurrences"] == 3 and g["usd_saved_est"] == 1.5


def test_rows_without_a_run_never_meet_the_per_run_threshold():
    loose = [_row(cls="rm", outcome="rejected_user", run=None) for _ in range(4)]
    assert repeated_rejections_in_runs(loose) == []
    assert repeated_rejections_across_runs(loose, NOW) == []  # 4 < 5, and no run reaches 3
    (f,) = repeated_rejections_across_runs(loose + [_row(cls="rm", outcome="rejected_user", run=None)], NOW)
    assert f["occurrences"] == 5


def test_catch_all_classes_keep_the_finding_without_naming_them():
    for tool, cls in (("Bash", "other"), ("Bash", "git other"), ("unknown", ""), ("Bash", "")):
        (f,) = repeated_rejections_in_runs([_row(tool=tool, cls=cls, outcome="rejected_user") for _ in range(3)])
        assert f["snippet"] is None and f["occurrences"] == 3, (tool, cls)
        assert "Claude keeps proposing commands you refuse" in f["fix"] and "see the examples" in f["fix"].lower()
        assert "CLAUDE.md" not in f["fix"] and "permissions.deny" not in f["fix"] and "Bash(" not in f["fix"]
        assert f["evidence_total"] == 3


def test_other_clients_get_neutral_advice_and_their_own_findings():
    codex = [_row(tool="shell", cls="", outcome="rejected_user", client="codex") for _ in range(3)]
    cc = [_row(tool="WebFetch", cls="", outcome="rejected_user") for _ in range(3)]
    cx_web = [_row(tool="WebFetch", cls="", outcome="rejected_user", client="codex") for _ in range(3)]
    by_key = {f["key"]: f for f in repeated_rejections_in_runs(codex + cc + cx_web)}
    assert set(by_key) == {"tool_repeated_rejection:codex:shell", "tool_repeated_rejection:WebFetch",
                           "tool_repeated_rejection:codex:WebFetch"}  # never merged across clients
    for k in ("tool_repeated_rejection:codex:shell", "tool_repeated_rejection:codex:WebFetch"):
        f = by_key[k]
        assert f["snippet"] is None and f["occurrences"] == 3
        assert "settings.json" not in f["fix"] and "CLAUDE.md" not in f["fix"] and "AGENTS.md" in f["fix"]
    other = repeated_rejections_in_runs([_row(tool="shell", outcome="rejected_user", client="aider")
                                         for _ in range(3)])
    assert other[0]["snippet"] is None and "AGENTS.md" not in other[0]["fix"]
    assert by_key["tool_repeated_rejection:WebFetch"]["snippet"]["kind"] == "claude_md"
    assert advisor.parse_advisor_action({"finding_key": "tool_repeated_rejection:codex:shell"})["rule"] == \
        "tool_repeated_rejection"


def test_tool_names_are_escaped_and_capped_for_markdown():
    tool = "mcp__x__get`evil`\n## heading" + "y" * 300
    (f,) = repeated_rejections_in_runs([_row(tool=tool, cls="", outcome="rejected_user") for _ in range(3)])
    content = f["snippet"]["content"]
    assert content.count("`") == 2 and content.count("\n") == 1 and len(content) < 140
    assert "\n" not in f["title"] and f["title"].count("`") == 2


def test_the_deny_entry_and_fix_carry_the_escaped_tool_name_never_the_raw_one():  # carried from Task 9 review
    tool = 'mcp__x__get"evil"\n## heading' + "y" * 300
    (f,) = repeated_rejections_in_runs([_row(tool=tool, cls="", outcome="rejected_user") for _ in range(3)])
    for text in (f["fix"], f["snippet"]["note"], f["snippet"]["content"], f["title"]):
        assert tool not in text and "\n" not in text.rstrip("\n") and '"evil"' not in text and len(text) < 500
    assert "mcp__x__get'evil' ## heading" in f["snippet"]["note"]


def test_drag_points_at_allow_rules_only_when_one_is_shown():
    few = [_row(gap=60_000) for _ in range(15)]  # git status is safe, but 15 approvals on one day suggest nothing
    assert allow_rule_suggestions(few, NOW) == []
    (f,) = approval_drag(few, NOW)
    assert "no allow rule is suggested" in f["fix"].lower() and "Allow ... without asking" not in f["fix"]
    assert "do not add the two" in f["assumption"]


def test_weekly_rejections_have_their_own_rule_and_cannot_be_marked_applied():  # Task 10 review I1
    rows = [_row(cls="rm", outcome="rejected_user", run=r) for r in (RUN_A, RUN_B, RUN_C, RUN_A, RUN_B)]
    (f,) = repeated_rejections_across_runs(rows, NOW)
    assert f["rule"] == "tool_repeated_rejection_week" and "tool_repeated_rejection_week" not in advisor.RULE_IDS
    assert advisor.parse_advisor_action({"finding_key": f["key"]}) == "invalid finding_key"
    (r,) = repeated_rejections_in_runs([_row(cls="rm", outcome="rejected_user") for _ in range(3)])
    assert isinstance(advisor.parse_advisor_action({"finding_key": r["key"]}), dict)


def test_per_run_keys_with_raw_control_characters_can_still_be_marked_applied():  # Task 10 review minor
    for tool in ("mcp__x__get\x07\n\tthing" + "z" * 300, "\x00\x1f", "a\x7fb"):
        (f,) = repeated_rejections_in_runs([_row(tool=tool, cls="", outcome="rejected_user") for _ in range(3)])
        parsed = advisor.parse_advisor_action({"finding_key": f["key"]})
        assert isinstance(parsed, dict), (tool, f["key"])
        assert parsed["rule"] == "tool_repeated_rejection"
