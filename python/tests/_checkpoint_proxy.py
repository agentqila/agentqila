"""One proxy "process" with the compile checkpoint, for the checkpoint isolation and no-content tests: a fresh
proxy/cc_proxy.py module over the fake upstream (proxy_session), either with its own checkpoint as configured from the
environment (local mode, file store) or in shared mode on a Postgres checkpoint (a scratch database) with the
identity set per request. The test suite runs the proxy without a database (CC_PROXY_NO_DB), so the shared-mode
checkpoint is opened here and given to the module's interceptor and record-once history exactly as the module does
at import when CC_PROXY_DSN is set."""
from __future__ import annotations

import json

import proxy_session as ps
from context_compiler.checkpoint import Checkpoint
from context_compiler.trace import TraceWriter


def set_load_deadline(cp: Checkpoint, seconds: float) -> None:
    """The shared store's read deadline (and its statement timeout) for this checkpoint."""
    cp._pg.load_deadline_s = seconds
    cp._pg._timeout_ms = max(1, int(seconds * 1000))


def identity(workspace: str, org: str = "org_default") -> dict:
    return {"org": org, "workspace": workspace, "principal": "pr_1", "role": "member", "credential_id": "tok_1",
            "chain": [], "unattributed": False, "project": None, "conversation": ""}


class Proc:
    """A proxy process: `send` posts one request (as `ident`, when set) and returns the forwarded body."""

    def __init__(self, name, monkeypatch, pg_dsn: str = "", key: str = "", load_deadline_s: float = 2.0):
        if pg_dsn:
            monkeypatch.setenv("CC_PROXY_CHECKPOINT", "0")  # the module's own stays off; the shared one is below
        self.mod = ps.load_proxy(name)
        self.sink = ps.Sink()
        self.ident = None
        if pg_dsn:
            cp = Checkpoint.open(store="postgres", dsn=pg_dsn, key=key)
            assert cp.enabled, cp.off_reason
            # These tests are about what is stored and used, not the read deadline (test_checkpoint_faults covers it):
            # a first read that opens a connection can take longer than 250 ms on a loaded host and would be a cold
            # start, which would make an isolation check pass for the wrong reason.
            set_load_deadline(cp, load_deadline_s)
            cc = self.mod.cc
            monkeypatch.setattr(self.mod, "CHECKPOINT", cp)
            monkeypatch.setattr(self.mod, "INSTALL_MODE", "shared")
            monkeypatch.setattr(cc, "_checkpoint", cp)
            monkeypatch.setattr(cc, "_reuse_base", cp.namespace)
            monkeypatch.setattr(cc, "_idle_scope", cc._fallback_base)
            monkeypatch.setattr(self.mod, "seen_history", self.mod.SeenHistory(enabled=True, checkpoint=cp))
        proc = self

        def identify(handler, trace, path):
            if proc.ident is None:
                return None, None
            self.mod._REQUEST_IDENTITY.value = proc.ident
            return dict(proc.ident), None
        monkeypatch.setattr(self.mod.CCProxyHandler, "_identify", identify)
        self.s = ps.start(self.mod, monkeypatch, TraceWriter(self.sink), cc=self.mod.cc)
        self.n = 0

    @property
    def checkpoint(self) -> Checkpoint:
        return self.mod.CHECKPOINT

    def send(self, payload, workspace=None, headers=None):
        if workspace is not None:
            self.ident = identity(workspace)
        status, _ = self.s.post(payload, headers=headers)
        assert status == 200
        self.n += 1
        assert self.s.settle(self.n)
        return ps.Upstream.bodies[-1]

    def steps(self, component="checkpoint"):
        rows = [dict(r) for r in self.sink.rows if component is None or r["component"] == component]
        for r in rows:
            if isinstance(r.get("detail"), str):
                r["detail"] = json.loads(r["detail"])
        return rows

    def status(self):
        code, raw = self.s.get("/__cc_status")
        assert code == 200
        return json.loads(raw)["checkpoint"]

    def stop(self) -> bool:
        self.s.close()
        return self.mod._shutdown_checkpoint() is True
