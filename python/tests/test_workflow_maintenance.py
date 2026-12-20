"""Expiry runs in application background context, never under a tenant request."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from context_compiler import workflow_maintenance as maintenance


def test_background_expiry_uses_transaction_and_bounded_batch(monkeypatch):
    calls = []
    class Connection:
        def execute(self, statement):
            calls.append(statement)
        @contextmanager
        def transaction(self):
            calls.append("begin")
            yield
            calls.append("commit")
    conn = Connection()
    class Pool:
        @contextmanager
        def connection(self):
            yield conn
    def purge(actual, *, limit):
        assert actual is conn and limit == 17
        calls.append("purge")
        return {"artifacts": 17}
    monkeypatch.setattr(maintenance.workflow_store, "purge_expired", purge)
    monkeypatch.setattr(maintenance.scope, "current_scope", lambda: None)
    assert maintenance.sweep(SimpleNamespace(_pool=Pool()), 17) == {"artifacts": 17}
    assert calls[0] == "begin" and calls[-2:] == ["purge", "commit"]
    assert any("statement_timeout" in c for c in calls)


def test_request_context_refused_and_read_only_does_not_touch_pool(monkeypatch):
    monkeypatch.setattr(maintenance.scope, "current_scope", lambda: {"workspace": "foreign"})
    with pytest.raises(RuntimeError, match="request_context_refused"):
        maintenance.sweep(None)
    monkeypatch.setattr(maintenance.scope, "current_scope", lambda: None)
    assert maintenance.sweep(SimpleNamespace(read_only=True)) == {}
    assert maintenance.sweep(None) == {}


def test_scheduler_starts_in_clean_context_and_stops(monkeypatch):
    import asyncio
    from contextvars import ContextVar
    caller_scope = ContextVar("test_workflow_scope", default=None)
    seen = []
    handlers = {}
    class App:
        def on_event(self, name):
            def register(handler):
                handlers[name] = handler
                return handler
            return register
    monkeypatch.setenv("CC_WORKFLOW_EXPIRY_INTERVAL_S", "1")
    def sweep(db):
        seen.append((db, caller_scope.get()))
    monkeypatch.setattr(maintenance, "sweep", sweep)
    maintenance.register(App(), lambda: "owned-db")
    async def exercise():
        token = caller_scope.set("authenticated-tenant")
        try:
            await handlers["startup"]()
            for _ in range(100):
                if seen:
                    break
                await asyncio.sleep(0.02)
            assert seen == [("owned-db", None)]
            await handlers["shutdown"]()
            assert caller_scope.get() == "authenticated-tenant"
        finally:
            caller_scope.reset(token)
    asyncio.run(exercise())
