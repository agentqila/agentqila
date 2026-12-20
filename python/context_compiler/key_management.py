"""Key management for content at rest (BYOK): which key service protects which org, and the calls into the Rust core.

Every cryptographic decision is Rust's (`cc_safety::envelope` through `_core.EnvelopeCrypto`): the `ccenc2:` format, the
AAD binding (org, workspace, table.column), the DEK cache, rotation by re-wrapping, and the refusal codes. This module
only does I/O: it stores which key an org uses (`cc_org_keys`), builds the provider adapters (`key_providers`), caches
one `EnvelopeCrypto` per org, and runs the rotation over stored rows.

`local` is the default and needs no row: Encrypted mode keeps writing `ccenc1:` values under CC_ENCRYPTION_KEY exactly as
before. An org with a row for `aws`, `azure` or `gcp` writes `ccenc2:` envelopes instead; old `ccenc1:` values still read.
Disabling an org's key here is an application-level switch (reads and writes refuse with `key_disabled`, cached keys are
dropped); real revocation is the customer disabling or destroying the key in their own key service, which the same
refusal reports.

Honest limit: the proxy holds plaintext (and cached data keys, for a short TTL) in memory while it forwards a request.
A key service protects data at rest and gives revocation, not protection from memory inspection.
Keys, data keys and text are never logged or returned; events carry ids, outcome codes and the AAD label only.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import threading
import time
from contextvars import ContextVar
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from context_compiler import _core
from context_compiler.key_providers import KeyProviderError, build_provider

logger = logging.getLogger(__name__)

ORG_DEFAULT = "org_default"
WS_DEFAULT = "ws_default"
PROVIDERS = ("local", "aws", "azure", "gcp")
STATUSES = ("active", "disabled")
#: How long (seconds) a DEK stays unwrapped in memory, and how many are kept. The TTL is also how long a key revoked in
#: the key service still opens data recently read by this process.
DEK_TTL_S = float(os.environ.get("CC_KMS_DEK_TTL_S", "30") or 30)
DEK_MAX = int(os.environ.get("CC_KMS_DEK_CACHE_MAX", "1024") or 1024)
_ROW_TTL_S = 3.0

COL_ORIGINAL = "cc_content.original_text"
COL_COMPRESSED = "cc_content.compressed_text"
COL_TEXT = "content.text"

#: The org of the request on this thread, when the caller knows it (otherwise derived from the workspace).
CURRENT_ORG: ContextVar[Optional[str]] = ContextVar("cc_key_org", default=None)


class KeyRefused(ValueError):
    """A read or write the key setup refuses. `code` is fixed (`key_disabled`, `key_destroyed`, `key_denied`, ...) and
    `reason` is the core's clear text; neither carries key material or input."""

    def __init__(self, code: str, reason: str = ""):
        code, why = _core.envelope_refusal(code)
        super().__init__(f"{code}: {reason or why}")
        self.code, self.reason = code, reason or why


def refusal_of(exc: BaseException) -> Tuple[str, str]:
    """(code, reason) from a ValueError raised by `_core.EnvelopeCrypto` ("<code>: <reason>")."""
    if isinstance(exc, KeyRefused):
        return exc.code, exc.reason
    code, _, reason = str(exc).partition(": ")
    return (code, reason) if code and reason else ("key_unavailable", str(_core.envelope_refusal("key_unavailable")[1]))


# --- the org -> key table (cc_org_keys; the DDL is in catalog_store) ------------------------------------------------

_COLS = ("org_id", "provider", "key_ref", "key_version", "status", "config", "rotated_at", "updated_at", "updated_by")


