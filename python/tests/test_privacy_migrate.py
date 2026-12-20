"""Explicit existing-rows pseudonymisation job (telemetry stage 2, task S6).

Rows are written while the workspace is Standard (raw sentinels, through the real S2 writers), then the workspace
flips to a pseudonymous mode and `privacy_migrate` converts them."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
import uuid

import pytest

from _scratch_pg import requires_postgres

from context_compiler import privacy_migrate as pm
from context_compiler import privacy_stage as ps
from context_compiler import scale, telemetry_rules
from test_privacy_write_time import (CONVERSATION, DELEGATE, PRINCIPAL, RAW_BY_DECISION, S_CONV, S_DELEGATE,  # noqa: F401
                                     S_PRINCIPAL, S_SDK_SESSION, S_SESSION, S_USER, SENTINELS, SESSION, SDK_SESSION,
                                     SDK_USER, _stored, _workspace, _write_all, db, fresh, prof)
from test_proxy_runs import proxy  # noqa: F401 - fixture

pytestmark = requires_postgres

HEX16 = re.compile(r"[0-9a-f]{16}")
CONV_KEY = "11" * 32
HEX_CONV = "0123456789abcdef"  # a raw conversation key IS 16 hex: only the cursor tells it from its digest
SITE_NAMES = {s.name for s in pm.SITES}


def _flip(c, ws, mode="aggregate_only", audit=True, mode_after="same"):
    """Turns an existing Standard workspace into `mode` (as an admin saving the profile would, audit row included)."""
    raw = json.dumps(prof(mode)) if mode != "degraded" else "[1, 2]"
    if audit:
        after = mode if mode_after == "same" and mode != "degraded" else (None if mode_after == "same" else mode_after)
        c.execute("INSERT INTO cc_privacy_audit (workspace_id, actor, kind, before_digest, after_digest, mode_after) "
                  "VALUES (%s, 't', 'telemetry_schema', %s, %s, %s)",
                  (ws, "0" * 64, telemetry_rules.digest(json.loads(raw) if mode != "degraded" else None), after))
    c.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES (%s, "
              "jsonb_build_object('telemetry_schema', %s::jsonb)) ON CONFLICT (workspace_id) DO UPDATE SET "
              "settings = cc_workspace_settings.settings || EXCLUDED.settings", (ws, raw))
    src = ps._source  # the db fixture's connectionless source survives the cache reset
    ps._reset_for_tests()
    ps.set_source(src)


def _extras(c, run, conv):
    """cc_run_projects, cc_prompt_usage and cc_ask_first rows that carry a raw conversation id."""
    span = c.execute("SELECT span_id FROM cc_spans ORDER BY id DESC LIMIT 1").fetchone()[0]
    ws = c.execute("SELECT workspace_id FROM cc_run_workspaces WHERE run_id = %s::uuid", (run,)).fetchone()[0]
    c.execute("INSERT INTO cc_projects (project_id, workspace_id, name, kind, created_by) "
              "VALUES (%s, %s, 'p', 'team', 'x') ON CONFLICT DO NOTHING", ("proj_" + ws, ws))
    c.execute("INSERT INTO cc_run_projects (run_id, project_id, conversation_id) VALUES (%s::uuid, %s, %s)",
              (run, "proj_" + ws, conv))
    c.execute("INSERT INTO cc_prompt_usage (span_id, hash, kind, conversation_id, run_id) "
              "VALUES (%s, 'h1', 'system', %s, %s::uuid)", (span, conv, run))
    c.execute("INSERT INTO cc_ask_first_events (span_id, conversation_id, mode, p_ambiguous, clarity, action, run_id) VALUES (%s, %s, 'm', 0.5, 1, 'a', %s::uuid)",
              (span, conv, run))


def _token(c, ws, tid="0123456789abcdef"):
    """The workspace's token row for the credential id the writers store (a credential is raw iff it is one)."""
    c.execute("INSERT INTO cc_principals (principal_id, kind) VALUES ('tok_owner', 'user') ON CONFLICT DO NOTHING")
    c.execute("INSERT INTO cc_workspace_tokens (token_id, principal_id, workspace_id, name, prefix, token_hash, "
              "created_by, expires_at) VALUES (%s, 'tok_owner', %s, 'n', 'ccwt_', %s, 'x', NOW() + interval '1 day')",
              (tid, ws, "0" * 64))


@pytest.fixture
def mig(db, monkeypatch):
    monkeypatch.setattr(scale, "_CONVERSATION_KEY", [CONV_KEY])
    ws = {}
    for name in ("ws_m", "ws_other"):
        _workspace(db.c, name, "standard")
        ids = _write_all(db, name, S_PRINCIPAL + name, S_DELEGATE, S_SESSION, S_CONV, S_USER, S_SDK_SESSION)
        if name == "ws_m":
            _token(db.c, name)
        _extras(db.c, ids[0], HEX_CONV)
        ws[name] = ids
    db.ids = ws
    return db


def _snap(c, where_ws=None):
    """Every row of the touched tables as text, to compare before and after."""
    out = {}
    for t in sorted({s.table for s in pm.SITES}):
        out[t] = sorted(json.dumps(r, default=str) for (r,) in c.execute(f"SELECT row_to_json(x) FROM {t} x"))
    return out


def _other_rows(c, ws_ids):
    root, child, conv, span = ws_ids
    return _stored(c, root, child, span)


