"""Compression-quality A/B harness (plan docs/superpowers/plans/2026-11-04-compression-quality-ab-harness.md).

Python orchestrates; every score, interval, agreement figure and verdict is computed in Rust
(`cc_observe::quality_ab`, reached through `_core.quality_ab`). This module holds:

- the golden-set loader with hash pinning (append-only; only content-on sources),
- the model and judge provider interfaces: `StubModel` / `StubJudge` run fully offline and deterministically;
  `AnthropicProvider` is the only network provider and is never created unless the caller passes an explicit key,
- the runner: for each task and level, the original (O0) and the compiled prompt go to the SAME model with the same
  settings, k samples each, checks first, a spend cap, resumable (stored results are skipped),
- human calibration records and the reports the dashboard renders.

Harness rows live in their own `cc_quality_*` tables, never in `cc_cbe_evaluations` or `cc_llm_usage`; runs on the
stub are flagged `is_test` and are kept out of the real view by default.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol

from context_compiler import _core

HARNESS_AGENT_PREFIX = "qa-harness-"
RUN_KIND = "quality_harness"
#: The compiler classes the product ships today (O3 is not exposed by ContextCompiler; a custom `compress` may add levels).
LEVELS = ("O1", "O2")
ORIGINAL = "O0"
JUDGE_VERDICTS = ("worse", "same", "better")


def rust(op: str, payload: dict) -> dict:
    """One call into the Rust harness maths (the only implementation of the statistics)."""
    fn = getattr(_core, "quality_ab", None)
    if fn is None:
        raise RuntimeError("the native extension predates the quality harness: run `cd python && python dev_build_core.py`")
    return json.loads(fn(op, json.dumps(payload)))


# --------------------------------------------------------------------------- golden tasks

@dataclass(frozen=True)
class Golden:
    task_id: str
    kind: str
    prompt: str
    check: Optional[dict] = None
    reference: str = ""
    size_tag: str = "m"
    source: str = "synthetic"
    prompt_hash: str = ""
    #: why the stored task cannot be run as written ("" = runnable): its text was protected one-way (redacted,
    #: sealed) or cannot be decrypted. Such a task is refused at run time and its text never goes upstream.
    unusable: str = ""

    def pinned(self) -> "Golden":
        return Golden(**{**self.__dict__, "prompt_hash": rust("pin", {"prompt": self.prompt})["hash"]})

    @property
    def messages(self) -> Optional[list]:
        """The Messages conversation of a message-list task (None for a plain text prompt)."""
        p = parse_session(self.prompt)
        return p[1] if p else None

    @property
    def system(self) -> str:
        p = parse_session(self.prompt)
        return p[0] if p else ""

    def verify(self) -> bool:
        return bool(self.prompt_hash) and rust("verify_pin", {"prompt": self.prompt, "hash": self.prompt_hash})["ok"]


SESSION_SENTINEL = '{"cc_session_v1":1,'


def session_prompt(system: str, messages: list) -> str:
    """The canonical text form of a message-list task: one JSON object with the system prompt and the Messages
    conversation. It is what is pinned (hashed), what the compress hook receives and what the provider sends as a real
    Messages request. Sorted keys and compact separators keep it byte-stable."""
    return json.dumps({"cc_session_v1": 1, "messages": messages, "system": system}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True)


def parse_session(prompt: str) -> Optional[tuple]:
    """(system, messages) when the prompt is a message-list task, else None."""
    if not prompt.startswith(SESSION_SENTINEL):
        return None
    d = json.loads(prompt)
    return d.get("system", ""), d["messages"]


def session_text(prompt: str) -> str:
    """Every string of a message-list task as plain lines (tool_result text, tool_use input fields, plain text): what the
    offline stub model reads its FACT lines from."""
    sysm, msgs = parse_session(prompt)
    out = [sysm]
    for m in msgs:
        c = m["content"]
        if isinstance(c, str):
            out.append(c)
            continue
        for b in c:
            t = b.get("type")
            if t == "text":
                out.append(b["text"])
            elif t == "tool_use":
                out += [v for v in b["input"].values() if isinstance(v, str)]
            elif t == "tool_result":
                bc = b.get("content", "")
                out.append(bc if isinstance(bc, str) else "\n".join(x.get("text", "") for x in bc))
    return "\n".join(out)


#: check_def of a task whose check was redacted on write (Standard): the task reads back unusable.
UNUSABLE_KEY = "cc_unusable"
#: reference of a task whose reference was redacted on write (Standard).
UNUSABLE_REFERENCE = "[cc_unusable: reference redacted]"


class GoldenRefused(ValueError):
    """A task the harness may not store (privacy) or may not change (append-only)."""


def make_golden(task_id: str, kind: str, prompt: str, *, check: Optional[dict] = None, reference: str = "",
                size_tag: str = "m", source: str = "synthetic", content_storage: str = "on",
                messages: Optional[list] = None, system: str = "") -> Golden:
    """Build a pinned golden task. A task drawn from a workspace is accepted only when that workspace has content
    storage on: sealed and content-off workspaces cannot contribute (the harness must not widen the privacy modes)."""
    if source != "synthetic" and content_storage != "on":
        raise GoldenRefused(f"workspace content storage is '{content_storage}': its prompts cannot become golden tasks")
    if messages is not None:
        prompt = session_prompt(system, messages)
    if not task_id or not prompt:
        raise GoldenRefused("a golden task needs an id and a prompt")
    return Golden(task_id, kind, prompt, check, reference, size_tag, source).pinned()


# --------------------------------------------------------------------------- providers

@dataclass
class Reply:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0


class ModelProvider(Protocol):
    name: str
    family: str
    live: bool

    def complete(self, prompt: str, *, temperature: float = 0.0, seed: int = 0) -> Reply: ...


class JudgeProvider(Protocol):
    name: str
    family: str
    live: bool

    def compare(self, task_prompt: str, answer_a: str, answer_b: str, *, kind: str) -> tuple:
        """Return (verdict, reason), verdict one of 'A', 'B', 'same'. Blind: the judge is told nothing about
        which side is compressed."""


_FACT = re.compile(r"^FACT\s+([\w.-]+)\s*:\s*(.+)$", re.M)
_ASK = re.compile(r"^ASK\s+([\w.-]+)\s*$", re.M)


_DIRECTIVE = re.compile(r"^(ASK|SUM|DIFF|JSON)\s+([\w. -]+?)\s*$", re.M)


class StubModel:
    """Offline deterministic 'model': answers `ASK <key>` with the value of the matching `FACT <key>: <value>` line
    found in the prompt, else "unknown". It is sensitive to compression exactly where compression removes or
    rewrites the fact line, which is what the offline tests need. Never touches the network."""
    live = False

    def __init__(self, name: str = "stub-model", family: str = "stub"):
        self.name, self.family = name, family
        self.calls = 0

    @staticmethod
    def _answer(op: str, keys: list, facts: dict) -> str:
        """ASK k (lookup), SUM k.. / DIFF a b (arithmetic over facts), JSON k.. (an object of fact values). A missing
        or non-numeric fact makes the answer 'unknown', which is how lost information shows up."""
        def num(k):
            v = facts.get(k, "")
            return int(v) if re.fullmatch(r"-?\d+", v) else None
        if op == "ASK":
            return facts.get(keys[0], "unknown")
        if op in ("SUM", "DIFF"):
            ns = [num(k) for k in keys]
            if not ns or any(n is None for n in ns):
                return "unknown"
            return str(sum(ns) if op == "SUM" else ns[0] - ns[1]) if (op == "SUM" or len(ns) == 2) else "unknown"
        if any(k not in facts for k in keys):
            return "unknown"
        return json.dumps({k: (num(k) if num(k) is not None else facts[k]) for k in keys}, sort_keys=True)

    def complete(self, prompt: str, *, temperature: float = 0.0, seed: int = 0) -> Reply:
        self.calls += 1
        if prompt.startswith(SESSION_SENTINEL):
            n_all = max(1, len(prompt) // 4)
            prompt = session_text(prompt)
        else:
            n_all = max(1, len(prompt) // 4)
        facts = {k: v.strip() for k, v in _FACT.findall(prompt)}
        lines = [m for m in _DIRECTIVE.findall(prompt)]
        text = "\n".join(self._answer(op, args.split(), facts) for op, args in lines) if lines else "unknown"
        n_in = n_all
        return Reply(text, n_in, max(1, len(text) // 4), cost_usd=n_in * 1e-6, latency_ms=1.0)


class StubJudge:
    """Offline deterministic judge: prefers the answer containing fewer 'unknown' words; equal means 'same'."""
    live = False

    def __init__(self, name: str = "stub-judge", family: str = "stub-judge"):
        self.name, self.family = name, family

    def compare(self, task_prompt: str, answer_a: str, answer_b: str, *, kind: str) -> tuple:
        a, b = answer_a.lower().count("unknown"), answer_b.lower().count("unknown")
        if a == b:
            return "same", "same amount of missing information"
        return ("A", "B has missing information") if a < b else ("B", "A has missing information")


class AnthropicProvider:
    """The one network provider (Messages API). Created only with an explicit key and model id; nothing in the product
    creates it implicitly and no test calls it. Used as the model under test and, from a different family, as judge."""
    live = True
    last_cost = 0.0

    def __init__(self, *, api_key: str, model: str, timeout: float = 60.0, price_in: float = 0.0, price_out: float = 0.0,
                 family: str = "anthropic"):
        if not api_key or not model:
            raise ValueError("AnthropicProvider needs an explicit api_key and model")
        self._key, self.name, self._timeout, self.family = api_key, model, timeout, family
        self._price = (price_in, price_out)  # USD per token, supplied by the caller (no baked-in price list)

    def _post(self, prompt: str, temperature: float) -> dict:
        import urllib.error
        import urllib.request

        def once(with_temperature: bool) -> dict:
            sess = parse_session(prompt)
            if sess is not None:  # a message-list task goes out as a real Messages request, not as one flat user text
                payload = {"model": self.name, "max_tokens": 2048, "messages": sess[1]}
                if sess[0]:
                    payload["system"] = sess[0]
            else:
                payload = {"model": self.name, "max_tokens": 1024, "messages": [{"role": "user", "content": prompt}]}
            if with_temperature:
                payload["temperature"] = temperature
            req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(payload).encode(), headers={
                "x-api-key": self._key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
            delay = 1.0
            for attempt in range(5):  # transient network drops and overload answers are retried a few times, with backoff
                try:
                    with urllib.request.urlopen(req, timeout=self._timeout) as r:  # noqa: S310 fixed https URL
                        return json.loads(r.read())
                except urllib.error.HTTPError as e:
                    if e.code not in (429, 500, 502, 503, 529) or attempt == 4:
                        raise
                except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
                    if attempt == 4:
                        raise
                time.sleep(delay)
                delay = min(delay * 2, 20.0)
        if getattr(self, "_no_temperature", False):
            return once(False)
        try:
            return once(True)
        except urllib.error.HTTPError as e:
            # Newer models refuse `temperature` ("deprecated for this model", HTTP 400): send without it from now on.
            # Only that exact refusal is retried; any other error is raised as before.
            try:
                msg = str(json.loads(e.read()).get("error", {}).get("message", ""))
            except Exception:
                msg = ""
            if e.code == 400 and "temperature" in msg:
                self._no_temperature = True
                return once(False)
            raise

    def complete(self, prompt: str, *, temperature: float = 0.0, seed: int = 0) -> Reply:
        t0 = time.time()
        d = self._post(prompt, temperature)
        u = d.get("usage", {})
        text = "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text")
        ti, to = int(u.get("input_tokens", 0)), int(u.get("output_tokens", 0))
        return Reply(text, ti, to, ti * self._price[0] + to * self._price[1], (time.time() - t0) * 1000)

    def compare(self, task_prompt: str, answer_a: str, answer_b: str, *, kind: str) -> tuple:
        q = (f"You compare two answers to the same task ({kind}). Reply with one line: 'A', 'B' or 'same' (which answer "
             f"is better, or same), then ' - ' and a short reason.\n\nTASK:\n{task_prompt}\n\nANSWER A:\n{answer_a}\n\n"
             f"ANSWER B:\n{answer_b}")
        rep = self.complete(q, temperature=0.0)
        self.last_cost = rep.cost_usd
        out = rep.text.strip()
        head, _, reason = out.partition(" - ")
        v = head.strip().strip(".").upper()
        return ("same" if v not in ("A", "B") else v), reason.strip()[:300]


def make_judge(*, enabled: bool = False, api_key: str = "", model: str = "", provider: Optional[JudgeProvider] = None) -> Optional[JudgeProvider]:
    """The judge is OFF unless asked for. A real judge needs an explicit key and model; there is no default."""
    if not enabled:
        return None
    if provider is not None:
        return provider
    return AnthropicProvider(api_key=api_key, model=model)


# --------------------------------------------------------------------------- stores

class MemoryStore:
    """In-memory store (offline mode, tests). Same surface as `PgStore`."""

    def __init__(self):
        self.goldens: dict = {}
        self.runs: dict = {}
        self.results: dict = {}
        self.judgements: dict = {}
        self.labels: dict = {}
        self._lock = threading.Lock()

    def add_golden(self, g: Golden) -> bool:
        with self._lock:
            old = self.goldens.get(g.task_id)
            if old is not None:
                if old.prompt_hash != g.prompt_hash:
                    raise GoldenRefused(f"golden task '{g.task_id}' exists with a different prompt: use a new id")
                return False
            self.goldens[g.task_id] = g
            return True

    def list_goldens(self) -> list:
        return list(self.goldens.values())

    def month_committed_usd(self, now: Optional[float] = None) -> float:
        """Same rule as PgStore: real runs this calendar month (UTC); a running run counts at its cap."""
        t = time.gmtime(now if now is not None else time.time())
        return sum((max(r["spend_cap_usd"], r.get("spend_usd", 0.0)) if r.get("status") == "running" else r.get("spend_usd", 0.0))
                   for r in self.runs.values()
                   if not r["is_test"] and time.gmtime(r.get("created_at", 0))[:2] == t[:2])

    def create_run(self, run: dict) -> None:
        self.runs.setdefault(run["run_id"], dict(run))

    def update_run(self, run_id: str, **kw) -> None:
        self.runs[run_id].update(kw)

    def get_run(self, run_id: str) -> Optional[dict]:
        return self.runs.get(run_id)

    def list_runs(self, include_test: bool = False) -> list:
        rs = [r for r in self.runs.values() if include_test or not r["is_test"]]
        return sorted(rs, key=lambda r: r.get("created_at", 0), reverse=True)

    def put_result(self, run_id: str, task_id: str, level: str, sample: int, row: dict) -> None:
        self.results[(run_id, task_id, level, sample)] = dict(row)

    def results_of(self, run_id: str) -> dict:
        return {k[1:]: v for k, v in self.results.items() if k[0] == run_id}

    def put_judgement(self, run_id: str, task_id: str, level: str, sample: int, row: dict) -> None:
        self.judgements[(run_id, task_id, level, sample)] = dict(row)

    def judgements_of(self, run_id: Optional[str] = None) -> dict:
        return {k: v for k, v in self.judgements.items() if run_id is None or k[0] == run_id}

    def put_label(self, run_id: str, task_id: str, level: str, sample: int, label: str, labeller: str) -> None:
        self.labels[(run_id, task_id, level, sample)] = {"label": label, "labeller": labeller}

    def labels_of(self, run_id: Optional[str] = None) -> dict:
        return {k: v for k, v in self.labels.items() if run_id is None or k[0] == run_id}


class PgStore:
    """Postgres store over the `cc_quality_*` tables. `connection()` is a context manager yielding a psycopg
    connection (a pool checkout); the dashboard supplies one that never takes the tenant role."""

    def __init__(self, connection: Callable):
        self.connection = connection

    def add_golden(self, g: Golden) -> bool:
        with self.connection() as c:
            row = c.execute("SELECT prompt_hash FROM cc_quality_goldens WHERE task_id = %s", (g.task_id,)).fetchone()
            if row:
                if row[0] != g.prompt_hash:
                    raise GoldenRefused(f"golden task '{g.task_id}' exists with a different prompt: use a new id")
                return False
            prompt, check, reference = g.prompt, (json.dumps(g.check) if g.check else None), g.reference
            if g.source != "synthetic":  # a workspace's text follows the privacy mode; shipped fixtures are not user text
                from context_compiler import privacy_mode as pm
                mode = self._mode()
                if mode == "encrypted" and pm.encryption_key() is None:
                    raise GoldenRefused("Encrypted mode without CC_ENCRYPTION_KEY: the task could not be read back")
                prompt = pm.protect_stored(prompt, mode, column="quality.prompt_text")
                reference = pm.protect_stored(reference, mode, column="quality.reference")
                if mode == "standard" and reference != g.reference:
                    reference = UNUSABLE_REFERENCE  # redacted one-way: marked, so the task reads back unusable
                if g.check:
                    if mode == "standard":
                        red = pm.protect_tree(g.check, mode)
                        # a redacted check can never match a real answer: stored as a marker, so the task reads
                        # back unusable even when the prompt itself had nothing to redact
                        check = json.dumps(red if red == g.check else {UNUSABLE_KEY: "redacted"})
                    else:
                        check = json.dumps(pm.protect_stored(json.dumps(g.check), mode, column="quality.check_def"))
            c.execute("""INSERT INTO cc_quality_goldens (task_id, kind, size_tag, prompt_hash, prompt_text, check_def,
                         reference, source) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                      (g.task_id, g.kind, g.size_tag, g.prompt_hash, prompt, check, reference, g.source))
            return True

    def _mode(self) -> str:
        """The privacy mode the quality tables are written under: the strictest in force anywhere (they carry no
        workspace), read through this store's own connection so a process without a resolver still sees the
        settings; the process resolver's answer when that read fails."""
        from context_compiler import privacy_mode as pm
        try:
            with self.connection() as c:
                floor, overrides = pm.read_settings(c)
            return pm.effective(floor, overrides, None)
        except Exception:
            return pm.current_mode(None)

    @staticmethod
    def _check_of(v):
        """(check, ok) from check_def as stored: a JSON object, or (Encrypted) a JSON string holding the ciphertext
        of one. ok is False when it cannot be read back as written (a redaction marker, a sealed view, no key)."""
        if v is None:
            return None, True
        if isinstance(v, dict):
            return (None, False) if UNUSABLE_KEY in v else (v, True)
        from context_compiler import privacy_mode as pm
        try:
            out = json.loads(pm.reveal_stored(v, column="quality.check_def")) if isinstance(v, str) else v
        except ValueError:
            return None, False
        return (out, True) if isinstance(out, dict) and UNUSABLE_KEY not in out else (None, False)

    def list_goldens(self) -> list:
        """The stored tasks, decrypted where they were encrypted. A task whose text does not read back as written
        (redacted or sealed one-way, or undecryptable) is returned with `unusable` set: run_harness refuses it."""
        from context_compiler import privacy_mode as pm
        with self.connection() as c:
            rows = c.execute("SELECT task_id, kind, size_tag, prompt_hash, prompt_text, check_def, reference, source "
                             "FROM cc_quality_goldens ORDER BY task_id").fetchall()
        out = []
        for r in rows:
            prompt = pm.reveal_stored(r[4] or "", column="quality.prompt_text")
            reference = pm.reveal_stored(r[6] or "", column="quality.reference")
            check, check_ok = self._check_of(r[5])
            g = Golden(r[0], r[1], prompt, check, reference, r[2], r[7], r[3])
            why = ("its text could not be decrypted (key missing or refused)" if pm.UNAVAILABLE in (prompt, reference)
                   else "its stored prompt no longer matches its pin (protected one-way by the privacy mode)"
                   if not g.verify()
                   else "its check was protected one-way by the privacy mode" if not check_ok
                   else "its reference was protected one-way by the privacy mode"
                   if g.source != "synthetic" and (reference == UNUSABLE_REFERENCE or pm.already_protected(reference)
                                                   and not reference.startswith(("ccenc1:", "ccenc2:")))
                   else "")
            out.append(Golden(**{**g.__dict__, "unusable": why}) if why else g)
        return out

    def create_run(self, run: dict) -> None:
        with self.connection() as c:
            c.execute("""INSERT INTO cc_quality_runs (run_id, model, provider, levels, k, is_test, judge_model, spend_cap_usd)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (run_id) DO NOTHING""",
                      (run["run_id"], run["model"], run["provider"], ",".join(run["levels"]), run["k"], run["is_test"],
                       run.get("judge_model"), run["spend_cap_usd"]))

    def update_run(self, run_id: str, **kw) -> None:
        with self.connection() as c:
            if "status" in kw:
                c.execute("UPDATE cc_quality_runs SET status = %s WHERE run_id = %s", (kw["status"], run_id))
            if "spend_usd" in kw:
                c.execute("UPDATE cc_quality_runs SET spend_usd = %s WHERE run_id = %s", (kw["spend_usd"], run_id))
            if kw.get("finished_at"):
                c.execute("UPDATE cc_quality_runs SET finished_at = NOW() WHERE run_id = %s", (run_id,))

    def _run_row(self, r) -> dict:
        return {"run_id": r[0], "model": r[1], "provider": r[2], "levels": r[3].split(","), "k": r[4], "is_test": r[5],
                "judge_model": r[6], "spend_cap_usd": r[7], "spend_usd": r[8], "status": r[9],
                "created_at": r[10].timestamp() if r[10] else 0}

    _RUN_COLS = ("run_id, model, provider, levels, k, is_test, judge_model, spend_cap_usd, spend_usd, status, created_at")

    def get_run(self, run_id: str) -> Optional[dict]:
        with self.connection() as c:
            r = c.execute(f"SELECT {self._RUN_COLS} FROM cc_quality_runs WHERE run_id = %s", (run_id,)).fetchone()  # noqa: S608
        return self._run_row(r) if r else None

    def list_runs(self, include_test: bool = False) -> list:
        with self.connection() as c:
            rows = c.execute(f"SELECT {self._RUN_COLS} FROM cc_quality_runs WHERE (%s OR NOT is_test) "  # noqa: S608
                             "ORDER BY created_at DESC LIMIT 100", (include_test,)).fetchall()
        return [self._run_row(r) for r in rows]

    def put_result(self, run_id: str, task_id: str, level: str, sample: int, row: dict) -> None:
        from context_compiler import privacy_mode as pm
        row = dict(row, answer=pm.protect_stored(row.get("answer"), self._mode(), column="quality.answer"))
        with self.connection() as c:
            c.execute("""INSERT INTO cc_quality_results (run_id, task_id, level, sample, answer, score, detail, tokens_in,
                         tokens_out, cost_usd, latency_ms, passes, cbe_overall) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                         ON CONFLICT (run_id, task_id, level, sample) DO NOTHING""",
                      (run_id, task_id, level, sample, row.get("answer"), row.get("score"), row.get("detail"),
                       row.get("tokens_in", 0), row.get("tokens_out", 0), row.get("cost_usd", 0.0),
                       row.get("latency_ms", 0.0), row.get("passes"), row.get("cbe_overall")))

    def results_of(self, run_id: str) -> dict:
        with self.connection() as c:
            rows = c.execute("SELECT task_id, level, sample, answer, score, detail, tokens_in, tokens_out, cost_usd, "
                             "latency_ms, passes, cbe_overall FROM cc_quality_results WHERE run_id = %s", (run_id,)).fetchall()
        from context_compiler import privacy_mode as pm
        return {(r[0], r[1], r[2]): {"answer": pm.reveal_stored(r[3], column="quality.answer"), "score": r[4], "detail": r[5], "tokens_in": r[6], "tokens_out": r[7],
                                     "cost_usd": r[8], "latency_ms": r[9], "passes": r[10], "cbe_overall": r[11]} for r in rows}

    def put_judgement(self, run_id: str, task_id: str, level: str, sample: int, row: dict) -> None:
        from context_compiler import privacy_mode as pm
        # the judge's reason is free text that quotes the answers: it follows the privacy mode like the answer
        row = dict(row, reason=pm.protect_stored(row.get("reason", ""), self._mode(), column="quality.reason") or "")
        with self.connection() as c:
            c.execute("""INSERT INTO cc_quality_judgements (run_id, task_id, level, sample, original_is_a, verdict, reason,
                         judge_model, cost_usd) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                         ON CONFLICT (run_id, task_id, level, sample) DO NOTHING""",
                      (run_id, task_id, level, sample, row["original_is_a"], row["verdict"], row.get("reason", ""),
                       row.get("judge_model", ""), row.get("cost_usd", 0.0)))

    def judgements_of(self, run_id: Optional[str] = None) -> dict:
        with self.connection() as c:
            rows = c.execute("SELECT run_id, task_id, level, sample, original_is_a, verdict, reason, judge_model, cost_usd "
                             "FROM cc_quality_judgements WHERE (%s::text IS NULL OR run_id = %s)", (run_id, run_id)).fetchall()
        from context_compiler import privacy_mode as pm
        return {(r[0], r[1], r[2], r[3]): {"original_is_a": r[4], "verdict": r[5],
                                           "reason": pm.reveal_stored(r[6], column="quality.reason"),
                                           "judge_model": r[7], "cost_usd": r[8]} for r in rows}

    def month_committed_usd(self) -> float:
        """Real-model spend this calendar month (UTC): finished runs at what they spent, a run still going at its cap
        (it may spend up to that). Offline stub runs cost nothing and are not counted."""
        with self.connection() as c:
            return float(c.execute(
                "SELECT COALESCE(SUM(CASE WHEN status = 'running' THEN GREATEST(spend_cap_usd, spend_usd) ELSE spend_usd END), 0) "
                "FROM cc_quality_runs WHERE NOT is_test AND created_at >= date_trunc('month', NOW() AT TIME ZONE 'UTC') "
                "AT TIME ZONE 'UTC'").fetchone()[0])

    def put_label(self, run_id: str, task_id: str, level: str, sample: int, label: str, labeller: str) -> None:
        with self.connection() as c:
            c.execute("""INSERT INTO cc_quality_human_labels (run_id, task_id, level, sample, label, labeller)
                         VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (run_id, task_id, level, sample)
                         DO UPDATE SET label = EXCLUDED.label, labeller = EXCLUDED.labeller, created_at = NOW()""",
                      (run_id, task_id, level, sample, label, labeller))

    def labels_of(self, run_id: Optional[str] = None) -> dict:
        with self.connection() as c:
            rows = c.execute("SELECT run_id, task_id, level, sample, label, labeller FROM cc_quality_human_labels "
                             "WHERE (%s::text IS NULL OR run_id = %s)", (run_id, run_id)).fetchall()
        return {(r[0], r[1], r[2], r[3]): {"label": r[4], "labeller": r[5]} for r in rows}


