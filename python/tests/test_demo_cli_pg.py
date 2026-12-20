"""`cc demo` on a scratch stack (embedded mode): the real pipeline end to end, labelled scripted provider, figures read back from
dashboard rows, no secret in the output. The proxy and hybrid demos are covered by the parity test's stack (same code path) and
were run by hand; they need proxy/cc_proxy.py."""
import os
import re
from types import SimpleNamespace

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres

pytestmark = requires_postgres
pytest.importorskip("anthropic")

from context_compiler import demo_cli  # noqa: E402


def _args(**kw):
    base = dict(embedded=True, proxy=False, hybrid=False, live=False, dsn=POSTGRES_DSN, no_open=True, no_wait=True, json=True)
    base.update(kw)
    return SimpleNamespace(**base)


def test_embedded_demo_runs_the_real_pipeline_and_labels_its_stand_in(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    lines = []
    assert demo_cli.run(_args(), lines.append) == 0
    text = "\n".join(lines)
    header = next(ln for ln in text.splitlines() if ln.startswith("AgentQila demo"))
    assert "scripted provider" in header  # the provider stand-in is named in the header
    assert "before (same requests, straight to the provider)" in text
    m = re.search(r"before \(same requests, straight to the provider\): (\d+)", text)
    a = re.search(r"after  \(total\):\s+(\d+)", text)
    assert m and a and int(a.group(1)) < int(m.group(1))  # measured, and smaller
    assert "path=embedded" in text and "blocked=1" in text  # a guard rule fired on the secret-shaped string
    assert "planner" in text and "summarizer" in text and "source=embedded" in text
    assert demo_cli.FAKE_KEY not in text and "client_secret" not in text.lower()
    assert "password" in text and re.search(r"signin\.txt", text)  # the sign-in is a file path, never the password itself
    assert not os.environ.get("CC_METRICS_DSN")


def test_live_without_a_key_is_refused_before_anything_starts(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    lines = []
    assert demo_cli.run(_args(live=True), lines.append) == 2
    assert "ANTHROPIC_API_KEY" in lines[0]