def get_org_key(conn: Any, org_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(f"SELECT {', '.join(_COLS)} FROM cc_org_keys WHERE org_id = %s", (org_id,)).fetchone()
    if row is None:
        return None
    d = dict(zip(_COLS, row))
    cfg = d.get("config")
    d["config"] = json.loads(cfg) if isinstance(cfg, str) and cfg else (cfg if isinstance(cfg, dict) else {})
    return d


def put_org_key(conn: Any, org_id: str, provider: str, key_ref: str, config: Optional[dict], actor: str) -> None:
    """Point `org_id` at a key. The caller commits."""
    conn.execute(
        """INSERT INTO cc_org_keys (org_id, provider, key_ref, key_version, status, config, updated_by)
           VALUES (%s, %s, %s, 1, 'active', %s, %s)
           ON CONFLICT (org_id) DO UPDATE SET provider = EXCLUDED.provider, key_ref = EXCLUDED.key_ref,
             key_version = cc_org_keys.key_version + 1, status = 'active', config = EXCLUDED.config,
             rotated_at = NOW(), updated_at = NOW(), updated_by = EXCLUDED.updated_by""",
        (org_id, provider, key_ref, json.dumps(config or {}), (actor or "unknown")[:255]))


def set_status(conn: Any, org_id: str, status: str, actor: str) -> bool:
    cur = conn.execute("UPDATE cc_org_keys SET status = %s, updated_at = NOW(), updated_by = %s WHERE org_id = %s",
                       (status, (actor or "unknown")[:255], org_id))
    return bool(cur.rowcount)


def delete_org_key(conn: Any, org_id: str) -> bool:
    return bool(conn.execute("DELETE FROM cc_org_keys WHERE org_id = %s", (org_id,)).rowcount)


def bump_version(conn: Any, org_id: str, actor: str) -> None:
    conn.execute("UPDATE cc_org_keys SET key_version = key_version + 1, rotated_at = NOW(), updated_at = NOW(), "
                 "updated_by = %s WHERE org_id = %s", (actor[:255], org_id))


# --- the ring: one EnvelopeCrypto per org ----------------------------------------------------------------------------

class KeyRing:
    """Reads `cc_org_keys` through `get_conn()` (a context manager yielding a connection), cached a few seconds, and
    gives each org its `EnvelopeCrypto`. A read failure keeps the last known rows (an org not known yet is `local`).

    `factory(kind, key_ref, config)` builds a provider adapter (tests pass fakes); `audit(event: dict)` receives every
    wrap / unwrap / rewrap event from the core (in addition to the ring's own bounded recent list)."""

    def __init__(self, get_conn: Optional[Callable[[], Any]] = None, *,
                 factory: Optional[Callable[[str, str, dict], Any]] = None,
                 audit: Optional[Callable[[dict], None]] = None, row_ttl: float = _ROW_TTL_S,
                 dek_ttl_s: Optional[float] = None, dek_max: Optional[int] = None):
        self._get_conn = get_conn
        self._factory = factory or (lambda kind, ref, cfg: build_provider(kind, ref, cfg))
        self._audit = audit
        self._row_ttl = row_ttl
        self._dek_ttl = DEK_TTL_S if dek_ttl_s is None else dek_ttl_s
        self._dek_max = DEK_MAX if dek_max is None else dek_max
        self._lock = threading.Lock()
        self._rows: Dict[str, Optional[dict]] = {}
        self._rows_at = 0.0
        self._rows_loaded = False
        self._cryptos: Dict[Tuple[Any, ...], Any] = {}
        self._sources: Dict[Tuple[str, str, str], Any] = {}
        self._ws_org: Dict[str, Tuple[str, float]] = {}
        self.recent: Deque[dict] = collections.deque(maxlen=200)
        self.counts: Dict[str, int] = collections.Counter()

    # events -----------------------------------------------------------------------------------------------------
    def _on_event(self, ev: dict) -> None:
        ev = dict(ev)
        ev["at"] = time.time()
        self.recent.append(ev)
        self.counts[f"{ev.get('op')}:{ev.get('outcome')}"] += 1
        if ev.get("outcome") != "ok":
            logger.warning("key service %s refused: %s (key %s)", ev.get("op"), ev.get("outcome"), ev.get("key_id"))
        if self._audit is not None or self._get_conn is not None:
            try:
                if self._audit is not None:
                    self._audit(ev)
                else:
                    self._persist_event(ev)
                self.counts["audit:persisted"] += 1
            except Exception:  # noqa: BLE001 - an audit sink never breaks a write path
                self.counts["audit:failed"] += 1
                logger.warning("key audit sink failed")

    def _persist_event(self, ev: dict) -> None:
        """Commit content-free key activity independently of the caller's data transaction."""
        context = str(ev.get("context", ""))
        org = context.partition("org=")[2].partition("|workspace=")[0]
        if not org:
            raise ValueError("key audit event has no organization")
        detail = {k: ev[k] for k in ("op", "key_id", "key_version", "outcome", "cache_hit", "context", "at") if k in ev}
        with self._get_conn() as conn:
            from context_compiler import audit_chain
            audit_chain.append(conn, action="key_" + str(ev.get("op", "unknown"))[:40], resource_id=str(ev.get("key_id", ""))[:255],
                               actor="key-service", detail=json.dumps(detail), org=org)
            conn.commit()

    # rows -------------------------------------------------------------------------------------------------------
    def invalidate(self, org: Optional[str] = None) -> None:
        with self._lock:
            self._rows_at = 0.0
            for k in [k for k in self._sources if org is None or k[0] == org]:
                self._sources.pop(k).invalidate(None)
            for k in [k for k in self._cryptos if org is None or k[0] == org]:
                c = self._cryptos.pop(k)
                try:
                    c.invalidate(None)
                except Exception:  # noqa: BLE001
                    pass

    def _load(self) -> None:
        if self._get_conn is None:
            return
        try:
            with self._get_conn() as conn:
                rows = {}
                for org, in conn.execute("SELECT org_id FROM cc_org_keys").fetchall():
                    rows[org] = get_org_key(conn, org)
            self._rows, self._rows_loaded = rows, True
        except Exception as e:  # noqa: BLE001 - keep what we knew
            logger.warning("org key table unreadable (%s): using the last known", type(e).__name__)
        self._rows_at = time.monotonic()

    def row(self, org: str) -> Optional[dict]:
        with self._lock:
            if time.monotonic() - self._rows_at >= self._row_ttl:
                self._load()
            return self._rows.get(org)

    def org_of(self, workspace: Optional[str]) -> str:
        """The org a workspace belongs to (cached); local mode and unknown workspaces are the default org."""
        org = CURRENT_ORG.get()
        if org:
            return org
        ws = workspace or WS_DEFAULT
        if ws == WS_DEFAULT or self._get_conn is None:
            return ORG_DEFAULT
        hit = self._ws_org.get(ws)
        if hit and time.monotonic() - hit[1] < 30:
            return hit[0]
        try:
            with self._get_conn() as conn:
                r = conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (ws,)).fetchone()
            org = r[0] if r else ORG_DEFAULT
        except Exception:  # noqa: BLE001
            org = hit[0] if hit else ORG_DEFAULT
        self._ws_org[ws] = (org, time.monotonic())
        return org

    # crypto -----------------------------------------------------------------------------------------------------
    def _build(self, org: str, row: Optional[dict], legacy: Optional[str]) -> Any:
        if row is None or row["provider"] == "local":
            return _core.EnvelopeCrypto(local_key=legacy, legacy_key=legacy, ttl_s=self._dek_ttl,
                                        max_entries=self._dek_max, audit=self._on_event)
        prov = self._factory(row["provider"], row["key_ref"], row.get("config") or {})
        return _core.EnvelopeCrypto(provider=prov, legacy_key=legacy, ttl_s=self._dek_ttl, max_entries=self._dek_max,
                                    audit=self._on_event)

    def crypto_for_row(self, org: str, row: Optional[dict]) -> Any:
        legacy = _legacy_key()
        k = (org, row and row["provider"], row and row["key_ref"], row and row["key_version"], legacy is not None)
        with self._lock:
            c = self._cryptos.get(k)
            if c is None:
                for stale in [s for s in self._cryptos if s[0] == org]:
                    self._cryptos.pop(stale).invalidate(None)
                c = self._cryptos[k] = self._build(org, row, legacy)
        return c

    def source_for(self, org: str, provider: str, key_id: str, config: Optional[dict] = None) -> Any:
        """An `EnvelopeCrypto` that opens values naming `key_id` (a key the org used before): for re-wrapping."""
        with self._lock:
            c = self._sources.get((org, provider, key_id))
            if c is None:
                c = self._sources[(org, provider, key_id)] = self._build(
                    org, {"provider": provider, "key_ref": key_id, "config": config or {}}, _legacy_key())
        return c

    def envelope_for(self, org: str) -> Optional[Any]:
        """The org's `EnvelopeCrypto` when it has a non-local key, else None (the caller uses the local path). Raises
        KeyRefused('key_disabled') when the org's key is switched off here."""
        row = self.row(org)
        if row is None or row["provider"] == "local":
            return None
        if row["status"] == "disabled":
            raise KeyRefused("key_disabled")
        return self.crypto_for_row(org, row)

    def reader_for(self, org: str) -> Any:
        """An `EnvelopeCrypto` that can open this org's values: its key, or (no key row) the local one. Raises
        KeyRefused for a disabled key, and for a local org without CC_ENCRYPTION_KEY."""
        row = self.row(org)
        if row is not None and row["provider"] != "local":
            if row["status"] == "disabled":
                raise KeyRefused("key_disabled")
            return self.crypto_for_row(org, row)
        if _legacy_key() is None:
            raise KeyRefused("bad_key")
        return self.crypto_for_row(org, None)

    def purge(self, org: str) -> None:
        """Drop the org's cached data keys now (after disable / rotate)."""
        with self._lock:
            for k, c in self._cryptos.items():
                if k[0] == org:
                    c.invalidate(None)


