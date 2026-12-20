"""GET /api/config/overview and /api/config/telemetry-catalog: a read-only 'where is this set' list of the settings that
exist today and the governed telemetry field catalogue. Secrets are reported as 'set' / 'not set' only; no I/O here."""
from __future__ import annotations

from typing import Any, Mapping, Optional

from context_compiler.otel_config import endpoint_origin

# (name, label, kind, level, where the page for it lives). kind: secret = never revealed; flag/text = value shown.
_ENV = (
    ("CC_DASHBOARD_HOST", "Dashboard bind address", "text", "Instance"),
    ("CC_DASHBOARD_READ_ONLY", "Dashboard read-only", "flag", "Instance"),
    ("CC_DASHBOARD_CORS_ORIGINS", "Allowed browser origins", "text", "Instance"),
    ("CC_TOKEN_EXPIRY_HOURS", "Sign-in token lifetime (hours)", "text", "Instance"),
    ("CC_PROXY_DEBUG", "Debug mode", "flag", "Instance"),
    ("CC_ENCRYPTION_KEY", "Vault encryption key", "secret", "Instance"),
    ("CC_SECRET_KEY", "Token signing key", "secret", "Instance"),
    ("CC_ADMIN_PASSWORD", "Initial admin password", "secret", "Instance"),
    ("CC_DASHBOARD_API_KEY", "Dashboard API key", "secret", "Instance"),
    ("CC_DASHBOARD_PUSH_TOKEN", "Push token", "secret", "Instance"),
    ("CC_METRICS_DSN", "Metrics database", "secret", "Instance"),
    ("CC_POLICY_PATH", "Policy file", "path", "Instance"),
    ("CC_CONFIG_PATH", "Config file path", "path", "Instance"),
    ("CC_PROXY_URL", "Proxy address", "origin", "Instance"),
    ("CC_ANOMALY", "Incident detector (off by default)", "flag", "Instance"),
    ("CC_WIDGET_DASHBOARDS", "Widget dashboards are the default view (off: Classic is the default)", "flag", "Instance"),
    ("CC_JUDGES_RULES", "Judges, rules and metric collections (runs judge models on live traffic; spends money)", "flag", "Instance"),
    ("CC_JUDGES_KILL", "Judges kill switch: stop every judge call at once", "flag", "Instance"),
    ("CC_JUDGES_WORKSPACE_CAP_CENTS", "Judges: most a workspace may spend on judge calls per day (US cents)", "text", "Instance"),
    ("CC_ANOMALY_INTERVAL_S", "Incident detector: seconds between checks", "text", "Instance"),
    ("CC_ANOMALY_WEBHOOK_URL", "Incident detector: notification URL", "secret", "Instance"),
    ("CC_ANOMALY_WEBHOOK_KIND", "Incident detector: notification format", "text", "Instance"),
    ("CC_INCIDENT_ESCALATE_H", "Incident detector: hours before escalation", "text", "Instance"),
    ("CC_RECONCILE_OK_PCT", "Invoice reconciliation: largest difference still reported as ok (percent)", "text", "Instance"),
    ("CC_RECONCILE_REVIEW_PCT", "Invoice reconciliation: largest difference reported as review, above it mismatch (percent)", "text", "Instance"),
    ("CC_SHADOW_RUNS", "Shadow runs: re-send a sampled request uncompressed to measure the real saving (a second provider call; spends money)", "flag", "Instance"),
    ("CC_SHADOW_CONSENT", "Shadow runs: the owner consents to a sampled request being re-sent to the provider", "flag", "Instance"),
    ("CC_SHADOW_KILL", "Shadow runs kill switch: stop every shadow call at once", "flag", "Instance"),
    ("CC_SHADOW_SAMPLE_PCT", "Shadow runs: share of requests that are sampled (percent)", "text", "Instance"),
    ("CC_SHADOW_CAP_CENTS", "Shadow runs: most a workspace may spend on shadow calls per day (US cents)", "text", "Instance"),
    ("CC_MODERN_UI", "Modern interface as the default (people can still choose Classic)", "flag", "Instance"),
    ("CC_ROLE_VIEWS", "Role-based views: roles carry pages, navigation and landing; admins can preview a role (shared mode)", "flag", "Instance"),
    ("CC_CONNECTORS", "Connectors to the tools you already use (auto: on in a local install, off in a shared one)", "text", "Instance"),
    ("CC_ENFORCEMENT_COVERAGE", "Enforcement coverage page and routes (read-only; off hides them)", "flag", "Instance"),
    ("CC_RULE_STATS", "Rule statistics graphs on the Safety rules page (counts only; off hides them and the activity route)", "flag", "Instance"),
    ("CC_EXTENSIONS", "Extensions: install packs and review, enable and remove extensions (off by default)", "flag", "Instance"),
    ("CC_EXTENSIONS_REMOTE", "Out-of-process extensions: call an extension's own server at its declared hosts (off by default)", "flag", "Instance"),
    ("CC_EXT_TRUST_BUNDLED_SEED", "Trust the bundled community seed: a shared install may install the six unsigned items shipped in this package, unchanged (off by default)", "flag", "Instance"),
    ("CC_PROMPT_SECRET_SCAN_OVERRIDE", "Prompt registry: let a save through when the secret scan finds a key (off by default; audited). On: the key is stored in the prompt, returned by resolve and sent upstream", "flag", "Instance"),
    ("CC_COMPLIANCE_FRAMEWORKS", "Compliance frameworks: enable GDPR, SOC 2, HIPAA, ISO 27001 and EU AI Act packs, scan and attest (off by default; readiness, not certification)", "flag", "Instance"),
    ("CC_LOCAL_WORKSPACES", "Workspaces in local mode (on by default; off: one implicit workspace)", "flag", "Instance"),
    ("CC_LOCAL_TOKEN_ENFORCEMENT", "Requests without a workspace token (local mode with workspaces: attribute_only or require_token)", "text", "Instance"),
    ("CC_EVAL_JUDGING_CEILING", "Evaluation judging ceiling (no workspace may judge above it)", "text", "Instance"),
    ("CC_CLARITY_JUDGE_URL", "Prompt clarity judge URL", "text", "Instance"),
    ("CC_CLARITY_JUDGE_MODEL", "Prompt clarity judge model", "text", "Instance"),
    ("CC_CLARITY_JUDGE_TIMEOUT_S", "Prompt clarity judge time budget per chunk (seconds)", "text", "Instance"),
    ("CC_DEPLOYMENT_MODE", "Deployment mode: how applications are governed (proxy, embedded or hybrid; a restart applies a change)", "text", "Instance"),
)
# Set from the UI (stored in the database), with the level they apply at and where to change them.
_UI = (
    ("Budgets", "Namespace", "/admin/budgets"),
    ("Grants", "Namespace", "/admin/grants"),
    ("Workspace quotas and runtime", "Account", "/account/workspaces"),
    ("Tool policy", "Account", "/account/tools/policy"),
    ("Guard settings", "Org", "/guard"),
)