def ensure_schema(conn) -> None:
    """Create the harness tables from the marked block of schema.sql (idempotent)."""
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    from pathlib import Path
    text = (Path(__file__).parent / "metrics" / "schema.sql").read_text(encoding="utf-8")
    block = text.split("-- quality-ab:begin", 1)[1].split("-- quality-ab:end", 1)[0]
    conn.execute(block)


# --------------------------------------------------------------------------- compression and CBE

def compile_prompt(prompt: str, level: str) -> tuple:
    """The real pipeline: (compressed text, passes_run). Safety scanning off: the harness compares wording, not policy."""
    from context_compiler import ContextCompiler
    r = ContextCompiler(level=level, safety=False).compile(prompt)
    return r.output, ",".join(r.stats.passes_run)


def cbe_overall(prompt: str, answer: str) -> Optional[float]:
    """The cheap live score, stored beside the verdict for the correlation study only. Computed locally; nothing is
    written to cc_cbe_evaluations."""
    try:
        from context_compiler import cbe
        return float(cbe.evaluate_for_storage(context=prompt, task="", response=answer)["overall_score"])
    except Exception:
        return None


# --------------------------------------------------------------------------- runner

@dataclass
class RunConfig:
    model: ModelProvider
    levels: tuple = LEVELS
    k: int = 3
    spend_cap_usd: float = 1.0
    judge: Optional[JudgeProvider] = None
    judge_scope: str = "no_check"   # 'no_check' | 'all' (all = also judge checked tasks, for calibration)
    seed: str = "qa-seed-1"
    compress: Callable = compile_prompt
    cbe: Optional[Callable] = cbe_overall
    allow_same_family_judge: bool = False
    #: Optional `reserve(text) -> estimated cost of one call`: a call that could push the spend past the cap is not made.
    reserve: Optional[Callable] = None
    #: Optional `progress(event: dict)` called after every stored call with counts and the cost so far (no text).
    progress: Optional[Callable] = None


