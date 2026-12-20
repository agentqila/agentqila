"""_core.AttachmentObserver: bytes in, content-free JSON out; never raises on a request body."""
import base64
import json
import struct

import pytest

from context_compiler import _core


def _png(w, h):
    return b"\x89PNG\r\n\x1a\n\0\0\0\x0dIHDR" + struct.pack(">II", w, h) + bytes(9)


def _body(*blocks):
    return json.dumps({"model": "claude-opus-4-6", "messages": [{"role": "user", "content": list(blocks)}]}).encode()


def test_a_request_report_is_json_with_rows_summary_and_decision():
    o = _core.AttachmentObserver(b"\x01" * 32)
    img = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                       "data": base64.b64encode(_png(1920, 1080)).decode()}}
    r = json.loads(o.observe_request(_body(img), "anthropic", "anthropic", "claude-opus-4-6", "local", ""))
    assert r["rows"][0]["est_tokens"] == 1560 and r["summary"]["occurrences"] == 1
    assert r["decision"].startswith("1 attachment(s): 1 image")
    assert json.loads(o.stats())["inclusions"] == 1


@pytest.mark.parametrize("body", [b"", b"\xff\xfe", b"[1,2", b'{"messages": 7, "image": 1}', b"x" * 10000])
def test_garbage_never_raises(body):
    o = _core.AttachmentObserver(b"\x01" * 32)
    r = json.loads(o.observe_request(body, "anthropic", "anthropic", "", "local", ""))
    assert r["rows"] == []


def test_the_secret_must_be_32_bytes_and_scopes_are_keyed():
    with pytest.raises(ValueError, match="32 bytes"):
        _core.AttachmentObserver(b"short")
    a, b = _core.AttachmentObserver(b"\x01" * 32), _core.AttachmentObserver(b"\x02" * 32)
    s = a.account_scope("anthropic", "sk-ant-secret")
    assert s == a.account_scope("anthropic", "sk-ant-secret") != b.account_scope("anthropic", "sk-ant-secret")
    assert len(s) == 32 and "sk-ant" not in s


def test_the_capability_registry_is_exposed_with_version_and_digest():
    o = _core.AttachmentObserver(b"\x01" * 32)
    c = json.loads(o.capabilities())
    assert c["version"] == "2026-10-17.1" and len(c["digest"]) == 16 and c["retrieved"] == "2026-10-17"
    assert json.loads(_core.attach_capabilities())["schema"] == "cc.attach.capabilities/1"
