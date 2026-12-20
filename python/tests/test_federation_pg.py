"""Two owned HTTP installations, two fake agents, pinned bilateral roots and real catalog/A2A gates."""
import contextlib
import json
import threading
import uuid
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer

import pytest
from _scratch_pg import requires_postgres,scratch_dsn
from context_compiler import client_profiles
from context_compiler.assurance import Refused,native
from context_compiler.assurance_service import Service
from context_compiler.federation import Federation
from fake_a2a import FakeA2A
from test_a2a_gateway import World
from test_assurance_pg import keys  # noqa: F401 - shared key/privacy isolation fixture

pytestmark=requires_postgres


class Installation:
    def __init__(self,world,name,key):
        self.world,self.name,self.key=world,name,key
        self.federation=Federation(world.pool,world.access,world.gateway,host_identity=name,host_key=key)
        self.packets=[]
        owner=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                packet=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                owner.packets.append(packet)
                try:
                    parts=self.path.split('/')
                    result=owner.federation.receive(parts[2],parts[3],packet)
                    status=200
                except Refused as error:
                    status,result=403,{"error":str(error)}
                except Exception:
                    status,result=503,{"error":"peer_unavailable"}
                body=json.dumps(result).encode()
                self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)));self.end_headers()
                self.wfile.write(body)
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.url='http://127.0.0.1:'+str(self.server.server_port)+'/federation'

    def close(self):
        self.server.shutdown();self.server.server_close();self.thread.join(timeout=2)
        self.world.gateway.close()


@pytest.fixture
def installations(monkeypatch,tmp_path):
    monkeypatch.setenv('CC_A2A_ALLOW_LOOPBACK_HTTP','1')
    monkeypatch.delenv('CC_AGENT_CLIENT_PROFILES',raising=False)
    profiles=tmp_path/'clients.json'
    profiles.write_text(json.dumps({"default_client":{"agents":{"reach":"all","peers":{"reach":"all"},"max_depth":3}}}))
    monkeypatch.setenv('CC_CLIENTS_FILE',str(profiles));client_profiles.reset()
    with scratch_dsn('cc_federation_a') as a_dsn,scratch_dsn('cc_federation_b') as b_dsn,FakeA2A('echo') as a_agent,FakeA2A('echo') as b_agent:
        a=Installation(World(a_dsn,{'support':a_agent}),'install_a',b'a'*32)
        b=Installation(World(b_dsn,{'support':b_agent}),'install_b',b'b'*32)
        try:
            rows={};proofs={}
            for local,remote in ((a,b),(b,a)):
                with monkeypatch.context() as env:
                    env.setenv('CC_INSTALL_ID',local.name);env.setenv('CC_ASSURANCE_SIGNING_KEY',local.key.hex());env.setenv('CC_FEDERATION_PUBLIC_URL',local.url)
                    with local.world.pool.connection() as conn:
                        s=Service(conn,'ws_default')
                        config={"remote_install":remote.name,"remote_workspace":"ws_default","remote_url":remote.url,
                            "remote_public_key":native('public_key',secret=remote.key)['public_key'],
                            "local_asset_id":local.world.assets['support'],"allowed_assets":[local.world.assets['support']],
                            "remote_allowed_assets":[remote.world.assets['support']],"principal_mappings":{"alice":"alice"},
                            "max_hops":3,"expires_at":s.store.now()+3600,"rpm":60,"concurrency":2,"link_revision":"a"*64,
                            "local_card_revision":local.world.row('support')['approved_digest'],"remote_card_revision":remote.world.row('support')['approved_digest']}
                        rows[local.name]=s.propose_peer(config,'admin')
                        proofs[local.name]=s.peer_proof(rows[local.name]['object_id'])
            for local,remote in ((a,b),(b,a)):
                with monkeypatch.context() as env:
                    env.setenv('CC_INSTALL_ID',local.name);env.setenv('CC_ASSURANCE_SIGNING_KEY',local.key.hex())
                    with local.world.pool.connection() as conn:
                        rows[local.name]=Service(conn,'ws_default').peer_action(rows[local.name]['object_id'],rows[local.name]['revision'],
                            'confirm','admin',proofs[remote.name])
            yield a,b,rows,a_agent,b_agent
        finally:
            a.close();b.close();client_profiles.reset()


