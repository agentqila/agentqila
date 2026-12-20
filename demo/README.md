# AgentQila Demo

## Embedded multi-agent framework demos

Start with the framework demo index for LangGraph, CrewAI, Google ADK,
AWS Strands, Microsoft Agent Framework, AutoGen and four additional SDKs. All framework demo code,
synthetic scenarios, cloud protocol fixtures, Langfuse integration, setup helpers, tests and recorded
result summaries live under `demo/framework_bench/`.

The index distinguishes embedded runtime tests from live dashboard acceptance and hosted AgentCore
coverage. See the full run guide for credentials and environment setup.

## Chat demo

A live chat application showing the AgentQila in action — compression, safety, and observability in real-time.

## Setup

```bash
cd demo
pip install -r requirements.txt

# Build the agentqila package (from repo root)
cd ../python
maturin develop
cd ../demo

# Set your API key
export ANTHROPIC_API_KEY=sk-...

# Run
chainlit run app.py
```

Opens at http://localhost:8000

## What You'll See

1. **On start:** A Python auth module is loaded and compressed — you see the token savings, quality score, and PII detections
2. **Each message:** The sidebar shows live compression stats, token breakdown by role, and safety scan results
3. **Long conversations:** Older turns are auto-compressed while recent turns are preserved
4. **PII:** Emails and secrets in the context are auto-redacted before reaching the LLM

## Try These Prompts

- "What's the token expiry?"
- "How does login handle wrong passwords?"
- "Is there a security issue in the password hashing?"
- "What validation does signup do?"
- "Contact admin@company.com about the API key sk-abc123 exposure" (triggers PII redaction)
