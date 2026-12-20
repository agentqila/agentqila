"""cloud_copilot_webhook: the Copilot Studio external threat-detection endpoint, with the request shape quoted from
Microsoft's developer page. The verdict source is a stand-in with the real `tool_call` signature."""
import contextlib
import io
import json

import pytest

from context_compiler import cloud_copilot_webhook as cw
from context_compiler.embedded import Refused, ToolVerdict

BODY = {"plannerContext": {"userMessage": "Send an email to the customer secret-text"},
        "toolDefinition": {"id": "tool-123", "type": "PrebuiltToolDefinition", "name": "Send email", "description": "d"},
        "inputValues": {"to": "a@b.c"},
        "conversationMetadata": {"agent": {"id": "a", "tenantId": "t", "environmentId": "e", "isPublished": True},
                                 "conversationId": "conv-id"}}


class Rt:
    def __init__(self, allow=True, refuse=None):
        self.allow, self.refuse, self.asked, self.convs = allow, refuse, [], []

    def conversation_id(self, framework, thread):
        assert framework == "copilotstudio"
        return "fw" + thread

    def acting_as(self, conversation=None):
        self.convs.append(conversation)
        return contextlib.nullcontext()

    def tool_call(self, name, **kw):
        self.asked.append(name)
        if self.refuse:
            raise self.refuse
        return ToolVerdict(self.allow, "grant" if self.allow else "no_grant",
                           "allowed" if self.allow else "withheld", "r")


def call(app, path, body=None, method="POST", auth="Bearer good"):
    raw = json.dumps(body).encode() if body is not None else b""
    seen = {}
    env = {"PATH_INFO": path, "REQUEST_METHOD": method, "CONTENT_LENGTH": str(len(raw)),
           "wsgi.input": io.BytesIO(raw), "HTTP_AUTHORIZATION": auth}
    out = b"".join(app(env, lambda s, h: seen.update(status=int(s.split()[0]))))
    return seen["status"], json.loads(out)


def verify(h):
    return h == "Bearer good"


def test_validate_answers_ok():
    assert call(cw.make_app(Rt(), verify), "/api/x/validate") == (200, {"isSuccessful": True, "status": "OK"})


def test_allowed_and_blocked_tool():
    rt = Rt()
    assert call(cw.make_app(rt, verify), "/analyze-tool-execution", BODY) == (200, {"blockAction": False})
    assert rt.asked == ["Send email"] and rt.convs == ["fwconv-id"]
    assert call(cw.make_app(Rt(allow=False), verify), "/analyze-tool-execution", BODY) == \
        (200, {"blockAction": True, "reason": "no_grant"})


def test_no_verdict_blocks():
    status, body = call(cw.make_app(Rt(refuse=Refused("policy_unavailable")), verify), "/analyze-tool-execution", BODY)
    assert status == 200 and body == {"blockAction": True, "reason": "policy_unavailable"}
    assert call(cw.make_app(None, verify), "/analyze-tool-execution", BODY)[1]["blockAction"] is True


def test_unauthenticated_is_refused_before_anything_is_read():
    rt = Rt()
    status, body = call(cw.make_app(rt, verify), "/analyze-tool-execution", BODY, auth="Bearer bad")
    assert status == 401 and body["errorCode"] == 2003 and rt.asked == []

    def boom(h):
        raise RuntimeError("x")
    assert call(cw.make_app(rt, boom), "/validate")[0] == 401


def test_a_verifier_is_required():
    with pytest.raises(TypeError):
        cw.make_app(Rt(), None)


def test_bad_requests_use_the_documented_error_shape():
    app = cw.make_app(Rt(), verify)
    assert call(app, "/analyze-tool-execution", {"inputValues": {}}) == \
        (400, {"errorCode": 4001, "message": "Missing required field: toolDefinition", "httpStatus": 400})
    assert call(app, "/analyze-tool-execution", [1])[0] == 400
    assert call(app, "/nope")[0] == 404
    assert call(app, "/validate", method="GET")[0] == 405


def test_message_text_and_inputs_are_never_logged(caplog):
    caplog.set_level("DEBUG")
    call(cw.make_app(Rt(refuse=Refused("policy_unavailable")), verify), "/analyze-tool-execution", BODY)
    assert "secret-text" not in caplog.text and "a@b.c" not in caplog.text


def test_entra_verifier_needs_an_allow_list_and_refuses_junk():
    with pytest.raises(ValueError):
        cw.entra_verifier("t", "aud", [])
    v = cw.entra_verifier("t", "aud", ["app1"], fetch_json=lambda u: {"keys": []})
    assert v("") is False and v("Basic x") is False and v("Bearer a.b.c") is False

    def down(u):
        raise OSError()
    assert cw.entra_verifier("t", "aud", ["app1"], fetch_json=down)("Bearer a.b.c") is False


def test_entra_verifier_accepts_a_signed_token_from_an_allowed_app_only():
    pytest.importorskip("cryptography")
    from mock_oidc import MockOIDC
    with MockOIDC() as m:
        m.aud = "api://cc"
        m.claims = {**m.claims, "azp": "app1"}
        tok = "Bearer " + m.id_token("n")

        def mk(aud, apps):
            return cw.entra_verifier("t", aud, apps, fetch_json=lambda u: m.jwks(), issuers=(m.issuer,))
        assert mk("api://cc", ["app1"])(tok) is True
        assert mk("api://cc", ["other"])(tok) is False
        assert mk("api://wrong", ["app1"])(tok) is False
        m.tamper = True
        assert mk("api://cc", ["app1"])("Bearer " + m.id_token("n")) is False