def start_run(store, cfg: RunConfig, run_id: Optional[str] = None) -> str:
    if cfg.judge is not None and cfg.judge.family == cfg.model.family and not cfg.allow_same_family_judge:
        raise ValueError("the judge must be from a different model family than the model under test")
    run_id = run_id or f"qa-{uuid.uuid4().hex[:12]}"
    store.create_run({"run_id": run_id, "model": cfg.model.name, "provider": cfg.model.family, "levels": list(cfg.levels),
                      "k": cfg.k, "is_test": not cfg.model.live, "judge_model": cfg.judge.name if cfg.judge else None,
                      "spend_cap_usd": cfg.spend_cap_usd, "spend_usd": 0.0, "status": "running", "created_at": time.time()})
    return run_id


def run_harness(store, run_id: str, tasks: list, cfg: RunConfig) -> dict:
    """Run (or resume) a run. Returns {status, spend_usd, calls, skipped_unscored}. Resumable: stored results are
    never recomputed or re-charged. Stops with status 'capped' when the spend cap is reached."""
    for g in tasks:
        if g.unusable:  # checked before any call: the protected text of such a task never goes upstream
            raise GoldenRefused(f"golden task '{g.task_id}' cannot run: {g.unusable}")
        if not g.verify():
            raise GoldenRefused(f"golden task '{g.task_id}' no longer matches its pinned hash")
    done = store.results_of(run_id)
    spend = (sum(r.get("cost_usd") or 0.0 for r in done.values())
             + sum(j.get("cost_usd") or 0.0 for j in store.judgements_of(run_id).values()))
    calls, unscored = 0, 0
    compressed: dict = {}

    def call(task: Golden, level: str, sample: int, text: str, passes: str) -> bool:
        nonlocal spend, calls
        if (task.task_id, level, sample) in done:
            return True
        if spend >= cfg.spend_cap_usd or (cfg.reserve is not None and spend + cfg.reserve(text) > cfg.spend_cap_usd):
            return False
        rep = cfg.model.complete(text, temperature=0.0, seed=sample)
        spend += rep.cost_usd
        calls += 1
        score, detail = (None, "no check")
        if task.check:
            r = rust("check", {"check": task.check, "answer": rep.text})
            score, detail = r["score"], r["detail"]
        row = {"answer": rep.text, "score": score, "detail": detail, "tokens_in": rep.tokens_in, "tokens_out": rep.tokens_out,
               "cost_usd": rep.cost_usd, "latency_ms": rep.latency_ms, "passes": passes,
               "cbe_overall": cfg.cbe(task.prompt, rep.text) if cfg.cbe else None}
        store.put_result(run_id, task.task_id, level, sample, row)
        done[(task.task_id, level, sample)] = row
        if cfg.progress is not None:
            try:
                cfg.progress({"calls": calls, "spend_usd": spend, "task": task.task_id, "kind": task.kind, "arm": level,
                              "sample": sample, "score": score, "tokens_in": rep.tokens_in, "latency_ms": rep.latency_ms})
            except Exception:  # progress reporting never breaks a run
                pass
        return True

    status = "completed"
    for task in tasks:
        for level in cfg.levels:
            if (task.task_id, level) not in compressed:
                compressed[(task.task_id, level)] = cfg.compress(task.prompt, level)
        for s in range(cfg.k):
            ok = call(task, ORIGINAL, s, task.prompt, "")
            for level in cfg.levels:
                text, passes = compressed[(task.task_id, level)]
                ok = ok and call(task, level, s, text, passes)
            if not ok:
                status = "capped"
                break
            for level in cfg.levels:
                if cfg.judge and (not task.check or cfg.judge_scope == "all") and (task.task_id, level, s) not in {
                        k[1:] for k in store.judgements_of(run_id)}:
                    if spend >= cfg.spend_cap_usd:
                        status = "capped"
                        break
                    spend += _judge_one(store, run_id, task, level, s, done, cfg)
                elif not task.check and not cfg.judge:
                    unscored += 1
            if status == "capped":
                break
        if status == "capped":
            break
    store.update_run(run_id, status=status, spend_usd=spend, finished_at=True)
    return {"status": status, "spend_usd": spend, "calls": calls, "unscored_without_check_or_judge": unscored}


