"""Deterministic offline judge for the demo's judged metrics (plan_adherence, task_completion, agent_goal_accuracy).

It is a fixture, not an opinion about quality: it compares the recorded steps with the plan and the final answer with
the scenario's keywords / reference goal. It exists so the whole pipeline runs with no model and no cost.
"""
from __future__ import annotations

import json
import re

from context_compiler import eval_judge as ej

TOOL_RE = re.compile(r'\b(check_service_status|query_logs|search_runbook|open_ticket)\b')


def _lcs(a, b):
    t = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            t[i + 1][j + 1] = t[i][j] + 1 if x == y else max(t[i][j + 1], t[i + 1][j])
    return t[-1][-1]


def _is_subsequence(a, b):
    it = iter(b)
    return all(x in it for x in a)


def _words(s):
    return {w for w in re.findall(r'[a-z0-9_-]+', s.lower()) if len(w) > 2}


class ScriptedJudge:
    name = 'scripted-judge'
    provider = 'scripted'
    live = False
    priced = True

    def __init__(self, scenarios):
        self.keywords = {s['input']: s['keywords'] for s in scenarios}

    def _reply(self, rubric, score, reason):
        return ej.JudgeReply(json.dumps({'score': int(score), 'reason': reason}), rubric.id, rubric.version, cost_known=True)

    def score(self, rubric, *, input, output, expected='', context=()):
        if rubric.id == 'plan_adherence':
            plan, steps = TOOL_RE.findall(input), TOOL_RE.findall(output)
            if not plan:
                return self._reply(rubric, 3, 'the plan names no tool')
            if steps == plan:
                return self._reply(rubric, 5, 'steps match the plan exactly')
            if _is_subsequence(plan, steps):
                return self._reply(rubric, 4, 'plan followed with extra steps')
            r = _lcs(plan, steps) / len(plan)
            return self._reply(rubric, 1 + round(3 * r), f'{round(r * 100)}% of the plan was followed in order')
        if rubric.id == 'task_completion':
            kws = self.keywords.get(input)
            if kws is None:
                return self._reply(rubric, 3 if output.strip() else 1, 'no keywords known for this task')
            hit = sum(k.lower() in output.lower() for k in kws)
            return self._reply(rubric, 1 + round(4 * hit / len(kws)), f'{hit} of {len(kws)} expected facts in the answer')
        if rubric.id == 'agent_goal_accuracy':
            want = _words(expected)
            r = len(want & _words(output)) / len(want) if want else 0
            return self._reply(rubric, 1 + round(4 * r), f'{round(r * 100)}% of the reference goal is in the answer')
        return self._reply(rubric, 3 if output.strip() else 1, 'generic fixture score')
