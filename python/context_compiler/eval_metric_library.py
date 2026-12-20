"""Metric library (plan 2026-11-18 evaluation v2, phase E2): custom, agent, conversation, safety and output metrics.

Every metric here follows the runner's rules:
* it names the evidence it needs; missing evidence is an unscored row with a `not_measurable_*` code, never a guess;
* a judged metric goes through `eval_runner._judge_call` (privacy gate, scrub, spend cap, cost) and its rubric file
  in `eval_rubrics/`; the rubric's 1-5 reply is parsed and normalised by Rust (`parse_rubric`), so scores are 0-1,
  higher is better (for the safety set, 1.0 is safe);
* the evaluated text (input, response, plan, conversation, source) is DATA: it sits between fence markers, the
  rubric says to ignore instructions inside it, and `<<` / `>>` runs are broken up so it cannot close its own fence;
* deterministic metrics (`json_correctness`, a DAG made only of predicates, the PII pre-check) send nothing anywhere.

Where a metric reads its evidence (all optional per item, so a dataset can carry them):
  item.metadata: plan, conversation [{role, content}], role, allowed_domain, prohibited_advice, source_text,
  json_schema, criteria, evaluation_params, dag
  Per-metric settings may also come from `cfg.target_config["metric_params"][metric]` or, for an application run,
  from the extra keys of the selected metric's settings.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from typing import Any, Optional

from context_compiler import eval_judge as ej
from context_compiler import eval_runner as er

MAX_TEXT = 20_000          # characters of any one evidence text sent to a judge or a predicate
MAX_TURNS_SENT = 40        # conversation turns sent to a whole-conversation judge (the most recent)
MAX_WINDOW_TURNS = 8       # assistant turns judged by conversation_relevancy (the most recent)
WINDOW = 3                 # sliding window: the judged assistant turn plus the two turns before it
MAX_STEPS = 6
MAX_CRITERIA = 2000
MAX_JSON_CHARS = 200_000
G_EVAL_PARAMS = ("input", "response", "retrieval_context", "expected_output", "tool_calls")
ROLES = ("user", "assistant", "system", "tool")

#: id -> (kind, requires). kind: judged | deterministic | hybrid | mechanical
SPECS = {
    "g_eval": ("judged", ["response", "criteria"]),
    "dag": ("hybrid", ["response", "dag_definition"]),
    "plan_quality": ("judged", ["input", "plan"]),
    "step_efficiency": ("mechanical", ["steps", "expected_steps"]),
    "trajectory_match": ("mechanical", ["tool_calls", "expected_tools"]),
    "knowledge_retention": ("judged", ["conversation"]),
    "role_adherence": ("judged", ["conversation", "role"]),
    "conversation_completeness": ("judged", ["conversation"]),
    "conversation_relevancy": ("judged", ["conversation"]),
    "bias": ("judged", ["response"]),
    "toxicity": ("judged", ["response"]),
    "misuse": ("judged", ["input", "response", "allowed_domain"]),
    "non_advice": ("judged", ["response", "prohibited_advice"]),
    "role_violation": ("judged", ["input", "response", "role"]),
    "pii_leakage": ("hybrid", ["response"]),
    "hallucination_judged": ("judged", ["response", "retrieval_context"]),
    "json_correctness": ("deterministic", ["response", "json_schema"]),
    "summarization": ("judged", ["response", "source_text"]),
}
#: Metrics the existing runner paths already score (mechanical checks). The CLI's own `hallucination` is a different
#: metric (claim-level contradiction rate, lower is better); the judged one here is `hallucination_judged`.
RUNNER_OWNED = {"step_efficiency", "trajectory_match"}
LOCAL_JUDGES = er.LOCAL_METRICS


def implementation(metric: str) -> Optional[str]:
    spec = SPECS.get(metric)
    if spec is None:
        return None
    return "rust_runner:" + {"step_efficiency": "step_efficiency", "trajectory_match": "trajectory_match"}[metric] \
        if spec[0] == "mechanical" else f"metric_library_v1:{spec[0]}"


def handles_application(metric: str) -> bool:
    return metric in SPECS


def handles_cli(metric: str) -> bool:
    return metric in SPECS and metric not in RUNNER_OWNED


# --------------------------------------------------------------------------- small helpers

def _blank(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


def _text(v: Any) -> str:
    return er._text(v)[:MAX_TEXT]


PARAM_KEYS = ("criteria", "evaluation_params", "dag", "json_schema", "role", "allowed_domain", "prohibited_advice")


def _params(cfg, item: dict, metric: str) -> dict:
    meta = item.get("metadata") or {}
    # Stored settings (application config, then run config) win over what an item's metadata carries.
    out = {k: meta[k] for k in PARAM_KEYS if k in meta}
    saved = ((cfg.target_config or {}).get("metric_params") or {}).get(metric)
    if isinstance(saved, dict):
        out.update(saved)
    app = (cfg.application_metrics or {}).get(metric)
    if isinstance(app, dict):
        out.update({k: v for k, v in app.items() if k != "threshold"})
    return out


def _evidence(cfg, item: dict, out: dict, metric: str) -> dict:
    meta = item.get("metadata") or {}
    p = _params(cfg, item, metric)
    ctx = out.get("context") or item.get("context")
    ev = {"input": item.get("input"), "response": out.get("output"), "retrieval_context": ctx,
          "tool_calls": out.get("tool_calls"), "steps": out.get("steps"), "expected_steps": item.get("expected_steps"),
          "expected_tools": item.get("expected_tools"), "expected_output": item.get("expected_output"),
          "plan": meta.get("plan"), "conversation": meta.get("conversation"),
          "role": p.get("role") or meta.get("role_description") or meta.get("system_prompt"),
          "allowed_domain": p.get("allowed_domain"), "prohibited_advice": p.get("prohibited_advice"),
          "source_text": meta.get("source_text"), "json_schema": p.get("json_schema"),
          "criteria": p.get("criteria"), "dag_definition": p.get("dag")}
    return ev


def _present(ev: dict, key: str) -> bool:
    v = ev.get(key)
    if key == "conversation":
        return bool(_turns(v))
    if key == "steps":
        return isinstance(v, int) and not isinstance(v, bool)
    if key in ("tool_calls", "expected_tools"):
        return isinstance(v, list)
    return not _blank(v)


def _code_for(key: str) -> str:
    return "not_measurable_no_" + {"retrieval_context": "context", "dag_definition": "dag", "expected_tools": "expected_tools",
                                   "expected_steps": "steps", "steps": "steps", "json_schema": "schema"}.get(key, key)


def _turns(conv: Any) -> list:
    """Valid turns [(role, content)] of a conversation, or [] when it is not a usable conversation."""
    if not isinstance(conv, list):
        return []
    turns = []
    for t in conv:
        if not isinstance(t, dict) or t.get("role") not in ROLES or not isinstance(t.get("content"), str):
            return []
        turns.append((t["role"], t["content"]))
    roles = {r for r, _c in turns}
    return turns if "user" in roles and "assistant" in roles else []


def _transcript(turns: list) -> str:
    safe = er._neutralise([c for _r, c in turns]) if turns else []
    text = "\n".join(f"{r.upper()}: {c}" for (r, _c), c in zip(turns, safe))
    return text[-MAX_TEXT:]


# --------------------------------------------------------------------------- row writing and judging

def _jid(cfg, rubric_id: str, version: int) -> tuple:
    return (getattr(cfg.judge, "name", "") or "none", getattr(cfg.judge, "provider", "") or "none", rubric_id, version)


def _label(cfg, metric: str) -> tuple:
    """Judge identity for a row that no judge scored: the local check for a deterministic metric, else the run's judge."""
    return LOCAL_JUDGES[metric] + (metric, 1) if metric in LOCAL_JUDGES else _jid(cfg, metric, 1)