def request():
    return {"jsonrpc":"2.0","id":7,"method":"SendMessage","params":{"message":{
        "messageId":"m-"+uuid.uuid4().hex,"role":"ROLE_USER","parts":[{"text":"FEDERATION-PRIVATE-CANARY"}]}}}


def test_two_installations_reply_is_bound_replay_and_substitution_refuse(installations):
    a,b,rows,_,fake=installations
    result=a.federation.send('ws_default',rows[a.name]['object_id'],b.world.assets['support'],
        {"workspace":"ws_default","chain":["alice"],"role":"operator"},request())
    assert result['status']==200
    answer=json.loads(result['body'])
    assert 'result' in answer,answer
    assert answer['result']['task']['artifacts'][0]['parts'][0]['text']=='echo: FEDERATION-PRIVATE-CANARY'
    packet=b.packets[-1]
    before=len(fake.requests)
    with pytest.raises(Refused,match='replay_detected'):
        b.federation.receive('ws_default','install_a',packet)
    changed={**packet,'body':packet['body'].replace('PRIVATE','CHANGED')}
    with pytest.raises(Refused,match='signature'):
        b.federation.receive('ws_default','install_a',changed)
    assert len(fake.requests)==before
    with b.world.pool.connection() as conn:
        raw=conn.execute('SELECT to_jsonb(r)::text FROM cc_assurance_records r').fetchall()
        assert 'FEDERATION-PRIVATE-CANARY' not in repr(raw)


def test_both_grants_mapping_profile_cards_and_withdrawal_are_enforced(installations,monkeypatch):
    a,b,rows,_,fake=installations
    def send(chain):
        return a.federation.send('ws_default',rows[a.name]['object_id'],b.world.assets['support'],
            {"workspace":"ws_default","chain":chain,"role":"admin"},request())
    with pytest.raises(Refused):send(['mallory'])  # source grant
    with pytest.raises(Refused):send(['bob'])  # granted locally, not mapped remotely
    saved=b.world.access.principals_by_sub['alice']
    b.world.access.principals_by_sub['alice']={**saved,'grants':[]}
    with pytest.raises(Refused):send(['alice'])  # receiver grant
    b.world.access.principals_by_sub['alice']=saved
    before=len(fake.requests)
    with monkeypatch.context() as env:
        env.setattr(client_profiles,'capability',lambda *a,**kw:{'allowed':False})
        with pytest.raises(Refused):send(['alice'])
    with monkeypatch.context() as env:
        env.setattr(client_profiles,'inbound_agent',lambda *a,**kw:{'allowed':False})
        with pytest.raises(Refused):send(['alice'])
    current=a.world.access.policy.get
    def changed_card():
        policy=current()
        return SimpleNamespace(snapshot=policy.snapshot,a2a=[{**r,'approved_digest':'0'*64} for r in policy.a2a])
    with monkeypatch.context() as env:
        env.setattr(a.world.access.policy,'get',changed_card)
        with pytest.raises(Refused,match='card_revision_changed'):send(['alice'])
    with monkeypatch.context() as env:
        env.setattr(b.federation,'host_key',b'c'*32)
        with pytest.raises(Refused):send(['alice'])
    # A mapped actor cannot claim an installation already visited by this request.
    with pytest.raises(Refused,match='depth'):
        a.federation.send('ws_default',rows[a.name]['object_id'],b.world.assets['support'],
            {"workspace":"ws_default","chain":['alice'],"delegation":{"federation":{"visited":['install_b','install_a'],"chain_id":str(uuid.uuid4())}}},request())
    with b.world.pool.connection() as conn:
        s=Service(conn,'ws_default')
        s.peer_action(rows[b.name]['object_id'],rows[b.name]['revision'],'revoke','admin')
    with pytest.raises(Refused):send(['alice'])
    assert len(fake.requests)==before
