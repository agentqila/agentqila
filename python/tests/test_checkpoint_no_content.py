"""No content at rest in the compile checkpoint (C3 R3 cache recovery, Task 10; CR2, CR4, CR5, CR21).

A corpus of requests carrying marker strings (in the system prompt, user turns, assistant turns, long and very short
tool results) goes through the proxy in local mode (file store) and in shared mode (a scratch Postgres database).
Then every stored byte (the checkpoint directory; the three checkpoint tables, every column of every row) is
searched for
- the markers and the corpus texts, as bytes, hex and base64;
- their unkeyed digests (SHA-256, BLAKE3, BLAKE2b-128 and every other unkeyed hashlib function), raw, hex and
  base64, whole or truncated;
- a 10,000-text dictionary of short strings hashed with every unkeyed function (what an attacker without the key
  would try);
- the key itself.
All must be absent. Status, logs and trace steps must hold no key and no digest of content either."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
import time

import pytest

from _checkpoint_bytes import blake3, field
from _checkpoint_proxy import Proc
from _scratch_pg import requires_postgres, scratch_dsn

_core = pytest.importorskip("context_compiler._core")
if not hasattr(_core, "checkpoint_scope_id"):
    pytest.skip("core built without the checkpoint bindings", allow_module_level=True)

KEY = "3c" * 32
MODEL = "gpt-4o"
PAD_HIGH = 400_000
TABLES = ("cc_checkpoint_conversations", "cc_checkpoint_pins", "cc_checkpoint_seen")
MARKERS = [f"zqvx-marker-{i:02d}-q7k" for i in range(8)]
SHORT = ["yes", "ok", "done", "0", "src/app.py", "continue", "no", "y"]


def _rows(i):
    return json.dumps([{"id": j, "name": f"row-{i}-{j}", "note": MARKERS[(i + j) % len(MARKERS)] if j == 3 else "",
                        "status": "ok" if j % 3 else "late", "count": j * 7} for j in range(40)], indent=2)


def _payload(k, first):
    """Request k: markers in the system prompt, the user turns and the tool results; short replies and results."""
    msgs = [{"role": "user", "content": first}]
    for i in range(k):
        msgs.append({"role": "assistant", "content": [
            {"type": "text", "text": f"Reading {MARKERS[i % len(MARKERS)]} now."},
            {"type": "tool_use", "id": f"toolu_{i:04d}", "name": "Bash", "input": {"command": f"cat data{i}.json"}}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{i:04d}", "content": _rows(i)}]})
        msgs.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"toolu_s{i:03d}", "name": "Bash", "input": {"command": "true"}}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_s{i:03d}", "content": SHORT[i % len(SHORT)]},
            {"type": "text", "text": SHORT[(i + 1) % len(SHORT)]}]})
    pad = PAD_HIGH if k > 1 else 0
    return {"model": MODEL, "max_tokens": 64, "messages": msgs,
            "system": f"You are a careful assistant. Project codename {MARKERS[-1]}. " + "Be brief. " * 40,
            "tools": [{"name": "pad", "description": "x" * pad, "input_schema": {"type": "object"}}]}


FIRSTS = [f"Summarise the files, mention {MARKERS[0]} first.", MARKERS[1], "yes"]


def _texts(payload) -> list:
    """Every text of a request: what the stored bytes must not contain, nor any unkeyed digest of."""
    out = [payload["system"]]
    for m in payload["messages"]:
        c = m["content"]
        if isinstance(c, str):
            out.append(c)
            continue
        for b in c:
            if b.get("type") == "text":
                out.append(b["text"])
            elif b.get("type") == "tool_result":
                out.append(b["content"])
            elif b.get("type") == "tool_use":
                out.append(json.dumps(b["input"]))
    return out


def _corpus() -> list:
    return [_payload(k, first) for first in FIRSTS for k in (1, 2, 3)]


# ── digests and the haystack ─────────────────────────────────────────────────────────────────────────────────────


def _hashes(data: bytes) -> list:
    """Every unkeyed digest of `data` an attacker could compute: hashlib's (guaranteed) functions, BLAKE2b and
    BLAKE2s at the sizes in use (16 bytes: BLAKE2b-128; 12: the guard's fingerprints), BLAKE3."""
    out = []
    for name in sorted(hashlib.algorithms_guaranteed):
        if name.startswith("shake"):
            out += [hashlib.new(name, data).digest(16), hashlib.new(name, data).digest(32)]
        else:
            out.append(hashlib.new(name, data).digest())
    out += [hashlib.blake2b(data, digest_size=n).digest() for n in (12, 16, 32)]
    out += [hashlib.blake2s(data, digest_size=16).digest(), blake3(data)]
    return out


def _framings(text: str) -> list:
    b = text.encode("utf-8")
    return [b, field(b), b + b"\n"]


class Haystack:
    """Stored bytes, searchable for text (raw, hex, base64) and for digests (any 8 bytes of a digest's prefix,
    found raw or inside a hex or base64 run)."""

    def __init__(self, blobs: list):
        self.raw = b"\x00".join(blobs)
        self.low = self.raw.lower()
        self.w8 = self._windows(self.raw)
        text = self.raw.decode("latin-1")
        for m in re.finditer(r"[0-9a-fA-F]{16,}", text):
            run = m.group(0)
            for off in (0, 1):
                part = run[off:]
                part = part[:len(part) // 2 * 2]
                try:
                    self.w8 |= self._windows(bytes.fromhex(part))
                except ValueError:
                    pass
        for m in re.finditer(r"[A-Za-z0-9+/_-]{12,}", text):
            run = m.group(0)
            for off in range(4):
                part = run[off:]
                part = part[:len(part) // 4 * 4]
                for dec in (base64.b64decode, base64.urlsafe_b64decode):
                    try:
                        self.w8 |= self._windows(dec(part))
                    except (binascii.Error, ValueError):
                        pass

    @staticmethod
    def _windows(b: bytes) -> set:
        return {b[i:i + 8] for i in range(0, max(0, len(b) - 7))}

    def has_digest(self, d: bytes) -> bool:
        return d[:8] in self.w8

    def has_text(self, t: str) -> bool:
        b = t.encode("utf-8")
        if len(b) >= 4 and (b in self.raw or b.hex().encode() in self.low):
            return True
        for k in range(3):  # base64 at each alignment: the stable middle of the encoding
            for enc in (base64.b64encode, base64.urlsafe_b64encode):
                core = enc(b"\x00" * k + b)[4 if k else 0:-4]
                if len(core) >= 8 and core in self.raw:
                    return True
        return False


def _dictionary(corpus_texts: list) -> list:
    """10,000 short strings an attacker would hash: words, numbers, answers, paths, commands, and the short texts
    the corpus really sent."""
    words = ("the a an and or not yes no ok okay done y n continue stop go run test tests build fix bug error warning "
             "file files dir src app main index readme config json yaml true false null none ls cat cd pwd git status "
             "diff commit push pull make npm pip python node bash echo hello world thanks please sure").split()
    out = list(dict.fromkeys(SHORT + MARKERS + words + [t for t in corpus_texts if len(t) <= 64]))
    i = 0
    while len(out) < 10_000:
        out += [str(i), f"src/module_{i}.py", f"ls {i}", f"line {i}", f"item-{i}"]
        i += 1
    return out[:10_000]


def _assert_nothing_derived(hay: Haystack, texts: list, where: str) -> None:
    found = [t for t in MARKERS + [t for t in texts if len(t) >= 4] if hay.has_text(t)]
    assert not found, (where, found[:3])
    hits = [t for t in texts + MARKERS for f in _framings(t) for d in _hashes(f) if hay.has_digest(d)]
    assert not hits, (where, hits[:3])


def _assert_no_dictionary_match(hay: Haystack, texts: list, where: str) -> None:
    words = _dictionary(texts)
    assert len(words) == 10_000
    hits = [w for w in words for f in _framings(w)[:2] for d in _hashes(f) if hay.has_digest(d)]
    assert not hits, (where, hits[:3])


def _assert_no_key(blob: bytes, where: str) -> None:
    key = bytes.fromhex(KEY)
    for form in (KEY.encode(), KEY.upper().encode(), key, base64.b64encode(key), base64.urlsafe_b64encode(key)):
        assert form not in blob, where


def _close_leftovers() -> None:
    """One Checkpoint per process: a test that failed before its close must not leave a flush thread working on the
    next test's book."""
    from context_compiler import checkpoint as _ck
    for cp in list(_ck._fork_registry._items):
        cp.close(timeout=1)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("CC_CHECKPOINT_KEY", KEY)
    monkeypatch.delenv("CC_CHECKPOINT_STORE", raising=False)
    monkeypatch.delenv("CC_CHECKPOINT_KEY_FILE", raising=False)
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()
    yield
    _close_leftovers()
    _core.checkpoint_close(int(time.time()))
    _core.process_cache_clear()


def test_the_haystack_finds_what_it_looks_for():
    secret = "zqvx-planted"
    d = hashlib.sha256(secret.encode()).digest()
    b3 = blake3(secret.encode())
    for blob in (secret.encode(), secret.encode().hex().encode(), base64.b64encode(b"xx" + secret.encode()),
                 b"pre" + d + b"post", d.hex().encode(), base64.b64encode(b"\x01" + b3[:16]), b3[:16].hex().encode()):
        hay = Haystack([blob])
        assert hay.has_text(secret) or any(hay.has_digest(x) for x in _hashes(secret.encode())), blob
    assert not Haystack([b"nothing here at all"]).has_text(secret)


def _send_corpus(p: Proc, workspace=None) -> list:
    texts = []
    for payload in _corpus():
        p.send(payload, workspace=workspace)
        texts += _texts(payload)
    conv_keys = [p.mod.RunTracker._conv_key(_payload(1, f)["messages"]) for f in FIRSTS]
    assert all(conv_keys)
    return list(dict.fromkeys(texts + FIRSTS + conv_keys))


def test_local_store_status_logs_and_trace_hold_no_content_digest_or_key(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    d = tmp_path / "ck"
    monkeypatch.setenv("CC_PROXY_CHECKPOINT", "1")
    monkeypatch.setenv("CC_CHECKPOINT_DIR", str(d))
    p = Proc("cc_proxy_nocontent_file", monkeypatch)
    texts = _send_corpus(p)
    st = p.status()
    assert st["enabled"] and st["pins"] > 0 and st["seen_conversations"]
    code, raw_status = p.s.get("/__cc_status")
    assert code == 200
    steps = p.steps()
    assert steps and any(s["detail"].get("pinned") for s in steps)
    trace = json.dumps(p.steps(None), default=str).encode()
    assert p.stop()  # the final flush and compaction

    stored = [f.read_bytes() for f in sorted(d.iterdir()) if f.is_file()]
    assert sum(map(len, stored)) > 0
    hay = Haystack(stored)
    _assert_nothing_derived(hay, texts, "checkpoint dir")
    _assert_no_dictionary_match(hay, texts, "checkpoint dir")
    _assert_no_key(b"".join(stored), "checkpoint dir")
    # Restarting proves the scan looked at a store that works (the pins are there, only as keyed digests).
    _core.process_cache_clear()
    again = Proc("cc_proxy_nocontent_file_again", monkeypatch)
    assert again.status()["loaded_pins"] > 0
    again.stop()

    logs = "\n".join(f"{r.name} {r.getMessage()}" for r in caplog.records).encode()
    checkpoint_logs = "\n".join(r.getMessage() for r in caplog.records if "checkpoint" in r.name
                                or "checkpoint" in r.getMessage().lower()).encode()
    status = json.dumps(st).encode()
    for blob, where in ((raw_status, "status"), (logs, "logs"), (trace, "trace")):
        _assert_no_key(blob, where)
    # Status, trace steps and logs: no digest of content (raw, hex, base64) and no conversation key; the
    # checkpoint's own status, steps and log lines hold no content at all.
    for blob, where in ((raw_status, "status"), (trace, "trace"), (logs, "logs")):
        hay = Haystack([blob])
        hits = [t for t in texts for f in _framings(t) for x in _hashes(f) if hay.has_digest(x)]
        assert not hits, (where, hits[:3])
    # What the checkpoint writes into its trace rows: the decision and the detail (the rows' run / conversation
    # envelope is the trace's own, shared by every component).
    own = json.dumps([[s["action"], s["decision"], s["detail"]] for s in steps]).encode()
    for blob, where in ((status, "checkpoint status"), (own, "checkpoint steps"),
                        (checkpoint_logs, "checkpoint logs")):
        hay = Haystack([blob])
        assert not [t for t in texts if len(t) >= 4 and hay.has_text(t)], where
    assert str(d).encode() not in status


@requires_postgres
def test_postgres_rows_hold_no_content_digest_or_key(monkeypatch):
    import psycopg
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_cknc") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_default', 'A')")
            c.commit()
        p = Proc("cc_proxy_nocontent_pg", monkeypatch, pg_dsn=dsn, key=KEY)
        texts = _send_corpus(p, workspace="ws_a")
        assert p.stop()
        with psycopg.connect(dsn, autocommit=True) as conn:
            counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
            assert all(counts.values()), counts
            blobs = []
            for t in TABLES:
                for row in conn.execute(f"SELECT * FROM {t}").fetchall():
                    for v in row:
                        blobs.append(bytes(v) if isinstance(v, (bytes, memoryview)) else str(v).encode())
            models = {r[0] for r in conn.execute("SELECT model FROM cc_checkpoint_conversations").fetchall()}
        assert models <= {MODEL, "claude-opus-5-5", ""}, models  # the guard's view: a model id, never content
        hay = Haystack(blobs)
        _assert_nothing_derived(hay, texts, "postgres rows")
        _assert_no_dictionary_match(hay, texts, "postgres rows")
        _assert_no_key(b"\x00".join(blobs), "postgres rows")
