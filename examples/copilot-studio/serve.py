"""AgentQila as the Copilot Studio external threat-detection endpoint (tool checks). WSGI: `gunicorn serve:app`.

Environment: CC_URL + a credential (embedded runtime), ENTRA_TENANT_ID, ENTRA_AUDIENCE (your app registration's
identifier), COPILOT_APP_IDS (comma separated application ids allowed to call). Not run against Copilot Studio.
"""
import os

from context_compiler.cloud_copilot_webhook import entra_verifier, make_app
from context_compiler.embedded import Runtime

app = make_app(
    Runtime.from_env(),   # None without CC_URL: every tool is then blocked (fail closed), see cloud_copilot_webhook.decide
    entra_verifier(tenant_id=os.environ["ENTRA_TENANT_ID"], audience=os.environ["ENTRA_AUDIENCE"],
                   allowed_app_ids=[a for a in os.environ["COPILOT_APP_IDS"].split(",") if a]))