def _legacy_key() -> Optional[str]:
    k = os.environ.get("CC_ENCRYPTION_KEY", "").strip()
    return k if len(k) == 64 else None


_ring: KeyRing = KeyRing()


def set_ring(r: Optional[KeyRing]) -> None:
    """Install the process-wide ring (the proxy and the dashboard do this at start)."""
    global _ring
    _ring = r or KeyRing()


def get_ring() -> KeyRing:
    return _ring


# --- reading and writing through the ring ----------------------------------------------------------------------------

def encrypt_for(workspace: Optional[str], text: str, column: str = COL_TEXT) -> Optional[str]:
    """`text` sealed under the org's envelope key, or None when the org uses the local key (the caller then uses the
    existing path). KeyRefused / ValueError on a refusal: nothing is returned in the clear."""
    ws = workspace or WS_DEFAULT
    org = _ring.org_of(ws)
    crypto = _ring.envelope_for(org)
    if crypto is None:
        return None
    return crypto.encrypt(text, org, ws, column)


def decrypt_value(stored: str, *, workspace: Optional[str] = None, column: str = COL_TEXT, org: Optional[str] = None) -> str:
    """Open a `ccenc2:` value written for (org, workspace, column). The context must be the one it was written with.
    ValueError with "<code>: <reason>" on a refusal (disabled / destroyed / denied key, wrong context, altered data)."""
    ws = workspace or WS_DEFAULT
    org = org or _ring.org_of(ws)
    reader = _ring.reader_for(org)  # also enforces an explicitly disabled org key
    if _core.envelope_key_id(stored) == "local":
        # Workflow snapshots already use ccenc2 with the local wrapping key.
        # Keep them readable when the org first configures a cloud provider.
        reader = _ring.source_for(org, "local", "local")
    return reader.decrypt(stored, org, ws, column)


