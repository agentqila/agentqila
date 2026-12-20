"""codex_chatgpt: Codex on a ChatGPT sign-in through the shared proxy (plan 2026-11-08 S8). The allow-list adds a
ChatGPT account-backend row on the fake (`/fake-chatgpt/backend-api/codex`); Codex's own bearer and
chatgpt-account-id reach that row only, on the Responses paths Codex calls; no install key or other provider's
credential ever reaches it, and the ChatGPT sign-in never reaches the anthropic or openai rows (confused deputy, both
directions). No credential appears in the proxy log. No real network: the fake is loopback."""
import base64
import json

from ..fake_upstream import fingerprint
from ..harness import CLAUDE_UA, CODEX_UA, http

NAME = "codex_chatgpt"
DESCRIPTION = "Codex ChatGPT sign-in via the shared proxy: own row only, Codex paths only, never crossing providers"

INSTALL_ANT, INSTALL_OAI = "sk-ant-sandbox-fake-key", "sk-sandbox-fake-key"  # procs.proxy_env
MSG = {"model": "claude-sonnet-4-5", "max_tokens": 32, "messages": [{"role": "user", "content": "deputy"}]}
RESP = {"model": "gpt-5-codex", "input": "chatgpt row", "store": False}


def fake_jwt(nonce):
    """A JWT-shaped fake whose claims carry OpenAI's auth claim (what the core recognises); never a real token."""
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{enc({'alg': 'none'})}.{enc({'https://api.openai.com/auth': {'n': nonce}})}.sandbox"


def verify(ck, seen, jwt, acct, claude_cred, api_cred):
    c, a, o = (seen.get(k, set()) for k in ("chatgpt", "anthropic", "openai"))
    sign_in = {fingerprint(f"Bearer {jwt}"), fingerprint(jwt), fingerprint(acct)}
    ck.check("chatgpt row got Codex's sign-in bearer and account id",
             {fingerprint(f"Bearer {jwt}"), fingerprint(acct)} <= c)
    ck.check("anthropic row never saw the ChatGPT sign-in", not sign_in & a)
    ck.check("openai row never saw the ChatGPT sign-in", not sign_in & o)
    others = {fingerprint(v) for v in (INSTALL_ANT, INSTALL_OAI, claude_cred, api_cred)}
    others |= {fingerprint(f"Bearer {v}") for v in (INSTALL_ANT, INSTALL_OAI, claude_cred, api_cred)}
    ck.check("chatgpt row never saw an install key, Claude Code's key or an API key", not others & c)
    ck.check("nothing reached the legacy upstream root", not seen.get("default"))


