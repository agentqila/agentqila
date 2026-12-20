"""Python / Node parity for the conformance contracts (programme spec 16.18, "Python / Node parity").

Every crate with shared conformance cases (`crates/<crate>/tests/conformance/*.json`) must be run on all three hosts:

- Rust: a test under `crates/<crate>/tests/` that reads the conformance directory;
- Python: a test under `python/tests/` that reads it;
- Node: a test under `sdk/nodejs/test/` that reads it (directly, or through a runner module kept beside the cases).

and the Node binding must have every op the contract has:

- every op the cases call (per contract, see OPS) is dispatched by the Node runner (a quoted name in its sources);
- every method of the Python binding's engine class (BINDINGS) exists on the Node binding's class;
- every Python binding function of a family (FUNCTIONS, e.g. `budget_*`) exists as a `#[napi]` function on Node.

Fixture suites kept beside the conformance cases (SUITES, e.g. `crates/cc-rules/tests/budget/*.json`) follow the same
rule: a Rust, a Python and a Node test read the directory, and the Node runner dispatches every call they make.

A gap fails the check unless ALLOWED names it with the reason and the release that closes it. An ALLOWED entry that
no longer hides a gap also fails, so the entry is removed in the same change that closes the gap.

Usage:
    python scripts/check_parity.py      # exit 0 when every gap is closed or allowed, 1 and one line per problem otherwise
Standard library only."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
PY_TESTS = "python/tests"
NODE_TESTS = "sdk/nodejs/test"


def _ops_rules(case: dict) -> set:
    return {s["call"] for s in case.get("steps", [])}


def _ops_catalog(case: dict) -> set:
    """The op of the case's request (or of its raw `request_text`, a request with a repeated key) and of every `also`."""
    first = case["request"] if "request" in case else json.loads(case["request_text"])
    return {first["op"]} | {a["request"]["op"] for a in case.get("also") or ()}


HANDOFF_STEP_OPS = ("seal", "import", "compress", "modify")


def _ops_handoff_gov(case: dict) -> set:
    return {k for s in case.get("steps", []) for k in HANDOFF_STEP_OPS if k in s}


TELEMETRY_OPS = ("filter", "model_name", "bounded_tool", "classify", "command_class", "allow_entry")


def _ops_telemetry(case: dict) -> set:
    return {k for k in TELEMETRY_OPS if k in case}


def _ops_gateway(case: dict) -> set:
    """The gateway cases: the case op, and the op of every `also` pair that names its own."""
    return {case["op"]} | {a["op"] for a in case.get("also") or () if "op" in a}


def _ops_decision_summary(case: dict) -> set:
    """A summary case (`runs`) calls decision_summary; a step-normaliser case file (`steps_*`) names its op."""
    if "cases" in case:
        return {case["op"]} if case["cases"] else set()
    return {"decision_summary"} if case["runs"] else set()


def _ops_mcp_gate(case: dict) -> set:
    """The inputs the MCP gate fixtures send: a `client`, `server` or `list` call, or a handle op (by its name)."""
    out = set()
    for step in case.get("steps", []):
        i = step.get("in", {})
        out |= {k for k in ("client", "server", "list") if k in i}
        if isinstance(i.get("op"), dict):
            out.add(i["op"]["op"])
    return out


def _ops_a2a_gate(case: dict) -> set:
    """The gate calls a cc-a2a gate fixture makes (`prepare`, `decide`, `server`, `event`, ...)."""
    return {s["call"] for s in case.get("steps", ())}


def _ops_a2a_handle(case: dict) -> set:
    """The contract 1 op of a cc-a2a case and of every `also` (each a `request` or a raw `request_text`)."""
    def op(c: dict) -> str:
        return (c["request"] if "request" in c else json.loads(c["request_text"]))["op"]
    return {op(case)} | {op(a) for a in case.get("also") or ()}


RUNTIME_CALLS = ("pre", "admit", "reply", "event", "finish", "close")


