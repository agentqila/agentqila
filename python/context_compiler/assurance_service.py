"""Transactional host I/O for approved roots, isolated replay and observed rollouts.

Callers hold a workspace-scoped database transaction. No public method accepts
an execution's provenance from an HTTP client. Decisions use the native core.
"""
import json
import os
import uuid

from context_compiler import workflow_store
from context_compiler.assurance import Refused, install_id, native, seed, sign
from context_compiler.assurance_store import Store, Conflict


def document(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Service:
    def __init__(self, conn, workspace):
        self.conn, self.workspace = conn, workspace
        self.store = Store(conn, workspace)
        self.workflows = workflow_store.Store(conn, workspace)

    def propose(self, kind, config, actor):
        data = native("registry_propose", kind=kind, config=config,
                      actor_ref=workflow_store.actor_ref(actor, self.workspace))
        return self.store.append(kind, str(uuid.uuid4()), data, actor, state="pending")

    def registry_action(self, kind, object_id, revision, action, actor):
        if kind not in ("observer", "replay_profile"):
            raise Refused("invalid_assurance_registry_kind")
        row = self.store.get(kind, object_id, lock=True)
        if revision != row["revision"]:
            raise Conflict("assurance_revision_conflict")
        data = native("registry_transition", record=row["data"], action=action,
                      actor_ref=workflow_store.actor_ref(actor, self.workspace))
        return self.store.append(kind, object_id, data, actor, state=data["state"], expected_revision=revision)

    def active(self, kind, object_id):
        row = self.store.get(kind, object_id, lock=True)
        config = native("registry_active", record=row["data"])["config"]
        return row, config

    def propose_peer(self, config, actor):
        from context_compiler import a2a_store
        if not isinstance(config,dict):
            raise ValueError("invalid_peer_config")
        local_url = a2a_store.check_url(os.environ.get("CC_FEDERATION_PUBLIC_URL",""))
        a2a_store.check_url(config.get("remote_url"))
        data = native("peer_propose",config=config,local_install=install_id(),workspace=self.workspace,
            local_url=local_url,local_public_key=native("public_key",secret=seed("CC_ASSURANCE_SIGNING_KEY"))["public_key"],
            now=self.store.now(),allow_loopback=a2a_store.loopback_allowed())
        return self.store.append("peer",str(uuid.uuid4()),data,actor,state="pending")

    def peer_proof(self, object_id):
        row = self.store.get("peer",object_id,lock=True)
        body = document(native("peer_invitation",agreement=row["data"]))
        token = sign("peer_agreement",self.workspace,object_id,row["data"]["revision"],row["data"]["remote_install"],body,
            seed("CC_ASSURANCE_SIGNING_KEY"),now=self.store.now())
        return {"object_id":object_id,"body":body,"token":token}

    def peer_action(self, object_id, revision, action, actor, proof=None):
        row = self.store.get("peer",object_id,lock=True)
        if row["revision"]!=revision:
            raise Conflict("assurance_revision_conflict")
        data = row["data"]
        if action=="confirm":
            claims = native("verify",purpose="peer_agreement",object_id=proof["object_id"],revision=data["revision"],
                issuer=data["remote_install"],audience=install_id(),workspace=data["remote_workspace"],
                public_key=data["remote_public_key"],token=proof["token"],body=proof["body"],now=self.store.now())["claims"]
            confirmed = native("peer_confirm",agreement=data,proof=json.loads(proof["body"]),verified_claims=claims)
            self.store.consume(claims["issuer"],"peer_agreement",claims["nonce"],claims["expires_at"])
        elif action=="revoke":
            confirmed = {**data,"enabled":False,"revoked":True,"state":"revoked"}
        else:
            raise Refused("invalid_peer_action")
        return self.store.append("peer",object_id,confirmed,actor,state=confirmed["state"],expected_revision=revision)

    def approved_version(self, workflow_id, version_id, *, content=False):
        row = self.workflows.get(workflow_id, version_id, content=content)
        verdict = workflow_store.native("workflow_promotion_check", workflow_store.version_key(),
            workspace=self.workspace, target="baseline", digest=row["digest"], approval=self.workflows._approval(version_id))
        if not verdict["allowed"]:
            raise Refused(verdict["reason"])
        return row

    def replay(self, workflow_id, version_id, profile_id, actor, runner=None):
        # Hold the approved profile lock through launch/persistence, so revocation
        # cannot race an execution into claiming the newer trust epoch.
        profile, config = self.active("replay_profile", profile_id)
        version = self.approved_version(workflow_id, version_id, content=True)
        definition = version["snapshot"]["configuration"].get("external_replay")
        native("replay_definition", definition=definition, profile_id=profile_id)
        if runner is None:
            from context_compiler.external_replay import DockerRunner
            runner = DockerRunner()
        result = runner.execute(config, definition["initial_input"], definition["events"])
        execution_id = str(uuid.UUID(result["execution_id"]))
        # Artifact retention and privacy policy are the same as workflow content.
        # Persist no transcript or adapter output in the metadata columns.
        data = {"workflow_id":workflow_id,"version_id":version_id,"digest":version["digest"],
                "profile_id":profile_id,"profile_revision":profile["revision"],"result":result}
        saved = self.store.append("replay_execution", execution_id, data, actor, state="complete", retention_days=30)
        return {"execution_id":execution_id,"revision":saved["revision"],"verified":True,
                "source_evidence":"isolated_recorded_agent_execution","promotion_allowed":False}

    def verify(self, purpose, object_id, revision, issuer, public_key, token, body):
        checked = native("verify", purpose=purpose, object_id=object_id, revision=revision, issuer=issuer,
            audience=install_id(), workspace=self.workspace, public_key=public_key,
            token=token, body=body, now=self.store.now())["claims"]
        self.store.consume(issuer, purpose, checked["nonce"], checked["expires_at"])
        return checked

    def plan_rollout(self, candidate, baseline, policy, observers, deployment_observer, actor):
        candidate = {k:str(uuid.UUID(candidate[k])) for k in ("workflow_id", "version_id")}
        baseline = {k:str(uuid.UUID(baseline[k])) for k in ("workflow_id", "version_id")}
        c = self.approved_version(**candidate)
        b = self.approved_version(**baseline)
        roots = {}
        for object_id in sorted(set(observers + [deployment_observer])):
            row, config = self.active("observer", object_id)
            roots[object_id] = {"revision":row["revision"],"epoch":row["epoch"],"config":config}
        data = native("rollout_plan", candidate={**candidate,"digest":c["digest"],"fingerprint":c["definition_fingerprint"]},
            baseline={**baseline,"digest":b["digest"],"fingerprint":b["definition_fingerprint"]},
            policy=policy, observers=observers, deployment_observer=deployment_observer, roots=roots,
            approval_policy=self.workflows.approval_policy())
        return self.store.append("rollout", str(uuid.uuid4()), data, actor, state="planned")

    def _current(self, rollout):
        data = rollout["data"]
        native("rollout_policy_current",expected=data["approval_policy"],current=self.workflows.approval_policy())
        for object_id, expected in sorted(data["roots"].items()):
            row, _ = self.active("observer", object_id)
            if row["revision"] != expected["revision"]:
                raise Refused("production_evidence_invalidated")
        for reference in (data["candidate"], data["baseline"]):
            current = self.approved_version(reference["workflow_id"], reference["version_id"])
            if current["digest"] != reference["digest"]:
                raise Refused("production_evidence_invalidated")
        head = self.conn.execute("SELECT head_version::text FROM cc_workflows WHERE workspace_id=%s AND workflow_id=%s FOR UPDATE",
            (self.workspace,data["candidate"]["workflow_id"])).fetchone()
        if not head or head[0] != data["candidate"]["version_id"]:
            raise Refused("production_artifact_changed")

    def deployment(self, rollout_id, observer_id, token, body, actor):
        rollout = self.store.get("rollout",rollout_id,lock=True)
        if rollout["state"]!="rollback_required":
            self._current(rollout)
        data = rollout["data"]
        if observer_id != data["deployment_observer"]:
            raise Refused("deployment_observer_not_authorized")
        row, config = self.active("observer",observer_id)
        observation = json.loads(body)
        expected = data["baseline"]["digest"] if rollout["state"]=="rollback_required" and observation.get("percent")==0 else data["candidate"]["digest"]
        claims = self.verify("deployment_observation",rollout_id,expected,observer_id,config["public_key"],token,body)
        verified = native("deployment_validate", observation=observation, verified_claims=claims,
            rollout_id=rollout_id, rollout=data, observer=config, now=self.store.now())
        saved = self.store.append("deployment",rollout_id,{**verified,"observer_id":observer_id,"observer_revision":row["revision"],
            "token":token,"body":body},actor,state="active",expected_revision=self._revision("deployment",rollout_id))
        if rollout["state"]=="canary" and verified["observed_at"]>data["started_at"]:
            self.store.append("rollout",rollout_id,{**data,"started_at":verified["observed_at"]},actor,
                state="canary",expected_revision=rollout["revision"])
        return saved

    def _revision(self, kind, object_id):
        row = self.conn.execute("SELECT revision FROM cc_assurance_heads WHERE workspace_id=%s AND kind=%s AND object_id=%s ORDER BY epoch DESC LIMIT 1",
            (self.workspace,kind,object_id)).fetchone()
        return row[0] if row else None

    def observation(self, rollout_id, observer_id, token, body, actor):
        rollout = self.store.get("rollout",rollout_id,lock=True)
        self._current(rollout)
        if observer_id not in rollout["data"]["observers"]:
            raise Refused("production_observer_not_authorized")
        row, config = self.active("observer",observer_id)
        observation = json.loads(body)
        run_id = str(uuid.UUID(observation["run_id"]))
        execution = self.store.get("execution",run_id)["data"]
        deployment = self.store.get("deployment",rollout_id)["data"]
        claims = self.verify("production_outcome",run_id,observation["revision"],observer_id,config["public_key"],token,body)
        verified = native("production_observation",observation=observation,execution=execution,deployment=deployment,
            rollout_id=rollout_id,window_id=rollout["data"]["window_id"],verified_claims=claims,
            observer={**config,"id":observer_id,"epoch":row["epoch"],"enabled":True,"approved":True},now=self.store.now())
        key = str(uuid.uuid5(uuid.UUID(run_id),observation["category"]))
        saved = self.store.append("production_observation",key,{"verified":verified,"token":token,"body":body,
            "observer_revision":row["revision"]},actor,state="complete",retention_days=30)
        return {"object_id":key,"revision":saved["revision"],"verified":True}

    def _evidence(self, rollout_id, data):
        # Bounded server-owned inventory. The client cannot omit failed assignments
        # or select a favourable subset of signed observations.
        executions = self._all("execution", 20_000)
        def selected(record):
            expected = data.get("baseline_window_id") if data.get("stage")==4 and record.get("arm")=="baseline" else data.get("window_id")
            return record.get("rollout_id")==rollout_id and record.get("window_id")==expected
        assignments = [r["data"] for r in executions if selected(r["data"])]
        records = []
        for row in self._all("production_observation",80_000):
            record = row["data"]["verified"]
            if not selected(record):
                continue
            observer, _ = self.active("observer",record["observer_id"])
            records.append({**record,"current_observer_epoch":observer["epoch"],"observer_enabled":True})
        return {"policy":data["policy"],"rollout_id":rollout_id,"window_id":data["window_id"],
            "deployment_id":self.store.get("deployment",rollout_id)["data"]["deployment_id"],"baseline_deployment_id":data.get("baseline_deployment_id"),
            "baseline_window_id":data.get("baseline_window_id"),"baseline_started_at":data.get("baseline_started_at"),
            "started_at":data["started_at"],"now":self.store.now(),"assignments":assignments,"records":records}

    def _all(self, kind, limit):
        ids = self.conn.execute("""SELECT r.object_id::text FROM cc_assurance_records r
            JOIN cc_assurance_heads h USING (workspace_id,kind,object_id,epoch,revision)
            WHERE r.workspace_id=%s AND r.kind=%s AND (r.expires_at IS NULL OR r.expires_at>NOW())
            AND h.epoch=(SELECT MAX(epoch) FROM cc_assurance_heads WHERE workspace_id=h.workspace_id AND kind=h.kind AND object_id=h.object_id)
            ORDER BY r.object_id LIMIT %s""",(self.workspace,kind,limit+1)).fetchall()
        if len(ids)>limit:
            raise Refused("production_evidence_bounds")
        return [self.store.get(kind,row[0]) for row in ids]

    def rollout_action(self, rollout_id, revision, action, actor):
        rollout = self.store.get("rollout",rollout_id,lock=True)
        if rollout["revision"] != revision:
            raise Conflict("assurance_revision_conflict")
        data = rollout["data"]
        if action not in ("abort","rollback_confirm"):
            try:
                self._current(rollout)
            except (Refused,KeyError):
                if rollout["state"] not in ("planned","canary","certified"):
                    raise
                return self.store.append("rollout",rollout_id,{**data,"state":"rollback_required","certified":False,
                    "reason":"production_trust_or_artifact_changed"},actor,state="rollback_required",expected_revision=revision)
        deployment = None
        if action in ("advance","rollback_confirm"):
            deployment = self.store.get("deployment",rollout_id)["data"]
        try:
            transition = native("rollout_transition",state=rollout["state"],action=action,stage=data.get("stage",0),
                approval_valid=True,revision_current=True,observers_current=True,
                deployment_verified=bool(deployment and deployment["window_id"]==data.get("window_id")),
                baseline_deployment_verified=bool(deployment and deployment["percent"]==0),
                deployment_percent=deployment["percent"] if deployment else None,
                deployment_observed_at=deployment["observed_at"] if deployment else None,
                evidence=self._evidence(rollout_id,data) if action=="advance" else None)
        except Refused as error:
            if action!="advance" or str(error) not in ("production_execution_binding_missing","production_evidence_invalidated","unassigned_production_evidence"):
                raise
            transition={"state":"rollback_required","stage":data["stage"],"percent":data["percent"],"certified":False,
                "reason":"production_execution_or_deployment_changed"}
        updated = {**data,**transition}
        if transition["state"]=="canary":
            if data.get("stage")==3:
                updated.update(baseline_window_id=data["window_id"],baseline_started_at=data["started_at"],baseline_deployment_id=deployment["deployment_id"])
            updated.update(window_id=str(uuid.uuid4()),started_at=self.store.now())
        saved = self.store.append("rollout",rollout_id,updated,actor,state=transition["state"],expected_revision=revision)
        if transition["certified"]:
            now = self.store.now()
            certificate = {"rollout_id":rollout_id,"rollout_revision":saved["revision"],"candidate":data["candidate"],
                "window_id":data["window_id"],"started_at":data["started_at"],"observed_at":now,
                "expires_at":now+transition["evidence"]["certificate_ttl_s"],"deployment_revision":self._revision("deployment",rollout_id),
                "signer_public_key":native("public_key",secret=seed("CC_ASSURANCE_SIGNING_KEY"))["public_key"]}
            body = document(certificate)
            token = sign("rollout_certificate",self.workspace,rollout_id,data["candidate"]["digest"],install_id(),body,
                seed("CC_ASSURANCE_SIGNING_KEY"),ttl=transition["evidence"]["certificate_ttl_s"],now=now)
            self.store.append("certificate",rollout_id,{"certificate":certificate,"body":body,"token":token},actor,
                state="certified",expected_revision=self._revision("certificate",rollout_id),retention_days=30)
        return saved

    def certificate(self, rollout_id, workflow_id, version_id):
        rollout = self.store.get("rollout",rollout_id,lock=True)
        self._current(rollout)
        row = self.store.get("certificate",rollout_id)
        certificate = row["data"]["certificate"]
        public = native("public_key",secret=seed("CC_ASSURANCE_SIGNING_KEY"))["public_key"]
        native("certificate_validate",certificate=certificate,rollout=rollout["data"],state=rollout["state"],
            rollout_revision=rollout["revision"],deployment_revision=self._revision("deployment",rollout_id),
            workflow_id=workflow_id,version_id=version_id,public_key=public,now=self.store.now())
        native("verify",purpose="rollout_certificate",object_id=rollout_id,revision=certificate["candidate"]["digest"],
            issuer=install_id(),audience=install_id(),workspace=self.workspace,public_key=public,
            token=row["data"]["token"],body=row["data"]["body"],now=self.store.now())
        return {"certified":True,"rollout_id":rollout_id,"expires_at":certificate["expires_at"]}