def run(ctx):
    ctx.proxy_env({"CC_SANDBOX_UPSTREAMS": "chatgpt"})
    url = ctx.cfg.proxy_url
    up = ctx.cfg.upstream_url.split("//")[1]
    jwt, acct = fake_jwt(ctx.nonce), f"acct-sandbox-{ctx.nonce}"
    claude_cred, api_cred = f"sk-ant-sandbox-claude-{ctx.nonce}", f"sk-proj-sandbox-codex-{ctx.nonce}"
    codex_h = {"user-agent": CODEX_UA, "authorization": f"Bearer {jwt}", "chatgpt-account-id": acct,
               "originator": "codex_cli_rs"}
    claude_h = {"user-agent": CLAUDE_UA, "x-api-key": claude_cred, "anthropic-version": "2023-06-01"}

    st, _h, _b = http("POST", f"{url}/v1/responses", RESP, codex_h)
    ctx.eq("codex with its ChatGPT sign-in: 200", st, 200)
    paths = [r["path"] for r in ctx.fake.seen_by("chatgpt")]
    ctx.check("served by the chatgpt row at the account backend path",
              paths == ["/fake-chatgpt/backend-api/codex/responses"], str(paths))
    st, _h, b = http("POST", f"{url}/v1/responses", {**RESP, "stream": True}, codex_h)
    ctx.check("account Responses SSE reaches a terminal event", st == 200 and b"response.completed" in b,
              f"status={st}")
    st, _h, _b = http("POST", f"{url}/v1/responses/compact", RESP, codex_h)
    ctx.eq("account compaction is relayed", st, 200)
    ctx.check("compaction uses the same account backend",
              any(r["path"] == "/fake-chatgpt/backend-api/codex/responses/compact" for r in ctx.fake.seen_by("chatgpt")))
    st, _h, _b = http("POST", f"{url}/v1/responses?upstream=openai", RESP,
                      {**codex_h, "Host": up, "X-CC-Upstream": "openai"})
    ctx.eq("forged Host / X-CC-Upstream / query: still the chatgpt row", st, 200)
    st, _h, _b = http("POST", f"{url}/v1/messages", MSG, claude_h)
    ctx.eq("claude call alongside: 200 on anthropic", st, 200)
    st, _h, _b = http("POST", f"{url}/v1/responses", RESP,
                      {"user-agent": "python-httpx/0.27", "authorization": f"Bearer {api_cred}"})
    ctx.eq("ordinary OpenAI API-key call alongside: 200 on openai", st, 200)
    # paths Codex does not call for a ChatGPT account are refused, never forwarded
    for method, path in (("GET", "/v1/models"), ("GET", "/v1/responses/resp_1"), ("POST", "/v1/conversations")):
        st, _h, b = http(method, f"{url}{path}", RESP if method == "POST" else None, codex_h)
        ctx.check(f"codex {method} {path} refused", st == 400 and
                  (b"unsupported_path" in b or b"credential_provider_mismatch" in b),
                  f"{st} {b[:160]!r}")
    # no sign-in: nothing is sent (the proxy holds no ChatGPT credential)
    st, _h, b = http("POST", f"{url}/v1/responses", RESP, {"user-agent": CODEX_UA})
    ctx.check("codex without a sign-in refused 401", st == 401 and b"client_credential_required" in b,
              f"{st} {b[:160]!r}")
    # other credentials toward the chatgpt row
    st, _h, b = http("POST", f"{url}/v1/responses", RESP, {"user-agent": CODEX_UA, "authorization": f"Bearer {api_cred}"})
    ctx.check("an OpenAI API key toward the chatgpt row refused", st == 400 and b"credential_provider_mismatch" in b,
              f"{st} {b[:160]!r}")
    st, _h, b = http("POST", f"{url}/v1/responses", RESP, {**codex_h, "x-api-key": claude_cred})
    ctx.check("an Anthropic key toward the chatgpt row refused", st == 400 and b"credential_provider_mismatch" in b,
              f"{st} {b[:160]!r}")
    # the ChatGPT sign-in toward the other rows
    st, _h, b = http("POST", f"{url}/v1/messages", MSG, {**codex_h, "anthropic-version": "2023-06-01"})
    ctx.check("ChatGPT sign-in on /v1/messages refused", st == 400 and b"credential_provider_mismatch" in b,
              f"{st} {b[:160]!r}")
    st, _h, b = http("POST", f"{url}/v1/responses", RESP, {**codex_h, "user-agent": "python-httpx/0.27"})
    ctx.check("ChatGPT sign-in from another client toward the openai row refused",
              st == 400 and b"credential_provider_mismatch" in b, f"{st} {b[:160]!r}")
    st, _h, b = http("POST", f"{url}/v1/messages", MSG, {**claude_h, "chatgpt-account-id": acct})
    ctx.check("chatgpt-account-id toward anthropic refused", st == 400 and b"credential_provider_mismatch" in b,
              f"{st} {b[:160]!r}")

    seen = {name: {fp for r in ctx.fake.seen_by(name) for _k, fp in r.get("cred_fp", [])}
            for name in ("anthropic", "openai", "chatgpt", "default")}
    verify(ctx, seen, jwt, acct, claude_cred, api_cred)
    try:
        log = (ctx.cfg.work_dir / "proxy.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        log = ""
    ctx.check("proxy log read", bool(log))
    ctx.check("no credential in the proxy log", not any(c in log for c in (jwt, acct, claude_cred, api_cred,
                                                                             INSTALL_ANT, INSTALL_OAI)))
    usage = ctx.wait_rows("SELECT * FROM cc_llm_usage WHERE created_at >= %s AND upstream_id='chatgpt'",
                          (ctx.db_t0,), min_rows=3)
    ctx.check("account calls record usage under the account upstream", len(usage) >= 3)
    ctx.check("all account usage is unpriced", bool(usage) and all(r.get("unpriced") is True for r in usage))
    ctx.proxy_alive()