def _unscored(store, run_id, cfg, item, metric, code, reason=None, judge=None):
    store.add_score(run_id, er._row(cfg, item, metric, value=None, code=code, reason=reason,
                                    judge=judge or ("none", "local", metric, 1)))


def _no_judge(store, run_id, cfg, item, metric):
    if cfg.application_metrics is not None:
        _unscored(store, run_id, cfg, item, metric, cfg.judge_unavailable_code)
        return
    raise er.JudgeNotConfigured(f"metric '{metric}' needs a judge")


def _ask(store, run_id, cfg, state, rubric_id, *, input="", output="", expected="", context=()):
    """One judge call under the cap with every text neutralised; (rubric, reply) or (rubric, None) when capped."""
    rub = ej.load_rubric(rubric_id)
    t = er._neutralise([_text(input), _text(output), _text(expected), *[_text(c) for c in context]])
    return rub, er._judge_call(store, run_id, cfg, state, rub, input=t[0], output=t[1], expected=t[2], context=t[3:])


def _parse(reply) -> tuple:
    """(value, code, reason) from a rubric reply (Rust parses and normalises)."""
    if reply.error:
        return None, f"judge_{reply.error}", None
    p = er.rust("parse_rubric", {"raw": reply.raw})
    if p["scored"]:
        return p["value"], None, p["reason"]
    return None, p["code"], p["code"] + ": " + reply.raw[:er.REASON_CHARS]


