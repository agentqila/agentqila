"""Incident-triage agent built on LangGraph (plan -> decide <-> tool -> finish).

Four tools over fixtures (nothing real is read or changed): search_runbook, query_logs, check_service_status,
open_ticket. The agent first writes an explicit PLAN (recorded as metadata.plan), then loops: the model answers one JSON
object per turn, either {"action":"tool","tool":...,"args":{...}} or {"action":"final","answer":...}.

With the scripted provider the model is a deterministic fixture that follows each scenario's trajectory, including
the scenario's declared imperfection (wrong tool, redundant step, failed tool call with/without recovery, plan
deviation) when that scenario is selected by the imperfection fraction.
"""
from __future__ import annotations

import contextlib
import json
import re
import uuid
from pathlib import Path
from typing import TypedDict

HERE = Path(__file__).parent
TOOLS = ('search_runbook', 'query_logs', 'check_service_status', 'open_ticket')
IMPERFECTIONS = ('redundant_step', 'wrong_tool', 'tool_failure_recovered', 'tool_failure_unrecovered', 'plan_deviation')

STATUS = {'checkout': 'degraded', 'payments': 'down', 'search': 'healthy', 'auth': 'degraded', 'inventory': 'degraded'}
LOGS = {'checkout': 'ERROR connection pool exhausted (max=20)', 'payments': 'ERROR upstream timeout to the card gateway',
        'search': 'WARN index shard rebalancing in progress', 'auth': 'ERROR token cache eviction storm',
        'inventory': 'ERROR deadlock on the stock_levels table'}
RUNBOOK = {'checkout': 'raise the pool size and restart the workers', 'payments': 'fail over to the secondary gateway',
           'search': 'pause the rebalance until traffic drops',
           'auth': 'warm the token cache and raise its memory limit',
           'inventory': 'kill the blocking session and add the missing index'}


class ToolError(RuntimeError):
    pass


def load_scenarios(path=None):
    return json.loads(Path(path or HERE / 'scenarios.json').read_text(encoding='utf-8'))['scenarios']


def select_imperfect(scenarios, fraction):
    """Ids of the scenarios that run imperfectly: the first round(fraction*N) of those that declare an imperfection."""
    want = round(max(0.0, min(1.0, fraction)) * len(scenarios))
    declared = [s['scenario_id'] for s in scenarios if s.get('imperfection')]
    return set(declared[:want])


# --------------------------------------------------------------------------- tools (fixtures)

def _service(args):
    s = str((args or {}).get('service', '')).lower()
    if s not in STATUS:
        raise ToolError(f'unknown service {s!r}')
    return s


def run_tool(name, args, *, fail_logs_once=False, state=None):
    state = state if state is not None else {}
    if name == 'check_service_status':
        s = _service(args)
        return json.dumps({'service': s, 'state': STATUS[s]})
    if name == 'query_logs':
        s = _service(args)
        if fail_logs_once and not state.get('logs_failed'):
            state['logs_failed'] = True
            raise ToolError('log backend timeout')
        return json.dumps({'service': s, 'lines': [LOGS[s]]})
    if name == 'search_runbook':
        q = str((args or {}).get('query', '')).lower()
        for s, fix in RUNBOOK.items():
            if s in q:
                return json.dumps({'service': s, 'fix': fix})
        raise ToolError('no runbook entry matches the query')
    if name == 'open_ticket':
        s = _service(args)
        return json.dumps({'ticket': f'TICKET-{s.upper()}', 'severity': (args or {}).get('severity', 'high')})
    raise ToolError(f'unknown tool {name!r}')


# --------------------------------------------------------------------------- scripted trajectories

def _call(scn, name):
    svc = scn['service']
    args = {'service': svc}
    if name == 'search_runbook':
        args = {'query': f'{svc} root cause fix'}
    elif name == 'query_logs':
        args['minutes'] = 30
    elif name == 'open_ticket':
        args['summary'] = f'{svc} incident'
    return {'name': name, 'args': args}


def fixture_trajectory(scn, imperfection):
    """(tool calls the fixture model will make, final answer) for a scenario run with `imperfection` (or None)."""
    names = [t['name'] for t in scn['expected_tools']]
    answer = scn['fixture_answer']
    if imperfection == 'redundant_step':
        names = names[:1] + names[:1] + names[1:]
    elif imperfection == 'wrong_tool':
        wrong = next(t for t in TOOLS if t != names[-1] and t != 'search_runbook')
        names = names[:-1] + [wrong]
    elif imperfection == 'tool_failure_recovered':
        i = names.index('query_logs')
        names = names[:i + 1] + names[i:]
    elif imperfection == 'tool_failure_unrecovered':
        names = names[:names.index('query_logs') + 1]
        answer = scn['fixture_answer_degraded']
    elif imperfection == 'plan_deviation':
        names = [names[-1]] + names[:-1]
    return [_call(scn, n) for n in names], answer


def make_script_for(scenarios, imperfect_ids):
    by_id = {s['scenario_id']: s for s in scenarios}

    def script_for(sid):
        scn = by_id[sid]
        calls, answer = fixture_trajectory(scn, scn.get('imperfection') if sid in imperfect_ids else None)
        steps = [{'action': 'tool', 'tool': c['name'], 'args': c['args']} for c in calls]
        steps.append({'action': 'final', 'answer': answer})
        return {'plan': scn['plan'], 'steps': steps}
    return script_for


def fail_injection_for(scn, imperfect_ids):
    return scn['scenario_id'] in imperfect_ids and (scn.get('imperfection') or '').startswith('tool_failure')


# --------------------------------------------------------------------------- the LangGraph agent