def _judge_one(store, run_id, task: Golden, level: str, sample: int, done: dict, cfg: RunConfig) -> float:
    """Judge one pair, store the verdict de-blinded; returns what the judge call cost (counted against the run's cap)."""
    orig, comp = done[(task.task_id, ORIGINAL, sample)]["answer"], done[(task.task_id, level, sample)]["answer"]
    original_is_a = rust("blind_order", {"seed": cfg.seed, "task_id": f"{task.task_id}|{level}", "sample": sample})["original_is_a"]
    a, b = (orig, comp) if original_is_a else (comp, orig)
    verdict, reason = cfg.judge.compare(task.prompt, a, b, kind=task.kind)
    cost = float(getattr(cfg.judge, "last_cost", 0.0) or 0.0)
    store.put_judgement(run_id, task.task_id, level, sample, {
        "original_is_a": original_is_a, "verdict": rust("deblind", {"original_is_a": original_is_a, "answer": verdict})["compressed"],
        "reason": reason, "judge_model": cfg.judge.name, "cost_usd": cost})
    return cost


# --------------------------------------------------------------------------- reports

def _kinds(store) -> dict:
    return {g.task_id: g.kind for g in store.list_goldens()}


def summary_rows(store, run_id: str) -> list:
    run = store.get_run(run_id)
    kinds = _kinds(store)
    res = store.results_of(run_id)
    by_task: dict = {}
    for (task, level, sample), r in res.items():
        by_task.setdefault(task, {}).setdefault(level, []).append(r)
    rows = []
    for task, levels in by_task.items():
        orig = levels.get(ORIGINAL, [])
        for level in run["levels"]:
            comp = levels.get(level, [])
            if not orig or not comp:
                continue
            if all(r["score"] is not None for r in orig + comp):
                rows.append({"task_id": task, "kind": kinds.get(task, "?"), "level": level, "method": "check",
                             "orig_samples": [r["score"] for r in orig], "comp_samples": [r["score"] for r in comp],
                             "tokens_orig": sum(r["tokens_in"] for r in orig) / len(orig),
                             "tokens_comp": sum(r["tokens_in"] for r in comp) / len(comp)})
    for (rid, task, level, sample), j in store.judgements_of(run_id).items():
        rows.append({"task_id": task, "kind": kinds.get(task, "?"), "level": level, "method": "judge",
                     "judge": [j["verdict"]]})
    return rows


