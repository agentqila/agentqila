"""Workspace-scoped immutable workflow history. All content is encrypted before SQL.

No original prompts, responses, snapshots, report JSON or arbitrary labels are
put in metadata columns. Deletion removes ciphertext while preserving history.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import uuid

from context_compiler import _core, key_management, privacy_mode
from context_compiler.workbench import native, Refused

SCHEMA_SQL = Path(__file__).with_name("metrics").joinpath("schema.sql").read_text(encoding="utf-8").split("-- workflow:begin", 1)[1].split("-- workflow:end", 1)[0]


class Conflict(ValueError):
    """Optimistic edit conflict; reload before creating another revision."""


def purge_expired(conn, *, workspace=None, limit=1000):
    """Delete a bounded expiry batch; SKIP LOCKED lets replicas cooperate.

    `workspace=None` is for the startup-owned maintenance worker only, never an
    authenticated request. Snapshot/version metadata and audit are untouched.
    """
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("invalid_workflow_maintenance_limit")
    counts = {}
    # Run links are metadata with their own retention (W5); version rows, approvals,
    # promotions and capture notices (one aggregated row per code) never expire.
    tables = (("cc_workflow_run_links", "request_id"), ("cc_workflow_experiments", "experiment_id"), ("cc_workflow_artifacts", "version_id"))
    if workspace is None:  # assurance history is append-only to tenant connections; the background owner maintains it
        tables += (("cc_assurance_records", "record_id"),)
    for table, ident in tables:
        predicate = " AND workspace_id=%s" if workspace is not None else ""
        params = (workspace, limit) if workspace is not None else (limit,)
        # A row lock (SKIP LOCKED lets replicas cooperate) needs the UPDATE privilege. The tenant role has none on these
        # ciphertext tables (it may append and delete only), so a purge a request runs on a tenant connection takes
        # no lock: a concurrent purge of the same row deletes it once.
        lock = " FOR UPDATE SKIP LOCKED" if conn.execute("SELECT has_table_privilege(%s, 'UPDATE')", (table,)).fetchone()[0] else ""
        sql = f"""WITH expired AS (SELECT workspace_id,{ident} FROM {table}
            WHERE expires_at<=NOW(){predicate} ORDER BY expires_at,workspace_id,{ident}
            {lock} LIMIT %s)
            DELETE FROM {table} target USING expired
            WHERE target.workspace_id=expired.workspace_id AND target.{ident}=expired.{ident}"""
        counts[table] = conn.execute(sql, params).rowcount
    if workspace is None:
        counts["cc_peer_requests"] = conn.execute("""WITH expired AS (SELECT ctid FROM cc_peer_requests
            WHERE expires_at<=NOW() ORDER BY expires_at FOR UPDATE SKIP LOCKED LIMIT %s)
            DELETE FROM cc_peer_requests target USING expired WHERE target.ctid=expired.ctid""",(limit,)).rowcount
        counts["cc_assurance_nonces"] = conn.execute("""WITH expired AS (SELECT ctid FROM cc_assurance_nonces
            WHERE expires_at<=NOW() ORDER BY expires_at FOR UPDATE SKIP LOCKED LIMIT %s)
            DELETE FROM cc_assurance_nonces target USING expired WHERE target.ctid=expired.ctid""",(limit,)).rowcount
    return counts


def version_key():
    try:
        key = bytes.fromhex(os.environ.get("CC_WORKFLOW_VERSION_KEY", ""))
    except ValueError:
        key = b""
    if len(key) != 32:
        raise Refused("workflow_version_key_required")
    return key


def clean(value):
    """Native secret replacement; PII stays only inside encrypted artifacts."""
    if isinstance(value, str):
        return _core.runs_redact_secrets(value)
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            name = clean(k)
            if name in out:
                raise Refused("workflow_redaction_key_collision")
            out[name] = clean(v)
        return out
    return value


def prepared(snapshot, workspace):
    return native("workflow_prepare", version_key(), workspace=workspace, snapshot=clean(snapshot))


def fingerprint(workspace, *, definition=None, family=None, body=None):
    """Agent-definition fingerprint (Rust); message content is never part of it."""
    args = {"definition": definition} if definition is not None else {"family": family, "body": body}
    return native("workflow_fingerprint", version_key(), workspace=workspace, **args)


def fingerprint_diff(workspace, a, b):
    """Changed part names between two fingerprint results (Rust)."""
    return native("workflow_fingerprint_diff", version_key(), workspace=workspace, a=a, b=b)


ORIGINS = ("captured", "supplied")
APPROVAL_POLICIES = ("manual", "rule")
APPROVAL_RULE_ID = "same-agent-no-new-tools-v1"  # mirrors cc_manifest::workflow::APPROVAL_RULE_ID
PROMOTION_TARGETS = ("regression_case", "baseline", "release_gate", "production")


def actor_ref(actor, workspace):
    return native("workflow_actor", version_key(), workspace=workspace, actor=actor)["actor_ref"]


def seal(value, workspace, context):
    if privacy_mode.current_mode(workspace) == "sealed":
        raise Refused("workflow_content_refused_sealed")
    try:
        return _seal(value, workspace, context)
    except Refused:
        raise
    except Exception:
        raise Refused("workflow_encryption_unavailable") from None


def _seal(value, workspace, context):
    raw = json.dumps({"workspace": workspace, "context": context, "value": value}, allow_nan=False)
    token = key_management.encrypt_for(workspace, raw, column=context)
    if token is None:
        key = privacy_mode.encryption_key()
        if not key:
            raise Refused("workflow_encryption_key_required")
        crypto = _core.EnvelopeCrypto(local_key=key)
        token = crypto.encrypt(raw, key_management.get_ring().org_of(workspace), workspace, context)
    if not isinstance(token, str) or not token.startswith(("ccenc1:", "ccenc2:")):
        raise Refused("workflow_encryption_unavailable")
    return token


def open_sealed(token, workspace, context):
    if privacy_mode.current_mode(workspace) == "sealed":
        raise Refused("workflow_content_refused_sealed")
    try:
        raw = privacy_mode.decrypt(token, workspace=workspace, column=context)
        envelope = json.loads(raw)
    except Exception:
        raise Refused("workflow_decryption_unavailable") from None
    if envelope.get("workspace") != workspace or envelope.get("context") != context:
        raise Refused("workflow_encryption_context_mismatch")
    return envelope["value"]


def _rows(cursor):
    names = [c.name for c in cursor.description]
    return [{k: str(v) if isinstance(v, uuid.UUID) else v.isoformat() if hasattr(v, "isoformat") else v
             for k, v in zip(names, row)} for row in cursor.fetchall()]


class Store:
    """The caller supplies an already scoped connection; every query also filters workspace."""

    def __init__(self, conn, workspace):
        self.conn, self.workspace = conn, workspace

    def list(self):
        return _rows(self.conn.execute("SELECT workflow_id,head_version,created_at FROM cc_workflows WHERE workspace_id=%s ORDER BY created_at DESC LIMIT 100", (self.workspace,)))

    def versions(self, workflow):
        return _rows(self.conn.execute("""SELECT v.*, (a.version_id IS NOT NULL AND a.expires_at > NOW()) AS content_available,
            (SELECT COUNT(DISTINCT COALESCE(l.run_id, l.request_id)) FROM cc_workflow_run_links l
              WHERE l.workspace_id=v.workspace_id AND l.version_id=v.version_id AND l.expires_at > NOW()) AS run_count,
            (SELECT l.counts FROM cc_workflow_run_links l WHERE l.workspace_id=v.workspace_id AND l.version_id=v.version_id
              AND l.expires_at > NOW() AND l.counts IS NOT NULL ORDER BY l.captured_at DESC LIMIT 1) AS last_run_counts,
            r.reviewer_ref FROM cc_workflow_versions v LEFT JOIN cc_workflow_artifacts a
            ON a.workspace_id=v.workspace_id AND a.version_id=v.version_id
            LEFT JOIN cc_workflow_reviews r ON r.workspace_id=v.workspace_id AND r.version_id=v.version_id
            WHERE v.workspace_id=%s AND v.workflow_id=%s ORDER BY v.ordinal DESC LIMIT 100""", (self.workspace, workflow)))

    def get(self, workflow, version, *, content=False):
        rows = _rows(self.conn.execute("""SELECT v.*, r.reviewer_ref FROM cc_workflow_versions v
            LEFT JOIN cc_workflow_reviews r ON r.workspace_id=v.workspace_id AND r.version_id=v.version_id
            WHERE v.workspace_id=%s AND v.workflow_id=%s AND v.version_id=%s""", (self.workspace, workflow, version)))
        if not rows:
            raise KeyError("workflow_version_not_found")
        row = rows[0]
        if content:
            a = self.conn.execute("SELECT ciphertext FROM cc_workflow_artifacts WHERE workspace_id=%s AND workflow_id=%s AND version_id=%s AND expires_at > NOW()", (self.workspace, workflow, version)).fetchone()
            if not a:
                raise KeyError("workflow_content_unavailable")
            context = f"workflow/{workflow}/{version}"
            snapshot = open_sealed(a[0], self.workspace, context)
            normalized = native("workflow_prepare", version_key(), workspace=self.workspace, snapshot=snapshot)
            if normalized["digest"] != row["digest"]:
                raise Refused("workflow_digest_mismatch")
            row["snapshot"] = snapshot
        return row

    def append(self, workflow, parent, snapshot, actor, *, capture_content=False, retention_days=30,
               origin="supplied", run_id=None, definition_fingerprint=None):
        with self.conn.transaction():
            return self._append(workflow, parent, snapshot, actor, capture_content=capture_content, retention_days=retention_days,
                                origin=origin, run_id=run_id, definition_fingerprint=definition_fingerprint)

    def _append(self, workflow, parent, snapshot, actor, *, capture_content=False, retention_days=30,
                origin="supplied", run_id=None, definition_fingerprint=None):
        if origin not in ORIGINS:
            raise Refused("invalid_workflow_origin")
        if run_id is not None and (not isinstance(run_id, str) or not 0 < len(run_id) <= 128):
            raise Refused("invalid_workflow_run_id")
        if definition_fingerprint is not None and (not isinstance(definition_fingerprint, str) or len(definition_fingerprint) != 64
                                                   or any(c not in "0123456789abcdef" for c in definition_fingerprint)):
            raise Refused("invalid_workflow_fingerprint")
        result = prepared(snapshot, self.workspace)
        ref = actor_ref(actor, self.workspace)
        version = str(uuid.uuid4())
        context = f"workflow/{workflow}/{version}"
        # Seal BEFORE any INSERT; key failures can never fall back to plaintext.
        token = seal(result["snapshot"], self.workspace, context) if capture_content else None
        self.conn.execute("INSERT INTO cc_workflows(workspace_id,workflow_id) VALUES (%s,%s) ON CONFLICT DO NOTHING", (self.workspace, workflow))
        head = self.conn.execute("SELECT head_version FROM cc_workflows WHERE workspace_id=%s AND workflow_id=%s FOR UPDATE", (self.workspace, workflow)).fetchone()
        if not head or (str(head[0]) if head[0] else None) != parent:
            raise Conflict("workflow_parent_conflict")
        ordinal = self.conn.execute("SELECT COALESCE(MAX(ordinal),0)+1 FROM cc_workflow_versions WHERE workspace_id=%s AND workflow_id=%s", (self.workspace, workflow)).fetchone()[0]
        self.conn.execute("""INSERT INTO cc_workflow_versions(workspace_id,workflow_id,version_id,parent_version,ordinal,digest,actor_ref,message_count,event_count,captures_content,origin,run_id,definition_fingerprint)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", (self.workspace, workflow, version, parent, ordinal, result["digest"], ref, result["message_count"], result["event_count"], capture_content, origin, run_id, definition_fingerprint))
        if token:
            self.conn.execute("INSERT INTO cc_workflow_artifacts(workspace_id,workflow_id,version_id,ciphertext,expires_at) VALUES (%s,%s,%s,%s,NOW()+make_interval(days=>%s))", (self.workspace, workflow, version, token, retention_days))
        self.conn.execute("UPDATE cc_workflows SET head_version=%s WHERE workspace_id=%s AND workflow_id=%s", (version, self.workspace, workflow))
        return self.get(workflow, version)

    def capture(self, workflow, family, body, mode, *, run_id=None, request_id, content_days=30, metadata_days=180,
                content_cap_bytes=64 * 1024 * 1024, refused=None, request_bytes=0, response_bytes=0, complete=True):
        """One proxied run's capture (origin=captured). The caller holds the transaction. Rust decides (`capture`):
        skip, or which version the run is on; a version is written only when the definition fingerprint differs
        from this workflow's head. Metadata rows hold ids, counts and digests; content is envelope ciphertext."""
        if run_id is not None and (not isinstance(run_id, str) or not 0 < len(run_id) <= 128):
            run_id = None
        self.conn.execute("INSERT INTO cc_workflows(workspace_id,workflow_id) VALUES (%s,%s) ON CONFLICT DO NOTHING", (self.workspace, workflow))
        head = self.conn.execute("""SELECT w.head_version, v.definition_fingerprint FROM cc_workflows w
            LEFT JOIN cc_workflow_versions v ON v.workspace_id=w.workspace_id AND v.version_id=w.head_version
            WHERE w.workspace_id=%s AND w.workflow_id=%s FOR UPDATE OF w""", (self.workspace, workflow)).fetchone()
        parent, latest = (str(head[0]) if head and head[0] else None), (head[1] if head else None)
        used = 0
        if mode == "content":
            used = self.conn.execute("""SELECT COALESCE(SUM(OCTET_LENGTH(a.ciphertext)),0) FROM cc_workflow_artifacts a
                JOIN cc_workflow_versions v ON v.workspace_id=a.workspace_id AND v.version_id=a.version_id
                WHERE a.workspace_id=%s AND v.origin='captured' AND a.expires_at > NOW()""", (self.workspace,)).fetchone()[0]
        d = native("workflow_capture", version_key(), workspace=self.workspace, family=family, body=body, mode=mode,
                   latest=latest, content_bytes=int(used), content_cap=int(content_cap_bytes),
                   request_bytes=int(request_bytes), response_bytes=int(response_bytes), complete=bool(complete))
        for code in (refused, d.get("notice")):
            if code:
                self.capture_notice(code)
        if d["capture"] == "skipped":
            return {"capture": "skipped", "reason": d.get("reason")}
        fp = d["fingerprint"]
        version, created = parent, False
        hit = None
        if d["new_version"] or parent is None:
            # interleaved agents in one workflow: reuse any earlier version with this definition (decision W17)
            hit = self.conn.execute("""SELECT version_id FROM cc_workflow_versions WHERE workspace_id=%s AND workflow_id=%s
                AND definition_fingerprint=%s ORDER BY ordinal DESC LIMIT 1""", (self.workspace, workflow, fp)).fetchone()
            if hit:
                version = str(hit[0])
        if (d["new_version"] or parent is None) and not hit:
            version, created = str(uuid.uuid4()), True
            if d["capture"] == "content" and "snapshot" in d:
                result = prepared(d["snapshot"], self.workspace)  # secret-redacted, revision digest (Rust)
                digest, messages, events = result["digest"], result["message_count"], result["event_count"]
                token = seal(result["snapshot"], self.workspace, f"workflow/{workflow}/{version}")  # before any INSERT
            else:
                digest, messages, events, token = fp, 0, 0, None
            ordinal = self.conn.execute("SELECT COALESCE(MAX(ordinal),0)+1 FROM cc_workflow_versions WHERE workspace_id=%s AND workflow_id=%s", (self.workspace, workflow)).fetchone()[0]
            self.conn.execute("""INSERT INTO cc_workflow_versions(workspace_id,workflow_id,version_id,parent_version,ordinal,digest,actor_ref,message_count,event_count,captures_content,origin,run_id,definition_fingerprint,definition_record)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'captured',%s,%s,%s)""", (self.workspace, workflow, version, parent, ordinal, digest, actor_ref("cc-proxy-capture", self.workspace), messages, events, bool(token), run_id, fp,
                json.dumps(d["record"]) if d.get("record") else None))
            if token:
                self.conn.execute("INSERT INTO cc_workflow_artifacts(workspace_id,workflow_id,version_id,ciphertext,expires_at) VALUES (%s,%s,%s,%s,NOW()+make_interval(days=>%s))", (self.workspace, workflow, version, token, content_days))
            self.conn.execute("UPDATE cc_workflows SET head_version=%s WHERE workspace_id=%s AND workflow_id=%s", (version, self.workspace, workflow))
        counts = d.get("counts")
        self.conn.execute("""INSERT INTO cc_workflow_run_links(workspace_id,request_id,run_id,workflow_id,version_id,expires_at,counts)
            VALUES (%s,%s,%s,%s,%s,NOW()+make_interval(days=>%s),%s) ON CONFLICT DO NOTHING""",
                          (self.workspace, request_id, run_id, workflow, version, metadata_days, json.dumps(counts) if counts else None))
        return {"capture": d["capture"], "workflow_id": workflow, "version_id": version, "new_version": created,
                "fingerprint": fp, "tool_count": d.get("tool_count"), "notice": d.get("notice"), "counts": counts}

    def capture_notice(self, code):
        """Count one fixed notice code for this workspace (never content)."""
        self.conn.execute("""INSERT INTO cc_workflow_capture_notices(workspace_id,code) VALUES (%s,%s)
            ON CONFLICT (workspace_id,code) DO UPDATE SET last_at=NOW(), occurrences=cc_workflow_capture_notices.occurrences+1""",
                          (self.workspace, code[:48]))

    def capture_notices(self):
        """Why content capture stopped or was refused in this workspace (fixed codes and times only)."""
        return _rows(self.conn.execute("SELECT code,first_at,last_at,occurrences FROM cc_workflow_capture_notices WHERE workspace_id=%s ORDER BY last_at DESC", (self.workspace,)))

    def run_versions(self, run_id):
        """The captured versions a run used (ids, ordinals, request counts); empty when the run has no live link."""
        return _rows(self.conn.execute("""SELECT l.workflow_id, l.version_id, v.ordinal, v.origin, COUNT(*) AS requests,
            MAX(l.captured_at) AS last_at FROM cc_workflow_run_links l
            JOIN cc_workflow_versions v ON v.workspace_id=l.workspace_id AND v.version_id=l.version_id
            WHERE l.workspace_id=%s AND l.run_id=%s AND l.expires_at > NOW()
            GROUP BY l.workflow_id, l.version_id, v.ordinal, v.origin ORDER BY MAX(l.captured_at) DESC LIMIT 20""",
            (self.workspace, run_id)))

    def definition_diff(self, workflow, version, other):
        """Which part of the agent definition changed between two versions (Rust `fingerprint_diff` over the stored,
        content-free definition records). Supplied versions have no record: `available` is then false."""
        rows = {r["version_id"]: r for r in _rows(self.conn.execute("""SELECT version_id, ordinal, origin, definition_record
            FROM cc_workflow_versions WHERE workspace_id=%s AND workflow_id=%s AND version_id IN (%s,%s)""",
            (self.workspace, workflow, version, other)))}
        if version not in rows or other not in rows:
            raise KeyError("workflow_version_not_found")
        a, b = rows[version].get("definition_record"), rows[other].get("definition_record")
        head = {"version_id": version, "other": other, "ordinal": rows[version]["ordinal"], "other_ordinal": rows[other]["ordinal"]}
        if not a or not b:
            return {**head, "available": False, "reason": "definition_record_missing"}
        a, b = (json.loads(x) if isinstance(x, str) else x for x in (a, b))
        return {**head, "available": True, **fingerprint_diff(self.workspace, a, b)}

    # Auto workflow capture (slice 4): approval only at promotion. Rust decides the rule and the digest binding;
    # this layer reads rows, writes rows and the audit row in the caller's transaction.
    def _audit(self, actor, action, resource, detail):
        from context_compiler import audit_chain
        audit_chain.append(self.conn, action=action[:50], resource_id=resource[:255], detail=json.dumps(detail, sort_keys=True),
                           actor=(actor or "unknown")[:255])

    def approval_policy(self):
        row = self.conn.execute("SELECT policy, updated_at FROM cc_workflow_approval_policy WHERE workspace_id=%s", (self.workspace,)).fetchone()
        return {"policy": row[0] if row else "manual", "updated_at": row[1].isoformat() if row else None, "rule_id": APPROVAL_RULE_ID}

    def set_approval_policy(self, policy, actor):
        if policy not in APPROVAL_POLICIES:
            raise Refused("invalid_approval_policy")
        old = self.approval_policy()["policy"]
        self.conn.execute("""INSERT INTO cc_workflow_approval_policy(workspace_id,policy,updated_by_ref) VALUES (%s,%s,%s)
            ON CONFLICT (workspace_id) DO UPDATE SET policy=EXCLUDED.policy, updated_by_ref=EXCLUDED.updated_by_ref, updated_at=NOW()""",
                          (self.workspace, policy, actor_ref(actor, self.workspace)))
        self._audit(actor, "workflow.approval_policy.set", self.workspace, {"workspace": self.workspace, "old": old, "new": policy})
        return self.approval_policy()

    def _approval(self, version):
        rows = _rows(self.conn.execute("SELECT version_id, digest, approver_ref, rule_id, approved_at FROM cc_workflow_approvals WHERE workspace_id=%s AND version_id=%s", (self.workspace, version)))
        return rows[0] if rows else None

    def _record(self, row):
        r = row.get("definition_record")
        return json.loads(r) if isinstance(r, str) else r

    def _rule(self, workflow, version, row):
        """Rust `approval_rule` against the last approved other version of the same workflow (same agent)."""
        prev = _rows(self.conn.execute("""SELECT a.workflow_id, v.definition_record FROM cc_workflow_approvals a
            JOIN cc_workflow_versions v ON v.workspace_id=a.workspace_id AND v.version_id=a.version_id
            WHERE a.workspace_id=%s AND a.workflow_id=%s AND a.version_id<>%s ORDER BY a.approved_at DESC LIMIT 1""",
            (self.workspace, workflow, version)))
        approved = {"workflow_id": prev[0]["workflow_id"], "record": self._record(prev[0])} if prev else None
        return native("workflow_approval_rule", version_key(), workspace=self.workspace,
                      candidate={"workflow_id": workflow, "record": self._record(row)}, approved=approved)

    def approval_state(self, workflow, version):
        row = self.get(workflow, version)
        policy = self.approval_policy()["policy"]
        approval = self._approval(version)
        out = {"version_id": version, "digest": row["digest"], "policy": policy, "approval": approval,
               "promotions": _rows(self.conn.execute("SELECT target, promoted_at FROM cc_workflow_promotions WHERE workspace_id=%s AND version_id=%s ORDER BY promoted_at", (self.workspace, version)))}
        if approval is None and policy == "rule":
            out["rule"] = self._rule(workflow, version, row)
        return out

    def approve(self, workflow, version, actor):
        """A person approves one version; bound to that version's digest. The author cannot approve their own."""
        row = self.get(workflow, version)
        ref = actor_ref(actor, self.workspace)
        if row["actor_ref"] == ref:
            raise Refused("distinct_authenticated_reviewer_required")
        if self._approval(version):
            raise Conflict("workflow_already_approved")
        self.conn.execute("INSERT INTO cc_workflow_approvals(workspace_id,workflow_id,version_id,digest,approver_ref) VALUES (%s,%s,%s,%s,%s)",
                          (self.workspace, workflow, version, row["digest"], ref))
        self._audit(actor, "workflow.approve", version, {"workflow_id": workflow, "version_id": version, "digest": row["digest"], "approved_by": "principal"})
        return self.approval_state(workflow, version)

    def promote(self, workflow, version, target, actor, *, rollout_id=None):
        """Promote a version to a regression case, baseline or release gate. Refused without an approval for this
        version's digest; under the `rule` policy the rule may approve first (its own audit row names the rule)."""
        row = self.get(workflow, version)
        approval = self._approval(version)
        if approval is None and self.approval_policy()["policy"] == "rule":
            verdict = self._rule(workflow, version, row)
            if verdict["approve"]:
                self.conn.execute("INSERT INTO cc_workflow_approvals(workspace_id,workflow_id,version_id,digest,rule_id) VALUES (%s,%s,%s,%s,%s)",
                                  (self.workspace, workflow, version, row["digest"], verdict["rule_id"]))
                self._audit(f"rule:{verdict['rule_id']}", "workflow.approve", version,
                            {"workflow_id": workflow, "version_id": version, "digest": row["digest"], "approved_by": "rule", "rule_id": verdict["rule_id"]})
                approval = self._approval(version)
        certificate = None
        if target=="production":
            if rollout_id is None:
                raise Refused("production_certificate_required")
            from context_compiler.assurance_service import Service
            certificate = Service(self.conn,self.workspace).certificate(rollout_id,workflow,version)
            certificate["digest"] = row["digest"]
        check = native("workflow_promotion_check", version_key(), workspace=self.workspace, target=target, digest=row["digest"], approval=approval,certificate=certificate)
        if not check["allowed"]:
            raise Refused(check["reason"])
        self.conn.execute("""INSERT INTO cc_workflow_promotions(workspace_id,workflow_id,version_id,target,digest,promoted_by_ref)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""", (self.workspace, workflow, version, target, row["digest"], actor_ref(actor, self.workspace)))
        self._audit(actor, "workflow.promote", version, {"workflow_id": workflow, "version_id": version, "digest": row["digest"], "target": target,
                    "approved_by": "rule" if approval.get("rule_id") else "principal", "rule_id": approval.get("rule_id"),
                    # certificate-gated production promotion: the certificate is named by its rollout id
                    "certificate_id": certificate["rollout_id"] if certificate else None})
        return {"promoted": True, "target": target, **self.approval_state(workflow, version)}

    def review(self, workflow, version, actor):
        row = self.get(workflow, version, content=True)
        reviewer = actor_ref(actor, self.workspace)
        if row["actor_ref"] == reviewer:
            raise Refused("distinct_authenticated_reviewer_required")
        self.conn.execute("INSERT INTO cc_workflow_reviews(workspace_id,workflow_id,version_id,reviewer_ref) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING", (self.workspace, workflow, version, reviewer))
        return {"version_id": version, "digest": row["digest"], "approved": True}

    def experiments(self, workflow, version):
        self.get(workflow, version)
        return _rows(self.conn.execute("SELECT experiment_id,version_id,created_at FROM cc_workflow_experiments WHERE workspace_id=%s AND workflow_id=%s AND version_id=%s AND expires_at > NOW() ORDER BY created_at DESC LIMIT 100", (self.workspace, workflow, version)))

    def get_experiment(self, workflow, version, experiment):
        row = self.conn.execute("SELECT ciphertext FROM cc_workflow_experiments WHERE workspace_id=%s AND workflow_id=%s AND version_id=%s AND experiment_id=%s AND expires_at > NOW()", (self.workspace, workflow, version, experiment)).fetchone()
        if not row:
            raise KeyError("workflow_experiment_unavailable")
        return open_sealed(row[0], self.workspace, f"experiment/{experiment}")

    def compare(self, workflow, version, other):
        a, b = self.get(workflow, version, content=True), self.get(workflow, other, content=True)
        return native("workflow_compare", version_key(), workspace=self.workspace, snapshot=a["snapshot"], other=b["snapshot"])

    def experiment(self, workflow, version, digest, report, actor, retention_days=30):
        row = self.get(workflow, version, content=True)
        if row["digest"] != digest:
            raise Conflict("workflow_version_digest_conflict")
        if report.get("workflow_reference") != {"workflow_id": workflow, "version_id": version, "digest": digest}:
            raise Conflict("workflow_report_revision_mismatch")
        if not row["reviewer_ref"]:
            # W19: a person's approval of this digest may stand in for the review; a rule approval may not.
            approval = self._approval(version)
            if approval is None or approval.get("rule_id") or not native(
                    "workflow_promotion_check", version_key(), workspace=self.workspace, target="baseline",
                    digest=row["digest"], approval=approval)["allowed"]:
                raise Refused("workflow_revision_review_required")
        # Imported scores are not certified observations. Store the supplied
        # report inside encryption, pinned to a reviewed immutable revision.
        experiment = str(uuid.uuid4())
        token = seal({"report": clean(report), "evidence": "operator_supplied", "promotion_allowed": False}, self.workspace, f"experiment/{experiment}")
        expiry = self.conn.execute("SELECT expires_at FROM cc_workflow_artifacts WHERE workspace_id=%s AND workflow_id=%s AND version_id=%s FOR SHARE", (self.workspace, workflow, version)).fetchone()
        if not expiry:
            raise KeyError("workflow_content_unavailable")
        self.conn.execute("INSERT INTO cc_workflow_experiments(workspace_id,workflow_id,version_id,experiment_id,actor_ref,ciphertext,expires_at) VALUES (%s,%s,%s,%s,%s,%s,LEAST(%s,NOW()+make_interval(days=>%s)))", (self.workspace, workflow, version, experiment, actor_ref(actor, self.workspace), token, expiry[0], retention_days))
        return {"experiment_id": experiment, "version_id": version, "evidence": "operator_supplied", "promotion_allowed": False}

    def delete_content(self, workflow, version):
        self.get(workflow, version)
        self.conn.execute("DELETE FROM cc_workflow_artifacts WHERE workspace_id=%s AND workflow_id=%s AND version_id=%s", (self.workspace, workflow, version))
        self.conn.execute("DELETE FROM cc_workflow_experiments WHERE workspace_id=%s AND workflow_id=%s AND version_id=%s", (self.workspace, workflow, version))
        return {"version_id": version, "content_deleted": True}

    def _evidence_source(self, workflow, version, experiment):
        row = self.get(workflow, version, content=True)
        if not row["reviewer_ref"]:
            raise Refused("workflow_revision_review_required")
        case = row["snapshot"].get("case")
        if not isinstance(case, dict) or case.get("workspace") != self.workspace:
            raise ValueError("workflow_supported_case_required")
        report = self.get_experiment(workflow, version, experiment)["report"]
        reference = {"workflow_id": workflow, "version_id": version, "digest": row["digest"]}
        if report.get("workflow_reference") != reference:
            raise Conflict("workflow_report_revision_mismatch")
        review = native("review", version_key(), case=case, reviewer="app_" + row["reviewer_ref"][:64])
        return row, case, review, report, reference

    def replay_experiment(self, workflow, version, experiment, arm, trial, actor):
        row, case, review, report, reference = self._evidence_source(workflow, version, experiment)
        if arm not in ("baseline", "candidate") or type(trial) is not int or not 0 <= trial < 20:
            raise ValueError("invalid_replay_selector")
        trials = report.get("trials")
        if not isinstance(trials, list) or len(trials) > 40:
            raise ValueError("invalid_replay_trials")
        matches = [r for r in trials if isinstance(r, dict) and r.get("arm") == arm and type(r.get("trial")) is int and r["trial"] == trial]
        if len(matches) != 1:
            raise ValueError("replay_trial_missing_or_duplicate")
        result = native("replay", version_key(), case=case, review=review, arm=arm, transcript=matches[0].get("transcript"))
        stored = self.experiment(workflow, version, row["digest"], {
            "workflow_reference": reference, "source_experiment_id": experiment,
            "kind": "recorded_fixture_replay", "result": result}, actor)
        return {"result": result, "stored": stored}

    def release_evidence(self, workflow, version, sources, criteria, actor):
        if not isinstance(sources, list) or not 1 <= len(sources) <= 100 or not isinstance(criteria, dict):
            raise ValueError("invalid_release_sources")
        target = self.get(workflow, version, content=True)
        receipts, references = [], []
        for source in sources:
            if not isinstance(source, dict) or set(source) != {"workflow_id", "version_id", "experiment_id"}:
                raise ValueError("invalid_release_source")
            source = {k: str(uuid.UUID(v)) for k, v in source.items()}
            _, case, review, report, reference = self._evidence_source(source["workflow_id"], source["version_id"], source["experiment_id"])
            receipts.append(native("case_evidence", version_key(), case=case, review=review, report=report))
            references.append({**reference, "experiment_id": source["experiment_id"]})
        result = native("release_assess", version_key(), workspace=self.workspace, receipts=receipts, criteria=criteria)
        stored = self.experiment(workflow, version, target["digest"], {
            "workflow_reference": {"workflow_id": workflow, "version_id": version, "digest": target["digest"]},
            "kind": "diagnostic_release_evidence", "sources": references, "receipts": receipts, "result": result}, actor)
        return {"result": result, "stored": stored}

    def expire(self):
        return purge_expired(self.conn, workspace=self.workspace)
