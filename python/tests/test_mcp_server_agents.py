"""The MCP server's read-only agent discovery: `agent__<app>__<agent>` tools and `cc_describe_agent`.

No network: `agents_view` takes the two dashboard answers (applications, A2A agents) the server fetched. Visibility is
the control plane's: only what the dashboard API returned is listed, and only an agent the Rust A2A access decision
allows (`may_call`) is invocable.
"""
import json

from context_compiler import mcp_server as m

APPS = {'applications': [
    {'application_id': 'app_1', 'name': 'support-bot', 'environment': 'prod', 'status': 'active', 'integration_mode': 'both',
     'agents': {'triage': {}, 'researcher': {}}},
    {'application_id': 'app_2', 'name': 'bad name!', 'environment': 'lab', 'status': 'disabled', 'integration_mode': 'embedded',
     'agents': {'caller': {}}}]}
A2A = {'agents': [
    {'name': 'researcher', 'status': 'approved', 'url': '/a2a/ws_1/researcher', 'may_call': True, 'reason': None},
    {'name': 'planner', 'status': 'approved', 'url': '/a2a/ws_1/planner', 'may_call': False, 'reason': 'no_grant'}]}


def test_tools_named_and_read_only():
    view = m.agents_view(APPS, A2A)
    names = [t['name'] for t in m.agent_tools(view)]
    assert 'agent__support-bot__triage' in names and 'agent__support-bot__researcher' in names
    assert not any('caller' in n for n in names)   # a disabled application's agents are not offered
    assert all(t['annotations']['readOnlyHint'] is True for t in m.agent_tools(view))
    assert all(len(n) <= 64 for n in names)


def test_only_an_allowed_a2a_agent_is_invocable():
    view = {a['tool']: a for a in m.agents_view(APPS, A2A)}
    assert view['agent__support-bot__researcher']['invocable'] is True       # a2a researcher, may_call
    assert view['agent__support-bot__triage']['invocable'] is False          # no endpoint registered
    planner = [a for a in view.values() if a['agent'] == 'planner']
    assert planner == []                                                    # not an application agent, not callable: not listed


def test_describe_is_metadata_only_and_never_secret():
    view = m.agents_view(APPS, A2A)
    out = m.describe_agent(view, 'agent__support-bot__triage')
    assert out['application'] == 'support-bot' and out['invocable'] is False and out['status'] == 'active'
    assert 'credential' not in json.dumps(out).lower()
    assert m.describe_agent(view, 'agent__nope__x')['error'] == 'unknown_agent'


def test_call_of_a_non_invocable_agent_returns_metadata_not_an_invocation():
    calls = []
    out = m.call_agent_tool(m.agents_view(APPS, A2A), 'agent__support-bot__triage', {'message': 'hi'},
                            invoke=lambda agent, text: calls.append(agent) or 'x')
    assert calls == [] and out['invocable'] is False


def test_call_of_an_invocable_agent_goes_through_the_gateway_callable():
    seen = []
    out = m.call_agent_tool(m.agents_view(APPS, A2A), 'agent__support-bot__researcher', {'message': 'checkout'},
                            invoke=lambda agent, text: seen.append((agent, text)) or 'answer')
    assert seen == [('researcher', 'checkout')] and out['answer'] == 'answer'


def test_tools_list_without_a_control_plane_is_unchanged(monkeypatch):
    monkeypatch.delenv('CC_URL', raising=False)
    names = [t['name'] for t in m.handle_request({'method': 'tools/list', 'id': 1})['result']['tools']]
    assert names == ['cc_compress', 'cc_compress_url', 'cc_analyze_pii', 'cc_explain']
