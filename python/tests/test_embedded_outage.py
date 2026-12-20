"""A control plane that goes away after start-up: `Runtime.set_outage_policy("block" | "allow")` (autowire: CC_AUTOWIRE_ON_OUTAGE).
`block` is the guarantee (refused `policy_unavailable`); `allow` lets MODEL calls through ungoverned, counted and logged, and
resumes by itself; tool checks and definite refusals never degrade. Against the fake control plane; bundles are signed and
verified by the real Rust core."""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_embedded_runtime import BODY, HEADERS, PATH, REPLY, cp, clock, make, one_call  # noqa: E402,F401 - shared harness

from context_compiler import embedded  # noqa: E402
from context_compiler.embedded import DegradedCall, Refused  # noqa: E402


def expired_outage(cp, clock, mode):
    rt = make(cp, clock)
    rt.set_outage_policy(mode)
    one_call(rt)  # a governed call: a bundle is held
    cp.down = True
    clock.mono += 400  # past the bundle's life (<= 300 s)
    return rt


def test_the_default_policy_of_a_runtime_is_block(cp, clock):
    rt = make(cp, clock)
    assert rt.outage_policy() == "block" and rt.status()["outage_policy"] == "block"
    with pytest.raises(ValueError):
        rt.set_outage_policy("maybe")


def test_block_refuses_after_the_bundle_expires_and_counts_nothing_as_degraded(cp, clock):
    rt = expired_outage(cp, clock, "block")
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "policy_unavailable"
    assert rt.status()["degraded"]["calls"] == 0


def test_allow_sends_the_request_untouched_and_hands_the_reply_back_untouched(cp, clock, caplog):
    rt = expired_outage(cp, clock, "allow")
    with caplog.at_level(logging.WARNING):
        call = rt.begin(PATH, HEADERS, BODY)
    assert isinstance(call, DegradedCall) and call.degraded is True
    assert call.body == BODY.encode() and call.wait_ms == 0  # no compression, no throttle
    assert call.reply(200, REPLY) == {"ok": True, "body": None, "refuse": None}  # the client keeps the provider's bytes
    assert call.event("{}", "message_start") == [{"event": "message_start", "data": "{}"}] and call.finish() == []
    assert call.close()["records"] == [] and call.close() is call.close()
    d = rt.status()["degraded"]
    assert d["calls"] == 1 and d["episodes"] == 1 and d["pending"] == 1 and d["since"] is not None
    assert any("UNGOVERNED" in r.getMessage() for r in caplog.records)  # said once, loudly


def test_allow_does_not_hammer_a_down_control_plane_on_every_call(cp, clock):
    rt = expired_outage(cp, clock, "allow")
    rt.begin(PATH, HEADERS, BODY)
    fetches = cp.calls["/api/runtime/policy"]
    for _ in range(5):
        rt.begin(PATH, HEADERS, BODY)  # inside the retry gap: no fetch, no wait
    assert cp.calls["/api/runtime/policy"] == fetches
    clock.mono += embedded.OUTAGE_RETRY_S + 1
    rt.begin(PATH, HEADERS, BODY)
    assert cp.calls["/api/runtime/policy"] > fetches  # one more try after the gap
    assert rt.status()["degraded"]["calls"] == 7 and rt.status()["degraded"]["episodes"] == 1


def test_governed_calls_resume_when_the_control_plane_answers_and_the_episode_is_closed(cp, clock, caplog):
    rt = expired_outage(cp, clock, "allow")
    rt.begin(PATH, HEADERS, BODY)
    rt.begin(PATH, HEADERS, BODY)
    cp.down = False
    clock.mono += embedded.OUTAGE_RETRY_S + 1
    with caplog.at_level(logging.WARNING):
        call = one_call(rt)
    assert not isinstance(call, DegradedCall) and call.body != b""  # a governed call again
    d = rt.status()["degraded"]
    assert d["calls"] == 2 and d["pending"] == 0 and d["since"] is None and d["recovered"] == 1
    assert any("answers again" in r.getMessage() and "2 call(s)" in r.getMessage() for r in caplog.records)
    marks = [r for _, r in list(rt._usage) + list(rt._telemetry)
             if r.get("kind") == "exec" and r.get("label") == "degraded:control_plane_outage"]
    assert len(marks) == 1 and marks[0]["run_id"]  # recorded although no run was in scope
    cp.down = True
    clock.mono += 400
    rt.begin(PATH, HEADERS, BODY)  # a second outage is a second episode
    assert rt.status()["degraded"]["episodes"] == 2


def test_a_valid_bundle_is_still_governed_in_allow_mode(cp, clock):
    rt = make(cp, clock)
    rt.set_outage_policy("allow")
    one_call(rt)
    cp.down = True
    clock.mono += 60  # inside the bundle's life: the held policy decides, nothing degrades
    assert not isinstance(one_call(rt), DegradedCall) and rt.status()["degraded"]["calls"] == 0


def test_a_definite_refusal_blocks_even_in_allow_mode(cp, clock):
    rt = make(cp, clock)
    rt.set_outage_policy("allow")
    cp.broken["/api/runtime/policy"] = 403  # the control plane ANSWERS: the credential or workspace is refused
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert e.value.definite and rt.status()["degraded"]["calls"] == 0


def test_tool_checks_never_degrade(cp, clock):
    rt = expired_outage(cp, clock, "allow")
    with pytest.raises(Refused) as e:
        rt.tool_call("some_tool")  # a tool that cannot be checked does not run
    assert e.value.code == "policy_unavailable"


def test_a_closed_runtime_blocks_even_in_allow_mode(cp, clock):
    rt = make(cp, clock)
    rt.set_outage_policy("allow")
    one_call(rt)
    rt.close()
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "policy_unavailable"


def test_allow_mode_survives_a_body_that_is_not_bytes_by_refusing_it(cp, clock):
    rt = expired_outage(cp, clock, "allow")
    with pytest.raises(Refused):
        rt.begin(PATH, HEADERS, {"not": "bytes"})