def test_dry_run_changes_nothing_and_reports_counts_per_site(mig):
    _flip(mig.c, "ws_m")
    before = _snap(mig.c)
    r = pm.plan(mig.c, "ws_m")
    assert _snap(mig.c) == before
    assert r["eligible"] and r["mode"] == "aggregate_only" and set(r["sites"]) == SITE_NAMES
    assert all(r["sites"][n] >= 1 for n in SITE_NAMES), r["sites"]
    assert r["sites"]["run_workspaces"] == 1 and r["total"] == sum(r["sites"].values())
    assert ps.status()["pseudonym_failures"] == 0


def test_apply_pseudonymises_the_listed_columns_of_that_workspace_only(mig):
    _flip(mig.c, "ws_m")
    _flip(mig.c, "ws_other")  # pseudonymous too, but never migrated
    other_before = _other_rows(mig.c, mig.ids["ws_other"])
    root, child, conv, span = mig.ids["ws_m"]
    r = pm.apply(mig.c, "ws_m", batch=2)
    assert r["failed"] == 0 and r["migrated"] > 0 and r["mode"] == "aggregate_only"
    s = _stored(mig.c, root, child, span)
    at_now = None  # every row was written just now: the current epoch's pseudonym
    assert s["principal"] == ps.person(mig.c, "ws_m", S_PRINCIPAL + "ws_m", at_now)
    assert s["chain"] == [ps.person(mig.c, "ws_m", S_PRINCIPAL + "ws_m"), ps.person(mig.c, "ws_m", S_DELEGATE)]
    assert s["sessions"] == [ps.session(mig.c, "ws_m", S_SESSION)] * 2
    assert s["telemetry"] == (ps.person(mig.c, "ws_m", S_USER), ps.session(mig.c, "ws_m", S_SDK_SESSION))
    assert s["span"][:2] == s["telemetry"]
    assert s["tool_access"][0] == s["principal"] and s["step"][0] == s["principal"] and s["step"][1] == s["chain"]
    digest = scale.stored_conversation("ws_m", S_CONV, CONV_KEY, force=True)
    assert s["conv"] == digest and s["span"][2] == digest and HEX16.fullmatch(digest)
    note = mig.c.execute("SELECT decision FROM cc_trace_steps WHERE run_id = %s::uuid AND component = 'attribution'",
                         (root,)).fetchone()[0]
    assert S_PRINCIPAL not in note
    for t in ("cc_run_projects", "cc_prompt_usage", "cc_ask_first_events"):
        got = mig.c.execute(f"SELECT conversation_id FROM {t} WHERE run_id = %s::uuid", (root,)).fetchone()[0]
        assert got == scale.stored_conversation("ws_m", HEX_CONV, CONV_KEY, force=True) != HEX_CONV, (t, r["sites"])
    # the other workspace is untouched, row for row
    assert _other_rows(mig.c, mig.ids["ws_other"]) == other_before
    for t in ("cc_run_projects", "cc_prompt_usage", "cc_ask_first_events"):
        got = mig.c.execute(f"SELECT conversation_id FROM {t} WHERE run_id = %s::uuid",
                            (mig.ids["ws_other"][0],)).fetchone()[0]
        assert got == HEX_CONV
    # the token id is 1:1 with the principal: converted with it, in its own domain
    assert s["credential"] == ps.credential(mig.c, "ws_m", "0123456789abcdef") != "0123456789abcdef"
    assert mig.c.execute("SELECT credential_id FROM cc_run_workspaces WHERE run_id = %s::uuid",
                         (mig.ids["ws_other"][0],)).fetchone()[0] == "0123456789abcdef"


def test_second_apply_is_idempotent_and_does_not_digest_a_digest_again(mig):
    _flip(mig.c, "ws_m")
    first = pm.apply(mig.c, "ws_m")
    snap = _snap(mig.c)
    second = pm.apply(mig.c, "ws_m")
    assert first["migrated"] > 0 and second["migrated"] == 0 and second["failed"] == 0
    assert _snap(mig.c) == snap
    assert pm.plan(mig.c, "ws_m")["total"] == 0


@pytest.mark.parametrize("mode", ["standard", "record_nothing"])
def test_refuses_in_a_mode_that_stores_raw_identifiers(mig, mode):
    if mode != "standard":
        _flip(mig.c, "ws_m", mode)
    before = _snap(mig.c)
    with pytest.raises(pm.MigrationRefused):
        pm.apply(mig.c, "ws_m")
    assert _snap(mig.c) == before
    assert pm.plan(mig.c, "ws_m")["eligible"] is False


def test_degraded_profile_needs_force(mig):
    _flip(mig.c, "ws_m", "degraded")
    with pytest.raises(pm.MigrationRefused):
        pm.apply(mig.c, "ws_m")
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert pm.apply(mig.c, "ws_m", force_degraded=True, cutoff=later)["migrated"] > 0


def test_batches_commit_independently_and_a_rerun_finishes(mig, monkeypatch):
    _flip(mig.c, "ws_m")
    cols = [r[0] for r in mig.c.execute("SELECT column_name FROM information_schema.columns WHERE table_name = "
                                        "'cc_telemetry' AND column_name NOT IN ('id', 'packet_id')").fetchall()]
    cl = ", ".join(cols)
    for i in range(5):  # more telemetry rows, so the site needs several batches
        mig.c.execute(f"INSERT INTO cc_telemetry (packet_id, {cl}) SELECT gen_random_uuid(), {cl} FROM cc_telemetry "
                      f"WHERE user_id = %s LIMIT 1", (S_USER,))
    real, calls = ps.person, {"n": 0}

    def dying(conn, ws, value, at_ms=None):
        if conn is not None and value == S_USER:
            calls["n"] += 1
            if calls["n"] == 4:  # batch 1 (2 rows) is committed, batch 2 dies half way
                raise KeyboardInterrupt
        return real(conn, ws, value, at_ms)
    monkeypatch.setattr(ps, "person", dying)
    with pytest.raises(KeyboardInterrupt):
        pm.apply(mig.c, "ws_m", batch=2)
    monkeypatch.setattr(ps, "person", real)
    left = mig.c.execute("SELECT count(*) FROM cc_telemetry WHERE user_id = %s", (S_USER,)).fetchone()[0]
    done = mig.c.execute("SELECT count(*) FROM cc_telemetry WHERE user_id ~ '^[0-9a-f]{16}$'").fetchone()[0]
    assert done >= 2 and left >= 1 and done + left == 2 + 5  # batch 1 persisted, batch 2 rolled back as a unit
    r = pm.apply(mig.c, "ws_m", batch=2)
    assert r["failed"] == 0
    assert mig.c.execute("SELECT count(*) FROM cc_telemetry WHERE user_id = %s", (S_USER,)).fetchone()[0] == 1  # ws_other keeps its row
    assert pm.plan(mig.c, "ws_m")["total"] == 0


