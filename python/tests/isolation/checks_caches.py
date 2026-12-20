"""The cache families of SO24 (caches keyed by workspace): 0 cross-workspace hits in each.

- result_cache, pins, seen: the real proxy with the shared (Postgres) compile checkpoint receives the same three-request
  conversation in A, B and C. B and C must get no result-cache hit, no restored pin and no resent seen piece from the
  others; no pin or seen digest may be shared between their rows, and a conversation's scope id exists only under its own
  workspace.
- guard_conversations: the same run id and conversation key in two workspaces: a model switch in B or C predicts
  nothing from A's cache state.
- vault: a restore in one workspace never reads another workspace's vault scope.
- mcp_sessions: a session opened in A is refused in B and C, by the cache (re-read, not served) and by the store.
- mcp_probe: the probe cache is keyed by (org, server): a probe of the same server id in another org is its own."""
from __future__ import annotations

import time

from . import seed
from .report import Results, missing

AREA = "caches"
FAMILIES = ("result_cache", "pins", "seen", "guard_conversations", "vault", "mcp_sessions", "mcp_probe")
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
T0 = 1_791_779_400.0


def _checkpoint_families(world) -> dict:
    """(result_cache, pins, seen) foreign counts and details, from one proxy process on the world's database."""
    import pytest
    import test_checkpoint_isolation as ck
    from _checkpoint_proxy import Proc, identity
    from context_compiler import _core
    tags = list(seed.TAGS)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CC_CHECKPOINT_KEY", ck.KEY)
        mp.delenv("CC_CHECKPOINT_STORE", raising=False)
        mp.delenv("CC_CHECKPOINT_KEY_FILE", raising=False)
        _core.checkpoint_close(int(time.time()))
        _core.process_cache_clear()
        p = None
        try:
            p = Proc("cc_proxy_isolation_checkpoint", mp, pg_dsn=world.dsn, key=ck.KEY)
            for t in tags:
                p.ident = identity(world.ws(t), world.tags[t].org)
                for k in (1, 2, 3):
                    p.send(ck._payload(k))
            steps, usage = p.steps(), p.steps("usage_record")
            assert len(steps) == len(usage) == 9, (len(steps), len(usage))
            assert p.checkpoint.flush()
            conv = ck._conv(p)
        finally:
            if p is not None:
                p.stop()
            ck._close_leftovers()
            _core.checkpoint_close(int(time.time()))
            _core.process_cache_clear()
    by = {t: (steps[3 * i:3 * i + 3], usage[3 * i:3 * i + 3]) for i, t in enumerate(tags)}
    sid = {t: ck._sid(world.ws(t), conv) for t in tags}
    own_pinned = [s["detail"]["pinned"] for s in by["a"][0]]
    assert all(n > 0 for n in own_pinned), "A's requests pinned nothing: the check would prove nothing"

    result = 0
    for t in ("b", "c"):
        for k, s in enumerate(by[t][0]):
            d = s["detail"]
            result += d["restored"] + d["mismatched"] + max(0, own_pinned[k] - d["pinned"])
    pins_n = seen_n = 0
    with world.connect(autocommit=True) as c:
        pins = {t: c.execute("SELECT item, out FROM cc_checkpoint_pins WHERE scope_id = %s AND workspace_id = %s",
                             (sid[t], world.ws(t))).fetchall() for t in tags}
        seen = {t: [bytes(r[0] or b"") for r in c.execute(
            "SELECT seen FROM cc_checkpoint_seen WHERE scope_id = %s AND workspace_id = %s",
            (sid[t], world.ws(t))).fetchall()] for t in tags}
        for t in tags:  # one conversation's scope id exists only under its own workspace
            for table in ("cc_checkpoint_pins", "cc_checkpoint_seen", "cc_checkpoint_conversations"):
                pins_n += c.execute(f"SELECT COUNT(*) FROM {table} WHERE scope_id = %s AND workspace_id <> %s",
                                    (sid[t], world.ws(t))).fetchone()[0]
    assert all(pins[t] for t in tags) and all(seen[t] for t in tags), "a workspace stored no pin or seen piece"
    for i, x in enumerate(tags):
        for y in tags[i + 1:]:
            pins_n += len({bytes(r[0]) for r in pins[x]} & {bytes(r[0]) for r in pins[y]})
            pins_n += len({bytes(r[1]) for r in pins[x]} & {bytes(r[1]) for r in pins[y]})
            cx = set().union(*(ck._chunks16(b) for b in seen[x]))
            cy = set().union(*(ck._chunks16(b) for b in seen[y]))
            seen_n += len(cx & cy)
    for t in ("b", "c"):  # the first request of a conversation: nothing is resent from another workspace's
        seen_n += by[t][1][0]["detail"]["pieces_resent"]
    return {"result_cache": (result, "restored / mismatched / pin shortfall in B and C against A"),
            "pins": (pins_n, "shared item/out digests and foreign scope rows"),
            "seen": (seen_n, "shared seen chunks and resent pieces")}