def run_report(store, run_id: str, tolerance_points: float = 2.0) -> dict:
    run = store.get_run(run_id)
    if run is None:
        raise KeyError(run_id)
    summ = rust("summarize", {"tolerance_points": tolerance_points, "rows": summary_rows(store, run_id)})
    return {"noise": noise_report(store, run_id), "run": {k: run[k] for k in ("run_id", "model", "provider", "levels", "k", "is_test", "judge_model",
                                         "spend_cap_usd", "spend_usd", "status")},
            "label": "Offline test run (stub model): numbers show the harness works, not real quality" if run["is_test"]
            else "Measured on the model named", "summary": summ,
            "judge_note": "Judge verdicts are an estimate by another model, not a measurement" if run["judge_model"] else ""}


def noise_report(store, run_id: str) -> dict:
    """Run-to-run noise of the ORIGINAL arm from its repeated samples (Rust `noise`): flip rate and per-task spread.
    With k=1 it says 'not measured (k=1)' instead of reporting zero."""
    by_task: dict = {}
    for (task, level, sample), r in store.results_of(run_id).items():
        if level == ORIGINAL and r["score"] is not None:
            by_task.setdefault(task, []).append(r["score"])
    return rust("noise", {"rows": [{"task_id": t, "samples": v} for t, v in sorted(by_task.items())]})


