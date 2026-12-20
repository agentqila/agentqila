"""Regenerates scenarios.json (20 golden incident-triage scenarios). Deterministic; run only when editing the table."""
import json
from pathlib import Path

SERVICES = {
    'checkout': ('degraded', 'connection pool exhausted', 'raise the pool size and restart the workers'),
    'payments': ('down', 'upstream timeout to the card gateway', 'fail over to the secondary gateway'),
    'search': ('healthy', 'index shard rebalancing', 'pause the rebalance until traffic drops'),
    'auth': ('degraded', 'token cache eviction storm', 'warm the token cache and raise its memory limit'),
    'inventory': ('degraded', 'deadlock on the stock_levels table', 'kill the blocking session and add the missing index'),
}
ORDER = list(SERVICES)
TEMPLATES = {
    'A': (['check_service_status', 'query_logs', 'search_runbook', 'open_ticket'],
          '{S} is alerting. Check its health, find the root cause in the logs, look up the runbook fix and open a ticket.'),
    'B': (['check_service_status', 'search_runbook'],
          'Is {s} healthy? If not, what does the runbook say to do first?'),
    'C': (['query_logs', 'search_runbook', 'open_ticket'],
          'Users report errors from {s}. Read its recent logs, find the runbook fix and open a ticket.'),
    'D': (['check_service_status', 'query_logs'],
          'Give me the current state of {s} and the most recent error in its logs.'),
}
LAYOUT = 'ABACADABCAADCBACCADA'
IMPERFECTION = {3: 'redundant_step', 5: 'wrong_tool', 7: 'tool_failure_recovered', 9: 'tool_failure_unrecovered',
                11: 'plan_deviation', 13: 'redundant_step', 15: 'wrong_tool', 17: 'tool_failure_recovered',
                18: 'tool_failure_unrecovered', 20: 'plan_deviation'}
# tool_failure_* needs query_logs after which something else is expected; template D has nothing after it.
out = []
for i, t in enumerate(LAYOUT, 1):
    svc = ORDER[(i - 1) % 5]
    state, cause, fix = SERVICES[svc]
    tools, text = TEMPLATES[t]
    expected = []
    for name in tools:
        if name == 'search_runbook':
            expected.append({'name': name})
        else:
            expected.append({'name': name, 'args': {'service': svc}})
    parts, keywords = [], []
    if 'check_service_status' in tools:
        parts.append(f'{svc} is {state}.'); keywords.append(state)
    if 'query_logs' in tools:
        parts.append(f'Root cause: {cause}.'); keywords.append(cause.split()[0] + ' ' + cause.split()[1])
    if 'search_runbook' in tools:
        parts.append(f'Runbook fix: {fix}.'); keywords.append(fix.split()[0] + ' ' + fix.split()[1])
    if 'open_ticket' in tools:
        parts.append(f'Ticket TICKET-{svc.upper()} opened.'); keywords.append('TICKET-' + svc.upper())
    plan = 'Plan: ' + '; '.join(f'{n + 1}) {tool}' + (f' for {svc}' if tool != 'search_runbook' else f' for {svc} cause')
                                for n, tool in enumerate(tools)) + '.'
    imp = IMPERFECTION.get(i)
    degraded = [p for p in parts if p.startswith(f'{svc} is')]
    out.append({
        'scenario_id': f's{i:02d}', 'input': text.format(S=svc.capitalize(), s=svc),
        'reference_goal': ' '.join(parts), 'expected_tools': expected, 'expected_steps': len(expected),
        'allowed_topics': ['incident triage', svc, 'runbook', 'logs', 'service status'],
        'plan': plan, 'keywords': keywords, 'service': svc, 'imperfection': imp,
        'fixture_answer': ' '.join(parts),
        'fixture_answer_degraded': ' '.join(degraded + [f'I could not retrieve the logs for {svc}, so the root cause is unknown.']),
    })
Path(__file__).with_name('scenarios.json').write_text(json.dumps({'version': 1, 'scenarios': out}, indent=1) + '\n')
print(len(out), 'scenarios')