def _ops_runtime(case: dict) -> set:
    """The runtime goldens drive the per-call sequence: every method a golden calls (the world file calls none)."""
    if "request" not in case:
        return set()
    p = case.get("provider_reply")
    streamed = p is not None and isinstance(p.get("body"), list)
    return {"pre", "admit", "close"} | ({"event", "finish"} if streamed else {"reply"} if p is not None else set())


def _ops_scale(case: dict) -> set:
    """The cc-scale cases: the case op, and for the counter books (`window`, `gauge`) every step op they drive."""
    return {case["op"]} | {s["op"] for s in case["in"].get("steps", ())}


def _ops_shape(case: dict) -> set:
    """The cc-shape cases: one op each."""
    return {case["op"]}


def _ops_request(case: dict) -> set:
    """The flat request/response cases (cc-embed presence.json, application.json). Each file is an array of
    {request, response} and every host runs them through one generic `handle(op, fields)`, so the op is data, not a
    name the Node runner must spell out: nothing to look for, but the file must still be readable."""
    for c in case:
        c["request"]["op"]
    return set()


#: How to read the ops a contract's cases call. A conformance crate missing here is itself a problem.
OPS: dict[str, Callable[[dict], set]] = {
    "cc-rules": _ops_rules,
    "cc-catalog": _ops_catalog,
    "cc-identity": _ops_catalog,
    "cc-handoff-gov": _ops_handoff_gov,
    "cc-telemetry": _ops_telemetry,
    "cc-embed": _ops_request,
}

#: (contract, Python binding source, Python #[pymethods] impl, Node binding source, Node #[napi] impl): every method of
#: the Python engine class must exist on the Node class (constructors and leading underscores aside).
BINDINGS = (
    ("cc-rules", "crates/cc-python/src/rules.rs", "PyJsonEngine", "crates/cc-node/src/lib.rs", "NativeRuleEngine"),
    ("cc-catalog", "crates/cc-python/src/catalog.rs", "PyCatalogSnapshot", "crates/cc-node/src/catalog.rs",
     "CatalogSnapshot"),
    ("cc-catalog", "crates/cc-python/src/catalog.rs", "PyToolGate", "crates/cc-node/src/catalog.rs", "NodeToolGate"),
    ("cc-catalog", "crates/cc-python/src/catalog.rs", "PyMcpGate", "crates/cc-node/src/catalog.rs", "NodeMcpGate"),
    ("cc-catalog", "crates/cc-python/src/catalog.rs", "PyMcpProbe", "crates/cc-node/src/catalog.rs", "NodeMcpProbe"),
    ("cc-handoff-gov", "crates/cc-python/src/handoff_gov.rs", "PyHandoffGovernor", "crates/cc-node/src/handoff_gov.rs",
     "NodeHandoffGovernor"),
    ("cc-telemetry", "crates/cc-python/src/telemetry.rs", "PyTelemetryGuard", "crates/cc-node/src/telemetry.rs",
     "NodeTelemetryGuard"),
    ("cc-telemetry", "crates/cc-python/src/telemetry.rs", "PyDecisionTracker", "crates/cc-node/src/telemetry.rs",
     "NodeDecisionTracker"),
    ("cc-rules", "crates/cc-python/src/rules.rs", "PyBudgetBook", "crates/cc-node/src/budget.rs", "NodeBudgetBook"),
    ("cc-embed", "crates/cc-python/src/embed.rs", "PyEmbedRuntime", "crates/cc-node/src/embed.rs", "EmbedRuntime"),
    ("cc-embed", "crates/cc-python/src/embed.rs", "PyEmbedCall", "crates/cc-node/src/embed.rs", "EmbedCall"),
    ("cc-embed", "crates/cc-python/src/embed.rs", "PyEmbedTurns", "crates/cc-node/src/embed.rs", "NodeEmbedTurns"),
    ("cc-scale", "crates/cc-python/src/scale.rs", "PyScaleWindowBook", "crates/cc-node/src/scale.rs",
     "NodeScaleWindowBook"),
    ("cc-scale", "crates/cc-python/src/scale.rs", "PyScaleGaugeBook", "crates/cc-node/src/scale.rs",
     "NodeScaleGaugeBook"),
    ("cc-a2a", "crates/cc-python/src/a2a.rs", "PyA2aGate", "crates/cc-node/src/a2a.rs", "NodeA2aGate"),
)