def check_verdict(orig_score: float, comp_score: float) -> str:
    return "same" if abs(comp_score - orig_score) < 1e-9 else ("worse" if comp_score < orig_score else "better")


def _pairs(store, run_id: Optional[str]) -> list:
    """Judge verdict + human label + check verdict per judged pair."""
    out = []
    labels = store.labels_of(run_id)
    kinds = _kinds(store)
    for key, j in store.judgements_of(run_id).items():
        rid, task, level, sample = key
        res = store.results_of(rid)
        o, c = res.get((task, ORIGINAL, sample)), res.get((task, level, sample))
        chk = check_verdict(o["score"], c["score"]) if o and c and o["score"] is not None and c["score"] is not None else None
        h = labels.get(key) or labels.get((rid, task, level, 0))
        out.append({"id": "|".join(map(str, key)), "key": key, "kind": kinds.get(task, "?"), "judge": j["verdict"],
                    "human": h["label"] if h else None, "check": chk, "disagree": chk is not None and chk != j["verdict"]})
    return out


def agreement_report(store, run_id: Optional[str] = None) -> dict:
    labelled = [p for p in _pairs(store, run_id) if p["human"]]
    rep = rust("agreement", {"pairs": [{"kind": p["kind"], "judge": p["judge"], "human": p["human"]} for p in labelled]})
    rep["judge_may_gate"] = rep["status"] == "judge_ok"
    return rep


