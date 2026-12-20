# Python SDK

Three levels, from no code changes to full control. The Python package is `context_compiler`.

## 1. Zero code changes

Add one import at the top of your agent. Every `openai` and `anthropic` client created afterwards is intercepted,
compressed and reported to the dashboard:

```python
import context_compiler.auto
```

Tune it with environment variables (all optional): `CC_LEVEL` (`O0`, `O1`, `O2`; default `O2`), `CC_AGENT_ID`,
`CC_SAFETY` (PII detection, default on), `CC_DICT`, `CC_DEDUP`.

## 2. Wrap a client

```python
import openai
from context_compiler import ContextInterceptor

cc = ContextInterceptor(level="O2", safety=True, guardrails=True)
client = cc.wrap(openai.OpenAI())    # every call is now compressed and protected
```

`@cc.intercept` decorates tool functions the same way. `ContextInterceptor(rules=[...])` adds
[guard rules](../concepts/guard-rules.md). Create one interceptor per process and close it on shutdown with
`cc.close()`.

## 3. Embedded runtime (shared mode)

The embedded runtime applies the organization's signed policy inside your process and uploads content-free records.
It needs a shared-mode dashboard, a workspace that allows embedded use, and a credential in `CC_URL` plus `CC_TOKEN`.
Your application keeps its own provider key.

```python
import anthropic
from context_compiler.embedded import Runtime

rt = Runtime.from_env()                    # None in local mode
client = rt.wrap(anthropic.Anthropic())    # also AsyncAnthropic, openai.OpenAI, openai.AsyncOpenAI

reply = client.messages.create(model="claude-sonnet-4-5", max_tokens=256,
                               messages=[{"role": "user", "content": "Hello"}])

with rt.acting_as(user_token=person_token):    # on behalf of a person
    client.messages.create(...)

rt.close()
```

In local mode `Runtime.from_env()` returns `None` and the framework helpers return your object unchanged, so the same
code runs in both modes. In shared mode nothing is ever sent to the provider ungoverned: with no valid policy a call is
refused.

Setting up the control plane (signing key, workspace placement, identity) is covered in
`docs/embedded-sdk.md` in the repository. For frameworks, see [Agent frameworks](frameworks.md).

## Node

A Node SDK (`sdk/nodejs`, package `context-compiler`) exposes the guard rules, catalog checks, governed handoffs, the
telemetry export guard and the embedded runtime. It is built from the repository (`npm run build:native` in `sdk/nodejs`).
