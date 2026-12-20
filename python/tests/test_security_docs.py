"""docs/security.md names every setting, flag, role and permission the security fixes added."""
from __future__ import annotations

from pathlib import Path

from context_compiler.dashboard.auth import Role

ROOT = Path(__file__).resolve().parents[2]
NAMES = [
    "CC_ADMIN_PASSWORD", "CC_SECRET_KEY", "CC_DASHBOARD_API_KEY", "CC_DASHBOARD_PUSH_TOKEN",
    "CC_DASHBOARD_CORS_ORIGINS", "CC_DASHBOARD_HOST", "CC_DASHBOARD_USERS_PATH", "CC_DASHBOARD_SECRET_PATH",
    "CC_DASHBOARD_ALLOWED_HOSTS", "CC_DASHBOARD_READ_ONLY", "CC_TOKEN_EXPIRY_HOURS", "CC_PROXY_HOST",
    "CC_PROXY_STORE_CONTENT", "CC_PROXY_DEBUG_LOG", "CC_PROXY_DEBUG_LOG_MAX_MB", "CC_VAULT_KEY", "CC_ENCRYPTION_KEY",
    "--reset-admin-password", "--redact-legacy-content", "cc_proxy_debug.log", "cc_proxy_debug.redacted.log",
    "/api/content/{packet_id}/restore", "CC_INSTALL_MODE", "X-CC-Scope", "org_wide_view", "scope_unavailable",
]


def _guide() -> str:
    return (ROOT / "docs" / "security.md").read_text(encoding="utf-8")


def test_the_guide_names_every_setting():
    text = _guide()
    assert [n for n in NAMES if n not in text] == []


def test_the_guide_names_every_role_and_permission():
    text = _guide()
    for role in Role.PERMISSIONS:
        assert f"`{role}`" in text, role
    for perm in Role.PERMISSIONS[Role.ADMIN]:
        assert f"`{perm}`" in text, perm


def test_the_readme_points_at_the_guide():
    assert "docs/security.md" in (ROOT / "README.md").read_text(encoding="utf-8")