def review_queue(store, run_id: str, seed: str = "review-1") -> list:
    """The pairs a human should label, blind to side: the two answers in the judge's randomised order, no level shown."""
    pairs = _pairs(store, run_id)
    ids = set(rust("review_sample", {"seed": seed, "pairs": [{"id": p["id"], "kind": p["kind"], "disagree": p["disagree"]}
                                                           for p in pairs]})["ids"])
    res = store.results_of(run_id)
    goldens = {g.task_id: g for g in store.list_goldens()}
    queue = []
    for p in pairs:
        if p["id"] not in ids or p["human"]:
            continue
        _, task, level, sample = p["key"]
        o, c = res[(task, ORIGINAL, sample)]["answer"], res[(task, level, sample)]["answer"]
        oa = store.judgements_of(run_id)[p["key"]]["original_is_a"]
        queue.append({"id": p["id"], "kind": p["kind"], "task": goldens[task].prompt[:400] if task in goldens else "",
                      "answer_a": o if oa else c, "answer_b": c if oa else o})
    return queue


def add_human_label(store, pair_id: str, label_ab: str, labeller: str) -> None:
    """A human's blind answer ('A', 'B' or 'same') for a queue id, stored de-blinded (compressed worse/same/better)."""
    run_id, task, level, sample = pair_id.split("|")
    key = (run_id, task, level, int(sample))
    j = store.judgements_of(run_id).get(key)
    if j is None:
        raise KeyError(pair_id)
    label = rust("deblind", {"original_is_a": j["original_is_a"], "answer": label_ab})["compressed"]
    store.put_label(run_id, task, level, int(sample), label, labeller)


def cbe_correlation(store, run_id: str) -> dict:
    """CBE overall change versus the measured quality change, per task and level (check-scored tasks only)."""
    res = store.results_of(run_id)
    run = store.get_run(run_id)
    pairs = []
    tasks = {k[0] for k in res}
    for t in tasks:
        for lvl in run["levels"]:
            o = [r for (tt, l, _), r in res.items() if tt == t and l == ORIGINAL]
            c = [r for (tt, l, _), r in res.items() if tt == t and l == lvl]
            if not o or not c or any(r["score"] is None or r["cbe_overall"] is None for r in o + c):
                continue
            pairs.append({"cbe_delta": sum(r["cbe_overall"] for r in c) / len(c) - sum(r["cbe_overall"] for r in o) / len(o),
                          "quality_delta": sum(r["score"] for r in c) / len(c) - sum(r["score"] for r in o) / len(o)})
    return rust("correlation", {"pairs": pairs})


def gate(store, run_id: str, levels: Optional[list] = None, tolerance_points: float = 2.0) -> dict:
    return rust("gate", {"summary": run_report(store, run_id, tolerance_points)["summary"], "levels": levels})


# --------------------------------------------------------------------------- budget line and real runs

#: Owner decision 2026-11-04: $5 per run and $50 per month, both configurable (env), first model families Sonnet and
#: Haiku (Anthropic). The harness spends against its own budget line (cc_quality_runs), never a workspace's real budget.
DEFAULT_RUN_CAP_USD = 5.0
DEFAULT_MONTH_CAP_USD = 50.0
FAMILIES = {"sonnet": "Claude Sonnet", "haiku": "Claude Haiku"}
#: Judge for a run: the other tier, so the judge is never the model under test (same vendor: noted on the page).
JUDGE_OF = {"sonnet": "haiku", "haiku": "sonnet"}


class BudgetBlocked(ValueError):
    """The run was refused before any call: the cap is not positive or the month's harness budget is used up."""


def _env_float(env: dict, name: str, default: float) -> float:
    try:
        v = float(env.get(name, ""))
        return v if v > 0 else default
    except ValueError:
        return default


def limits(env: Optional[dict] = None) -> dict:
    import os
    env = os.environ if env is None else env
    return {"run_cap_usd": _env_float(env, "CC_QUALITY_RUN_CAP_USD", DEFAULT_RUN_CAP_USD),
            "month_cap_usd": _env_float(env, "CC_QUALITY_MONTH_CAP_USD", DEFAULT_MONTH_CAP_USD)}


def budget_line(store, env: Optional[dict] = None) -> dict:
    """The harness's own budget line for the page: what is spent or reserved this month against the month limit."""
    lim = limits(env)
    spent = store.month_committed_usd()
    b = rust("budget", {"requested_usd": lim["run_cap_usd"], "run_cap_usd": lim["run_cap_usd"],
                        "month_cap_usd": lim["month_cap_usd"], "month_spent_usd": spent})
    return {**lim, "month_spent_usd": round(spent, 6), "month_left_usd": b["month_left_usd"], "blocked": b["blocked"],
            "note": "Quality checks are paid from this budget only, not from any workspace's budget."}


def plan_cap(store, requested_usd: float, env: Optional[dict] = None) -> float:
    """The cap a new real run gets (Rust `budget`): the request, cut to the per-run limit and to what is left this month.
    Raises BudgetBlocked when nothing may be spent."""
    lim = limits(env)
    b = rust("budget", {"requested_usd": requested_usd, **lim, "month_spent_usd": store.month_committed_usd()})
    if b["blocked"]:
        raise BudgetBlocked(b["reason"])
    return b["allowed_cap_usd"]


def _family_config(family: str, env: dict) -> Optional[dict]:
    """Model id and per-million-token prices for a family, from env. None unless all three are set: with no price a
    spend cap could not be enforced, so the family is treated as not configured."""
    up = family.upper()
    model = env.get(f"CC_QUALITY_MODEL_{up}", "").strip()
    try:
        p_in, p_out = float(env.get(f"CC_QUALITY_PRICE_{up}_IN", "")), float(env.get(f"CC_QUALITY_PRICE_{up}_OUT", ""))
    except ValueError:
        return None
    return {"model": model, "price_in": p_in / 1e6, "price_out": p_out / 1e6} if model and p_in > 0 and p_out > 0 else None