def _guard(world) -> int:
    from context_compiler.guard import Fingerprint, GuardRequest, RunawayGuard
    clock = [T0]
    g = RunawayGuard(clock=lambda: clock[0])

    def fp(model):
        return Fingerprint(model, b"s", b"t", (b"h1",))

    def check(ws, model):
        return g.check(GuardRequest(run_id=RUN, root_run_id=RUN, turn_seq=1, conv="c1", model=model, body_bytes=4000,
                                    request_id=f"r-{ws}-{model}", fingerprint=fp(model), workspace=ws))
    a, b, c = (world.ws(t) for t in seed.TAGS)
    check(a, OPUS)
    g.record_usage({"run_id": RUN, "root_run_id": RUN, "conv": "c1", "model": OPUS, "request_bytes_sent": 4000,
                    "guard_fp": fp(OPUS), "workspace": a},
                   {"input_tokens": 10, "output_tokens": 10, "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 200_000})
    clock[0] += 30
    leaks = 0
    for other in (b, c):
        leaks += g.conversation_uses_1h(RUN, "c1", workspace=other) is not None
        r = check(other, SONNET)  # a switch there predicts nothing: it has no cache state of its own
        leaks += r.cache["action"] != "skipped" or bool(r.findings)
    leaks += g.conversation_uses_1h(RUN, "c1") is not None  # local mode ('') has its own key
    own = g.conversation_uses_1h(RUN, "c1", workspace=a)
    assert own is False, "A's own conversation state is gone: the check proves nothing"
    return int(leaks)


def _vault(world) -> int:
    import pytest
    from test_workspace_keyed_caches import FakeVaultSink, _store_in
    from context_compiler.content_protect import CONTENT_VAULT_SCOPE, restore_text
    from context_compiler.vault import PostgresVaultStore
    leaks = 0
    with pytest.MonkeyPatch.context() as mp:
        vs = FakeVaultSink()
        text = {t: f"write to {t}{t}{t}@example.test today" for t in seed.TAGS}
        stored = {t: _store_in(world.ws(t), text[t], vs, mp) for t in seed.TAGS}
        assert {c for c, _ in vs.rows} == {f"{world.ws(t)}/cc_content" for t in seed.TAGS}
        for me in seed.TAGS:
            for other in seed.TAGS:
                if other == me:
                    continue
                vs.reads.clear()
                restored, _ = restore_text(stored[other],
                                           PostgresVaultStore.restoring(vs, CONTENT_VAULT_SCOPE, world.ws(me)))
                leaks += int(f"{other}{other}{other}@example.test" in restored)
                leaks += sum(1 for c in vs.reads if c.startswith(world.ws(other) + "/"))
    return leaks


def _mcp_sessions(world) -> int:
    from context_compiler import mcp_store
    from context_compiler.mcp_gateway import Sessions
    from test_workspace_keyed_caches import FakeSessionStore
    leaks = 0
    store = FakeSessionStore()
    s = Sessions(store, clock=lambda: T0)
    binds = {t: (world.tags[t].server, world.ws(t), "p1", "-") for t in seed.TAGS}
    sids = {t: s.open(binds[t], f"up-{t}") for t in seed.TAGS}
    for t in seed.TAGS:
        assert s.find(sids[t], binds[t]) == (True, f"up-{t}")  # warms the cache with the session's own workspace
    for me in seed.TAGS:
        for other in seed.TAGS:
            if me == other:
                continue
            bind = (binds[other][0], world.ws(me), *binds[other][2:])  # the other's session presented in my workspace
            before = len(store.finds)
            ok, up = s.find(sids[other], bind)
            leaks += int(ok) + int(up is not None)
            leaks += int(len(store.finds) == before)  # served without asking the store: a hit across workspaces
            key = Sessions._key(sids[other], bind)
            s._cache[key] = (f"up-{other}", T0, world.ws(other))  # a colliding key: the entry's workspace decides
            ok, up = s.find(sids[other], bind)
            leaks += int(ok) + int(up is not None)
    with world.connect() as conn:  # the real store: a session is found only with its own workspace
        for t in seed.TAGS:
            tag = world.tags[t]
            sid = mcp_store.open_session(conn, tag.server, world.ws(t), f"{t}_user", "tok", "up")
            for o in seed.TAGS:
                if o != t:
                    leaks += int(mcp_store.find_session(conn, sid, tag.server, world.ws(o), f"{t}_user", "tok")
                                 is not None)
        conn.rollback()
    return leaks


def _mcp_probe() -> int:
    from context_compiler.mcp_gateway import Probe, Prober
    calls = []

    class P(Prober):
        def _probe(self, row, gen):
            calls.append(row["org_id"])
            return Probe(f"d-{row['org_id']}", None, (), (), self._clock(), (row["endpoint"], None, None), gen)

    p = P(store=None, replica="r1", clock=lambda: T0)
    row = {"server_id": "srv1", "endpoint": "https://mcp.example", "probe_ttl_s": 60}
    leaks = 0
    got = {org: p.get({**row, "org_id": org}) for org in ("org_default", "org_two")}
    leaks += int(got["org_default"] is got["org_two"] or got["org_two"].digest != "d-org_two")
    leaks += int(calls != ["org_default", "org_two"])  # each org probed for itself
    leaks += int(set(p._cache) != {("org_default", "srv1"), ("org_two", "srv1")})
    return leaks


def run(world, results: Results) -> Results:
    for name, (n, detail) in _checkpoint_families(world).items():
        results.add(AREA, name, n, detail)
    results.add(AREA, "guard_conversations", _guard(world), "model switch in B/C predicts nothing from A")
    results.add(AREA, "vault", _vault(world), "restore reads only its own workspace's scope")
    results.add(AREA, "mcp_sessions", _mcp_sessions(world), "cache and store refuse another workspace's session")
    results.add(AREA, "mcp_probe", _mcp_probe(), "keyed by (org, server)")
    return results


def expected() -> list:
    return list(FAMILIES)


def coverage(results: Results) -> list:
    return missing(expected(), results.of(AREA))
