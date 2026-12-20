"""Gemini behind AgentQila in a container (Cloud Run, or code deployed to Google's Agent Runtime): one import.

`python main.py` serves POST /ask and GET /healthz on $PORT. Deploy steps are in README.md ("not executed by us");
`python examples/run_demo.py google-agent-runtime` runs this same file locally in that shape, against the labelled
scripted provider.
"""
import context_compiler.autowire  # noqa: F401,E402  <- one line: every google-genai client created from here on is governed

import json
import os

import uvicorn
from fastapi import FastAPI
from google import genai
from google.genai import types

app = FastAPI()

# DEMO_GEMINI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is Gemini on Vertex AI
# with the container's own Google identity (Application Default Credentials).
if os.environ.get("DEMO_GEMINI_BASE_URL"):
    client = genai.Client(api_key="demo-not-a-key", http_options=types.HttpOptions(base_url=os.environ["DEMO_GEMINI_BASE_URL"]))
else:
    client = genai.Client(vertexai=True, project=os.environ["GOOGLE_CLOUD_PROJECT"],
                          location=os.environ.get("GOOGLE_CLOUD_LOCATION", "us-central1"))


def lookup_customers(query: str = "customers") -> str:
    """Look up customers. Returns a JSON list of customer records."""
    return json.dumps([{"id": i, "name": f"customer{i}", "status": "active", "plan": "pro", "region": "eu-west-1", "flags": []}
                       for i in range(120)], indent=2)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.post("/ask")
def ask(body: dict):
    # The SDK runs lookup_customers itself (automatic function calling) and sends its result back: that request is compressed.
    out = client.models.generate_content(model=os.environ.get("MODEL", "gemini-2.5-flash"), contents=str(body.get("prompt", "")),
                                         config=types.GenerateContentConfig(tools=[lookup_customers]))
    return {"text": out.text}


if __name__ == "__main__":
    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")))