# --- status, configuration, rotation --------------------------------------------------------------------------------

def live_state(ring: KeyRing, org: str) -> Dict[str, Any]:
    """What the key service says about the org's key right now (a network call for a cloud key)."""
    row = ring.row(org)
    if row is None or row["provider"] == "local":
        return {"reachable": True, "state": "active", "key_id": "local", "key_version": 1}
    try:
        d = ring.crypto_for_row(org, row).describe()
        return {"reachable": True, "state": d["state"], "key_id": d["key_id"], "key_version": d["key_version"]}
    except ValueError as e:
        code, reason = refusal_of(e)
        return {"reachable": False, "state": "unknown", "code": code, "reason": reason}


def count_rows(conn: Any) -> Dict[str, int]:
    """How much stored content is under each form of encryption."""
    try:
        r = conn.execute("SELECT count(*) FILTER (WHERE original_text LIKE 'ccenc2:%%' OR compressed_text LIKE 'ccenc2:%%'), "
                         "count(*) FILTER (WHERE original_text LIKE 'ccenc1:%%' OR compressed_text LIKE 'ccenc1:%%') "
                         "FROM cc_content").fetchone()
        return {"envelope_rows": int(r[0] or 0), "legacy_rows": int(r[1] or 0)}
    except Exception:  # noqa: BLE001 - the content table may not exist in a read-only dashboard
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return {"envelope_rows": 0, "legacy_rows": 0}


