"""Embedded ingest facts that must reach the run row (embedded adapter gaps 2 and 3, 2026-11-19), on real PostgreSQL."""
import time

from _scratch_pg import requires_postgres
from test_runtime_api_pg import w, _scope, _sql, _upload  # noqa: F401 - `w` is the fixture
from context_compiler import runtime_api

pytestmark = requires_postgres


def _now():
    return int(time.time() * 1000)


def _run(w, run_id):
    uid = runtime_api.run_uuid(w.a, run_id)
    return _sql(w, "SELECT client, warned, blocked, requests FROM cc_runs WHERE run_id = %s::uuid", (uid,))


def _step(rid, component, action, run="run1"):
    return {"kind": "step", "request_id": rid, "ts": _now(), "component": component, "action": action, "run_id": run}


def test_client_label_survives_an_exec_event_that_created_the_run_first(w):
    exec_first = {"kind": "exec", "v": 1, "event_id": "e1", "run_id": "run1", "ts": _now(), "exec_id": "x1",
                  "type": "workflow", "phase": "started", "basis": "explicit", "label": "lab:x:y"}
    r = _upload(w, [exec_first])
    assert r.status_code == 200 and r.json()["accepted"] == 1, r.text
    assert _run(w, "run1")[0][0] == ""  # the run exists with no client yet
    r = _upload(w, [{"kind": "run_begin", "run_id": "run1", "ts": _now(), "client": "embedded-lab"}])
    assert r.status_code == 200 and r.json()["accepted"] == 1, r.text
    assert _run(w, "run1")[0][0] == "embedded-lab"
    # a later begin with another label does not rewrite a label that is set
    _upload(w, [{"kind": "run_begin", "run_id": "run1", "ts": _now(), "client": "other"}])
    assert _run(w, "run1")[0][0] == "embedded-lab"


def test_guard_steps_roll_up_into_the_run_row_once_per_request_and_action(w):
    batch = [_step("r1", "secret_guard", "blocked"), _step("r1", "secret_guard", "blocked"),
             _step("r1", "provider_policy", "blocked"), _step("r2", "secret_guard", "warned"),
             _step("r3", "secret_guard", "passed"),
             _step("r4", "tool_decisions", "warned"),  # observe-only: not a safety warning
             _step("r5", "runaway_guard", "blocked")]  # the rule guard's own: counted in guard events, not here
    r = _upload(w, batch)
    assert r.status_code == 200 and r.json()["accepted"] == len(batch), r.text
    client, warned, blocked, requests = _run(w, "run1")[0]
    # distinct (request, action) over safety components, as the proxy's run_delta counts: r1 blocked (three steps),
    # r2 warned; r4 is observe-only, r5 the rule guard's, r3 passed
    assert (warned, blocked, requests) == (1, 1, 0)