def _present(env: Mapping[str, str], name: str) -> bool:
    return bool((env.get(name) or "").strip())


def overview(env: Mapping[str, str], cfg: Optional[dict], config_file_found: bool, install_mode: str,
             proxy: Optional[dict] = None) -> dict:
    """{"items": [{name, label, source, value, level, to, editable}], "install_mode", "config_file"}. Values: secrets 'set' or
    'not set'; a path 'set'; a proxy address its origin only; everything else the raw text."""
    from context_compiler.instance_settings import names as _editable
    editable = _editable()
    items = []
    for name, label, kind, level in _ENV:
        if not _present(env, name):
            items.append({"name": name, "label": label, "source": "default", "value": "not set", "level": level, "to": "", "editable": name in editable})
            continue
        raw = env[name].strip()
        value = "set" if kind in ("secret", "path") else (endpoint_origin(raw) or "set") if kind == "origin" else raw[:80]
        items.append({"name": name, "label": label, "source": "env var", "value": value, "level": level, "to": "", "editable": name in editable})
    rec = (proxy or {}).get("recording") if isinstance(proxy, dict) else None
    store = rec.get("store_content") if isinstance(rec, dict) else None
    items.append({"name": "CC_PROXY_STORE_CONTENT", "label": "Content storage (set on the proxy)", "source": "proxy env var",
                  "value": "on" if store else "off" if store is not None else "unknown (proxy not reporting)",
                  "level": "Instance", "to": "", "editable": False})
    c = cfg if isinstance(cfg, dict) else {}
    rules, channels = c.get("rules"), c.get("rule_channels")
    for key, label, value in (
            ("rules", "Guard rules in the file", f"{len(rules)} rule(s)" if isinstance(rules, list) else "none"),
            ("rule_channels", "Notification channels in the file", f"{len(channels)} channel(s)" if isinstance(channels, (list, dict)) else "none"),
            ("otel", "Telemetry export section", "set" if isinstance(c.get("otel"), dict) else "not set"),
            ("claude_projects_dir", "Transcript folder", "set" if c.get("claude_projects_dir") else "not set")):
        items.append({"name": f"cc.config.json:{key}", "label": label, "source": "cc.config.json" if value not in ("none", "not set") else "default",
                      "value": value, "level": "Instance", "to": "", "editable": False})
    for label, level, to in _UI:
        items.append({"name": f"ui:{label}", "label": label, "source": "UI (stored in the database)", "value": "see page", "level": level, "to": to, "editable": False})
    return {"items": items, "install_mode": install_mode, "config_file": "found" if config_file_found else "not found"}


def telemetry_catalogue(catalog: dict) -> dict:
    """The governed fields grouped by export class (public / internal / local-only), plus what never leaves. Values only
    from the Rust catalogue; nothing is invented."""
    groups: dict = {}
    for f in catalog.get("fields", []):
        groups.setdefault(f.get("export_class") or "unknown", []).append(
            {"signal": f.get("signal"), "name": f.get("name"), "level": f.get("level"), "description": f.get("description")})
    return {"catalog_version": catalog.get("catalog_version"), "levels": catalog.get("levels", []), "groups": groups,
            "metrics": [m.get("name") for m in catalog.get("metrics", [])], "never_leaves": catalog.get("never_leaves", [])}
