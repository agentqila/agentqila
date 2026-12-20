"""Multi-tenant SaaS — tenant isolation for AgentQila.

Each tenant gets:
- Isolated data (spans, telemetry, content keyed by tenant_id)
- Separate encryption keys
- Configurable compression settings
- Usage quotas and billing tracking
"""
from __future__ import annotations
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class Tenant:
    tenant_id: str
    name: str
    api_key: str
    encryption_key: str = ""
    level: str = "O2"
    max_tokens_per_month: int = 10_000_000
    tokens_used: int = 0
    created_at: float = field(default_factory=time.time)
    active: bool = True
    settings: Dict[str, Any] = field(default_factory=dict)
    region: str = "us-east-1"


class TenantManager:
    """Manages tenant lifecycle, isolation, and quotas."""

    def __init__(self):
        self._tenants: Dict[str, Tenant] = {}
        self._api_key_map: Dict[str, str] = {}  # api_key -> tenant_id
        self._lock = threading.Lock()

    def create_tenant(self, name: str, level: str = "O2",
                      max_tokens: int = 10_000_000, region: str = "us-east-1") -> Tenant:
        tenant_id = f"tenant_{secrets.token_hex(8)}"
        api_key = f"cc_{secrets.token_hex(24)}"
        encryption_key = secrets.token_hex(32)
        tenant = Tenant(
            tenant_id=tenant_id, name=name, api_key=api_key,
            encryption_key=encryption_key, level=level,
            max_tokens_per_month=max_tokens, region=region,
        )
        with self._lock:
            self._tenants[tenant_id] = tenant
            self._api_key_map[api_key] = tenant_id
        return tenant

    def get_tenant(self, tenant_id: str) -> Optional[Tenant]:
        return self._tenants.get(tenant_id)

    def get_by_api_key(self, api_key: str) -> Optional[Tenant]:
        tid = self._api_key_map.get(api_key)
        return self._tenants.get(tid) if tid else None

    def record_usage(self, tenant_id: str, tokens: int) -> bool:
        tenant = self._tenants.get(tenant_id)
        if not tenant or not tenant.active:
            return False
        tenant.tokens_used += tokens
        if tenant.tokens_used > tenant.max_tokens_per_month:
            return False  # Over quota
        return True

    def list_tenants(self) -> List[dict]:
        return [
            {"tenant_id": t.tenant_id, "name": t.name, "active": t.active,
             "tokens_used": t.tokens_used, "max_tokens": t.max_tokens_per_month,
             "usage_pct": round(t.tokens_used / max(t.max_tokens_per_month, 1) * 100, 1),
             "level": t.level, "region": t.region}
            for t in self._tenants.values()
        ]

    def deactivate_tenant(self, tenant_id: str) -> bool:
        t = self._tenants.get(tenant_id)
        if t:
            t.active = False
            return True
        return False

    def get_tenant_config(self, tenant_id: str) -> dict:
        t = self._tenants.get(tenant_id)
        if not t:
            return {}
        return {
            "level": t.level,
            "encryption_key": t.encryption_key,
            "region": t.region,
            **t.settings,
        }

    def reset_monthly_usage(self):
        for t in self._tenants.values():
            t.tokens_used = 0