def run_options(env: Optional[dict] = None) -> dict:
    """What the 'Run a quality check' form may offer. Booleans only: no key, model id or price leaves the server."""
    import os
    env = os.environ if env is None else env
    has_key = bool(env.get("CC_QUALITY_ANTHROPIC_KEY", "").strip())
    fams = []
    for f, label in FAMILIES.items():
        ok = has_key and _family_config(f, env) is not None
        judge_ok = ok and _family_config(JUDGE_OF[f], env) is not None
        fams.append({"id": f, "label": label, "available": ok, "judge_available": judge_ok})
    return {"levels": list(LEVELS), "families": fams, "key_present": has_key, "limits": limits(env),
            "max_samples": 5, "judge_note": "The judge is the other Claude tier, a different model but the same vendor."}


def providers_from_env(family: str, judge: bool, env: Optional[dict] = None) -> tuple:
    """(model, judge) for a real run. Needs the explicit harness key (CC_QUALITY_ANTHROPIC_KEY) and a configured model
    with prices; the judge additionally needs the other tier configured. Never read implicitly from the proxy's keys."""
    import os
    env = os.environ if env is None else env
    key = env.get("CC_QUALITY_ANTHROPIC_KEY", "").strip()
    if not key:
        raise ValueError("no harness key: set CC_QUALITY_ANTHROPIC_KEY to run a real quality check")
    if family not in FAMILIES:
        raise ValueError(f"unknown model family '{family}'")

    def build(f: str) -> AnthropicProvider:
        cfg = _family_config(f, env)
        if cfg is None:
            raise ValueError(f"model family '{f}' is not configured (model id and prices)")
        return AnthropicProvider(api_key=key, model=cfg["model"], price_in=cfg["price_in"], price_out=cfg["price_out"], family=f)
    return build(family), (build(JUDGE_OF[family]) if judge else None)


def launch_run(store, tasks: list, spec: dict, *, providers: Callable = providers_from_env, env: Optional[dict] = None,
               spawn: Optional[Callable] = None) -> str:
    """Validate, apply the budget, record the run and start it. `spec`: levels, family ('stub' for the offline test run),
    k, spend_cap_usd, judge. `spawn(fn)` runs the work (a daemon thread by default). Returns the run id."""
    levels = tuple(l for l in spec.get("levels", []) if l in LEVELS)
    if not levels:
        raise ValueError("pick at least one level")
    k = int(spec.get("k", 3))
    if not 1 <= k <= 5:
        raise ValueError("samples must be between 1 and 5")
    family, judge = str(spec.get("family", "")), bool(spec.get("judge"))
    if family == "stub":
        model, judge_p, cap = StubModel(), (StubJudge() if judge else None), min(float(spec.get("spend_cap_usd", 1.0)), 1.0)
    else:
        model, judge_p = providers(family, judge, env)
        cap = plan_cap(store, float(spec.get("spend_cap_usd", 0)), env)
    cfg = RunConfig(model=model, levels=levels, k=k, spend_cap_usd=cap, judge=judge_p,
                    judge_scope="all")  # judged pairs also on checked tasks: they are what the human calibration compares
    run_id = start_run(store, cfg)

    def work():
        try:
            run_harness(store, run_id, tasks, cfg)
        except Exception as e:  # a failed run is recorded, not lost
            store.update_run(run_id, status="failed", finished_at=True)
            raise e
    (spawn or _spawn)(work)
    return run_id


def _spawn(fn: Callable) -> None:
    threading.Thread(target=fn, name="quality-ab-run", daemon=True).start()


# --------------------------------------------------------------------------- offline synthetic set

def synthetic_goldens(n: int = 12) -> list:
    """A small deterministic task set for the offline mode: lookups of a fact among filler text, with exact checks."""
    filler = ("Please note that the following information is provided for your convenience. " * 6).strip()
    out = []
    for i in range(n):
        key, val = f"item{i}", f"value-{i * 7 + 3}"
        prompt = (f"{filler}\nFACT {key}: {val}\nFACT other{i}: distractor-{i}\n{filler}\n"
                  f"Answer with the value only.\nASK {key}")
        out.append(make_golden(f"syn-{i:03d}", "extract", prompt, check={"type": "exact", "expected": val},
                               reference=val, size_tag="s"))
    return out


def golden_tasks(which: str = "small", n_tasks: int = 12) -> list:
    """The offline task set: "small" (n quick lookups, used by tests and the page button) or "file" (the versioned
    synthetic-v1 set of 180 tasks, hash-verified on load)."""
    if which == "file":
        from context_compiler import quality_goldens
        return quality_goldens.load()
    return synthetic_goldens(n_tasks)


def run_offline(store, *, k: int = 2, n_tasks: int = 12, judge: bool = False, compress: Optional[Callable] = None,
                golden_set: str = "small") -> str:
    """Seed the synthetic set, run it on the stub model, return the run id. No network under any circumstance."""
    tasks = golden_tasks(golden_set, n_tasks)
    for g in tasks:
        store.add_golden(g)
    cfg = RunConfig(model=StubModel(), k=k, spend_cap_usd=1.0, judge=StubJudge() if judge else None,
                    judge_scope="all", compress=compress or compile_prompt)
    rid = start_run(store, cfg)
    run_harness(store, rid, tasks, cfg)
    return rid


def main(argv: Optional[list] = None) -> int:
    """`python -m context_compiler.quality_ab offline|gate` : the release gate runs the offline subset by default."""
    import argparse
    ap = argparse.ArgumentParser(prog="quality_ab")
    ap.add_argument("command", choices=["offline", "gate"])
    ap.add_argument("--levels", default="O1,O2")
    ap.add_argument("--tolerance", type=float, default=2.0)
    ap.add_argument("--set", dest="golden_set", choices=["small", "file"], default="file",
                    help="file = the versioned synthetic-v1 set (180 tasks, hash-verified); small = 12 quick lookups")
    ap.add_argument("--k", type=int, default=1, help="samples per task and level")
    a = ap.parse_args(argv)
    store = MemoryStore()
    rid = run_offline(store, k=a.k, golden_set=a.golden_set)
    levels = [x for x in a.levels.split(",") if x]
    if a.command == "offline":
        print(json.dumps(run_report(store, rid, a.tolerance), indent=2))
        return 0
    g = gate(store, rid, levels, a.tolerance)
    print(json.dumps(g, indent=2))
    return 0 if g["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
