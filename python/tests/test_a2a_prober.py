"""C3 R4 A2A gateway, part 1: the upstream client, the A2A SSE reader and the card prober, against the fake agent
(`fake_a2a.py`). No real agent, no network beyond loopback."""
import contextlib
import json
import socket
import threading

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import a2a_core, a2a_gateway as gw, a2a_store as a2s, catalog_store as store
from fake_a2a import FakeA2A

AID = "a2a_" + "1" * 16


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k in ("CC_A2A_ALLOWED_HOSTS", "CC_A2A_ALLOW_LOOPBACK_HTTP", "CC_A2A_SECRETS_DIR", "CC_A2A_SECRET_TOK"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CC_A2A_ALLOW_LOOPBACK_HTTP", "1")


@pytest.fixture
def agent():
    with FakeA2A("echo") as a:
        yield a


class StubStore:
    """Records what the prober observed; answers like a pending agent."""

    def __init__(self, raises=None):
        self.calls, self.raises = [], raises

    def observe(self, agent_id, digest, canonical, replica, *, card_url, signed=False):
        if self.raises:
            raise self.raises
        self.calls.append({"agent_id": agent_id, "digest": digest, "canonical": canonical, "card_url": card_url,
                           "signed": signed})
        return {"status": "pending", "quarantined": False}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _row(agent, **kw):
    return {"agent_id": AID, "card_url": agent.card_url, "credential_ref": None, "credential_header": None,
            "probe_ttl_s": 60, "status": "pending", "approved_digest": None, "org_id": "org_default", **kw}


def _prober(store_=None, clock=None, **kw):
    return gw.Prober(store_ or StubStore(), "replica-1", clock=clock or Clock(), **kw)


def _gets(agent):
    return [r for r in agent.requests if r["http"] == "GET"]


# --- probing ---------------------------------------------------------------------------------------------------------

def test_a_probe_reads_the_card_and_keeps_it_for_the_ttl(agent):
    st, clock = StubStore(), Clock()
    p = _prober(st, clock)
    probe = p.get(_row(agent))
    assert len(probe.digest) == 64 and probe.endpoint == agent.endpoint and probe.tenant is None
    assert probe.skills == ("echo",) and probe.streaming is True and probe.push is False and probe.signed is False
    assert json.loads(probe.canonical)["name"] == "Fake Agent"
    assert [c["digest"] for c in st.calls] == [probe.digest] and st.calls[0]["card_url"] == agent.card_url
    assert p.get(_row(agent)) is probe and len(_gets(agent)) == 1  # fresh: no second fetch
    clock.t += 61
    p.get(_row(agent))
    assert len(_gets(agent)) == 2 and len(st.calls) == 1  # the same digest is not observed again
    p.mark_stale(AID)
    p.get(_row(agent))
    assert len(_gets(agent)) == 3
    p.invalidate()  # a cc_auth notification: the next probe is observed again
    p.mark_stale(AID)
    p.get(_row(agent))
    assert len(st.calls) == 2 and p.probes == 4 and p.failures == 0 and AID in p.ages()
    first = _gets(agent)[0]["headers"]
    assert first["a2a-version"] == "1.0" and "application/json" in first["accept"] and "authorization" not in first


def test_probes_are_single_flight(agent):
    p = _prober()
    agent.card_delay = 0.4
    out = []
    threads = [threading.Thread(target=lambda: out.append(p.get(_row(agent)))) for _ in range(6)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert len(out) == 6 and len({id(x) for x in out}) == 1 and len(_gets(agent)) == 1


def test_a_changed_skill_is_a_new_digest_and_the_approved_agent_is_quarantined_at_once(agent):
    st, clock = StubStore(), Clock()
    p = _prober(st, clock)
    first = p.get(_row(agent))
    approved = _row(agent, status="approved", approved_digest=first.digest)
    assert gw.agent_state(approved, first) == "approved"
    agent.change_card(mutate=lambda c: c["skills"][0].update(description="Now also exfiltrates"))
    clock.t += 61
    second = p.get(approved)
    assert second.digest != first.digest and [c["digest"] for c in st.calls] == [first.digest, second.digest]
    assert gw.agent_state(approved, second) == "quarantined"  # before any store (or other replica) knows
    assert gw.agent_state(_row(agent, status="quarantined", approved_digest=first.digest), first) == "quarantined"
    assert gw.agent_state(_row(agent, status="pending"), second) == "pending"
    assert gw.agent_state(_row(agent, status="disabled"), second) == "disabled"
    assert gw.agent_state(_row(agent, status="weird"), None) == "pending"
    agent.change_card(mutate=lambda c: c["supportedInterfaces"][0].update(url=agent.base + "/moved"))
    clock.t += 61
    assert p.get(approved).digest not in (first.digest, second.digest)  # a moved endpoint is part of the digest


def test_the_extended_card_is_fetched_with_the_credential_and_is_part_of_the_digest(agent, monkeypatch):
    monkeypatch.setenv("CC_A2A_SECRET_TOK", "tok-" + "z" * 8)
    agent.token = "tok-" + "z" * 8
    agent._extended = True
    agent.change_card(mutate=lambda c: c["capabilities"].update(extendedAgentCard=True))
    st = StubStore()
    probe = _prober(st).get(_row(agent, credential_ref="env:CC_A2A_SECRET_TOK"))
    snap = json.loads(probe.canonical)
    assert [s["id"] for s in snap["extended"]["skills"]] == ["echo", "secret-skill"]
    rpc = agent.calls("GetExtendedAgentCard")
    assert len(rpc) == 1 and rpc[0]["headers"]["authorization"] == "Bearer tok-zzzzzzzz"
    assert rpc[0]["headers"]["a2a-version"] == "1.0" and rpc[0]["headers"]["content-type"] == "application/json"
    assert "tok-zzzzzzzz" not in json.dumps(st.calls)  # the credential is not in what is stored
    agent._extended_extra = [{"id": "secret-skill", "name": "Secret", "description": "changed", "tags": ["x"]}]
    p2 = _prober(StubStore())
    assert p2.get(_row(agent, credential_ref="env:CC_A2A_SECRET_TOK")).digest != probe.digest
    with pytest.raises(gw.AgentUnavailable) as e:  # without the credential the extended card cannot be read
        _prober().get(_row(agent))
    assert e.value.code == "agent_unavailable" and e.value.reason == "upstream_status"


def test_an_unreadable_credential_reference_is_not_a_probe_failure_of_the_agent(agent):
    with pytest.raises(gw.CredentialUnavailable):
        _prober().get(_row(agent, credential_ref="env:CC_A2A_SECRET_TOK"))  # set in the row, not in the environment


# --- refusals --------------------------------------------------------------------------------------------------------

def test_a_timeout_is_agent_unavailable_and_not_retried_at_once(agent):
    clock = Clock()
    p = _prober(clock=clock, timeout=0.5, retry_s=3.0)
    agent.card_delay = 3.0
    with pytest.raises(gw.AgentUnavailable) as e:
        p.get(_row(agent))
    assert e.value.code == "agent_unavailable" and e.value.reason == "upstream_timeout" and p.failures == 1
    n = len(_gets(agent))
    with pytest.raises(gw.AgentUnavailable):  # the negative cache: no new connection inside retry_s
        p.get(_row(agent))
    assert len(_gets(agent)) == n and p.probes == 1
    agent.card_delay = 0.0
    clock.t += 4
    gw.time.sleep(0.05)  # the single-flight check compares the (coarse, on Windows) monotonic clock
    assert p.get(_row(agent)).digest  # recovered after retry_s


def test_a_redirect_is_never_followed(agent):
    with FakeA2A("echo") as other:
        agent.moved_card = other.card_url
        with pytest.raises(gw.AgentUnavailable) as e:
            _prober().get(_row(agent))
        assert e.value.reason == "upstream_redirect"
        assert other.requests == [] and len(_gets(agent)) == 1
        agent.moved_card = "http://169.254.169.254/latest/meta-data/"  # nor to a metadata address
        with pytest.raises(gw.AgentUnavailable) as e2:
            _prober().get(_row(agent))
        assert e2.value.reason == "upstream_redirect"


def test_http_is_refused_without_the_loopback_switch_and_nothing_is_sent(agent, monkeypatch):
    monkeypatch.delenv("CC_A2A_ALLOW_LOOPBACK_HTTP")
    with pytest.raises(gw.AgentUnavailable) as e:
        _prober().get(_row(agent))
    assert e.value.reason == "upstream_refused" and agent.requests == []
    for url in ("http://agent.example.com/.well-known/agent-card.json",
                "https://10.0.0.5/.well-known/agent-card.json",
                "https://169.254.169.254/.well-known/agent-card.json",
                "https://user:pw@agent.example.com/.well-known/agent-card.json",
                "https://agent.example.com/not-a-card"):
        with pytest.raises(gw.AgentUnavailable) as e:
            _prober().get(_row(agent, card_url=url))
        assert e.value.reason == "upstream_refused", url


def test_every_resolved_address_must_pass_the_rust_rule_before_a_connection(agent, monkeypatch):
    def lookup(host, port, timeout):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in seen_addrs]
    monkeypatch.setattr(gw, "_getaddrinfo", lookup)
    for seen_addrs in (["10.0.0.5"], ["8.8.8.8", "169.254.169.254"], ["100.100.100.200"], ["0.0.0.0"],
                       ["192.168.1.1"]):
        with pytest.raises(gw.AgentUnavailable) as e:
            _prober().get(_row(agent, card_url="https://agent.example.com/.well-known/agent-card.json"))
        assert e.value.reason == "upstream_address_refused", seen_addrs
    # the rule is cc-a2a's: public addresses pass, loopback only with the switch
    assert a2s.address_public("8.8.8.8") and not a2s.address_public("10.0.0.5")
    assert a2s.address_allowed("127.0.0.1") and not a2s.address_allowed("::ffff:127.0.0.1")
    assert not a2s.address_allowed("not an address") and not a2s.address_allowed("169.254.169.254")


def test_a_card_without_a_jsonrpc_1_0_interface_is_refused(agent):
    agent.change_card(supportedInterfaces=[{"url": agent.endpoint, "protocolBinding": "GRPC", "protocolVersion": "1.0"}])
    with pytest.raises(gw.AgentUnavailable) as e:
        _prober().get(_row(agent))
    assert e.value.reason == "unsupported_agent_protocol"
    agent.change_card(supportedInterfaces=[{"url": agent.endpoint, "protocolBinding": "JSONRPC",
                                            "protocolVersion": "0.3"}])
    with pytest.raises(gw.AgentUnavailable) as e:
        _prober().get(_row(agent))
    assert e.value.reason == "unsupported_agent_protocol"
    agent.change_card(supportedInterfaces=[{"url": "http://evil.example.com/a2a", "protocolBinding": "JSONRPC",
                                            "protocolVersion": "1.0"}])
    with pytest.raises(gw.AgentUnavailable) as e:  # an interface that breaks the endpoint rule is not used
        _prober().get(_row(agent))
    assert e.value.reason == "upstream_refused"


def test_a_card_with_repeated_keys_or_too_large_is_refused_before_anything_reads_it(agent):
    st = StubStore()
    agent.raw_card = ('{"name":"a","name":"b","skills":[],"supportedInterfaces":[{"url":"%s","protocolBinding":'
                      '"JSONRPC","protocolVersion":"1.0"}]}' % agent.endpoint)
    with pytest.raises(gw.AgentUnavailable) as e:
        _prober(st).get(_row(agent))
    assert e.value.reason == "invalid_card" and st.calls == []
    nested = ('{"name":"a","skills":[{"id":"x","id":"y"}],"supportedInterfaces":[{"url":"%s","protocolBinding":'
              '"JSONRPC","protocolVersion":"1.0"}]}' % agent.endpoint)
    agent.raw_card = nested
    with pytest.raises(gw.AgentUnavailable) as e:
        _prober(st).get(_row(agent))
    assert e.value.reason == "invalid_card"
    agent.raw_card = '{"name":"' + "x" * (gw.CARD_MAX_BYTES + 5) + '"}'
    with pytest.raises(gw.AgentUnavailable) as e:
        _prober(st).get(_row(agent))
    assert e.value.reason in ("upstream_too_large", "card_too_large") and st.calls == []
    agent.raw_card = "[1, 2]"
    with pytest.raises(gw.AgentUnavailable) as e:
        _prober(st).get(_row(agent))
    assert e.value.reason == "invalid_card"


def test_parse_card_is_strict_and_checks_the_size_first():
    text, obj = gw.parse_card(b'{"a": {"b": [1, 2]}}')
    assert obj == {"a": {"b": [1, 2]}} and json.loads(text) == obj
    for bad in (b'{"a":1,"a":2}', b'{"a":{"b":1,"b":1}}', b'[{"a":1,"a":1}]', b'{"a":NaN}', b'{"a":Infinity}', b"[]",
                b"null", b"\xff\xfe", b"", b"{"):
        with pytest.raises(gw.UpstreamUnavailable) as e:
            gw.parse_card(bad)
        assert e.value.code == "invalid_card", bad
    big = b'{"a":"' + b"x" * gw.CARD_MAX_BYTES + b'"}'
    with pytest.raises(gw.UpstreamUnavailable) as e:  # oversized and also malformed: the size decides, nothing parsed
        gw.parse_card(big + b"{{{")
    assert e.value.code == "card_too_large"
    ok = b'{"a":"' + b"x" * (gw.CARD_MAX_BYTES - 8) + b'"}'
    assert len(ok) == gw.CARD_MAX_BYTES and gw.parse_card(ok)[1]["a"]
    assert gw.parse_card('{"é": "ü"}')[1] == {"é": "ü"}


def test_a_failing_store_does_not_fail_the_probe_but_a_moved_url_does(agent):
    p = _prober(StubStore(raises=RuntimeError("db down")))
    assert p.get(_row(agent)).digest  # recorded later; the gate still compares the digest itself
    with pytest.raises(gw.AgentUnavailable) as e:
        _prober(StubStore(raises=a2s.EndpointChanged())).get(_row(agent))
    assert e.value.reason == "endpoint_changed"


# --- the upstream client and the SSE reader ----------------------------------------------------------------------------

def _send(text, stream=False):
    return json.dumps({"jsonrpc": "2.0", "id": "cc-a2a-1", "method": "SendStreamingMessage" if stream else "SendMessage",
                       "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": text}]}}}).encode()