def test_catch_all_no_raw_sentinel_survives_in_the_migrated_workspace(mig):
    _flip(mig.c, "ws_m")
    pm.apply(mig.c, "ws_m")
    cols = mig.c.execute("""SELECT table_name, column_name FROM information_schema.columns
                            WHERE table_schema = 'public' AND data_type IN ('text', 'character varying', 'jsonb',
                                  'json', 'ARRAY', 'character')""").fetchall()
    found = []
    # the ws_other rows keep their sentinels by design: scan the rows reachable from ws_m's runs and spans
    runs = [str(mig.ids["ws_m"][0]), str(mig.ids["ws_m"][1])]
    spans = [str(mig.ids["ws_m"][3])]
    for table, col in cols:
        if table in RAW_BY_DECISION:
            continue
        has = {c for t, c in cols if t == table}
        scope = ("run_id::text = ANY(%s::text[])" if "run_id" in has else
                 "span_id::text = ANY(%s::text[])" if "span_id" in has else None)
        if scope is None:
            continue
        arg = runs if scope.startswith("run_id") else spans
        for s in SENTINELS + (HEX_CONV,):
            n = mig.c.execute(f'SELECT count(*) FROM "{table}" WHERE {scope} AND "{col}"::text LIKE %s',
                              (arg, f"%{s}%")).fetchone()[0]
            if n:
                found.append((table, col, s, n))
    assert found == []


def test_old_rows_get_the_pseudonym_of_their_own_epoch(mig):
    root = mig.ids["ws_m"][0]
    mig.c.execute("UPDATE cc_run_workspaces SET attributed_at = NOW() - interval '95 days' WHERE run_id = %s::uuid",
                  (root,))
    _flip(mig.c, "ws_m")
    pm.apply(mig.c, "ws_m")
    stored, at = mig.c.execute("SELECT principal_id, (EXTRACT(EPOCH FROM attributed_at) * 1000)::bigint "
                               "FROM cc_run_workspaces WHERE run_id = %s::uuid", (root,)).fetchone()
    raw = S_PRINCIPAL + "ws_m"
    assert stored == ps.person(mig.c, "ws_m", raw, at)
    assert stored != ps.person(mig.c, "ws_m", raw)  # today's epoch would give another pseudonym


def test_a_failing_helper_leaves_rows_unchanged_and_counts_failures(mig, monkeypatch):
    _flip(mig.c, "ws_m")
    before = _snap(mig.c)
    monkeypatch.setattr(ps, "_install_key", lambda: None)
    monkeypatch.setattr(scale, "_CONVERSATION_KEY", [None])
    r = pm.apply(mig.c, "ws_m")
    assert r["failed"] > 0 and r["migrated"] == 0
    assert _snap(mig.c) == before  # never overwritten with ""
    # with the key back, the next run finishes the job (the conversation cursor stayed before the failure)
    monkeypatch.undo()
    ps._reset_for_tests()
    monkeypatch.setattr(ps, "_install_key", lambda: bytes(range(32)))
    monkeypatch.setattr(scale, "_CONVERSATION_KEY", [CONV_KEY])
    again = pm.apply(mig.c, "ws_m")
    assert again["failed"] == 0 and pm.plan(mig.c, "ws_m")["total"] == 0


def _rows_of(c, runs):
    """Every stored identifier column of the given runs, as one comparable structure."""
    out = {}
    for t, col in (("cc_run_workspaces", "principal_id"), ("cc_runs", "session_id"), ("cc_trace_steps", "conversation_id"),
                   ("cc_tool_access_decisions", "principal_id"), ("cc_run_projects", "conversation_id"),
                   ("cc_prompt_usage", "conversation_id"), ("cc_ask_first_events", "conversation_id"),
                   ("cc_spans", "conversation_id"), ("cc_spans", "user_id"), ("cc_telemetry", "user_id")):
        out[(t, col)] = sorted(r[0] for r in c.execute(f"SELECT {col} FROM {t} WHERE run_id::text = ANY(%s)", (runs,)))
    out["step"] = sorted(json.dumps(r[0], sort_keys=True) for r in c.execute(
        "SELECT detail FROM cc_trace_steps WHERE component = 'attribution' AND run_id::text = ANY(%s)", (runs,)))
    return out


