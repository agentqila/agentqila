"""Encrypted append-only assurance revisions. Host I/O only; trust decisions are native."""
import contextlib
import uuid

from context_compiler import key_management, workflow_store
from context_compiler.assurance import Refused, native

KINDS = ("peer", "observer", "replay_profile", "replay_execution", "production_observation", "rollout", "certificate", "deployment", "execution")


class Conflict(ValueError):
    """Reload before changing an assurance object that acquired a newer revision."""


class Store:
    def __init__(self, conn, workspace):
        self.conn, self.workspace = conn, workspace

    @contextlib.contextmanager
    def _organization(self):
        row = self.conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id=%s", (self.workspace,)).fetchone()
        if not row:
            raise Refused("assurance_workspace_required")
        token = key_management.CURRENT_ORG.set(row[0])
        try:
            yield
        finally:
            key_management.CURRENT_ORG.reset(token)

    def now(self):
        return int(self.conn.execute("SELECT EXTRACT(EPOCH FROM clock_timestamp())::bigint").fetchone()[0])

    def get(self, kind, object_id, *, lock=False):
        object_id = str(uuid.UUID(object_id))
        if lock:
            self.conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self.workspace+"/"+kind+"/"+object_id,))
        row = self.conn.execute("""SELECT r.record_id::text,r.epoch,r.revision,r.state,r.actor_ref FROM cc_assurance_records r
            JOIN cc_assurance_heads h USING (workspace_id,kind,object_id,epoch,revision)
            WHERE r.workspace_id=%s AND r.kind=%s AND r.object_id=%s
            AND h.epoch=(SELECT MAX(epoch) FROM cc_assurance_heads WHERE workspace_id=h.workspace_id AND kind=h.kind AND object_id=h.object_id)""", (self.workspace,kind,object_id)).fetchone()
        if not row:
            raise KeyError("assurance_object_unavailable")
        record, epoch, digest, state, actor = row
        token = self.conn.execute("""SELECT ciphertext FROM cc_assurance_records WHERE workspace_id=%s AND record_id=%s
            AND (expires_at IS NULL OR expires_at>NOW())""", (self.workspace,record)).fetchone()
        if not token:
            raise KeyError("assurance_object_expired")
        with self._organization():
            value = workflow_store.open_sealed(token[0],self.workspace,f"assurance/{kind}/{record}")
        native("record_verify",value=value,digest=digest,secret=workflow_store.version_key(),
            metadata={"kind":kind,"object_id":object_id,"workspace":self.workspace,"record_id":record,"epoch":epoch,"state":state,"actor_ref":actor})
        return {**value,"revision":digest}

    def append(self, kind, object_id, data, actor, *, state, expected_revision=None, retention_days=None):
        if kind not in KINDS:
            raise ValueError("invalid_assurance_kind")
        object_id = str(uuid.UUID(object_id))
        self.conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self.workspace+"/"+kind+"/"+object_id,))
        # Heads survive ciphertext retention. Expiry must never resurrect an older
        # approval, reset an epoch, or make an old object id reusable.
        previous = self.conn.execute("""SELECT epoch,revision FROM cc_assurance_heads
            WHERE workspace_id=%s AND kind=%s AND object_id=%s ORDER BY epoch DESC LIMIT 1""", (self.workspace,kind,object_id)).fetchone()
        if (previous[1] if previous else None) != expected_revision:
            raise Conflict("assurance_revision_conflict")
        record = str(uuid.uuid4())
        value = {"schema":1,"workspace":self.workspace,"kind":kind,"object_id":object_id,"record_id":record,
            "epoch":previous[0]+1 if previous else 1,"state":state,"actor_ref":workflow_store.actor_ref(actor,self.workspace),"data":data}
        digest = native("record_digest",value=value,secret=workflow_store.version_key())["digest"]
        # Configuration and explicit replay/observer payloads share mandatory
        # envelope encryption. Content-bearing receipts have bounded retention.
        with self._organization():
            token = workflow_store._seal(value,self.workspace,f"assurance/{kind}/{record}")
        if retention_days is not None and (type(retention_days) is not int or not 1<=retention_days<=365):
            raise ValueError("invalid_assurance_retention")
        self.conn.execute("""INSERT INTO cc_assurance_records(workspace_id,kind,object_id,record_id,epoch,revision,state,actor_ref,ciphertext,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s::int IS NULL THEN NULL ELSE NOW()+make_interval(days=>%s) END)""",
            (self.workspace,kind,object_id,record,value["epoch"],digest,state,value["actor_ref"],token,retention_days,retention_days))
        self.conn.execute("""INSERT INTO cc_assurance_heads(workspace_id,kind,object_id,epoch,revision)
            VALUES (%s,%s,%s,%s,%s)""",
            (self.workspace,kind,object_id,value["epoch"],digest))
        return {**value,"revision":digest}

    def consume(self, issuer, purpose, nonce, expires_at):
        nonce = str(uuid.UUID(nonce))
        issuer_ref = workflow_store.actor_ref(issuer,self.workspace)
        inserted = self.conn.execute("""INSERT INTO cc_assurance_nonces(workspace_id,issuer_ref,purpose,nonce,expires_at)
            VALUES (%s,%s,%s,%s,to_timestamp(%s)) ON CONFLICT DO NOTHING RETURNING nonce""",
            (self.workspace,issuer_ref,purpose,nonce,expires_at)).fetchone()
        if not inserted:
            raise Refused("assurance_replay_detected")

    def listing(self, kind):
        rows = self.conn.execute("""SELECT r.object_id::text,r.epoch,r.revision,r.state,r.created_at
            FROM cc_assurance_records r JOIN cc_assurance_heads h USING (workspace_id,kind,object_id,epoch,revision)
            WHERE r.workspace_id=%s AND r.kind=%s AND (r.expires_at IS NULL OR r.expires_at>NOW())
            AND h.epoch=(SELECT MAX(epoch) FROM cc_assurance_heads WHERE workspace_id=h.workspace_id AND kind=h.kind AND object_id=h.object_id)
            ORDER BY r.object_id LIMIT 200""",(self.workspace,kind)).fetchall()
        return [{"object_id":row[0],"epoch":row[1],"revision":row[2],"state":row[3],"created_at":row[4].isoformat()} for row in rows]
