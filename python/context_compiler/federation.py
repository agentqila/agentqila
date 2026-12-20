"""Bilateral federation transport. Every foreign call re-enters the ordinary A2A gate.

The proxy owns this object and supplies authenticated local identities. Assertions
are never accepted as dashboard credentials or as replacement catalog grants.
"""
import json
import time
import uuid

from context_compiler import catalog, client_profiles
from context_compiler.a2a_gateway import Upstream
from context_compiler.assurance import Refused, install_id, native, seed, sign
from context_compiler.assurance_service import Service, document
from context_compiler.tool_access import _ident_parts

MAX_BYTES = 1024*1024


class Federation:
    def __init__(self, pool, access, gateway, transport=None, *, host_identity=None, host_key=None):
        self.pool, self.access, self.gateway = pool, access, gateway
        self.transport = transport or self._transport
        self.host_identity, self.host_key = host_identity, host_key

    def _install(self):
        return self.host_identity or install_id()

    def _key(self):
        return self.host_key if self.host_key is not None else seed("CC_ASSURANCE_SIGNING_KEY")

    @staticmethod
    def _transport(url, packet):
        response = Upstream({"endpoint":url}).rpc(document(packet).encode(),deadline=time.monotonic()+20)
        try:
            if response.status != 200 or response.content_type != "application/json":
                raise Refused("peer_transport_refused")
            return json.loads(response.body(2*MAX_BYTES))
        finally:
            response.close()

    def _peer(self, service, remote_install):
        rows = [r for r in service._all("peer",200) if r["data"].get("remote_install")==remote_install
                and r["data"].get("enabled") is True and r["state"]=="active" and r["data"].get("expires_at",0)>service.store.now()]
        if len(rows)!=1:
            raise Refused("peer_agreement_unavailable")
        return service.store.get("peer",rows[0]["object_id"],lock=True)

    def _active(self, data, now):
        # The native accept decision repeats these checks at the receiving side.
        public = native("public_key",secret=self._key())["public_key"]
        native("peer_active",agreement=data,public_key=public,install_id=self._install(),now=now)

    def _reserve(self, service, peer, request_id):
        row = service.conn.execute("""SELECT COUNT(*) FILTER (WHERE started_at>NOW()-INTERVAL '60 seconds'),
            COUNT(*) FILTER (WHERE running AND expires_at>NOW()) FROM cc_peer_requests
            WHERE workspace_id=%s AND peer_id=%s""",(service.workspace,peer["object_id"])).fetchone()
        native("peer_budget",agreement=peer["data"],requests=row[0],running=row[1])
        inserted = service.conn.execute("""INSERT INTO cc_peer_requests(workspace_id,peer_id,request_id) VALUES (%s,%s,%s)
            ON CONFLICT DO NOTHING RETURNING request_id""",(service.workspace,peer["object_id"],request_id)).fetchone()
        if not inserted:
            raise Refused("peer_request_already_consumed")

    def _finish(self, workspace, peer_id, request_id):
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE cc_peer_requests SET running=FALSE WHERE workspace_id=%s AND peer_id=%s AND request_id=%s",
                (workspace,peer_id,request_id))

    def _authorize(self, data, workspace, chain, headers, *, inbound=False, target=None):
        policy = self.access.policy.get()
        asset = target if inbound else data["local_asset_id"]
        matches = [r for r in policy.a2a if r.get("asset_id")==asset]
        if len(matches)!=1:
            raise Refused("peer_asset_unavailable")
        row = matches[0]
        if row.get("status")!="approved" or row.get("approved_digest")!=data["local_card_revision"]:
            raise Refused("peer_card_revision_changed")
        decision = catalog.agent_decide(policy.snapshot,self.access.principals(chain,"operator"),workspace,
            {"asset":asset,"status":"approved","max_depth":data["max_hops"]})
        restriction = client_profiles.capability("peer",data["remote_install"],"/federation",headers,
            depth=len(chain)-1,catalog_max_depth=data["max_hops"],caller=chain[-1],workspace=workspace)
        if not decision["allowed"] or not restriction["allowed"]:
            raise Refused("peer_catalog_or_profile_denied")
        if inbound and not client_profiles.inbound_agent(asset,chain[-1])["allowed"]:
            raise Refused("peer_catalog_or_profile_denied")
        return row

    def send(self, workspace, peer_id, target, identity, request, headers=()):
        ws,principal,chain,_,_ = _ident_parts(identity)
        if ws!=workspace or not principal or not chain:
            raise Refused("peer_authenticated_principal_required")
        # Lineage arrives only through a host-verified identity, never through body fields.
        lineage = identity.get("federation") or (identity.get("delegation") or {}).get("federation") or {}
        visited = lineage.get("visited",[self._install()])
        if visited[-1]!=self._install():
            raise Refused("peer_cycle_or_depth")
        request_id = str(uuid.uuid4())
        with self.pool.connection() as conn, conn.transaction():
            service = Service(conn,workspace)
            peer = service.store.get("peer",peer_id,lock=True)
            data = peer["data"]
            self._active(data,service.store.now())
            self._authorize(data,workspace,chain,headers)
            if target not in data["remote_allowed_assets"] or data["remote_install"] in visited or len(visited)>data["max_hops"]:
                raise Refused("peer_target_or_depth_denied")
            self._reserve(service,peer,request_id)
            envelope = {"schema":1,"request_id":request_id,"chain_id":lineage.get("chain_id",str(uuid.uuid4())),
                "target_install":data["remote_install"],"target_workspace":data["remote_workspace"],
                "target_asset":target,"chain":chain,"visited":visited,"request":request}
            body = document(envelope)
            if len(body.encode())>MAX_BYTES:
                raise Refused("peer_body_limit")
            token = sign("peer_call",workspace,request_id,data["revision"],data["remote_install"],body,
                self._key(),now=service.store.now(),issuer=self._install())
        try:
            packet = self.transport(data["remote_url"].rstrip("/")+"/"+data["remote_workspace"]+"/"+self._install(),
                {"object_id":request_id,"token":token,"body":body})
            with self.pool.connection() as conn, conn.transaction():
                service = Service(conn,workspace)
                current = service.store.get("peer",peer_id,lock=True)
                self._active(current["data"],service.store.now())
                if current["revision"]!=peer["revision"]:
                    raise Refused("peer_agreement_changed")
                claims = native("verify",purpose="peer_reply",object_id=request_id,revision=data["revision"],
                    issuer=data["remote_install"],audience=self._install(),workspace=data["remote_workspace"],public_key=data["remote_public_key"],
                    token=packet["token"],body=packet["body"],now=service.store.now())["claims"]
                service.store.consume(claims["issuer"],"peer_reply",claims["nonce"],claims["expires_at"])
                result = json.loads(packet["body"])
                if result.get("request_id")!=request_id:
                    raise Refused("peer_reply_binding_mismatch")
                return result
        finally:
            self._finish(workspace,peer_id,request_id)

    def receive(self, workspace, remote_install, packet):
        if set(packet)!={"object_id","token","body"} or not isinstance(packet["body"],str) or len(packet["body"].encode())>MAX_BYTES:
            raise Refused("invalid_peer_packet")
        with self.pool.connection() as conn, conn.transaction():
            service = Service(conn,workspace)
            peer = self._peer(service,remote_install)
            data = peer["data"]
            self._active(data,service.store.now())
            claims = native("verify",purpose="peer_call",object_id=packet["object_id"],revision=data["revision"],
                issuer=remote_install,audience=self._install(),workspace=data["remote_workspace"],public_key=data["remote_public_key"],
                token=packet["token"],body=packet["body"],now=service.store.now())["claims"]
            mapped = native("peer_accept",agreement=data,verified_claims=claims,envelope=json.loads(packet["body"]),now=service.store.now())
            row = self._authorize(data,workspace,mapped["chain"],(),inbound=True,target=mapped["target_asset"])
            service.store.consume(remote_install,"peer_call",claims["nonce"],claims["expires_at"])
            self._reserve(service,peer,mapped["foreign_request_id"])
        # Nonce and lease commit BEFORE any external effect. A failed or disconnected
        # call remains consumed; callers need a new assertion and request id to retry.
        try:
            identity = {"workspace":workspace,"chain":mapped["chain"],"role":"operator",
                "federation":{"visited":mapped["visited"],"chain_id":mapped["chain_id"]},
                "delegation":{"depth":len(mapped["visited"])-1},"federation_deadline":time.monotonic()+20}
            response = self.gateway.handle("POST",workspace,row["name"],identity,{"A2A-Version":"1.0"},document(mapped["request"]).encode())
            try:
                if response.streaming:
                    raise Refused("peer_streaming_not_supported")
                raw = b"".join(response.body)
                if len(raw)>MAX_BYTES:
                    raise Refused("peer_reply_limit")
                body = document({"request_id":mapped["foreign_request_id"],"status":response.status,"body":raw.decode("utf-8")})
            finally:
                response.close()
            with self.pool.connection() as conn, conn.transaction():
                service = Service(conn,workspace)
                current = service.store.get("peer",peer["object_id"],lock=True)
                self._active(current["data"],service.store.now())
                if current["revision"]!=peer["revision"]:
                    raise Refused("peer_agreement_changed")
                token = sign("peer_reply",workspace,mapped["foreign_request_id"],data["revision"],remote_install,body,
                    self._key(),now=service.store.now(),issuer=self._install())
                return {"body":body,"token":token}
        finally:
            self._finish(workspace,peer["object_id"],mapped["foreign_request_id"])