#: (contract, Python binding source, function name prefix, Node binding source): every `#[pyfunction]` with the prefix
#: must be a `#[napi]` function of the same name on Node. Families with no entry are Python-only by design: the
#: `checkpoint_` functions (crates/cc-python/src/checkpoint.rs) belong to the process-hosted compile checkpoint
#: (C3 R3, CR19: Node does not compress and the embedded SDK is out of scope), so they are deliberately not listed.
FUNCTIONS = (
    ("cc-rules", "crates/cc-python/src/rules.rs", "budget_", "crates/cc-node/src/budget.rs"),
    ("cc-identity", "crates/cc-python/src/identity.rs", "identity_", "crates/cc-node/src/identity.rs"),
    ("cc-rules", "crates/cc-python/src/rules.rs", "rules_reconcile_", "crates/cc-node/src/lib.rs"),
    ("cc-telemetry", "crates/cc-python/src/telemetry.rs", "telemetry_decision_", "crates/cc-node/src/telemetry.rs"),
    ("cc-embed", "crates/cc-python/src/embed.rs", "embed_", "crates/cc-node/src/embed.rs"),
    ("cc-scale", "crates/cc-python/src/scale.rs", "scale_", "crates/cc-node/src/scale.rs"),
    ("cc-a2a", "crates/cc-python/src/a2a.rs", "a2a_", "crates/cc-node/src/a2a.rs"),
    ("cc-shape", "crates/cc-python/src/shape.rs", "shape_", "crates/cc-node/src/shape.rs"),
)

#: (contract, fixture directory under crates/<crate>/tests/, op reader): fixture suites beside the conformance cases.
#: Each needs a Rust, a Python and a Node run, and the Node runner must dispatch every op (no ALLOWED entry hides it).
SUITES = (
    ("cc-rules", "budget", _ops_rules),
    ("cc-catalog", "mcp_gate", _ops_mcp_gate),
    ("cc-catalog", "conformance/agent_decide", _ops_catalog),
    ("cc-rules", "reconcile", _ops_rules),
    ("cc-identity", "conformance/gateway", _ops_gateway),
    ("cc-telemetry", "decision_summary", _ops_decision_summary),
    ("cc-identity", "conformance/runtime", _ops_gateway),
    ("cc-identity", "conformance/delegation", _ops_gateway),
    ("cc-embed", "conformance/bundle", _ops_gateway),
    ("cc-embed", "conformance/ingest", _ops_gateway),
    ("cc-embed", "conformance/lease", _ops_gateway),
    ("cc-embed", "conformance/tool_execute", _ops_gateway),
    ("cc-embed", "conformance/conversation", _ops_gateway),
    ("cc-embed", "runtime", _ops_runtime),
    ("cc-scale", "conformance/window", _ops_scale),
    ("cc-scale", "conformance/gauge", _ops_scale),
    ("cc-scale", "conformance/freshness", _ops_scale),
    ("cc-scale", "conformance/single_use", _ops_scale),
    ("cc-scale", "conformance/quota", _ops_scale),
    ("cc-a2a", "conformance/gate", _ops_a2a_gate),
    ("cc-a2a", "conformance/card", _ops_a2a_handle),
    ("cc-a2a", "conformance/methods", _ops_a2a_handle),
    ("cc-a2a", "conformance/ids", _ops_a2a_handle),
    ("cc-a2a", "conformance/parts", _ops_a2a_handle),
    ("cc-a2a", "conformance/push", _ops_a2a_handle),
    ("cc-shape", "conformance/slots", _ops_shape),
    ("cc-shape", "conformance/reply", _ops_shape),
    ("cc-shape", "conformance/moderation", _ops_shape),
    ("cc-shape", "conformance/vault", _ops_shape),
    ("cc-shape", "conformance/guard", _ops_shape),
    ("cc-shape", "conformance/compress", _ops_shape),
    ("cc-shape", "conformance/notice", _ops_shape),
    ("cc-shape", "conformance/turn", _ops_shape),
    ("cc-shape", "conformance/tools", _ops_shape),
    ("cc-shape", "conformance/conv", _ops_shape),
    ("cc-shape", "conformance/responses_route", _ops_shape),
    ("cc-shape", "conformance/responses_slots", _ops_shape),
    ("cc-shape", "conformance/responses_reply", _ops_shape),
    ("cc-shape", "conformance/responses_moderation", _ops_shape),
    ("cc-shape", "conformance/responses_vault", _ops_shape),
    ("cc-shape", "conformance/responses_guard", _ops_shape),
    ("cc-shape", "conformance/responses_compress", _ops_shape),
    ("cc-shape", "conformance/responses_notice", _ops_shape),
    ("cc-shape", "conformance/responses_turn", _ops_shape),
    ("cc-shape", "conformance/responses_tools", _ops_shape),
    ("cc-shape", "conformance/responses_conv", _ops_shape),
    ("cc-shape", "conformance/responses_unknown", _ops_shape),
)