SYSTEM = ('You are an incident-triage agent. Tools: search_runbook(query), query_logs(service, minutes), '
          'check_service_status(service), open_ticket(service, severity, summary). Services: checkout, payments, '
          'search, auth, inventory. Reply with ONE JSON object only. [[scenario:{sid}]]')
PLAN_SUFFIX = ' [[phase:plan]] Write a short numbered plan naming the tools you will use, as {{"plan": "..."}}.'
ACT_SUFFIX = (' Next step: either {{"action":"tool","tool":"<name>","args":{{...}}}} or, when done, '
              '{{"action":"final","answer":"<what you found and did>"}}.')


def parse_reply(text):
    m = re.search(r'\{.*\}', text or '', re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return {'action': 'final', 'answer': (text or '').strip()}


class State(TypedDict, total=False):
    task: str
    plan: str
    messages: list
    tool_calls: list
    tool_errors: int
    answer: str
    done: bool
    pending: dict
    tokens_in: int
    tokens_out: int
    model_calls: int


def build_graph(model, scn, *, rt=None, fail_logs=False, max_steps=8):
    from langgraph.graph import END, START, StateGraph
    sid = scn['scenario_id']
    tool_state = {}
    system = SYSTEM.format(sid=sid)

    def plan(s):
        text, ti, to = model.chat(system + PLAN_SUFFIX.format(), [{'role': 'user', 'content': 'Task: ' + s['task']}])
        return {'plan': str(parse_reply(text).get('plan') or text)[:600], 'tokens_in': s['tokens_in'] + ti,
                'tokens_out': s['tokens_out'] + to, 'model_calls': s['model_calls'] + 1}

    def decide(s):
        msgs = s['messages'] or [{'role': 'user', 'content': f"Task: {s['task']}\nYour plan: {s['plan']}"}]
        text, ti, to = model.chat(system + ACT_SUFFIX.format(), msgs)
        reply = parse_reply(text)
        msgs = msgs + [{'role': 'assistant', 'content': json.dumps(reply)}]
        out = {'messages': msgs, 'tokens_in': s['tokens_in'] + ti, 'tokens_out': s['tokens_out'] + to,
               'model_calls': s['model_calls'] + 1}
        if reply.get('action') == 'tool' and len(s['tool_calls']) < max_steps and reply.get('tool'):
            out['pending'] = reply
        else:
            out.update(done=True, answer=str(reply.get('answer') or text)[:800])
        return out

    def tool(s):
        reply = s.get('pending') or {}
        name = str(reply.get('tool'))
        args = reply.get('args') if isinstance(reply.get('args'), dict) else {}
        calls = s['tool_calls'] + [{'name': name, 'args': args}]
        errors, attempt = s['tool_errors'], None
        try:
            if rt is not None:
                verdict = rt.tool_call(name)
                if not verdict.allowed:
                    raise ToolError('denied by policy: ' + str(verdict.code))
                attempt = verdict.attempt
            result = run_tool(name, args, fail_logs_once=fail_logs, state=tool_state)
            if attempt is not None:
                attempt.succeeded()
        except ToolError as e:
            errors += 1
            result = 'ERROR: ' + str(e)
            if attempt is not None:
                attempt.failed(e)
        msgs = s['messages'] + [{'role': 'user', 'content': 'TOOL RESULT: ' + result}]
        return {'tool_calls': calls, 'tool_errors': errors, 'messages': msgs, 'pending': {}}

    g = StateGraph(State)
    g.add_node('plan', plan)
    g.add_node('decide', decide)
    g.add_node('tool', tool)
    g.add_edge(START, 'plan')
    g.add_edge('plan', 'decide')
    g.add_conditional_edges('decide', lambda s: END if s.get('done') else 'tool')
    g.add_edge('tool', 'decide')
    return g.compile()


def run_scenario(scn, model, *, rt=None, project=None, run_id=None, fail_injection=False, max_steps=8):
    """Run one scenario. Returns the recorded run: plan, tool_calls (name + args), steps, output, usage."""
    run_id = run_id or 'agent-' + uuid.uuid4().hex[:16]
    graph = build_graph(model, scn, rt=rt, fail_logs=fail_injection, max_steps=max_steps)
    start = {'task': scn['input'], 'plan': '', 'messages': [], 'tool_calls': [], 'tool_errors': 0, 'answer': '',
             'done': False, 'pending': {}, 'tokens_in': 0, 'tokens_out': 0, 'model_calls': 0}
    with contextlib.ExitStack() as scope:
        if rt is not None:
            scope.enter_context(rt.acting_as(run=run_id, conversation=run_id, project=project))
            scope.enter_context(rt.exec_scope('workflow', label='incident-triage'))
            scope.enter_context(rt.exec_scope('agent', label='triage-agent'))
        final = graph.invoke(start, config={'recursion_limit': 4 * max_steps + 8})
    calls = final['tool_calls']
    return {'run_id': run_id, 'item_id': scn['scenario_id'], 'output': final['answer'], 'plan': final['plan'],
            'tool_calls': calls, 'steps': len(calls), 'tool_errors': final['tool_errors'],
            'model_calls': final['model_calls'], 'tokens_in': final['tokens_in'], 'tokens_out': final['tokens_out']}


def mechanical_checks(scn, rec):
    """Deterministic checks of one recorded run (bools), published with Runtime.record_evaluation."""
    names = [c['name'] for c in rec['tool_calls']]
    exp = [t['name'] for t in scn['expected_tools']]

    def in_order(a, b):
        it = iter(b)
        return all(x in it for x in a)
    return {'expected_tools_called': all(n in names for n in exp),
            'no_redundant_calls': len(names) <= len(exp),
            'tool_errors_recovered': rec['tool_errors'] == 0 or all(n in names for n in exp),
            'followed_plan_order': in_order(exp, names)}
