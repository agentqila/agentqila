"""The Copilot Studio external threat-detection webhook, called the way Copilot Studio calls it.

It starts `serve.py`'s app (the real `make_app` with the real Rust token validator) on a loopback port and posts the
documented requests with an RS256 bearer token. The ONE stand-in is the identity provider: a key pair made here plays
Microsoft Entra, and its public key is handed to the verifier through `fetch_json` (nothing is fetched from Microsoft).
Everything else is real: signature, issuer, audience, expiry and caller checks, and the tool verdict from the workspace.
Run it with `python examples/run_demo.py copilot-studio`. Not run against a Copilot Studio tenant.
"""
import base64
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from wsgiref.simple_server import WSGIRequestHandler, make_server

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from context_compiler.cloud_copilot_webhook import entra_verifier, make_app
from context_compiler.embedded import Runtime

TENANT, AUDIENCE, COPILOT_APP = "00000000-demo-tenant", "api://cc-copilot-demo", "11111111-copilot-studio-app"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
nums = key.public_key().public_numbers()
jwks = {"keys": [{"kty": "RSA", "kid": "local-demo", "use": "sig", "alg": "RS256",
                  "n": b64(nums.n.to_bytes(256, "big")), "e": b64(nums.e.to_bytes(3, "big"))}]}


def token(app_id: str = COPILOT_APP, exp_in: int = 600) -> str:
    head = b64(json.dumps({"alg": "RS256", "typ": "JWT", "kid": "local-demo"}).encode())
    body = b64(json.dumps({"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": AUDIENCE, "azp": app_id, "sub": "copilot-studio-service",
                           "iat": int(time.time()), "nbf": int(time.time()) - 5, "exp": int(time.time()) + exp_in}).encode())
    sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{b64(sig)}"


rt = Runtime.from_env()
if rt is None:
    sys.exit("set CC_URL and a credential (aq init --embedded writes them), or run: python examples/run_demo.py copilot-studio")
verifier = entra_verifier(tenant_id=TENANT, audience=AUDIENCE, allowed_app_ids=[COPILOT_APP], fetch_json=lambda url: jwks)
app = make_app(rt, verifier)                        # serve.py does exactly this with Entra's real key set

class Quiet(WSGIRequestHandler):
    def log_message(self, *a):
        pass

server = make_server("127.0.0.1", 0, app, handler_class=Quiet)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_port}"


def post(path: str, body: dict, bearer: str) -> tuple:
    req = urllib.request.Request(base + path + "?api-version=2025-05-01", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def analyze(tool: str) -> dict:
    return {"plannerContext": {"userMessage": "(never read by AgentQila)"}, "toolDefinition": {"name": tool},
            "inputValues": {"query": "customers"}, "conversationMetadata": {"conversationId": "demo-conversation-1"}}


st, out = post("/validate", {}, token())
print(f"POST /validate                      -> {st} {out}")
for name in ("lookup_customers", "delete_all_customers"):
    st, out = post("/analyze-tool-execution", analyze(name), token())
    print(f"analyze-tool-execution {name:<21} -> {st} blockAction={out.get('blockAction')} reason={out.get('reason', '-')}")
st, out = post("/analyze-tool-execution", analyze("lookup_customers"), token(app_id="22222222-some-other-app"))
print(f"caller not on the allow list        -> {st} {out.get('message')}")
st, out = post("/analyze-tool-execution", analyze("lookup_customers"), token(exp_in=-60))
print(f"expired token                       -> {st} {out.get('message')}")
sys.stdout.flush()
server.shutdown()
rt.close()