#: Known gaps: contract -> why, and what closes it. Remove the entry in the change that adds the Node run.
ALLOWED: dict[str, str] = {
    "cc-embed": "the Node SDK is deferred (owner decision 2026-11-22: core logic in Rust, Python as the outer layer, Node later): "
                 "embed_bedrock_tool_check, embed_bedrock_trace_map and embed_otlp_map (observe-only ingest) get their Node binding with it",
    "cc-scale": "the Node SDK is deferred (owner decision 2026-11-22): scale_schema_plan and scale_schema_registry_ok get their Node "
                "binding with it",
}


def conformance_crates(root: Path) -> list:
    return sorted(p.parent.parent.name for p in root.glob("crates/*/tests/conformance") if any(p.glob("*.json")))


def _cases(root: Path, crate: str) -> list:
    return [json.loads(p.read_text(encoding="utf-8"))
            for p in sorted((root / "crates" / crate / "tests" / "conformance").glob("*.json"))]


def _mentions(text: str, crate: str, suite: str = "conformance") -> bool:
    """The source reads `crates/<crate>/tests/<suite>`, as a path string or as path parts."""
    parts = re.escape(crate) + r"""['"]?\s*[,/\\]\s*['"]?tests['"]?\s*[,/\\]\s*['"]?""" + re.escape(suite)
    return re.search(parts, text) is not None


def _runners(root: Path, rel: str, globs: tuple, crate: str, suite: str = "conformance") -> list:
    return [p for g in globs for p in sorted((root / rel).glob(g))
            if _mentions(p.read_text(encoding="utf-8"), crate, suite)]


def rust_runners(root: Path, crate: str) -> list:
    """Integration tests of the crate that read its conformance directory (`"tests/conformance"` or a CARGO path)."""
    out = []
    for p in sorted((root / "crates" / crate / "tests").glob("*.rs")):
        text = p.read_text(encoding="utf-8")
        if "conformance" in text and ("tests/conformance" in text or '"conformance"' in text):
            out.append(p)
    return out


def node_sources(root: Path, crate: str) -> list:
    """The Node tests that run the crate's cases, plus the runner modules kept beside the cases (`*.mjs`, `*.js`)."""
    tests = _runners(root, NODE_TESTS, ("*.js", "*.mjs", "*.cjs"), crate)
    if not tests:
        return []
    beside = root / "crates" / crate / "tests" / "conformance"
    return tests + sorted(p for g in ("*.mjs", "*.js", "*.cjs") for p in beside.glob(g))


