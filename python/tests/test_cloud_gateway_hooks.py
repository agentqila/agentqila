"""cloud_gateway_hooks: the AgentCore Gateway REQUEST interceptor, against the payload shapes quoted from the AWS docs.
The verdict source is a stand-in with the real `tool_call` signature; the decision itself is the Rust core's."""
from context_compiler import cloud_gateway_hooks as gh
from context_compiler.embedded import Refused, ToolVerdict


class Rt:
    def __init__(self, allow=(), refuse=None):
        self.allow, self.refuse, self.asked = set(allow), refuse, []

    def tool_call(self, name, *, server=None):
        self.asked.append((name, server))
        if self.refuse:
            raise self.refuse
        ok = (server, name) in self.allow
        return ToolVerdict(ok, "grant" if ok else "no_grant", "allowed" if ok else "withheld", "r1")


def ev(method="tools/call", name="crm___lookup", rid=7, headers=None):
    req = {"path": "/mcp", "httpMethod": "POST",
           "body": {"jsonrpc": "2.0", "id": rid, "method": method, "params": {"name": name, "arguments": {"q": "x"}}}}
    if headers:
        req["headers"] = headers
    return {"interceptorInputVersion": "1.0", "mcp": {"rawGatewayRequest": {"body": "..."}, "gatewayRequest": req}}


def text_of(out):
    return out["mcp"]["transformedGatewayResponse"]["body"]["result"]["content"][0]["text"]


def test_allowed_tool_passes_through_and_the_name_is_split():
    rt = Rt(allow={("crm", "lookup")})
    out = gh.decide(rt, ev(headers={"Authorization": "Bearer x"}))
    assert rt.asked == [("lookup", "crm")]
    assert out["interceptorOutputVersion"] == "1.0"
    fwd = out["mcp"]["transformedGatewayRequest"]
    assert fwd["body"]["params"]["name"] == "crm___lookup" and "transformedGatewayResponse" not in out["mcp"]


def test_withheld_tool_is_answered_by_the_gateway_as_an_mcp_tool_error():
    out = gh.decide(Rt(), ev())
    resp = out["mcp"]["transformedGatewayResponse"]
    assert resp["statusCode"] == 200 and resp["body"]["id"] == 7 and resp["body"]["jsonrpc"] == "2.0"
    assert resp["body"]["result"]["isError"] is True
    assert "no_grant" in text_of(out)
    assert "transformedGatewayRequest" not in out["mcp"]


def test_no_verdict_means_the_tool_does_not_run():
    assert "policy_unavailable" in text_of(gh.decide(Rt(refuse=Refused("policy_unavailable")), ev()))


def test_other_methods_pass_through_without_asking():
    rt = Rt()
    out = gh.decide(rt, ev(method="tools/list"))
    assert rt.asked == [] and "transformedGatewayRequest" in out["mcp"]


def test_no_separator_decides_the_name_as_given():
    rt = Rt(allow={(None, "crm___lookup")})
    assert "transformedGatewayRequest" in gh.decide(rt, ev(), server_separator=None)["mcp"]


def test_unconfigured_deployment_is_closed_not_open():
    assert "cc_not_configured" in text_of(gh.decide(None, ev()))
    assert "transformedGatewayRequest" in gh.decide(None, ev(), local_ok=True)["mcp"]


def test_http_targets_and_garbage_are_passed_through_untouched():
    assert gh.decide(Rt(), {"interceptorInputVersion": "1.0", "http": {"gatewayRequest": {}}}) == \
        {"interceptorOutputVersion": "1.0", "http": {}}
    assert gh.decide(Rt(), {})["interceptorOutputVersion"] == "1.0"
    assert "invalid_tool" in text_of(gh.decide(Rt(), ev(name="")))


def test_handler_builds_the_runtime_once_from_env(monkeypatch):
    built = []
    import context_compiler.embedded as emb
    monkeypatch.setattr(emb.Runtime, "from_env",
                        classmethod(lambda cls, *a, **k: built.append(1) or Rt(allow={("crm", "lookup")})))
    h = gh.request_interceptor()
    h(ev(), None)
    h(ev(), None)
    assert built == [1]
