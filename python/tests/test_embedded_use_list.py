"""The application use list in the embedded SDK (context_compiler.embedded) against the fake control plane: the signed
bundle carries the list, the Rust core decides each tool check on the host (no decision logic in the SDK), the agent
narrowing follows `agent=` / the one connected agent, observe records would-deny, and a fresh bundle's configuration
generation reaches presence."""
from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_control_plane import FakeControlPlane  # noqa: E402

from context_compiler.embedded import Runtime  # noqa: E402


def digest(ws: str, gid: str) -> str:
    """The bundle's salted digest (cc_embed::bundle::tool_digest), to write a test bundle by hand."""
    return hashlib.sha256(b"cc-embed/tool/v1\0" + ws.encode() + b"\0" + gid.encode()).hexdigest()[:32]


def use_list(mode: str, agents=None, **kw) -> dict:
    return {"v": 1, "application": "app_1", "mode": mode, "version": 3, "grants_version": 5, "config_version": 7,
            "facts_unavailable": False, "granted": sorted([digest("ws_fin", "tool:zz_granted")]),
            "agents": agents or {}, **kw}


class Clock:
    mono, wall = 10_000.0, time.time()

    def m(self):
        return self.mono

    def w(self):
        return self.wall


def runtime(cp) -> Runtime:
    return Runtime(cp.url, cp.token(), "ws_fin", transport=cp, clock=Clock().m, wall=Clock().w, background=False)


@pytest.fixture
def cp():
    return FakeControlPlane()


def _baseline(cp, *keys):
    rt = runtime(cp)
    out = {k: rt.tool_call(k).allowed for k in keys}
    rt.close()
    return out


def test_enforce_withholds_off_list_tools_and_narrows_by_agent(cp):
    base = _baseline(cp, "zz_granted", "zz_other")
    assert base == {"zz_granted": True, "zz_other": True}  # the world bundle allows unregistered tools
    cp.bundle_body = {"use_list": use_list("enforce", agents={"bot": []})}
    rt = runtime(cp)
    assert rt.tool_call("zz_granted").allowed
    v = rt.tool_call("zz_other")
    assert (v.allowed, v.code) == (False, "not_in_use_list")
    v = rt.tool_call("zz_granted", agent="bot")
    assert (v.allowed, v.code) == (False, "agent_narrowed")
    assert rt.tool_call("zz_granted", agent="unnarrowed").allowed
    with pytest.raises(TypeError):
        rt.tool_call("zz_granted", agent=3)
    rt.close()


def test_observe_keeps_the_verdict_and_records_would_deny(cp):
    cp.bundle_body = {"use_list": use_list("observe")}
    rt = runtime(cp)
    v = rt.tool_call("zz_other")
    assert v.allowed and v.outcome == "allowed"
    recs = [r for _, r in list(rt._telemetry) + list(rt._usage) if r.get("kind") == "tool_decision"]
    assert recs and recs[-1]["would_deny"] == "not_in_use_list"
    rt.close()


def test_the_one_connected_agent_is_the_default_and_presence_takes_the_bundle_generation(cp):
    cp.bundle_body = {"use_list": use_list("enforce", agents={"bot": []})}
    rt = runtime(cp)
    rt._presence["bot"] = {"config_version": 6, "workspace_config_version": 1, "sequence": 0, "next": 99}
    assert rt._default_agent() == "bot"
    v = rt.tool_call("zz_granted")  # decided for "bot": narrowed to nothing
    assert (v.allowed, v.code) == (False, "agent_narrowed")
    assert rt._presence["bot"]["config_version"] == 7 and rt._presence["bot"]["next"] == 0
    rt._presence["writer"] = {"config_version": 7, "workspace_config_version": 1, "sequence": 0, "next": 99}
    assert rt._default_agent() is None  # two named agents: pass agent= per call
    assert rt.tool_call("zz_granted").allowed
    rt.close()


def test_a_bundle_with_a_widening_agent_is_refused(cp):
    cp.bundle_body = {"use_list": use_list("enforce", agents={"bot": [digest("ws_fin", "tool:zz_other")]})}
    rt = runtime(cp)
    from context_compiler.embedded import Refused
    with pytest.raises(Refused) as e:
        rt.tool_call("zz_granted")
    assert e.value.code == "invalid_bundle"
    rt.close()


def test_several_agents_require_the_agent_and_the_policy_request_names_the_capability(cp):
    cp.bundle_body = {"use_list": use_list("enforce", require_agent=True)}
    rt = runtime(cp)
    v = rt.tool_call("zz_granted")
    assert (v.allowed, v.code) == (False, "agent_required")
    assert rt.tool_call("zz_granted", agent="writer").allowed
    caps = [h.get("x-cc-sdk-caps") for _, path, h in cp.log if path == "/api/runtime/policy"]
    assert caps and all(c == "use_list" for c in caps)
    rt.close()
