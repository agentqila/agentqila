"""The four former `role == "admin"` comparisons ask the core (permissions.org_admin -> action `users`, the Manage
ceiling only admin holds). Built-in roles behave exactly as before; an unknown role is denied."""
from __future__ import annotations

import pytest

from context_compiler import alert_jobs, monitoring_scope
from context_compiler.dashboard import permissions

ROLES = [("admin", True), ("operator", False), ("viewer", False), ("pusher", False), ("custodian", False),
         ("", False), ("root", False), ("ADMIN", False)]


@pytest.mark.parametrize("role,expected", ROLES)
def test_org_admin_comes_from_the_core(role, expected):
    assert permissions.org_admin(role) is expected


class _NoDb:
    def execute(self, *a, **k):
        raise AssertionError("no query expected")


@pytest.mark.parametrize("role,expected", ROLES)
def test_alert_may_act_org_admin_only_without_department_admin(role, expected):
    row = {"scope_kind": "org", "scope_id": "o"}
    assert alert_jobs.may_act({}, row, role, [], _NoDb()) is expected


@pytest.mark.parametrize("role,expected", ROLES)
def test_monitoring_fallback_org_scope_for_admin_only(role, expected):
    got = monitoring_scope._fallback(_NoDb(), "", role)
    assert (got["kind"] == "org") is expected
    if not expected:
        assert got["kind"] == "none"