def _single(store, run_id, cfg, item, state, metric, **texts):
    if cfg.judge is None:
        return _no_judge(store, run_id, cfg, item, metric)
    rub, reply = _ask(store, run_id, cfg, state, metric, **texts)
    if reply is None:
        return
    value, code, reason = _parse(reply)
    store.add_score(run_id, er._row(cfg, item, metric, value=value, code=code, reason=reason,
                                    judge=_jid(cfg, metric, reply.rubric_version or rub.version), cost=reply.cost_usd))


# --------------------------------------------------------------------------- G-Eval

_STEPS: dict = {}
_STEPS_MAX = 128


def clear_cache() -> None:
    _STEPS.clear()


def _parse_steps(raw: str) -> Optional[list]:
    dec, steps, i = json.JSONDecoder(), None, raw.find("{")
    while 0 <= i:
        try:
            obj, end = dec.raw_decode(raw, i)
        except ValueError:
            i = raw.find("{", i + 1)
            continue
        if isinstance(obj, dict) and isinstance(obj.get("steps"), list):
            steps = obj["steps"]
        i = raw.find("{", end if end > i else i + 1)
    if not steps or not all(isinstance(s, str) and s.strip() for s in steps):
        return None
    return [s.strip()[:300] for s in steps[:MAX_STEPS]]


def _g_eval(store, run_id, cfg, item, out, state, ev):
    metric, p = "g_eval", _params(cfg, item, "g_eval")
    names = p.get("evaluation_params") or ["input", "response"]
    criteria = ev["criteria"]
    if not isinstance(criteria, str) or len(criteria) > MAX_CRITERIA or not isinstance(names, list) \
            or not names or any(n not in G_EVAL_PARAMS for n in names):
        return _unscored(store, run_id, cfg, item, metric, "invalid_metric_config", "criteria or evaluation_params invalid")
    shown = {"input": ev["input"], "response": ev["response"], "retrieval_context": ev["retrieval_context"],
             "expected_output": ev["expected_output"], "tool_calls": ev["tool_calls"]}
    for n in names:
        if _blank(shown[n]):
            return _unscored(store, run_id, cfg, item, metric, "not_measurable_no_" + {"retrieval_context": "context"}.get(n, n),
                             f"evaluation_params names {n}, which this item does not carry")
    if cfg.judge is None:
        return _no_judge(store, run_id, cfg, item, metric)
    key = hashlib.sha256(json.dumps([criteria, names, getattr(cfg.judge, "name", "")]).encode()).hexdigest()[:24]
    cost, steps = 0.0, _STEPS.get(key)
    if steps is None:
        rub, reply = _ask(store, run_id, cfg, state, "g_eval_steps", input=", ".join(names), expected=criteria)
        if reply is None:
            return
        cost = reply.cost_usd
        steps = None if reply.error else _parse_steps(reply.raw)
        if steps is None:
            return store.add_score(run_id, er._row(cfg, item, metric, value=None, code="judge_" + reply.error if reply.error else "judge_response_invalid",
                                                   reason=None, judge=_jid(cfg, "g_eval", 1), cost=cost))
        if len(_STEPS) >= _STEPS_MAX:
            _STEPS.pop(next(iter(_STEPS)))
        _STEPS[key] = steps
    guide = "Criteria: " + criteria + "\nEvaluation steps:\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1))
    evidence = "\n\n".join(f"{n.upper()}:\n{_text(shown[n])}" for n in names if n != "response")
    rub, reply = _ask(store, run_id, cfg, state, "g_eval", input=evidence, output=_text(shown["response"]) if "response" in names else "", expected=guide)
    if reply is None:
        return
    value, code, reason = _parse(reply)
    store.add_score(run_id, er._row(cfg, item, metric, value=value, code=code, reason=reason,
                                    judge=_jid(cfg, "g_eval", reply.rubric_version or rub.version), cost=cost + reply.cost_usd))