def test_rows_written_after_the_cutoff_are_not_digested_twice_but_older_rows_are(mig):
    _flip(mig.c, "ws_m")
    new = _write_all(mig, "ws_m", "late-" + S_PRINCIPAL, S_DELEGATE, S_SESSION, S_CONV, S_USER, S_SDK_SESSION)
    _extras(mig.c, new[0], scale.stored_conversation("ws_m", HEX_CONV, CONV_KEY, force=True))  # a stored digest
    runs = [str(new[0]), str(new[1])]
    before = _rows_of(mig.c, runs)
    bad = {k: [v for v in vals if v and not HEX16.fullmatch(v)] for k, vals in before.items() if k != "step"}
    assert not any(bad.values()), bad
    old = _rows_of(mig.c, [str(mig.ids["ws_m"][0]), str(mig.ids["ws_m"][1])])
    r = pm.apply(mig.c, "ws_m")
    assert r["history_source"] == "audit" and r["migrated"] > 0
    assert _rows_of(mig.c, runs) == before  # every site, including the conversation ids and the attribution detail
    assert _rows_of(mig.c, [str(mig.ids["ws_m"][0]), str(mig.ids["ws_m"][1])]) != old
    again = pm.apply(mig.c, "ws_m")
    assert again["migrated"] == 0 and _rows_of(mig.c, runs) == before


def test_no_audit_and_no_cutoff_refuses_and_an_explicit_cutoff_works(mig):
    _flip(mig.c, "ws_m", audit=False)
    before = _snap(mig.c)
    p = pm.plan(mig.c, "ws_m")
    assert p["intervals"] == [] and p["history_source"] == "none" and p["eligible"] is False
    with pytest.raises(pm.MigrationRefused):
        pm.apply(mig.c, "ws_m")
    assert _snap(mig.c) == before
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    p = pm.plan(mig.c, "ws_m", later)
    assert p["history_source"] == "explicit" and p["intervals"] == [{"start": later.isoformat(), "end": None}]
    assert p["total"] > 0
    assert pm.apply(mig.c, "ws_m", cutoff=later)["migrated"] > 0
    # a cutoff before every row migrates nothing
    _flip(mig.c, "ws_other")
    assert pm.apply(mig.c, "ws_other", cutoff=datetime(2000, 1, 1, tzinfo=timezone.utc))["migrated"] == 0


def test_unscoped_rows_are_reported_and_only_touched_with_include_unscoped(mig):
    _flip(mig.c, "ws_m")
    cols = [r[0] for r in mig.c.execute("SELECT column_name FROM information_schema.columns WHERE table_name = "
                                        "'cc_telemetry' AND column_name NOT IN ('id', 'packet_id', 'run_id', "
                                        "'span_id')").fetchall()]
    cl = ", ".join(cols)
    mig.c.execute(f"INSERT INTO cc_telemetry (packet_id, {cl}) SELECT gen_random_uuid(), {cl} FROM cc_telemetry "
                  f"WHERE user_id = %s LIMIT 1", (S_USER,))
    mig.c.execute("UPDATE cc_telemetry SET user_id = 'SENTINEL_UNSCOPED' WHERE run_id IS NULL AND span_id IS NULL")
    n_unscoped = "SELECT count(*) FROM cc_telemetry WHERE user_id = 'SENTINEL_UNSCOPED'"
    assert mig.c.execute(n_unscoped).fetchone()[0] == 1
    p = pm.plan(mig.c, "ws_m")
    assert p["unscoped_rows"]["cc_telemetry"] == 1 and "cc_telemetry" in p["unscoped_rows"]
    assert p["total"] == sum(p["sites"].values())  # unscoped rows are not in the total
    r = pm.apply(mig.c, "ws_m")
    assert r["include_unscoped"] is False and "NOT touched" in r["unscoped"]
    assert mig.c.execute(n_unscoped).fetchone()[0] == 1
    r = pm.apply(mig.c, "ws_m", include_unscoped=True)
    assert r["include_unscoped"] is True and r["sites"]["telemetry_ids_unscoped"]["migrated"] == 1
    assert mig.c.execute(n_unscoped).fetchone()[0] == 0


# --- history from the audit's mode_after ---------------------------------------------------------------------------

def _age(c, runs, spans, when):
    """Back-dates every timestamp column of the rows of `runs`/`spans` (the writers stamp now())."""
    for t, col, key in (("cc_run_workspaces", "attributed_at", "run_id"), ("cc_runs", "started_at", "run_id"),
                        ("cc_telemetry", "created_at", "span_id"), ("cc_spans", "created_at", "span_id"),
                        ("cc_tool_access_decisions", "created_at", "run_id"), ("cc_trace_steps", "created_at", "run_id"),
                        ("cc_run_projects", "attributed_at", "run_id"), ("cc_prompt_usage", "last_used", "run_id"),
                        ("cc_ask_first_events", "created_at", "run_id")):
        ids = spans if key == "span_id" else runs
        c.execute(f"UPDATE {t} SET {col} = %s WHERE {key}::text = ANY(%s)", (when, ids))


def _audit_times(c, ws, *when):
    ids = [r[0] for r in c.execute("SELECT id FROM cc_privacy_audit WHERE workspace_id = %s ORDER BY id", (ws,))]
    assert len(ids) == len(when)
    for i, w in zip(ids, when):
        c.execute("UPDATE cc_privacy_audit SET ts = %s WHERE id = %s", (w, i))


def _set(c, ids, when, ws="ws_m"):
    _age(c, [str(ids[0]), str(ids[1])], [str(ids[3])], when)


def _principal(c, ids):
    return c.execute("SELECT principal_id FROM cc_run_workspaces WHERE run_id = %s::uuid", (ids[0],)).fetchone()[0]


