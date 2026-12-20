"""The proxy goldens (plan 2026-10-22-c3-r3-embedded-sdk Task 1; data/embedded_golden/proxy.json, written by
tests/embedded_golden.py): what they hold, that they say what the proxy decided, and (with Postgres) that a fresh
recording is byte-identical to the stored file."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import embedded_golden as eg
from _scratch_pg import POSTGRES_DSN
from fake_gateways import load_corpus

KEYS = ("component", "action")
ENTRY_KEYS = {"id", "name", "family", "request", "headers", "provider_reply", "forwarded_body", "client_reply",
              "steps", "decision_summary", "refused", "charged"}
#: The earlier turns of a conversation (e24 only): `{request, provider_reply, decision_summary, charged}` each.
EARLIER_KEYS = {"request", "provider_reply", "decision_summary", "charged"}
BASE = eg.GOLDEN.with_name("proxy_r3_base.json")
#: The OpenAI entries whose answers C3 R3 CT19 changes by design (OpenAI chat is now governed like Anthropic); the
#: gateway corpus ids and e04. Every other entry of the pre-slice file must be byte-identical (M8).
CT19 = {"c07", "c08", "c09", "c10", "c12", "c14", "c20", "e04"}
#: The 18 Anthropic entries of the pre-slice file (c01-c06, c11, c13, c15-c19, e01-e03, e05, e06).
ANTHROPIC_BASE = ["c01", "c02", "c03", "c04", "c05", "c06", "c11", "c13", "c15", "c16", "c17", "c18", "c19", "e01",
                  "e02", "e03", "e05", "e06"]


@pytest.fixture(scope="module")
def doc():
    return eg.load()


@pytest.fixture(scope="module")
def by_id(doc):
    return {g["id"]: g for g in doc["entries"]}


def test_the_goldens_are_rerecorded_for_every_entry(doc):
    """The one test that tells a stale file from a broken one: the stored goldens hold exactly the corpus and the
    current EXTRA entries, in order. Until `python tests/embedded_golden.py` has been run (Postgres), this fails and
    the tests below that read the new entries are skipped."""
    ids = [g["id"] for g in doc["entries"]]
    assert ids == [e["id"] for e in load_corpus()] + [e["id"] for e in eg.EXTRA]
    assert len(ids) == 68


needs_rerecord = pytest.mark.skipif(
    [g["id"] for g in eg.load()["entries"]] != [e["id"] for e in load_corpus()] + [e["id"] for e in eg.EXTRA],
    reason="proxy.json is not re-recorded for e07-e25 yet (python tests/embedded_golden.py, Postgres)")


def test_every_corpus_entry_and_every_extra_one_is_recorded(doc):
    ids = [g["id"] for g in doc["entries"]]
    assert ids[:20] == [e["id"] for e in load_corpus()] and ids[20:26] == [f"e0{n}" for n in range(1, 7)]
    for g in doc["entries"]:
        assert set(g) - {"earlier"} == ENTRY_KEYS, g["id"]
        if "earlier" in g:
            assert g["id"] in ("e24", "r14") and all(set(t) == EARLIER_KEYS for t in g["earlier"]), g["id"]
        if g["id"] == "r21":  # a retrieve: the proxy writes no decision summary for a stored-response call
            assert g["decision_summary"] is None
            continue
        assert g["decision_summary"], g["id"]
        assert json.loads(g["decision_summary"])["identify"]["principal"] == "fin", g["id"]
        assert all(len(s) == 2 for s in g["steps"])
    assert doc["header"]["version"] == eg.VERSION


def test_nothing_secret_or_volatile_is_stored():
    text = eg.GOLDEN.read_text(encoding="utf-8")
    for bad in ("sk-ant-provider-key", "sk-openai-provider-key", "ccwt_", "authorization", "x-api-key",
                "X-CC-Session", "cc_golden_"):
        assert bad.lower() not in text.lower(), bad
    assert "ws_fin" in text and "prj_personal_fin" in text and "prj_team" in text


def test_refusals_never_reach_the_provider_and_are_never_charged(by_id):
    corpus = {e["id"]: e for e in load_corpus() + eg.EXTRA}
    for cid, g in by_id.items():
        if not corpus[cid]["reaches_provider"]:
            assert g["provider_reply"] is None and g["forwarded_body"] is None, cid
            assert g["refused"] and g["refused"]["status"] >= 400 and not g["charged"], cid
            if g["decision_summary"] is None:
                continue
            assert json.loads(g["decision_summary"])["forwarded"] is False, cid
        else:
            assert g["provider_reply"] is not None, cid
    assert by_id["c13"]["refused"] == {"status": 403, "component": "tool_filter", "code": "tool_not_permitted"}
    assert by_id["c14"]["refused"] == {"status": 403, "component": "tool_filter", "code": "tool_not_permitted"}
    assert by_id["c15"]["refused"] == {"status": 400, "component": "budget", "code": "budget_exhausted"}
    assert by_id["c16"]["refused"]["component"] == "runaway_guard"
    assert by_id["e02"]["refused"]["component"] == "content_moderation"
    assert by_id["c18"]["refused"] is None  # the provider's 529, passed on: not a refusal


def test_the_summaries_say_what_was_decided(by_id):
    s = {cid: json.loads(g["decision_summary"]) for cid, g in by_id.items() if g["decision_summary"]}
    assert s["c16"]["guard"] == {"action": "blocked", "rules": ["corpus_secret_pattern"]}
    assert s["e01"]["moderation"] == {"action": "warned", "rules": ["builtin.moderation.weapons"]}
    assert s["e01"]["forwarded"] is True
    assert s["e02"]["moderation"] == {"action": "blocked", "rules": ["builtin.moderation.sexual_minors"]}
    assert s["e05"]["identify"]["project"] == "prj_team"
    assert s["e06"]["identify"]["project"] == "prj_personal_fin" == s["c01"]["identify"]["project"]
    assert s["c01"]["identify"]["workspace"] == "ws_fin"
    for cid in ("c11", "c12"):
        assert [w["key"] for w in s[cid]["tools"]["withheld"]] == ["delete_repo"], cid


def test_the_vault_tokenizes_on_the_way_out_and_restores_on_the_way_back(by_id):
    g = by_id["e03"]
    email = "alice@example.com"
    assert email not in json.dumps(g["forwarded_body"]) and email not in json.dumps(g["provider_reply"])
    assert email in json.dumps(g["client_reply"])
    assert ["pii_vault", "applied"] in g["steps"]


def test_the_header_records_coverage_and_include_usage(doc, by_id):
    h = doc["header"]
    assert set(h["coverage"]["acted"]) == {"anthropic", "openai", "openai_responses"}
    assert "tool_filter" in h["coverage"]["acted"]["openai"] and "budget" in h["coverage"]["acted"]["openai"]
    iu = h["include_usage"]
    # the proxy asks for a stream's usage when the client did not, charges it and keeps the usage chunk from the client
    assert iu["entry"] == "e04" and iu["proxy_adds_stream_options"] is True and iu["provider_sent_usage"] is True
    assert by_id["e04"]["forwarded_body"]["stream_options"] == {"include_usage": True}
    assert iu["client_saw_usage"] is False and iu["charged"] is True and by_id["e04"]["charged"] is True
    assert iu["usage_record"] == ["applied"]


# ---- what the re-recording must show (C3 R3 Task 15); skipped until proxy.json holds e07-e25 ----

def _text(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _stream_text(frames) -> str:
    """The assistant text a client saw in an OpenAI stream (its content deltas, joined)."""
    return "".join(((c.get("delta") or {}).get("content") or "") for f in frames if isinstance(f["data"], dict)
                   for c in f["data"].get("choices") or [])


@needs_rerecord
def test_no_control_acts_on_one_family_only(doc):
    """M3: the controls act on both families. The lists are computed from the recording, not written down."""
    cov = doc["header"]["coverage"]
    # Steps that are one-sided by construction, none of them one of the seven governance controls: the cache-control
    # breakpoints (auto_cache) and the reply tool_use counts (tool_decisions) exist only for Anthropic Messages calls,
    # and bm25_select acts where a tool output is over its budget, which only the OpenAI e19-e23 entries are.
    assert [c for c in cov["anthropic_only"] if c not in {"auto_cache", "tool_decisions"}] == [], cov["anthropic_only"]
    assert [c for c in cov["openai_only"] if c != "bm25_select"] == [], cov["openai_only"]
    assert {"tool_filter", "budget"} <= set(cov["acted"]["anthropic"]), cov["acted"]["anthropic"]  # Minor 2
    assert "vault_restore" in cov["acted"]["openai"] and "runaway_guard" in cov["acted"]["openai"]


@needs_rerecord
def test_the_anthropic_entries_are_byte_identical_to_the_pre_slice_goldens(by_id):
    """M8: the 18 Anthropic entries of proxy_r3_base.json (the file before this slice's re-recording) are unchanged,
    and so is every other entry the slice does not change by design (CT19 names the OpenAI ones that may move)."""
    def norm(g):  # the proxy trace gained a ("checkpoint", ...) step with the cache-recovery merge; it is not embedded
        return {**g, "steps": [x for x in g["steps"] if x[0] != "checkpoint"]}

    base = {g["id"]: norm(g) for g in json.loads(BASE.read_text(encoding="utf-8"))["entries"]}
    by_id = {k: norm(v) for k, v in by_id.items()}
    assert list(base) == list(by_id)[:26] and all(base[i]["family"] == "anthropic" for i in ANTHROPIC_BASE)
    for cid in ANTHROPIC_BASE:
        assert by_id[cid] == base[cid], cid
    moved = sorted(cid for cid, g in base.items() if by_id[cid] != g)
    assert set(moved) <= CT19, moved  # nothing but the CT19 entries differs from the pre-slice file
    print("entries that moved against proxy_r3_base.json:", moved)


@needs_rerecord
def test_openai_moderation_and_the_vault_act_as_on_anthropic(by_id):
    s = {cid: json.loads(g["decision_summary"]) for cid, g in by_id.items() if g["decision_summary"]}
    assert s["e07"]["moderation"] == {"action": "warned", "rules": ["builtin.moderation.weapons"]}
    assert by_id["e07"]["forwarded_body"] is not None and by_id["e07"]["refused"] is None
    assert s["e08"]["moderation"] == {"action": "blocked", "rules": ["builtin.moderation.sexual_minors"]}
    assert by_id["e08"]["refused"]["component"] == "content_moderation" and by_id["e08"]["provider_reply"] is None
    email = "alice@example.com"
    g = by_id["e09"]
    assert email not in _text(g["forwarded_body"]) and email not in _text(g["provider_reply"])
    assert email in _text(g["client_reply"]) and ["pii_vault", "applied"] in g["steps"]
    assert ["vault_restore", "applied"] in g["steps"]
    g = by_id["e10"]  # the token is cut across chunks, and the client still gets the original whole
    assert email not in _text(g["forwarded_body"]) and email not in _text(g["provider_reply"])
    assert email in _stream_text(g["client_reply"]["body"])
    assert ["vault_restore", "applied"] in g["steps"]


@needs_rerecord
def test_a_secret_never_reaches_the_provider_or_the_client(by_id):
    marker = "[BLOCKED by guardrail 'secrets/detected']"
    for cid in ("e11", "e13", "e14", "e15"):  # request places: Anthropic's CT7 places and OpenAI's tool places
        g = by_id[cid]
        assert g["refused"] is None and eg.SECRET not in _text(g["forwarded_body"]), cid
        assert marker in _text(g["forwarded_body"]), cid
        assert ["secret_guard", "blocked"] in g["steps"], cid
    g = by_id["e12"]  # CT9: the reply's tool input is replaced, the call stays well formed
    assert eg.SECRET in _text(g["provider_reply"]) and eg.SECRET not in _text(g["client_reply"])
    block = next(b for b in g["client_reply"]["body"]["content"] if b["type"] == "tool_use")
    assert block["input"] == {"withheld_by_content_moderation": "secret"}
    g = by_id["e16"]
    assert eg.SECRET in _text(g["provider_reply"]) and eg.SECRET not in _text(g["client_reply"])
    assert marker in g["client_reply"]["body"]["choices"][0]["message"]["content"]
    g = by_id["e17"]  # split across chunks: not one byte of the key (not even the held prefix) reaches the client
    text = _stream_text(g["client_reply"]["body"])
    sent = _stream_text(g["provider_reply"]["body"])  # the key arrives in pieces: it is in the joined text only
    assert eg.SECRET in sent and eg.SECRET not in text
    assert text.strip(), text  # something was delivered, not an empty stream
    assert eg.SECRET[:eg.SECRET_CUT] not in text, text


@needs_rerecord
def test_the_openai_runaway_guard_blocks_and_the_summary_says_so(by_id):
    g = by_id["e18"]
    assert g["refused"]["component"] == "runaway_guard" and g["provider_reply"] is None and not g["charged"]
    assert json.loads(g["decision_summary"])["guard"] == {"action": "blocked", "rules": ["corpus_secret_pattern"]}


def _tool_content(family: str, body: dict) -> str:
    """The text of the (one) tool result in a request body of `family`."""
    if family == "anthropic":
        block = body["messages"][-1]["content"][0]
        return block["content"] if isinstance(block["content"], str) else _text(block["content"])
    return next(m for m in body["messages"] if m["role"] == "tool")["content"]


@needs_rerecord
def test_the_type_passes_rewrite_the_over_budget_outputs_and_leave_the_image_part(by_id):
    for cid in ("e19", "e21", "e22", "e23"):
        g = by_id[cid]
        sent = _tool_content(g["family"], g["request"]["body"])
        got = _tool_content(g["family"], g["forwarded_body"])
        assert len(got) < len(sent), (cid, len(got), len(sent))
    for cid in ("e21", "e22", "e23"):  # lossy, so the model is told what was folded
        assert "[cc:" in _tool_content(by_id[cid]["family"], by_id[cid]["forwarded_body"]), cid
    e22 = _tool_content("openai", by_id["e22"]["forwarded_body"])
    assert "\\|" in e22 and "Reykjavik" in e22  # carried item 2: a pipe in a sampled cell is escaped
    assert ["json_toon", "applied"] in by_id["e19"]["steps"]
    g = by_id["e20"]
    parts = g["forwarded_body"]["messages"][0]["content"]
    assert parts[1] == g["request"]["body"]["messages"][0]["content"][1], "the image part is untouched"


@needs_rerecord
def test_a_two_turn_conversation_is_one_entry_with_its_first_turn(by_id):
    g = by_id["e24"]
    assert len(g["earlier"]) == 1 and g["earlier"][0]["charged"] and g["charged"]
    assert g["earlier"][0]["request"]["messages"] == g["request"]["body"]["messages"][:1]
    assert json.loads(g["earlier"][0]["decision_summary"])["forwarded"] is True


@needs_rerecord
def test_a_prompt_injection_is_decided_before_compression_in_the_proxy(by_id):
    """Carried item 4: the proxy scans with safety on, embedded compresses with safety off. The guardrails (a block
    category: prompt injection) decide before any compression, so the slot is withheld and no compressed byte of it
    exists. This is the proxy's side of that pair; the fixture holds embedded to it (summary, forwarded body, steps)."""
    g = by_id["e25"]
    if g["forwarded_body"] is not None:
        assert eg.INJECTION_TEXT not in _text(g["forwarded_body"])
    else:
        assert g["refused"] is not None


@pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
def test_a_fresh_recording_is_byte_identical():
    """The recorder in its own process (it loads the golden moderation lexicon, once per process)."""
    root = Path(eg.__file__).resolve().parents[1]
    r = subprocess.run([sys.executable, str(Path(eg.__file__)), "--check"], cwd=root, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=240)
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    assert "goldens unchanged" in r.stdout


# ---- C3 R4 Task 13: the Responses API entries r01-r23 ----

R4_BASE = Path(__file__).parent / "data" / "embedded_golden" / "proxy_r4_base.json"


def test_rm7_every_pre_track_entry_is_byte_identical():
    """RM7: the re-recording adds r01-r23 and the header's Responses coverage; every entry of proxy_r4_base.json (the
    file before this track's re-recording) is byte for byte the same."""
    base = json.loads(R4_BASE.read_text(encoding="utf-8"))
    now = eg.load()
    assert now["entries"][:len(base["entries"])] == base["entries"]
    assert [g["id"] for g in now["entries"][len(base["entries"]):]] == [f"r{n:02d}" for n in range(1, 24)]
    for k, v in base["header"].items():
        if k != "coverage":
            assert now["header"][k] == v, k
    for k, v in base["header"]["coverage"].items():
        if k in ("acted", "seen"):
            assert {f: now["header"]["coverage"][k][f] for f in v} == v, k
        else:
            assert now["header"]["coverage"][k] == v, k


def test_responses_controls_act_as_on_chat(doc):
    """RM: every control that acts on an OpenAI chat entry acts on a Responses entry."""
    acted = doc["header"]["coverage"]["acted"]
    assert set(acted["openai_responses"]) >= set(acted["openai"]), set(acted["openai"]) - set(acted["openai_responses"])
    assert doc["header"]["coverage"]["chat_not_responses"] == []


def test_the_responses_entries_say_what_the_spec_says(by_id):
    def code(cid):
        return by_id[cid]["refused"] and by_id[cid]["refused"]["code"]
    assert code("r12") == "responses_item_unsupported" and code("r13") == "responses_path_unsupported"
    assert code("r15") == "responses_server_history_refused" and code("r17") == "responses_background_unsupported"
    assert by_id["r11"]["refused"]["component"] == "content_moderation"
    assert by_id["r18"]["refused"]["component"] == "runaway_guard"
    for cid in ("r03", "r04", "r07", "r08", "r09", "r21"):  # a secret never reaches the provider or the client
        g = by_id[cid]
        assert eg.SECRET not in _text(g["forwarded_body"]) and eg.SECRET not in _text(g["client_reply"]), cid
    assert by_id["r16"]["forwarded_body"]["store"] is False
    r14 = by_id["r14"]
    assert r14["request"]["body"]["previous_response_id"] == r14["earlier"][0]["provider_reply"]["body"]["id"]
    assert r14["charged"] and r14["earlier"][0]["charged"]
    assert "items[40]" in by_id["r19"]["forwarded_body"]["input"][2]["output"]  # TOON
    assert eg.INJECTION_TEXT not in _text(by_id["r20"]["forwarded_body"])
    assert by_id["r21"]["decision_summary"] is None and not by_id["r21"]["charged"]
    usage = by_id["r22"]["client_reply"]["body"][-1]["data"]["response"]["usage"]
    assert usage["input_tokens_details"]["cached_tokens"] == 80 and by_id["r22"]["charged"]
    email = "alice@example.com"
    for cid in ("r05", "r06"):
        g = by_id[cid]
        assert email not in _text(g["forwarded_body"]) and email in _text(g["client_reply"]), cid