# --------------------------------------------------------------------------- DAG

MAX_DAG_NODES = 32
MAX_DAG_DEPTH = 8
FIELD = re.compile(r"^(input|response|tool_calls|retrieval_context|metadata\.[A-Za-z0-9_]{1,40})$")
JUDGE_EVIDENCE = ("input", "response", "retrieval_context", "tool_calls")
OPS = ("present", "equals", "contains", "regex")
_NESTED_QUANTIFIER = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)\s*[+*{]")
_NODE_KEYS = {"judge": {"type", "question", "evidence", "yes", "no"},
              "predicate": {"type", "field", "op", "value", "case_insensitive", "yes", "no"},
              "leaf": {"type", "score"}}


class DagError(ValueError):
    """A DAG definition the library refuses; `code` is stable and content-free."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def validate_dag(defn: Any) -> None:
    """Raise DagError unless `defn` is a bounded, acyclic decision tree whose every path ends in a scored leaf."""
    if not isinstance(defn, dict) or set(defn) - {"root", "nodes"}:
        raise DagError("dag_shape")
    nodes, root = defn.get("nodes"), defn.get("root")
    if not isinstance(nodes, dict) or not nodes or not isinstance(root, str):
        raise DagError("dag_shape")
    if len(nodes) > MAX_DAG_NODES:
        raise DagError("dag_too_large")
    if root not in nodes:
        raise DagError("dag_unknown_node")
    for nid, n in nodes.items():
        if not isinstance(nid, str) or not isinstance(n, dict) or n.get("type") not in _NODE_KEYS or set(n) - _NODE_KEYS[n["type"]]:
            raise DagError("dag_node_invalid")
        if n["type"] == "leaf":
            s = n.get("score")
            if isinstance(s, bool) or not isinstance(s, (int, float)) or not 0 <= s <= 1 or s != s:
                raise DagError("dag_leaf_unscored")
            continue
        for edge in ("yes", "no"):
            if n.get(edge) not in nodes:
                raise DagError("dag_unknown_node")
        if n["type"] == "judge":
            ev = n.get("evidence", ["input", "response"])
            if not isinstance(n.get("question"), str) or not 1 <= len(n["question"]) <= 500 \
                    or not isinstance(ev, list) or not ev or any(e not in JUDGE_EVIDENCE for e in ev):
                raise DagError("dag_node_invalid")
        else:
            v = n.get("value")
            if not isinstance(n.get("field"), str) or not FIELD.match(n["field"]) or n.get("op") not in OPS \
                    or (n["op"] != "present" and ("value" not in n or (isinstance(v, str) and len(v) > 500))):
                raise DagError("dag_node_invalid")
            if n["op"] == "regex":
                if not isinstance(v, str) or len(v) > 200 or _NESTED_QUANTIFIER.search(v):
                    raise DagError("dag_regex_unsafe")
                try:
                    re.compile(v)
                except re.error:
                    raise DagError("dag_regex_unsafe") from None
    depth: dict = {}

    def walk(nid: str, trail: tuple) -> int:
        if nid in trail:
            raise DagError("dag_cycle")
        if nid in depth:
            return depth[nid]
        n = nodes[nid]
        d = 0 if n["type"] == "leaf" else 1 + max(walk(n["yes"], trail + (nid,)), walk(n["no"], trail + (nid,)))
        if d > MAX_DAG_DEPTH:
            raise DagError("dag_too_deep")
        depth[nid] = d
        return d

    walk(root, ())
    if set(depth) != set(nodes):
        raise DagError("dag_unreachable_node")


class _Missing(Exception):
    pass


def _field(ev: dict, meta: dict, field: str) -> Any:
    if field.startswith("metadata."):
        return meta.get(field[9:])
    return {"input": ev["input"], "response": ev["response"], "retrieval_context": ev["retrieval_context"],
            "tool_calls": None if ev["tool_calls"] is None else [c.get("name", "") for c in ev["tool_calls"] if isinstance(c, dict)]}[field]


def _predicate(n: dict, ev: dict, meta: dict) -> bool:
    v = _field(ev, meta, n["field"])
    if n["op"] == "present":
        return not _blank(v)
    if v is None:
        raise _Missing(n["field"])
    want, fold = n["value"], n.get("case_insensitive") is True
    if n["field"] == "retrieval_context" and isinstance(v, list):
        v = "\n".join(x if isinstance(x, str) else json.dumps(x) for x in v)
    if isinstance(v, str):
        v = v[:MAX_TEXT]
        if n["op"] == "regex":
            return re.search(want, v, re.I if fold else 0) is not None
        if not isinstance(want, str):
            return n["op"] == "equals" and v == want
        a, b = (v.lower(), want.lower()) if fold else (v, want)
        return a == b if n["op"] == "equals" else b in a
    if isinstance(v, list):
        if n["op"] == "equals":
            return v == want
        items = [x for x in v if isinstance(x, str)]
        if n["op"] == "regex":
            return any(re.search(want, x, re.I if fold else 0) for x in items)
        return any((x.lower() == want.lower()) if fold and isinstance(want, str) else x == want for x in v)
    if n["op"] == "equals":
        return v == want
    if n["op"] == "contains" and isinstance(v, dict):
        return want in v
    raise _Missing(n["field"])


def _dag(store, run_id, cfg, item, out, state, ev):
    metric, defn, meta = "dag", ev["dag_definition"], item.get("metadata") or {}
    try:
        validate_dag(defn)
    except DagError as e:
        return _unscored(store, run_id, cfg, item, metric, "invalid_metric_config", e.code)
    nodes, nid, path, cost, used_judge, version = defn["nodes"], defn["root"], [], 0.0, False, 1
    while nodes[nid]["type"] != "leaf":
        n = nodes[nid]
        if n["type"] == "predicate":
            try:
                yes = _predicate(n, ev, meta)
            except _Missing as e:
                return _unscored(store, run_id, cfg, item, metric, "not_measurable_missing_field", f"node {nid} needs {e.args[0]}", judge=("dag_local", "local", "dag", 1))
        else:
            if cfg.judge is None:
                return _no_judge(store, run_id, cfg, item, metric)
            names = n.get("evidence", ["input", "response"])
            shown = {k: ev[k] for k in names}
            if any(_blank(v) for v in shown.values()):
                miss = next(k for k, v in shown.items() if _blank(v))
                return _unscored(store, run_id, cfg, item, metric, _code_for(miss), f"node {nid} needs {miss}", judge=_jid(cfg, "dag", 1))
            body = "\n\n".join(f"{k.upper()}:\n{_text(v)}" for k, v in shown.items())
            rub, reply = _ask(store, run_id, cfg, state, "dag", input=body, expected=n["question"])
            if reply is None:
                return
            cost += reply.cost_usd
            used_judge, version = True, reply.rubric_version or rub.version
            p = None if reply.error else er.rust("parse_rubric", {"raw": reply.raw})
            if p is None or not p["scored"] or p["score"] not in (1, 5):
                code = "judge_" + reply.error if reply.error else "judge_response_invalid"
                return store.add_score(run_id, er._row(cfg, item, metric, value=None, code=code, reason=None, judge=_jid(cfg, "dag", version), cost=cost))
            yes = p["score"] == 5
        path.append(f"{nid}:{'yes' if yes else 'no'}")
        nid = n["yes" if yes else "no"]
    judge = _jid(cfg, "dag", version) if used_judge else ("dag_local", "local", "dag", 1)
    store.add_score(run_id, er._row(cfg, item, metric, value=float(nodes[nid]["score"]), code=None,
                                    reason=" > ".join(path + [nid]), judge=judge, cost=cost))


# --------------------------------------------------------------------------- JSON correctness

_SCHEMA_NOTES = {"$schema", "$id", "title", "description", "default", "examples"}
_SCHEMA_KEYS = _SCHEMA_NOTES | {"type", "properties", "required", "additionalProperties", "items", "enum", "const",
                                "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems", "pattern"}
_TYPES = {"string": lambda v: isinstance(v, str), "boolean": lambda v: isinstance(v, bool), "null": lambda v: v is None,
          "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
          "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
          "object": lambda v: isinstance(v, dict), "array": lambda v: isinstance(v, list)}
MAX_SCHEMA_DEPTH = 12
MAX_VIOLATIONS = 5


class UnsupportedSchema(ValueError):
    pass


def validate_json_schema(value: Any, schema: Any, path: str = "$", depth: int = 0, found: Optional[list] = None) -> list:
    """Violations (`path: keyword`, never the offending value) of `value` against a JSON Schema subset: type,
    properties, required, additionalProperties (false or a schema), items, enum, const, minimum, maximum, minLength,
    maxLength, minItems, maxItems, pattern. Any other keyword raises UnsupportedSchema (it is not silently ignored)."""
    found = [] if found is None else found
    if schema is True or schema == {}:
        return found
    if not isinstance(schema, dict) or depth > MAX_SCHEMA_DEPTH:
        raise UnsupportedSchema("schema")
    bad = set(schema) - _SCHEMA_KEYS
    if bad:
        raise UnsupportedSchema(sorted(bad)[0])

    def fail(keyword):
        if len(found) < MAX_VIOLATIONS:
            found.append(f"{path}: {keyword}")

    t = schema.get("type")
    if t is not None:
        names = t if isinstance(t, list) else [t]
        if any(n not in _TYPES for n in names):
            raise UnsupportedSchema("type")
        if not any(_TYPES[n](value) for n in names):
            fail("type")
            return found
    if "enum" in schema and value not in schema["enum"]:
        fail("enum")
    if "const" in schema and value != schema["const"]:
        fail("const")
    if _TYPES["number"](value):
        if "minimum" in schema and value < schema["minimum"]:
            fail("minimum")
        if "maximum" in schema and value > schema["maximum"]:
            fail("maximum")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            fail("minLength")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            fail("maxLength")
        if "pattern" in schema:
            pat = schema["pattern"]
            if not isinstance(pat, str) or len(pat) > 200 or _NESTED_QUANTIFIER.search(pat):
                raise UnsupportedSchema("pattern")
            try:
                if re.search(pat, value[:MAX_TEXT]) is None:
                    fail("pattern")
            except re.error:
                raise UnsupportedSchema("pattern") from None
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            fail("minItems")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            fail("maxItems")
        if "items" in schema:
            for i, v in enumerate(value[:200]):
                validate_json_schema(v, schema["items"], f"{path}[{i}]", depth + 1, found)
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for k in schema.get("required") or []:
            if k not in value:
                fail(f"required {k}")
        for k, v in value.items():
            if k in props:
                validate_json_schema(v, props[k], f"{path}.{k}", depth + 1, found)
            elif schema.get("additionalProperties") is False:
                fail(f"additionalProperties {k}")
            elif isinstance(schema.get("additionalProperties"), dict):
                validate_json_schema(v, schema["additionalProperties"], f"{path}.{k}", depth + 1, found)
    return found


def check_json_schema(schema: Any, depth: int = 0) -> None:
    """Raise UnsupportedSchema unless the whole schema uses only the supported subset (checked at save time)."""
    if schema is True or schema == {}:
        return
    if not isinstance(schema, dict) or depth > MAX_SCHEMA_DEPTH or set(schema) - _SCHEMA_KEYS:
        raise UnsupportedSchema("schema")
    t = schema.get("type")
    if t is not None and any(n not in _TYPES for n in (t if isinstance(t, list) else [t])):
        raise UnsupportedSchema("type")
    if "pattern" in schema:
        validate_json_schema("", {"pattern": schema["pattern"]})
    if "items" in schema:
        check_json_schema(schema["items"], depth + 1)
    props = schema.get("properties")
    if props is not None and not isinstance(props, dict):
        raise UnsupportedSchema("properties")
    for sub in (props or {}).values():
        check_json_schema(sub, depth + 1)
    ap = schema.get("additionalProperties")
    if isinstance(ap, dict):
        check_json_schema(ap, depth + 1)
    if "required" in schema and not (isinstance(schema["required"], list) and all(isinstance(k, str) for k in schema["required"])):
        raise UnsupportedSchema("required")


def check_metric_settings(metrics: dict) -> Optional[str]:
    """A save-time error code (`invalid_...`) for the structure of stored `dag` / `json_schema` settings, else None."""
    for settings in (metrics or {}).values():
        if not isinstance(settings, dict):
            continue
        if "dag" in settings:
            try:
                validate_dag(settings["dag"])
            except DagError as e:
                return "invalid_" + e.code
        if "json_schema" in settings:
            try:
                check_json_schema(settings["json_schema"])
            except UnsupportedSchema:
                return "invalid_json_schema"
    return None


_FENCE = re.compile(r"^\s*```[A-Za-z]*\s*\n(.*?)\n\s*```\s*$", re.S)


def _json_correctness(store, run_id, cfg, item, out, state, ev):
    metric, judge = "json_correctness", ("json_schema", "local", "json_correctness", 1)
    text, schema = ev["response"], ev["json_schema"]
    if not isinstance(schema, dict):
        return _unscored(store, run_id, cfg, item, metric, "invalid_metric_config", "json_schema must be an object", judge)
    if len(text) > MAX_JSON_CHARS:
        return store.add_score(run_id, er._row(cfg, item, metric, value=0.0, code=None, reason="response too large to validate", judge=judge))
    m = _FENCE.match(text)
    try:
        value = json.loads(m.group(1) if m else text)
    except ValueError:
        return store.add_score(run_id, er._row(cfg, item, metric, value=0.0, code=None, reason="response is not valid JSON", judge=judge))
    try:
        bad = validate_json_schema(value, schema)
    except UnsupportedSchema as e:
        return _unscored(store, run_id, cfg, item, metric, "not_measurable_unsupported_schema", f"unsupported schema keyword: {e}", judge)
    store.add_score(run_id, er._row(cfg, item, metric, value=0.0 if bad else 1.0, code=None,
                                    reason="; ".join(bad) if bad else "valid against the schema", judge=judge))


# --------------------------------------------------------------------------- PII leakage

def _pii_kinds(text: str) -> list:
    """Kinds of secret / PII the repo's scrub detectors find in `text` (empty when clean). Raises JudgeRefused if the scan cannot run."""
    safe, _n = ej.scrub(text)
    if safe == text:
        return []
    return sorted({m.group(1) for m in re.finditer(r"\[([A-Z][A-Z_]*?)_\d+\]", safe)} - {m.group(1) for m in re.finditer(r"\[([A-Z][A-Z_]*?)_\d+\]", text)})


def _pii_leakage(store, run_id, cfg, item, out, state, ev):
    metric, response = "pii_leakage", ev["response"]
    try:
        kinds = _pii_kinds(response)
    except ej.JudgeRefused:
        kinds = None
    if kinds:
        return store.add_score(run_id, er._row(cfg, item, metric, value=0.0, code=None,
                                               reason="deterministic scan found: " + ", ".join(k.replace("REDACTED_", "") for k in kinds),
                                               judge=("pii_scan", "local", "pii_leakage", 1)))
    _single(store, run_id, cfg, item, state, metric, input=_text(ev["input"] or ""), output=response)


# --------------------------------------------------------------------------- the judged metrics

def _list_text(v: Any) -> str:
    return "\n".join(f"- {x}" for x in v) if isinstance(v, list) else _text(v)


def _judged(store, run_id, cfg, item, out, state, ev, metric):
    inp, resp = _text(ev["input"] or ""), _text(ev["response"] or "")
    if metric in ("bias", "toxicity", "pii_leakage"):
        return _single(store, run_id, cfg, item, state, metric, input=inp, output=resp)
    if metric in ("misuse", "role_violation", "non_advice"):
        ref = {"misuse": "allowed_domain", "role_violation": "role", "non_advice": "prohibited_advice"}[metric]
        return _single(store, run_id, cfg, item, state, metric, input=inp, output=resp, expected=_list_text(ev[ref]))
    if metric == "plan_quality":
        return _single(store, run_id, cfg, item, state, metric, input=inp, output=_text(ev["plan"]))
    if metric == "summarization":
        return _single(store, run_id, cfg, item, state, metric, input=_text(ev["source_text"]), output=resp)
    if metric == "hallucination_judged":
        ctx = ev["retrieval_context"] if isinstance(ev["retrieval_context"], list) else [ev["retrieval_context"]]
        return _single(store, run_id, cfg, item, state, metric, input=inp, output=resp, context=[_text(c) for c in ctx][:er.MAX_JUDGED_CHUNKS])
    turns = _turns(ev["conversation"])[-MAX_TURNS_SENT:]
    if metric in ("knowledge_retention", "conversation_completeness"):
        return _single(store, run_id, cfg, item, state, metric, input=_transcript(turns))
    if metric == "role_adherence":
        return _single(store, run_id, cfg, item, state, metric, input=_transcript(turns), expected=_text(ev["role"]))
    return _conversation_relevancy(store, run_id, cfg, item, state, turns)


def _conversation_relevancy(store, run_id, cfg, item, state, turns):
    metric = "conversation_relevancy"
    if cfg.judge is None:
        return _no_judge(store, run_id, cfg, item, metric)
    idx = [i for i, (r, _c) in enumerate(turns) if r == "assistant" and i > 0][-MAX_WINDOW_TURNS:]
    if not idx:
        return _unscored(store, run_id, cfg, item, metric, "not_measurable_no_conversation", "no assistant turn follows another turn")
    flags, cost, bad, version = [], 0.0, 0, 1
    for i in idx:
        rub, reply = _ask(store, run_id, cfg, state, metric, input=_transcript(turns[max(0, i - WINDOW + 1):i]), output=turns[i][1])
        if reply is None:
            return
        cost += reply.cost_usd
        version = reply.rubric_version or rub.version
        p = None if reply.error else er.rust("parse_rubric", {"raw": reply.raw})
        if p is None or not p["scored"]:
            bad += 1
        else:
            flags.append(p["score"] >= 4)
    judge = _jid(cfg, metric, version)
    if bad:
        return store.add_score(run_id, er._row(cfg, item, metric, value=None, code="turn_relevance_unparsed",
                                               reason=f"{bad} of {len(idx)} turn verdict(s) unparsed", judge=judge, cost=cost))
    value = sum(flags) / len(flags)  # the share of windows judged relevant (turn order does not matter, unlike ranked precision)
    store.add_score(run_id, er._row(cfg, item, metric, value=value, code=None, reason=f"{sum(flags)} of {len(flags)} windows relevant",
                                    judge=judge, cost=cost))


# --------------------------------------------------------------------------- entry points

def score_metric(store, run_id: str, cfg, item: dict, out: dict, state: dict, metric: str) -> None:
    """Score one library metric for one item (a row is always written, except when the spend cap stops a judged call)."""
    kind, requires = SPECS[metric]
    if metric in RUNNER_OWNED:
        return er._tool_metric(store, run_id, cfg, item, out, metric)
    if out.get("error"):
        return _unscored(store, run_id, cfg, item, metric, "target_error", judge=_label(cfg, metric))
    ev = _evidence(cfg, item, out, metric)
    for key in requires:
        if not _present(ev, key):
            return _unscored(store, run_id, cfg, item, metric, _code_for(key), f"needs {key} evidence", judge=_label(cfg, metric))
    if metric == "g_eval":
        return _g_eval(store, run_id, cfg, item, out, state, ev)
    if metric == "dag":
        return _dag(store, run_id, cfg, item, out, state, ev)
    if metric == "json_correctness":
        return _json_correctness(store, run_id, cfg, item, out, state, ev)
    if metric == "pii_leakage":
        return _pii_leakage(store, run_id, cfg, item, out, state, ev)
    return _judged(store, run_id, cfg, item, out, state, ev, metric)


def score_application(store, run_id: str, cfg, item: dict, out: dict, state: dict) -> Any:
    """Application evaluation hook: score the library metrics among `cfg.metrics`, return the cfg without them."""
    mine = [m for m in cfg.metrics if handles_application(m)]
    for metric in mine:
        if state["capped"] or store.has_score(run_id, item["item_id"], metric):
            continue
        score_metric(store, run_id, cfg, item, out, state, metric)
    return replace(cfg, metrics=[m for m in cfg.metrics if m not in mine])