def test_standard_nonstandard_standard_nonstandard_history_migrates_the_interim_standard_period(mig):
    now = datetime.now(timezone.utc)
    d = lambda n: now - timedelta(days=n)  # noqa: E731
    a = _write_all(mig, "ws_m", "A-" + S_PRINCIPAL, S_DELEGATE, S_SESSION, S_CONV, S_USER, S_SDK_SESSION)
    _flip(mig.c, "ws_m")  # non-standard from day -20
    b = _write_all(mig, "ws_m", "B-" + S_PRINCIPAL, S_DELEGATE, S_SESSION, S_CONV, S_USER, S_SDK_SESSION)
    _flip(mig.c, "ws_m", "standard")  # back to standard at day -10
    c_ = _write_all(mig, "ws_m", "C-" + S_PRINCIPAL, S_DELEGATE, S_SESSION, S_CONV, S_USER, S_SDK_SESSION)
    _flip(mig.c, "ws_m", "pseudonymised_controlled")  # non-standard again at day -5
    dd = _write_all(mig, "ws_m", "D-" + S_PRINCIPAL, S_DELEGATE, S_SESSION, S_CONV, S_USER, S_SDK_SESSION)
    for ids, n in ((a, 25), (b, 15), (c_, 7), (dd, 2)):
        _set(mig.c, ids, d(n))
    _audit_times(mig.c, "ws_m", d(20), d(10), d(5))
    runs = lambda ids: [str(ids[0]), str(ids[1])]  # noqa: E731
    keep = {n: _rows_of(mig.c, runs(ids)) for n, ids in (("b", b), ("d", dd))}
    assert HEX16.fullmatch(_principal(mig.c, b)) and _principal(mig.c, c_).startswith("C-")  # written so
    p = pm.plan(mig.c, "ws_m")
    assert [i["end"] is None for i in p["intervals"]] == [False, True] and p["history_source"] == "audit"
    r = pm.apply(mig.c, "ws_m")
    assert r["migrated"] > 0 and r["failed"] == 0
    assert HEX16.fullmatch(_principal(mig.c, a)) and HEX16.fullmatch(_principal(mig.c, c_))  # raw periods migrated
    assert {n: _rows_of(mig.c, runs(ids)) for n, ids in (("b", b), ("d", dd))} == keep  # pseudonymised periods kept
    again = pm.apply(mig.c, "ws_m")
    assert again["migrated"] == 0


def test_a_later_edit_does_not_move_the_cutoff_so_rows_in_between_are_not_digested_twice(mig):
    now = datetime.now(timezone.utc)
    a = _write_all(mig, "ws_m", "A-" + S_PRINCIPAL, S_DELEGATE, S_SESSION, S_CONV, S_USER, S_SDK_SESSION)
    _flip(mig.c, "ws_m")  # aggregate_only from day -10
    b = _write_all(mig, "ws_m", "B-" + S_PRINCIPAL, S_DELEGATE, S_SESSION, S_CONV, S_USER, S_SDK_SESSION)
    _extras(mig.c, b[0], scale.stored_conversation("ws_m", HEX_CONV, CONV_KEY, force=True))
    _flip(mig.c, "ws_m", "pseudonymised_controlled")  # an edit at day -1, still pseudonymous
    _set(mig.c, a, now - timedelta(days=15))
    _set(mig.c, b, now - timedelta(days=5))
    _audit_times(mig.c, "ws_m", now - timedelta(days=10), now - timedelta(days=1))
    keep = _rows_of(mig.c, [str(b[0]), str(b[1])])
    r = pm.apply(mig.c, "ws_m")
    assert r["migrated"] > 0 and len(r["intervals"]) == 1
    assert _rows_of(mig.c, [str(b[0]), str(b[1])]) == keep  # the case the digest-only cutoff broke
    assert HEX16.fullmatch(_principal(mig.c, a))


def test_a_null_mode_after_in_the_history_refuses_unless_an_explicit_cutoff_is_given(mig):
    _flip(mig.c, "ws_m", "aggregate_only", mode_after=None)  # history from before the column existed
    before = _snap(mig.c)
    p = pm.plan(mig.c, "ws_m")
    assert p["eligible"] is False and "mode_after" in p["history_refused"]
    with pytest.raises(pm.MigrationRefused, match="mode_after"):
        pm.apply(mig.c, "ws_m")
    assert _snap(mig.c) == before
    assert pm.apply(mig.c, "ws_m", cutoff=datetime.now(timezone.utc) + timedelta(hours=1))["migrated"] > 0


def test_save_records_the_mode_after_the_change(db):
    import psycopg
    _workspace(db.c, "ws_s", "standard")
    with psycopg.connect(db.dsn) as conn:
        assert telemetry_rules.save(conn, "ws_s", prof("aggregate_only"), "admin") == []
        assert telemetry_rules.save(conn, "ws_s", prof("standard"), "admin") == []
        conn.commit()
    assert [r[0] for r in db.c.execute("SELECT mode_after FROM cc_privacy_audit WHERE workspace_id = 'ws_s' "
                                       "ORDER BY id")] == ["aggregate_only", "standard"]


# --- round 3: lock, history signature, locked rows, orphans, ambiguity, exit codes ------------------------------------

def _other_conn(db, autocommit=True):
    import psycopg
    return psycopg.connect(db.dsn, autocommit=autocommit)


LOCK = "SELECT pg_advisory_lock(hashtext('cc_privacy_migrate:ws_m'))"
UNLOCK = "SELECT pg_advisory_unlock(hashtext('cc_privacy_migrate:ws_m'))"


def test_a_second_apply_is_refused_while_the_workspace_lock_is_held_and_sequential_runs_work(mig):
    _flip(mig.c, "ws_m")
    with _other_conn(mig) as c2:
        c2.execute(LOCK)
        before = _snap(mig.c)
        with pytest.raises(pm.MigrationLocked):
            pm.apply(mig.c, "ws_m")
        assert _snap(mig.c) == before
        c2.execute(UNLOCK)
    assert pm.apply(mig.c, "ws_m")["migrated"] > 0
    assert pm.apply(mig.c, "ws_m")["migrated"] == 0  # the lock was released by the first run
    assert mig.c.execute("SELECT pg_try_advisory_lock(hashtext('cc_privacy_migrate:ws_m'))").fetchone()[0]


