"""Entry point of the proxy subprocess the restart measure runs (restart_harness.py): the real proxy/cc_proxy.py and
its own main(), with two additions the measure needs and a test install cannot give it otherwise.

- The trace (CC_PROXY_NO_DB has no trace writer): the request's trace rows are appended to `--trace` (JSON lines),
  so the measure reads each request's `checkpoint` and `cache_check` steps.
- `--pg DSN --workspace WS` (shared mode): the identity of every request is `WS` (the identity store needs the
  dashboard's database and tokens, out of scope for the measure) and, with `--checkpoint 1`, the compile checkpoint is
  the Postgres one on DSN with the proxy's real limits (the 250 ms read deadline, background prewarm), wired exactly as
  the module wires it at import when CC_PROXY_DSN is set. The module's own checkpoint is off (CC_PROXY_CHECKPOINT=0).

Usage: python _restart_proxy_main.py --trace PATH [--pg DSN --workspace WS --checkpoint 0|1]
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DEMO = ROOT / "proxy"
for p in (str(ROOT / "python"), str(DEMO)):
    if p not in sys.path:
        sys.path.insert(0, p)


class JsonlSink:
    """TraceWriter sink: trace rows as JSON lines (one line per request); everything else is dropped."""

    def __init__(self, path: str):
        self._f = open(path, "a", encoding="utf-8")
        self._lock = threading.Lock()

    def emit_trace_steps(self, rows):
        line = json.dumps([{k: r.get(k) for k in ("request_id", "conversation_id", "component", "action",
                                                   "decision", "detail")} for r in rows], default=str)
        with self._lock:
            self._f.write(line + "\n")
            self._f.flush()

    def __getattr__(self, name):
        if name.startswith("emit_"):
            return lambda *a, **k: None
        raise AttributeError(name)


def identity(workspace: str) -> dict:
    return {"org": "org_default", "workspace": workspace, "principal": "pr_measure", "role": "member",
            "credential_id": "tok_measure", "chain": [], "unattributed": False, "project": None, "conversation": ""}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trace", required=True)
    ap.add_argument("--pg", default="")
    ap.add_argument("--workspace", default="")
    ap.add_argument("--checkpoint", default="1")
    # C3 R3 SO16: "1" makes the checkpoint's auto sync see more than one live proxy (the replicas test has no
    # shared tick); default: the module's probe (the tick's live count).
    ap.add_argument("--sync-live", default="")
    a = ap.parse_args(argv)

    spec = importlib.util.spec_from_file_location("cc_proxy", DEMO / "cc_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["cc_proxy"] = mod
    spec.loader.exec_module(mod)

    from context_compiler.trace import TraceWriter
    mod.trace_writer = TraceWriter(JsonlSink(a.trace))

    if a.pg:
        ident = identity(a.workspace)

        def _identify(handler, trace, path):
            mod._REQUEST_IDENTITY.value = ident
            return dict(ident), None
        mod.CCProxyHandler._identify = _identify
        if a.checkpoint == "1":
            from context_compiler.checkpoint import Checkpoint
            cp = Checkpoint.open(store="postgres", dsn=a.pg)  # CC_CHECKPOINT_KEY from the environment
            if not cp.enabled:
                sys.exit(f"shared checkpoint off: {cp.off_reason}")
            cc = mod.cc
            cp.sync_live = (lambda: True) if a.sync_live == "1" else (lambda: mod._multi_replica())
            mod.CHECKPOINT = cp
            cc._checkpoint = cp
            cc._reuse_base = cp.namespace
            cc._idle_scope = cc._fallback_base
            mod.seen_history = mod.SeenHistory(enabled=mod.seen_history.enabled, checkpoint=cp)
    mod.main()


if __name__ == "__main__":
    main()