def _functions(path: Path, attr: str, prefix: str) -> set:
    """Names of the `#[attr]` / `#[attr(...)]` free functions starting with `prefix` (an attribute with arguments, such
    as `#[pyfunction(signature = ...)]`, still exports the function)."""
    text = path.read_text(encoding="utf-8")
    return set(re.findall(rf"#\[{attr}(?:\([^\n]*\))?\]\s*(?:(?:#\[[^\n]*\]|///[^\n]*)\s*)*pub\s+fn\s+({re.escape(prefix)}\w+)", text))


def suite_problems(root: Path, suites: tuple) -> list:
    """One line per fixture suite without a run on a host, or with an op the Node runner does not dispatch."""
    out = []
    for crate, suite, reader in suites:
        files = sorted((root / "crates" / crate / "tests" / suite).glob("*.json"))
        where = f"crates/{crate}/tests/{suite}"
        if not files:
            out.append(f"{crate}: SUITES names {where} but it has no fixtures")
            continue
        rust = [p for p in sorted((root / "crates" / crate / "tests").glob("*.rs"))
                if re.search(rf"""["']{re.escape(suite)}["']|tests/{re.escape(suite)}\b""", p.read_text(encoding="utf-8"))]
        if not rust:
            out.append(f"{crate}: no Rust run of {where} under crates/{crate}/tests/")
        if not _runners(root, PY_TESTS, ("*.py",), crate, suite):
            out.append(f"{crate}: no Python run of {where} under {PY_TESTS}/")
        try:
            ops = set().union(*(reader(json.loads(p.read_text(encoding="utf-8"))) for p in files))
        except (KeyError, TypeError, AttributeError, ValueError) as e:
            out.append(f"{crate}: a {suite} fixture has no readable op ({type(e).__name__}: {e})")
            continue
        tests = _runners(root, NODE_TESTS, ("*.js", "*.mjs", "*.cjs"), crate, suite)
        if not tests:
            out.append(f"{crate}: no Node run of {where} under {NODE_TESTS}/ (ops: {', '.join(sorted(ops))})")
            continue
        beside = root / "crates" / crate / "tests" / "conformance"
        sources = tests + sorted(p for g in ("*.mjs", "*.js", "*.cjs") for p in beside.glob(g))
        text = "\n".join(p.read_text(encoding="utf-8") for p in sources)
        missing = sorted(op for op in ops if not re.search(rf"""['"]{re.escape(op)}['"]""", text))
        if missing:
            out.append(f"{crate}: the Node runner does not dispatch {suite} op(s) {', '.join(missing)}")
    return out


def _impl_methods(path: Path, type_name: str, attr: str) -> set:
    """Exported `fn` names in the `#[attr] impl <type_name> {` block (to its closing brace at column 0). Under
    `#[napi]` a method is exported only with its own `#[napi...]` attribute, so a bare `fn` there does not count."""
    text = path.read_text(encoding="utf-8")
    m = re.search(rf"#\[{attr}\]\s*impl\s+{re.escape(type_name)}\s*\{{(.*?)^\}}", text, re.S | re.M)
    if not m:
        raise ValueError(f"{path}: no #[{attr}] impl {type_name}")
    fn = r"\bfn\s+(\w+)\s*[<(]"
    if attr == "napi":  # the method's own #[napi(...)], then any other attributes or doc comments, then the fn
        fn = r"#\[napi\b[^\n]*\]\s*(?:(?:#\[[^\n]*\]|///[^\n]*)\s*)*(?:pub\s+)?" + fn
    return {n.lstrip("_") for n in re.findall(fn, m.group(1))} - {"new"}