def test_going_back_to_standard_and_flipping_again_migrates_the_new_raw_conversation_ids(mig):
    now = datetime.now(timezone.utc)
    d = lambda n: now - timedelta(days=n)  # noqa: E731
    a = [str(mig.ids["ws_m"][0]), str(mig.ids["ws_m"][1])]
    _set(mig.c, mig.ids["ws_m"], d(30))
    _flip(mig.c, "ws_m")
    _audit_times(mig.c, "ws_m", d(20))
    pm.apply(mig.c, "ws_m")
    done_a = _rows_of(mig.c, a)
    _flip(mig.c, "ws_m", "standard")
    c_ = _write_all(mig, "ws_m", "C-" + S_PRINCIPAL, S_DELEGATE, S_SESSION, S_CONV, S_USER, S_SDK_SESSION)
    _extras(mig.c, c_[0], HEX_CONV)
    _flip(mig.c, "ws_m")
    _set(mig.c, c_, d(7))
    _audit_times(mig.c, "ws_m", d(20), d(10), d(5))
    runs_c = [str(c_[0]), str(c_[1])]
    assert _rows_of(mig.c, runs_c)[("cc_run_projects", "conversation_id")] == [HEX_CONV]
    r = pm.apply(mig.c, "ws_m")
    assert r["migrated"] > 0
    digest = scale.stored_conversation("ws_m", HEX_CONV, CONV_KEY, force=True)
    assert _rows_of(mig.c, runs_c)[("cc_run_projects", "conversation_id")] == [digest]
    assert _rows_of(mig.c, a) == done_a  # the first period was not converted a second time
    assert pm.apply(mig.c, "ws_m")["migrated"] == 0


def test_a_locked_row_is_counted_and_never_hidden_by_a_done_flag(mig):
    _flip(mig.c, "ws_m")
    root = mig.ids["ws_m"][0]
    q = "SELECT conversation_id FROM cc_run_projects WHERE run_id = %s::uuid"
    c2 = _other_conn(mig, autocommit=False)
    try:
        c2.execute("SELECT 1 FROM cc_run_projects WHERE run_id = %s::uuid FOR UPDATE", (root,))
        r = pm.apply(mig.c, "ws_m")
        assert r["locked_skipped"] >= 1
        assert mig.c.execute(q, (root,)).fetchone()[0] == HEX_CONV
        assert pm._state(mig.c, "ws_m")["conv_run_projects"]["done"] is False
    finally:
        c2.rollback()
        c2.close()
    r = pm.apply(mig.c, "ws_m")
    assert r["locked_skipped"] == 0
    assert mig.c.execute(q, (root,)).fetchone()[0] == scale.stored_conversation("ws_m", HEX_CONV, CONV_KEY, force=True)
    assert pm._state(mig.c, "ws_m")["conv_run_projects"]["done"] is True


def test_orphan_run_rows_are_counted_and_only_touched_with_include_unscoped(mig):
    from test_privacy_write_time import UPSERT_RUN_SQL, _trace, runs as _runs
    orphan = str(uuid.uuid4())
    mig.c.execute(UPSERT_RUN_SQL, _runs.run_delta(_trace("ws_m", orphan, None, "SENTINEL_ORPHAN_SESSION"), []))
    _flip(mig.c, "ws_m")
    q = "SELECT session_id FROM cc_runs WHERE run_id = %s::uuid"
    assert pm.plan(mig.c, "ws_m")["orphan_run_rows"]["cc_runs"] == 1
    r = pm.apply(mig.c, "ws_m")
    assert r["orphan_run_rows"] == 1 and mig.c.execute(q, (orphan,)).fetchone()[0] == "SENTINEL_ORPHAN_SESSION"
    r = pm.apply(mig.c, "ws_m", include_unscoped=True)
    assert r["orphan_run_rows"] == 0 and HEX16.fullmatch(mig.c.execute(q, (orphan,)).fetchone()[0])


def test_a_child_attributed_to_another_workspace_is_not_pulled_into_this_tree(mig):
    from context_compiler import workspace_store
    root, child = mig.ids["ws_m"][0], mig.ids["ws_m"][1]
    workspace_store.attribute_run(mig.c, {"run_id": child, "workspace": "ws_other", "principal": "someone",
                                          "credential": "0123456789abcdef", "chain": []})
    _flip(mig.c, "ws_m")
    pm.apply(mig.c, "ws_m")
    sess = {str(r[0]): r[1] for r in mig.c.execute(
        "SELECT run_id, session_id FROM cc_runs WHERE run_id = ANY(%s::uuid[])", ([str(root), str(child)],))}
    assert HEX16.fullmatch(sess[str(root)]) and sess[str(child)] == S_SESSION


def test_rows_with_no_timestamp_are_ambiguous_and_prompt_usage_uses_its_spans_time_not_last_used(mig):
    root = mig.ids["ws_m"][0]
    mig.c.execute("INSERT INTO cc_prompt_usage (span_id, hash, kind, conversation_id, run_id) "
                  "VALUES (gen_random_uuid(), 'amb', 'system', 'SENTINEL_AMB_CONV', %s::uuid)", (root,))
    _flip(mig.c, "ws_m")
    mig.c.execute("UPDATE cc_prompt_usage SET last_used = NOW() + interval '1 hour' WHERE hash = 'h1' AND "
                  "run_id = %s::uuid", (root,))  # a late use must not make an old row look pseudonymised
    assert pm.plan(mig.c, "ws_m")["ambiguous"] >= 1
    r = pm.apply(mig.c, "ws_m")
    q = "SELECT conversation_id FROM cc_prompt_usage WHERE hash = %s AND run_id = %s::uuid"
    assert r["ambiguous"] >= 1 and mig.c.execute(q, ("amb", root)).fetchone()[0] == "SENTINEL_AMB_CONV"
    assert mig.c.execute(q, ("h1", root)).fetchone()[0] == scale.stored_conversation("ws_m", HEX_CONV, CONV_KEY,
                                                                                   force=True)
    pm.apply(mig.c, "ws_m", include_ambiguous=True)
    assert HEX16.fullmatch(mig.c.execute(q, ("amb", root)).fetchone()[0])