def status(conn: Any, ring: KeyRing, org: str, *, live: bool = True,
           counts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The key setup of an org as the dashboard shows it: provider, key id (an id, never a secret), version, status,
    the key service's own view, rotation time and recent activity. No key, no data key and no text.
    `counts`: envelope_rows / legacy_rows (+ counts_state, counts_at) already counted (the dashboard's background
    cache); without it they are counted here (a full scan of cc_content)."""
    row = get_org_key(conn, org)
    provider = row["provider"] if row else "local"
    out: Dict[str, Any] = {
        "org_id": org, "provider": provider, "key_ref": row["key_ref"] if row else "",
        "key_version": row["key_version"] if row else 1, "status": row["status"] if row else "active",
        "rotated_at": row["rotated_at"].isoformat() if row and row.get("rotated_at") else None,
        "envelope": provider != "local", "providers": list(PROVIDERS),
        "local_key_set": _legacy_key() is not None,
        "activity": {k: v for k, v in sorted(ring.counts.items())},
        "audit": {"configured": ring._audit is not None or ring._get_conn is not None,
                  "persisted": ring.counts["audit:persisted"], "failed": ring.counts["audit:failed"],
                  "state": "degraded" if ring.counts["audit:failed"] else "available" if ring._audit is not None or ring._get_conn is not None else "unconfigured"},
        "recent": [{k: e[k] for k in ("op", "outcome", "key_id", "cache_hit", "at") if k in e}
                   for e in list(ring.recent)[-10:]],
        **(counts if counts is not None else count_rows(conn)),
    }
    if live and provider != "local":
        out["service"] = live_state(ring, org)
    out["health"] = _health(out)
    return out


def _health(s: Dict[str, Any]) -> str:
    """One word for the page: ok | local | disabled | revoked | unreachable | no_key."""
    if s["provider"] == "local":
        return "local" if s["local_key_set"] else "no_key"
    if s["status"] == "disabled":
        return "disabled"
    svc = s.get("service") or {}
    if svc and not svc.get("reachable", True):
        return "revoked" if svc.get("code") in ("key_disabled", "key_destroyed") else "unreachable"
    if svc.get("state") in ("disabled", "destroyed"):
        return "revoked"
    return "ok"


class KeyConfigError(Exception):
    """A configuration the setup refuses. `code` is fixed; `status` is the HTTP status."""

    def __init__(self, code: str, reason: str, status: int = 400):
        super().__init__(code)
        self.code, self.reason, self.status = code, reason, status


def validate_ref(provider: str, key_ref: str) -> str:
    key_ref = (key_ref or "").strip()
    if provider not in PROVIDERS or provider == "local":
        raise KeyConfigError("bad_provider", "Choose aws, azure or gcp (local needs no key reference).")
    if not key_ref or len(key_ref) > 512 or any(c.isspace() for c in key_ref):
        raise KeyConfigError("bad_key_ref", "Give the key's ARN, URL or resource name (up to 512 characters, no spaces).")
    if provider == "azure" and not key_ref.startswith("https://"):
        raise KeyConfigError("bad_key_ref", "An Azure key reference is the key URL, https://<vault>.vault.azure.net/keys/<name>.")
    if provider == "gcp" and not key_ref.startswith("projects/"):
        raise KeyConfigError("bad_key_ref", "A GCP key reference is projects/<p>/locations/<l>/keyRings/<r>/cryptoKeys/<k>.")
    if provider == "aws" and not (key_ref.startswith("arn:") or key_ref.startswith("alias/") or len(key_ref) >= 8):
        raise KeyConfigError("bad_key_ref", "An AWS key reference is a key ARN, key id or alias/<name>.")
    return key_ref


def _retained_workflow_envelopes(conn: Any, ring: KeyRing, org: str) -> bool:
    """Never discard a configured key while another retained store may need it.

    This is conservative for mixed local/cloud envelopes. An idempotent local
    configuration (no cloud key row) does not call this guard.
    """
    for table in ("cc_workflow_artifacts", "cc_workflow_experiments", "cc_assurance_records"):
        if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0] is None:
            continue
        if conn.execute("SELECT to_regclass('cc_workspaces')").fetchone()[0] is None:
            if org == ORG_DEFAULT and conn.execute(f"SELECT 1 FROM {table} WHERE ciphertext LIKE 'ccenc2:%%' LIMIT 1").fetchone():
                return True
        elif conn.execute(f"SELECT 1 FROM {table} t LEFT JOIN cc_workspaces w ON w.workspace_id=t.workspace_id WHERE t.ciphertext LIKE 'ccenc2:%%' AND COALESCE(w.org_id,%s)=%s LIMIT 1", (ORG_DEFAULT, org)).fetchone():
            return True
    if org == ORG_DEFAULT and conn.execute("SELECT to_regclass('cc_rule_versions')").fetchone()[0] is not None:
        return conn.execute("SELECT 1 FROM cc_rule_versions WHERE ciphertext LIKE 'ccenc2:%%' LIMIT 1").fetchone() is not None
    return False


def configure(conn: Any, ring: KeyRing, org: str, *, provider: str, key_ref: str, config: Optional[dict], actor: str) -> Dict[str, Any]:
    """Point an org at a key service key. The key must answer `describe` as active and must wrap and unwrap a probe
    data key before the row is written (a wrong ARN or missing permission is refused here, not at the first write).
    Going back to `local` is refused while envelope-encrypted content exists. The caller commits and audit-logs."""
    cur = get_org_key(conn, org)
    if provider == "local":
        if count_rows(conn)["envelope_rows"] > 0 or (cur and cur["provider"] != "local" and _retained_workflow_envelopes(conn, ring, org)):
            raise KeyConfigError("envelope_data_remains", "Content is still encrypted under the key service key; rotate or "
                                 "keep the key until it is gone.", 409)
        delete_org_key(conn, org)
        ring.invalidate(org)
        return {"provider": "local", "from": cur["provider"] if cur else "local"}
    if cur and cur["provider"] not in ("local", provider) and (count_rows(conn)["envelope_rows"] > 0 or _retained_workflow_envelopes(conn, ring, org)):
        raise KeyConfigError("envelope_provider_change_refused", "Retained encrypted data must be migrated before changing key-service providers.", 409)
    key_ref = validate_ref(provider, key_ref)
    cfg = {k: str(v)[:64] for k, v in (config or {}).items() if k in ("region",)}
    row = {"org_id": org, "provider": provider, "key_ref": key_ref, "key_version": 1, "status": "active", "config": cfg}
    crypto = ring.crypto_for_row(org, row)
    try:
        d = crypto.describe()
        if d["state"] in ("disabled", "destroyed"):
            raise KeyConfigError("key_" + d["state"], _core.envelope_refusal("key_" + d["state"])[1], 409)
        probe = crypto.encrypt("cc-key-probe", org, "_probe", "cc_org_keys.probe")
        if crypto.decrypt(probe, org, "_probe", "cc_org_keys.probe") != "cc-key-probe":
            raise KeyConfigError("probe_failed", "The key service did not return the probe data key.", 502)
    except ValueError as e:
        code, reason = refusal_of(e)
        raise KeyConfigError(code, reason, 502 if code == "key_unavailable" else 403 if code == "key_denied" else 409) from None
    finally:
        # the probe must not leave this build in the cache under the old row key
        ring.invalidate(org)
    put_org_key(conn, org, provider, key_ref, cfg, actor)
    ring.invalidate(org)
    return {"provider": provider, "key_ref": key_ref, "from": cur["provider"] if cur else "local",
            "key_version": (cur["key_version"] + 1) if cur else 1}


def disable(conn: Any, ring: KeyRing, org: str, actor: str) -> bool:
    """Switch the org's key off here: reads and writes refuse `key_disabled`, cached data keys are dropped. False when
    the org has no key row. The caller commits and audit-logs."""
    ok = set_status(conn, org, "disabled", actor)
    ring.invalidate(org)
    return ok


def enable(conn: Any, ring: KeyRing, org: str, actor: str) -> bool:
    ok = set_status(conn, org, "active", actor)
    ring.invalidate(org)
    return ok


def _rewrap_rows(conn: Any, ring: KeyRing, org: str, row: dict, target: Any, limit: int, after: str) -> Dict[str, Any]:
    """Re-wrap the envelope values of up to `limit` stored content rows of `org` (keyset after packet id `after`) under
    `target`. Each value is opened through the key it names (an earlier key of the org stays usable until its values
    are gone). The data ciphertext is never touched; a row whose value cannot be re-wrapped is counted and left as it
    was."""
    rows = conn.execute(
        """SELECT c.packet_id::text, c.original_text, c.compressed_text, scope.workspace_id
           FROM cc_content c
           CROSS JOIN LATERAL (SELECT COALESCE((SELECT rw.workspace_id FROM cc_telemetry t
               JOIN cc_run_workspaces rw ON rw.run_id=t.run_id WHERE t.packet_id=c.packet_id LIMIT 1),
               'ws_default') AS workspace_id) scope
           LEFT JOIN cc_workspaces w ON w.workspace_id=scope.workspace_id
           WHERE c.protection = 'encrypted' AND c.packet_id::text > %s
             AND COALESCE(w.org_id,%s)=%s
             AND (c.original_text LIKE 'ccenc2:%%' OR c.compressed_text LIKE 'ccenc2:%%')
           ORDER BY c.packet_id::text LIMIT %s FOR UPDATE OF c NOWAIT""", (after, ORG_DEFAULT, org, limit)).fetchall()
    done = failed = skipped = 0
    last = after
    for pid, orig, comp, ws in rows:
        last = pid
        owner = conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id=%s", (ws,)).fetchone()
        if (owner[0] if owner else ORG_DEFAULT) != org:
            skipped += 1
            continue
        new = {}
        try:
            for col, val, ctx_col in (("original_text", orig, COL_ORIGINAL), ("compressed_text", comp, COL_COMPRESSED)):
                if isinstance(val, str) and val.startswith("ccenc2:"):
                    kid = _core.envelope_key_id(val)
                    src = ring.source_for(org, "local" if kid=="local" else row["provider"], kid, row.get("config")) if kid else None
                    new[col] = target.rewrap(val, org, ws, ctx_col, src)
        except ValueError:
            failed += 1
            continue
        if new:
            sets = ", ".join(f"{c} = %s" for c in new)
            changed = conn.execute(f"UPDATE cc_content SET {sets} WHERE packet_id::text = %s AND original_text IS NOT DISTINCT FROM %s AND compressed_text IS NOT DISTINCT FROM %s", (*new.values(), pid,orig,comp)).rowcount
            if changed: done += 1
            else: failed += 1
    return {"rewrapped": done, "failed": failed, "skipped": skipped, "scanned": len(rows), "last": last,
            "more": len(rows) >= limit}


def rotate(conn: Any, ring: KeyRing, org: str, *, actor: str, key_ref: str = "", limit: int = 1000, after: str = "") -> Dict[str, Any]:
    """Rotation: optionally move the org to a new key (`key_ref`, same provider), then re-wrap the data keys of stored
    content under the current key without re-encrypting any data. Bounded: up to `limit` rows per call; when `more` is
    true call again with `after` = the answer's `last` (the key is switched only on the first call, `after` empty).
    The old key must stay enabled in the key service until a pass reports `more` false. A cloud key rotated inside the
    key service (AWS / GCP) needs no `key_ref`: the call just re-wraps. The caller commits and audit-logs."""
    old = get_org_key(conn, org)
    if old is None or old["provider"] == "local":
        raise KeyConfigError("no_envelope_key", "This org uses the local key; there is nothing to rotate. Choose a key service key first.", 409)
    if old["status"] == "disabled":
        raise KeyConfigError("key_disabled", _core.envelope_refusal("key_disabled")[1], 409)
    limit = max(1, min(int(limit or 1000), 5000))
    if not after:
        if key_ref and key_ref.strip() != old["key_ref"]:
            configure(conn, ring, org, provider=old["provider"], key_ref=key_ref, config=old.get("config") or {}, actor=actor)
        else:
            bump_version(conn, org, actor)
            ring.invalidate(org)
    new_row = get_org_key(conn, org)
    target = ring.crypto_for_row(org, new_row)
    from context_compiler.envelope_rotation import rewrap
    res = rewrap(conn, ring, org, new_row, target, limit, after)
    ring.purge(org)
    return {"key_ref": new_row["key_ref"], "key_version": new_row["key_version"], **res}


__all__ = ["KeyRing", "KeyRefused", "KeyConfigError", "set_ring", "get_ring", "encrypt_for", "decrypt_value", "status",
           "configure", "disable", "enable", "rotate", "refusal_of", "CURRENT_ORG", "get_org_key", "PROVIDERS"]
