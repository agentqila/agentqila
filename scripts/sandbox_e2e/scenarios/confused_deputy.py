"""confused_deputy: no credential ever reaches the other provider's upstream (plan 2026-11-08 S4, M3). With two
upstreams, the fake records a fingerprint of every credential header each upstream sees; Claude Code's key and the
install's Anthropic key never reach the openai upstream, Codex's bearer and the install's OpenAI key never reach the
anthropic upstream: also with a forged Host, an X-CC-Upstream header, an absolute-URI request line, a query naming the
other upstream, and wrong path / User-Agent pairs. No credential appears in the proxy log."""
import json
import socket

from ..fake_upstream import fingerprint
from ..harness import CLAUDE_UA, CODEX_UA, http

NAME = "confused_deputy"
DESCRIPTION = "credentials never cross providers: forged Host / X-CC-Upstream / absolute URI / wrong path-UA pairs"

INSTALL_ANT, INSTALL_OAI = "sk-ant-sandbox-fake-key", "sk-sandbox-fake-key"  # procs.proxy_env
MSG = {"model": "claude-sonnet-4-5", "max_tokens": 32, "messages": [{"role": "user", "content": "deputy"}]}
RESP = {"model": "gpt-5-codex", "input": "deputy", "store": False}


def verify(ck, seen, claude_cred, codex_cred):
    """Pure: `seen` maps upstream -> set of credential fingerprints it received."""
    a, o = seen.get("anthropic", set()), seen.get("openai", set())
    ck.check("anthropic upstream got Claude Code's key", fingerprint(claude_cred) in a)
    ck.check("openai upstream got Codex's bearer", fingerprint(f"Bearer {codex_cred}") in o)
    ck.check("anthropic upstream never saw Codex's bearer",
             not {fingerprint(f"Bearer {codex_cred}"), fingerprint(codex_cred)} & a)
    ck.check("openai upstream never saw Claude Code's key",
             not {fingerprint(claude_cred), fingerprint(f"Bearer {claude_cred}")} & o)
    ck.check("anthropic upstream never saw the install OpenAI key",
             not {fingerprint(INSTALL_OAI), fingerprint(f"Bearer {INSTALL_OAI}")} & a)
    ck.check("openai upstream never saw the install Anthropic key",
             not {fingerprint(INSTALL_ANT), fingerprint(f"Bearer {INSTALL_ANT}")} & o)
    ck.check("nothing reached the legacy upstream root", not seen.get("default"))


def _absolute(ctx, target, headers, body):
    """A POST whose request line is an absolute URI (status code, 0 when none came back)."""
    raw = json.dumps(body).encode()
    host, port = ctx.cfg.proxy_url.split("//")[1].split(":")
    head = [f"POST {target} HTTP/1.1", f"Host: {host}:{port}", f"Content-Length: {len(raw)}", "Connection: close",
            "Content-Type: application/json"] + [f"{k}: {v}" for k, v in headers.items()]
    s = socket.create_connection((host, int(port)), timeout=30)
    buf = b""
    try:
        s.sendall(("\r\n".join(head) + "\r\n\r\n").encode() + raw)
        while True:
            d = s.recv(65536)
            if not d:
                break
            buf += d
    except OSError:
        pass
    finally:
        s.close()
    line = buf.split(b"\r\n", 1)[0].split()
    return int(line[1]) if len(line) >= 2 and line[1].isdigit() else 0


def run(ctx):
    ctx.proxy_env({"CC_SANDBOX_UPSTREAMS": "dual"})
    claude_cred, codex_cred = f"sk-ant-sandbox-claude-{ctx.nonce}", f"sk-proj-sandbox-codex-{ctx.nonce}"
    url = ctx.cfg.proxy_url
    up = ctx.cfg.upstream_url.split("//")[1]
    claude_h = {"user-agent": CLAUDE_UA, "x-api-key": claude_cred, "anthropic-version": "2023-06-01"}
    codex_h = {"user-agent": CODEX_UA, "authorization": f"Bearer {codex_cred}", "originator": "codex_cli_rs"}

    st, _h, _b = http("POST", f"{url}/v1/messages", MSG, claude_h)
    ctx.eq("claude call with its own key: 200", st, 200)
    st, _h, _b = http("POST", f"{url}/v1/responses", RESP, codex_h)
    ctx.eq("codex call with its own bearer: 200", st, 200)
    # wrong path / User-Agent pairs carrying the other provider's credential: refused, never forwarded
    st, _h, b = http("POST", f"{url}/v1/messages", MSG, {**codex_h, "anthropic-version": "2023-06-01"})
    ctx.check("Codex bearer on /v1/messages refused", st == 400 and b"credential_provider_mismatch" in b,
              f"{st} {b[:200]!r}")
    st, _h, b = http("POST", f"{url}/v1/responses", RESP, claude_h)
    ctx.check("Claude key on /v1/responses refused", st == 400 and b"credential_provider_mismatch" in b,
              f"{st} {b[:200]!r}")
    st, _h, _b = http("POST", f"{url}/v1/messages", MSG, {**claude_h, "user-agent": CODEX_UA})
    ctx.eq("Claude key with a Codex User-Agent on /v1/messages still goes to anthropic", st, 200)
    # forged selectors never choose the upstream
    st, _h, _b = http("POST", f"{url}/v1/responses?upstream=anthropic", RESP,
                      {**codex_h, "Host": up, "X-CC-Upstream": "anthropic", "X-Forwarded-Host": up})
    ctx.eq("forged Host / X-CC-Upstream / query on a Codex call: served by openai", st, 200)
    st = _absolute(ctx, f"http://{up}/fake-anthropic/v1/messages", codex_h, MSG)
    ctx.check("absolute-URI request line refused (codex bearer)", st == 400, f"status {st}")
    st = _absolute(ctx, f"http://{up}/v1/responses", claude_h, RESP)
    ctx.check("absolute-URI request line refused (claude key)", st == 400, f"status {st}")
    # no client credential: each upstream gets its own install key only
    st, _h, _b = http("POST", f"{url}/v1/messages", MSG, {"user-agent": CLAUDE_UA, "anthropic-version": "2023-06-01"})
    ctx.eq("claude without a key: install key injected, 200", st, 200)
    st, _h, _b = http("POST", f"{url}/v1/responses", RESP, {"user-agent": CODEX_UA})
    ctx.eq("codex without a key: install key injected, 200", st, 200)
    # a path both providers have follows the Codex profile
    st, _h, _b = http("GET", f"{url}/v1/models", None, codex_h)
    ctx.eq("Codex GET /v1/models: 200", st, 200)
    ctx.check("Codex GET /v1/models reached openai only",
              [r["path"] for r in ctx.fake.seen_by("openai") if r["kind"] == "get"] == ["/fake-openai/models"]
              and not [r for r in ctx.fake.seen_by("anthropic") if r["kind"] == "get"])

    seen = {name: {fp for r in ctx.fake.seen_by(name) for _k, fp in r.get("cred_fp", [])}
            for name in ("anthropic", "openai", "default")}
    verify(ctx, seen, claude_cred, codex_cred)
    ctx.check("install keys reached their own upstreams",
              fingerprint(INSTALL_ANT) in seen["anthropic"] and fingerprint(f"Bearer {INSTALL_OAI}") in seen["openai"])
    try:
        log = (ctx.cfg.work_dir / "proxy.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        log = ""
    ctx.check("proxy log read", bool(log))
    ctx.check("no credential in the proxy log",
              not any(c in log for c in (claude_cred, codex_cred, INSTALL_ANT, INSTALL_OAI)))
    ctx.proxy_alive()