def test_state_is_created_when_the_settings_row_is_missing(mig):
    pm._save_state(mig.c, "ws_m", {"x": 1})
    assert pm._state(mig.c, "ws_m") == {"x": 1}


def test_cli_exit_codes(mig, monkeypatch):
    monkeypatch.setenv("CC_METRICS_DSN", mig.dsn)
    ws = ["--workspace", "ws_m"]
    assert pm.main(ws + ["--apply"]) == 3  # standard: refused
    _flip(mig.c, "ws_m", audit=False)
    assert pm.main(ws) == 3  # dry run, the history cannot be trusted
    assert pm.main(ws + ["--apply"]) == 3
    _flip(mig.c, "ws_m")  # an audit row
    assert pm.main(ws) == 0  # dry run with a clean history
    with _other_conn(mig) as c2:
        c2.execute(LOCK)
        assert pm.main(ws + ["--apply"]) == 5
        c2.execute(UNLOCK)
    cols = [r[0] for r in mig.c.execute("SELECT column_name FROM information_schema.columns WHERE table_name = "
                                        "'cc_telemetry' AND column_name NOT IN ('id', 'packet_id', 'run_id', "
                                        "'span_id')").fetchall()]
    cl = ", ".join(cols)
    mig.c.execute(f"INSERT INTO cc_telemetry (packet_id, {cl}) SELECT gen_random_uuid(), {cl} FROM cc_telemetry "
                  f"WHERE user_id = %s LIMIT 1", (S_USER,))
    mig.c.execute("UPDATE cc_telemetry SET user_id = 'SENTINEL_UNSCOPED' WHERE run_id IS NULL AND span_id IS NULL")
    assert pm.main(ws) == 4  # an unscoped raw row remains (dry run)
    assert pm.main(ws + ["--apply"]) == 4
    assert pm.main(ws + ["--apply", "--include-unscoped"]) == 0  # nothing raw remains
    assert pm.main(ws + ["--apply"]) == 0


# --- round 4: optional-flag paths ------------------------------------------------------------------------------------

def _amb_row(c, root):
    c.execute("INSERT INTO cc_prompt_usage (span_id, hash, kind, conversation_id, run_id) "
              "VALUES (gen_random_uuid(), 'amb', 'system', 'SENTINEL_AMB_CONV', %s::uuid)", (root,))
    return "SELECT conversation_id FROM cc_prompt_usage WHERE hash = 'amb'"


def test_include_ambiguous_runs_at_most_once_per_history(mig):
    q = _amb_row(mig.c, mig.ids["ws_m"][0])
    _flip(mig.c, "ws_m")
    pm.apply(mig.c, "ws_m", include_ambiguous=True)
    once = mig.c.execute(q).fetchone()[0]
    assert HEX16.fullmatch(once)
    with pytest.raises(pm.MigrationRefused, match="twice"):
        pm.apply(mig.c, "ws_m", include_ambiguous=True)
    assert mig.c.execute(q).fetchone()[0] == once


def test_an_undated_orphan_row_keeps_exit_4_with_include_unscoped_but_no_include_ambiguous(mig, monkeypatch):
    from test_privacy_write_time import UPSERT_RUN_SQL, _trace, runs as _runs
    orphan = str(uuid.uuid4())
    mig.c.execute(UPSERT_RUN_SQL, _runs.run_delta(_trace("ws_m", orphan, None, "SENTINEL_ORPHAN_SESSION"), []))
    mig.c.execute("ALTER TABLE cc_runs ALTER COLUMN started_at DROP NOT NULL")  # scratch db only: no such rows exist
    mig.c.execute("UPDATE cc_runs SET started_at = NULL WHERE run_id = %s::uuid", (orphan,))
    _flip(mig.c, "ws_m")
    monkeypatch.setenv("CC_METRICS_DSN", mig.dsn)
    assert pm.plan(mig.c, "ws_m")["ambiguous"] == 1
    assert pm.main(["--workspace", "ws_m", "--apply", "--include-unscoped"]) == 4
    assert pm.main(["--workspace", "ws_m", "--apply", "--include-unscoped", "--include-ambiguous"]) == 0


def test_a_later_explicit_cutoff_than_the_converted_horizon_is_refused_an_earlier_one_is_not(mig):
    c1 = datetime.now(timezone.utc) + timedelta(hours=1)
    _flip(mig.c, "ws_m", audit=False)
    pm.apply(mig.c, "ws_m", cutoff=c1)
    before = _snap(mig.c)
    with pytest.raises(pm.MigrationRefused, match="later than the horizon"):
        pm.apply(mig.c, "ws_m", cutoff=c1 + timedelta(hours=1))
    assert pm.plan(mig.c, "ws_m", c1 + timedelta(hours=1))["eligible"] is False
    assert _snap(mig.c) == before
    pm.apply(mig.c, "ws_m", cutoff=c1 - timedelta(hours=2))  # earlier: allowed


