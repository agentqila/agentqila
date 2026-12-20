"""Encrypted exact rule revisions. Global configuration follows cc_rules ownership.

Only observed current configurations are backfilled; no invented historical rule.
The native engine stamps its actual decision while holding its snapshot lock.
"""
import json

from context_compiler import _core, workflow_store, privacy_mode, key_management


def configured_key():
    """Absent key means provenance unavailable, never an unkeyed fallback."""
    try:
        return workflow_store.version_key()
    except workflow_store.Refused:
        return None


def capture_status(key):
    """Configuration remains editable when Sealed forbids historical content."""
    if key is None:
        return "key_unconfigured"
    return "sealed" if privacy_mode.current_mode("ws_default") == "sealed" else "enabled"


def record(conn, rules, key):
    """Persist exact encrypted revisions in the caller's transaction."""
    if capture_status(key) != "enabled":
        return 0
    added = 0
    for rule in rules:
        revision = json.loads(_core.rules_revision(key, json.dumps(rule)))
        digest = revision["digest"]
        if conn.execute("SELECT 1 FROM cc_rule_versions WHERE digest=%s", (digest,)).fetchone():
            continue
        canonical = json.loads(revision["canonical"])
        # Rules are install-global today. An authenticated caller's ambient
        # organization must not silently choose this configuration's key owner.
        org_token = key_management.CURRENT_ORG.set(key_management.ORG_DEFAULT)
        try:
            token = workflow_store.seal(canonical, "ws_default", "rule_revision/" + digest)
        finally:
            key_management.CURRENT_ORG.reset(org_token)
        added += conn.execute("INSERT INTO cc_rule_versions (digest,rule_id,rule_version,ciphertext) VALUES (%s,%s,%s,%s) ON CONFLICT (digest) DO NOTHING",
            (digest, canonical["id"], canonical["version"], token)).rowcount
    return added