def _binding_gaps(root: Path, crate: str, bindings: tuple, functions: tuple, out: list) -> list:
    """The Node gaps of the crate's binding classes and functions (a table entry that names nothing goes to `out`)."""
    gaps = []
    for contract, py_src, py_type, node_src, node_type in bindings:
        if contract != crate:
            continue
        py = _impl_methods(root / py_src, py_type, "pymethods")
        node = _impl_methods(root / node_src, node_type, "napi")
        missing = sorted(py - node)
        if missing:
            gaps.append(f"{crate}: Node {node_type} lacks Python {py_type} method(s) {', '.join(missing)}")
    for contract, py_src, prefix, node_src in functions:
        if contract != crate:
            continue
        py = _functions(root / py_src, "pyfunction", prefix)
        if not py:
            out.append(f"{crate}: FUNCTIONS names {prefix}* but {py_src} has none")
        missing = sorted(py - _functions(root / node_src, "napi", prefix))
        if missing:
            gaps.append(f"{crate}: Node {node_src} lacks Python function(s) {', '.join(missing)}")
    return gaps


def problems(root: Path = ROOT, allowed: dict | None = None, bindings: tuple | None = None,
             functions: tuple | None = None, suites: tuple | None = None) -> tuple[list, list]:
    """(problems, allowed gaps): one line each."""
    allowed = ALLOWED if allowed is None else allowed
    bindings = BINDINGS if bindings is None else bindings
    functions = FUNCTIONS if functions is None else functions
    suites = SUITES if suites is None else suites
    out, gaps_allowed = [], []
    crates = conformance_crates(root)
    for crate in crates:
        gaps = []
        if not rust_runners(root, crate):
            out.append(f"{crate}: no Rust conformance run under crates/{crate}/tests/")
        if not _runners(root, PY_TESTS, ("*.py",), crate):
            out.append(f"{crate}: no Python conformance run under {PY_TESTS}/")
        reader = OPS.get(crate)
        if reader is None:
            out.append(f"{crate}: conformance cases but no op reader in scripts/check_parity.py OPS")
            continue
        try:
            ops = set().union(*(reader(c) for c in _cases(root, crate)))
        except (KeyError, TypeError, AttributeError) as e:
            out.append(f"{crate}: a case has no readable op ({type(e).__name__}: {e})")
            continue
        sources = node_sources(root, crate)
        if not sources:
            gaps.append(f"{crate}: no Node conformance run under {NODE_TESTS}/ (ops: {', '.join(sorted(ops))})")
        else:
            text = "\n".join(p.read_text(encoding="utf-8") for p in sources)
            missing = sorted(op for op in ops if not re.search(rf"""['"]{re.escape(op)}['"]""", text))
            if missing:
                gaps.append(f"{crate}: the Node runner does not dispatch op(s) {', '.join(missing)}")
        gaps += _binding_gaps(root, crate, bindings, functions, out)
        if gaps and crate in allowed:
            gaps_allowed += [f"{g} [allowed: {allowed[crate]}]" for g in gaps]
        elif gaps:
            out += gaps
        elif crate in allowed:
            out.append(f"{crate}: listed in ALLOWED but has no Node gap any more; remove the entry")
    # a crate whose cases are all in fixture suites (no top-level conformance cases) still has its bindings checked
    for crate in sorted({c for c, _, _ in suites} - set(crates)):
        gaps = _binding_gaps(root, crate, bindings, functions, out)
        if gaps and crate in allowed:
            gaps_allowed += [f"{g} [allowed: {allowed[crate]}]" for g in gaps]
        else:
            out += gaps
    out += suite_problems(root, suites)
    for crate in sorted(set(allowed) - set(crates) - {c for c, _, _ in suites}):  # a suites-only crate is checked above
        out.append(f"{crate}: listed in ALLOWED but has no conformance cases; remove the entry")
    return out, gaps_allowed


def main(argv=None) -> int:
    found, allowed = problems()
    for line in allowed:
        print(f"allowed gap: {line}")
    for line in found:
        print(line)
    if not found:
        print(f"parity ok: {len(conformance_crates(ROOT))} conformance contracts, {len(allowed)} allowed gap(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
