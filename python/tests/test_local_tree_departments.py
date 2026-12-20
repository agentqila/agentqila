"""Local mode: a workspace tagged to a department sits under that department, named, and the department counts it."""
from context_compiler import view_scopes_api


class _Res:
    def __init__(self, rows): self._r = rows
    def fetchall(self): return self._r


class _Conn:
    def execute(self, sql, params=None):
        if "FROM cc_departments" in sql:
            return _Res([("dept_g", "General")])
        return _Res([("ws_a", "Alpha", "dept_g"), ("ws_b", "Beta", "")])
    def rollback(self): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False


class _Pool:
    def connection(self): return _Conn()


class _Db:
    _pool = _Pool()


class _Guard:
    _mode = "local"


def test_local_facts_carry_named_departments_with_their_workspaces():
    f = view_scopes_api._facts(_Guard(), {"role": "admin"}, lambda: _Db())
    assert f["departments"] == [{"id": "dept_g", "name": "General", "metrics": True, "workspaces": ["ws_a"]}]
    assert [w["department_id"] for w in f["workspaces"]] == ["dept_g", ""]