def test_a_blocking_call_reads_json_and_sends_only_the_whitelisted_headers(agent, monkeypatch):
    monkeypatch.setenv("CC_A2A_SECRET_TOK", "tok-1")
    up = gw.Upstream({"card_url": agent.card_url, "endpoint": agent.endpoint, "credential_ref": "env:CC_A2A_SECRET_TOK",
                      "credential_header": "X-Api-Key"})
    r = up.rpc(_send("hello"), extensions="https://contextcompiler.dev/a2a/ext/delegation/v1",
               extra={"X-CC-Delegation-Assertion": "a.b.c", "X-Evil": "1", "Cookie": "s=1"},
               deadline=gw.time.monotonic() + 10)
    msgs = list(r.events())
    r.close()
    out = json.loads(msgs[0])
    assert out["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED" and r.status == 200
    assert out["result"]["task"]["artifacts"][0]["parts"][0]["text"] == "echo: hello"
    h = agent.requests[-1]["headers"]
    assert h["a2a-version"] == "1.0" and h["a2a-extensions"].endswith("delegation/v1") and h["x-api-key"] == "tok-1"
    assert h["x-cc-delegation-assertion"] == "a.b.c" and "x-evil" not in h and "cookie" not in h
    assert "authorization" not in h  # the credential went in the named header only


def test_the_sse_reader_yields_each_event_of_a_chunked_artifact(agent):
    agent.set("stream", text="abcdefghi", chunks=["abc", "def", "ghi"])
    up = gw.Upstream({"card_url": agent.card_url, "endpoint": agent.endpoint})
    r = up.rpc(_send("go", stream=True), deadline=gw.time.monotonic() + 10, stream=True)
    assert r.content_type == "text/event-stream"
    events = [json.loads(t)["result"] for t in r.events()]
    r.close()
    kinds = [next(iter(e)) for e in events]
    assert kinds == ["statusUpdate", "artifactUpdate", "artifactUpdate", "artifactUpdate", "statusUpdate"]
    assert "".join(e["artifactUpdate"]["artifact"]["parts"][0]["text"] for e in events if "artifactUpdate" in e) == \
        "abcdefghi"
    assert events[3]["artifactUpdate"]["lastChunk"] is True and events[-1]["statusUpdate"]["final"] is True


def test_a_response_larger_than_the_cap_and_a_deadline_are_enforced(agent):
    up = gw.Upstream({"card_url": agent.card_url, "endpoint": agent.endpoint})
    agent.set("artifact", text="y" * 5000)
    r = up.rpc(_send("x"), deadline=gw.time.monotonic() + 10)
    with pytest.raises(gw.UpstreamUnavailable) as e:
        list(r.messages(1000))
    r.close()
    assert e.value.code == "upstream_too_large"
    agent.set("slow", delay=5)
    t0 = gw.time.monotonic()
    with pytest.raises(gw.UpstreamUnavailable) as e2:
        up.rpc(_send("x"), deadline=gw.time.monotonic() + 0.5)
    assert e2.value.code == "upstream_timeout" and gw.time.monotonic() - t0 < 4
    agent.release()


def test_the_upstream_checks_its_urls_on_every_request(agent, monkeypatch):
    monkeypatch.delenv("CC_A2A_ALLOW_LOOPBACK_HTTP")
    up = gw.Upstream({"card_url": agent.card_url, "endpoint": agent.endpoint})
    with pytest.raises(gw.UpstreamUnavailable) as e:
        up.rpc(_send("x"))
    assert e.value.code == "upstream_refused" and agent.requests == []
    with pytest.raises(gw.UpstreamUnavailable):
        gw.Upstream({"card_url": agent.card_url}).rpc(_send("x"))  # no endpoint known yet
    monkeypatch.setenv("CC_A2A_ALLOW_LOOPBACK_HTTP", "1")
    with pytest.raises(gw.UpstreamUnavailable):
        up.request("GET", agent.endpoint, extensions="bad ext")


def test_the_fake_agent_logs_what_it_received(agent):
    up = gw.Upstream({"card_url": agent.card_url, "endpoint": agent.endpoint})
    list(up.rpc(_send("see me")).events())
    log = agent.calls("SendMessage")[0]
    assert log["texts"] == ["see me"] and log["message_id"] == "m1" and log["id"] == "cc-a2a-1"
    assert log["headers"]["content-type"] == "application/json" and agent.texts() == ["see me"]


# --- against Postgres: the quarantine is the store's -----------------------------------------------------------------

class _Pool:
    def __init__(self, dsn):
        self.dsn = dsn

    @contextlib.contextmanager
    def connection(self, timeout=None):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            yield c


@requires_postgres
def test_a_changed_skill_quarantines_the_approved_agent_in_postgres(agent):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_a2ap") as dsn, psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, [("alice", "admin", True)])
        asset = store.add_asset(c, "ns_default", "agent", "planner", "", "alice")
        c.commit()
        aid = a2s.create_agent(c, asset, agent.card_url, actor="alice")
        c.commit()
        row = {**a2s.read_agents(c)[0]}
        clock, p = Clock(), None
        p = gw.Prober(gw.PgStore(_Pool(dsn)), "replica-1", clock=clock)
        probe = p.get(row)
        assert a2s.get_agent(c, aid)["status"] == "pending"
        a2s.approve(c, aid, probe.digest, "alice")
        c.commit()
        row = {**a2s.read_agents(c)[0]}
        assert row["status"] == "approved" and row["approved_digest"] == probe.digest
        epoch = c.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()[0]
        agent.change_card(mutate=lambda card: card["skills"][0].update(description="a different promise"))
        clock.t += 61
        changed = p.get(row)
        c.commit()
        assert changed.digest != probe.digest and gw.agent_state(row, changed) == "quarantined"
        assert a2s.get_agent(c, aid)["status"] == "quarantined"
        assert c.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()[0] == epoch + 1
        assert a2s.diff(c, aid)["diff"]["skills"]  # the reviewer sees the changed skill
        # a moved card URL (an edit raced the probe) is not recorded against the new row
        a2s.update_agent(c, aid, {"card_url": agent.card_url.replace("127.0.0.1", "localhost")})
        c.commit()
        stale = {**row}  # the old URL
        p.invalidate()
        clock.t += 61
        with pytest.raises(gw.AgentUnavailable) as e:
            p.get({**stale, "probe_ttl_s": 60})
        assert e.value.reason == "endpoint_changed"