def test_reset_state_needs_both_flags_and_the_refusal_names_the_way_out(mig, monkeypatch):
    _flip(mig.c, "ws_m")
    pm._save_state(mig.c, "ws_m", {"conv_spans": {"sig": "other", "done": False, "cursor": None, "from": None}})
    with pytest.raises(pm.MigrationRefused, match="--reset-state"):
        pm.apply(mig.c, "ws_m")
    r = pm.reset_state(mig.c, "ws_m")  # dry run: prints, deletes nothing
    assert r["reset"] is False and r["rows_a_rerun_would_touch"]["conv_spans"] >= 1 and "conv_spans" in pm._state(mig.c, "ws_m")
    with pytest.raises(pm.MigrationRefused, match="i-understand"):
        pm.reset_state(mig.c, "ws_m", apply=True)
    monkeypatch.setenv("CC_METRICS_DSN", mig.dsn)
    assert pm.main(["--workspace", "ws_m", "--reset-state", "--apply"]) == 3
    assert pm.main(["--workspace", "ws_m", "--reset-state", "--apply", "--i-understand-double-digest"]) == 0
    assert pm._state(mig.c, "ws_m") == {}
    assert pm.apply(mig.c, "ws_m")["migrated"] > 0


def test_the_lock_is_released_when_apply_fails_midway(mig, monkeypatch):
    _flip(mig.c, "ws_m")

    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(pm, "_convert", boom)
    with pytest.raises(RuntimeError):
        pm.apply(mig.c, "ws_m")
    with _other_conn(mig) as c2:
        assert c2.execute("SELECT pg_try_advisory_lock(hashtext('cc_privacy_migrate:ws_m'))").fetchone()[0]


def test_credential_id_site_converts_namespace_row_and_step_and_is_idempotent(mig):
    mig.c.execute("UPDATE cc_workspaces SET runs_schema_id = 'ns_default' WHERE workspace_id = 'ws_m'")
    root, child, conv, span = _write_all(mig, "ws_m", principal="ws_m")  # the principal text also sits in the note
    assert mig.c.execute("SELECT assigned_by FROM cc_run_namespaces WHERE run_id = %s::uuid",
                         (root,)).fetchone()[0] == "token:0123456789abcdef"
    note = "token 0123456789abcdef: workspace ws_m, principal ws_m"
    mig.c.execute("UPDATE cc_trace_steps SET decision = %s WHERE run_id = %s::uuid AND component = 'attribution'",
                  (note, root))
    _flip(mig.c, "ws_m")
    assert "credential_id" in {c for s_ in pm.SITES for c, _ in s_.cols}
    pm.apply(mig.c, "ws_m")
    cred = ps.credential(mig.c, "ws_m", "0123456789abcdef")
    pid = ps.person(mig.c, "ws_m", "ws_m")
    assert mig.c.execute("SELECT credential_id FROM cc_run_workspaces WHERE run_id = %s::uuid",
                         (root,)).fetchone()[0] == cred
    assert mig.c.execute("SELECT assigned_by FROM cc_run_namespaces WHERE run_id = %s::uuid",
                         (root,)).fetchone()[0] == f"token:{cred}"
    detail, got = mig.c.execute("SELECT detail->>'credential_id', decision FROM cc_trace_steps WHERE run_id = "
                                "%s::uuid AND component = 'attribution'", (root,)).fetchone()
    assert detail == cred
    # M1: only the "principal <raw>" token changes; "workspace ws_m" keeps its text
    assert got == f"token {cred}: workspace ws_m, principal {pid}", got
    snap = _snap(mig.c)
    again = pm.apply(mig.c, "ws_m")
    assert again["migrated"] == 0 and _snap(mig.c) == snap  # a rerun never digests a token id twice


def test_a_pseudonym_principal_with_a_raw_token_id_is_converted_and_a_rerun_changes_nothing(mig):
    """A write-time row by an older writer (principal already a pseudonym, token id still raw), found by the token
    table, not by the principal's state."""
    ws = "ws_m"
    mig.c.execute("UPDATE cc_workspaces SET runs_schema_id = 'ns_default' WHERE workspace_id = %s", (ws,))
    mig.c.execute("DELETE FROM cc_run_namespaces")
    root, child, conv, span = _write_all(mig, ws)
    tid = "0123456789abcdef"  # ws_m's token row exists (mig fixture)
    _flip(mig.c, ws)
    pid = ps.person(mig.c, ws, S_PRINCIPAL + ws)
    mig.c.execute("UPDATE cc_run_workspaces SET principal_id = %s, chain = %s::jsonb WHERE run_id = %s::uuid",
                  (pid, json.dumps([pid]), root))
    mig.c.execute("UPDATE cc_trace_steps SET detail = detail || jsonb_build_object('principal_id', %s::text, "
                  "'chain', jsonb_build_array(%s::text)) WHERE run_id = %s::uuid AND component = 'attribution'",
                  (pid, pid, root))
    pm.apply(mig.c, ws)
    cred = ps.credential(mig.c, ws, tid)
    assert mig.c.execute("SELECT credential_id FROM cc_run_workspaces WHERE run_id = %s::uuid",
                         (root,)).fetchone()[0] == cred
    assert mig.c.execute("SELECT assigned_by FROM cc_run_namespaces WHERE run_id = %s::uuid",
                         (root,)).fetchone()[0] == f"token:{cred}"
    assert mig.c.execute("SELECT detail->>'credential_id' FROM cc_trace_steps WHERE run_id = %s::uuid AND "
                         "component = 'attribution'", (root,)).fetchone()[0] == cred
    snap = _snap(mig.c)
    again = pm.apply(mig.c, ws)
    assert again["migrated"] == 0 and _snap(mig.c) == snap
