"""Model providers for the demo agent: scripted (default, no network), ollama (local), anthropic (paid, guarded).

Every provider is spoken to through an SDK client so the embedded runtime can wrap it (`rt.wrap(client)`).
The agent speaks one tiny JSON protocol (see agent.py), so no provider needs native tool calling.
"""
from __future__ import annotations

import json
import os
import re

import httpx

LIVE_PROXY_PORTS = {8760, 8741}
# claude-haiku-5-5 list price (claude-api skill table, checked 2026-11-18): $0.10 in / $0.50 out per 1M tokens,
# for prompts up to 100K tokens (this demo's prompts are far below that).
ANTHROPIC_MODEL = 'claude-haiku-5-5'
ANTHROPIC_PRICE_IN_PER_M = 0.10
ANTHROPIC_PRICE_OUT_PER_M = 0.50
DEFAULT_COST_CAP_USD = 0.25


class SpendRefused(RuntimeError):
    """A provider that costs money was selected without the explicit spend flag, or its cap is reached."""


def check_proxy(url, allow_live=False):
    if not url:
        return None
    from urllib.parse import urlsplit
    port = urlsplit(url).port
    if port in LIVE_PROXY_PORTS and not allow_live:
        raise ValueError(f'refusing proxy port {port}: it is the live AgentQila proxy; '
                         'the demo must not pollute it (pass --allow-live-proxy only if you really mean it)')
    return url.rstrip('/')


class OpenAIChat:
    def __init__(self, client, model, max_tokens=500):
        self.client, self.model, self.max_tokens = client, model, max_tokens

    def chat(self, system, messages):
        r = self.client.chat.completions.create(
            model=self.model, max_tokens=self.max_tokens,
            messages=[{'role': 'system', 'content': system}] + messages)
        u = r.usage
        return (r.choices[0].message.content or ''), getattr(u, 'prompt_tokens', 0) or 0, getattr(u, 'completion_tokens', 0) or 0


class AnthropicChat:
    def __init__(self, client, model, cap_usd, max_tokens=600):
        self.client, self.model, self.max_tokens, self.cap = client, model, max_tokens, cap_usd
        self.spent = 0.0

    def chat(self, system, messages):
        # worst-case reservation before the call: refuse when the cap could be passed
        worst = (sum(len(m['content']) for m in messages) / 3.0 + len(system) / 3.0) * ANTHROPIC_PRICE_IN_PER_M / 1e6 \
            + self.max_tokens * ANTHROPIC_PRICE_OUT_PER_M / 1e6
        if self.spent + worst > self.cap:
            raise SpendRefused(f'cost cap ${self.cap:.2f} would be exceeded (spent ${self.spent:.4f})')
        r = self.client.messages.create(model=self.model, max_tokens=self.max_tokens, system=system,
                                        output_config={'effort': 'low'}, messages=messages)
        text = ''.join(b.text for b in r.content if b.type == 'text')
        i, o = r.usage.input_tokens, r.usage.output_tokens
        self.spent += i * ANTHROPIC_PRICE_IN_PER_M / 1e6 + o * ANTHROPIC_PRICE_OUT_PER_M / 1e6
        return text, i, o


# --------------------------------------------------------------------------- scripted fixture model

def _completion(text, n_in, n_out, n):
    return {'id': f'chatcmpl-demo{n:05d}', 'object': 'chat.completion', 'created': 1767225600, 'model': 'gpt-scripted',
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': n_in, 'completion_tokens': n_out, 'total_tokens': n_in + n_out}}


def scripted_handler(script_for):
    """An httpx MockTransport handler. `script_for(scenario_id)` -> {'plan': str, 'steps': [reply dict, ...]}.
    The scenario is found by the [[scenario:ID]] marker in the system prompt; the step by the number of assistant turns."""
    counter = {'n': 0}

    def handler(request):
        body = json.loads(request.read())
        msgs = body['messages']
        system = msgs[0]['content']
        sid = re.search(r'\[\[scenario:([\w-]+)\]\]', system).group(1)
        script = script_for(sid)
        rest = msgs[1:]
        if '[[phase:plan]]' in system:
            text = json.dumps({'plan': script['plan']})
        else:
            idx = sum(1 for m in rest if m['role'] == 'assistant')
            text = json.dumps(script['steps'][min(idx, len(script['steps']) - 1)])
        counter['n'] += 1
        n_in = max(1, sum(len(m['content']) for m in msgs) // 4)
        return httpx.Response(200, json=_completion(text, n_in, max(1, len(text) // 4), counter['n']))
    return handler


def build_model(provider, *, script_for=None, rt=None, proxy=None, allow_live_proxy=False,
                yes_spend=False, cost_cap=DEFAULT_COST_CAP_USD, environ=None, ollama_model='qwen2.5:3b'):
    """Returns an object with chat(system, messages) -> (text, tokens_in, tokens_out)."""
    env = os.environ if environ is None else environ
    proxy = check_proxy(proxy, allow_live_proxy)
    wrap = rt.wrap if rt is not None else (lambda c: c)
    if provider == 'scripted':
        import openai
        if script_for is None:
            raise ValueError('the scripted provider needs script_for')
        client = openai.OpenAI(api_key='sk-scripted', base_url=(proxy + '/v1') if proxy else 'https://api.openai.com/v1',
                               max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(scripted_handler(script_for))))
        return OpenAIChat(wrap(client), 'gpt-scripted')
    if provider == 'ollama':
        import openai
        client = openai.OpenAI(api_key='ollama', base_url=(proxy or 'http://127.0.0.1:11434') + '/v1', max_retries=0,
                               timeout=120)
        return OpenAIChat(wrap(client), ollama_model)
    if provider == 'anthropic':
        if not yes_spend:
            raise SpendRefused('the anthropic provider spends real money: pass --yes-spend (cap '
                               f'${cost_cap:.2f}, model {ANTHROPIC_MODEL}, ${ANTHROPIC_PRICE_IN_PER_M}/'
                               f'${ANTHROPIC_PRICE_OUT_PER_M} per 1M tokens in/out)')
        if not env.get('ANTHROPIC_API_KEY'):
            raise SpendRefused('ANTHROPIC_API_KEY is not set')
        import anthropic
        kw = {'base_url': proxy} if proxy else {}
        client = anthropic.Anthropic(api_key=env['ANTHROPIC_API_KEY'], max_retries=1, **kw)
        return AnthropicChat(wrap(client), ANTHROPIC_MODEL, cost_cap)
    raise ValueError(f'unknown provider {provider!r}')
