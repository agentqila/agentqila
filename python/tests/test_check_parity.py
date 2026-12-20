"""scripts/check_parity.py (Python / Node parity of the conformance contracts) and scripts/check_dashboard_bundle.py."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _module(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cp = _module("check_parity")
cb = _module("check_dashboard_bundle")

RULES_CASE = {"name": "x", "rules": [], "steps": [{"call": "before_request"}, {"call": "tick"}]}
PY_RUNNER = 'CASES = Path(__file__).parents[2] / "crates" / "cc-rules" / "tests" / "conformance"\n'
NODE_RUNNER = "const r = path.join(__dirname, '..', '..', '..', 'crates', 'cc-rules', 'tests', 'conformance', 'run.mjs')\n"
RUST_RUNNER = 'let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests").join("conformance");\n'
PY_BINDING = "#[pymethods]\nimpl PyEngine {\n    #[new]\n    fn new() -> Self {}\n    fn before_request(&self) {}\n    fn tick(&self) {}\n}\n"
NODE_BINDING = "#[napi]\nimpl NodeEngine {\n    #[napi(constructor)]\n    pub fn new() -> Self {}\n    #[napi]\n    pub fn before_request(&self) {}\n}\n"
BINDINGS = (("cc-rules", "py.rs", "PyEngine", "node.rs", "NodeEngine"),)


def _tree(tmp: Path, *, node=True, dispatch=("before_request", "tick"), node_tick=True) -> Path:
    files = {
        "crates/cc-rules/tests/conformance/01.json": json.dumps(RULES_CASE),
        "crates/cc-rules/tests/conformance.rs": RUST_RUNNER,
        "python/tests/test_rules_conformance.py": PY_RUNNER,
        "py.rs": PY_BINDING,
        "node.rs": NODE_BINDING.replace("}\n}\n", "}\n    #[napi]\n    pub fn tick(&self) {}\n}\n") if node_tick else NODE_BINDING,
    }
    if node:
        files["sdk/nodejs/test/conformance.test.js"] = NODE_RUNNER
        files["crates/cc-rules/tests/conformance/run.mjs"] = "".join(f"case '{op}': break\n" for op in dispatch)
    for rel, text in files.items():
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp / rel).write_text(text, encoding="utf-8")
    return tmp


def test_the_repository_has_parity_or_an_allowed_gap():
    found, _ = cp.problems()
    assert found == []


def test_every_conformance_crate_has_an_op_reader():
    assert set(cp.conformance_crates(ROOT)) <= set(cp.OPS)


def test_a_complete_tree_passes(tmp_path):
    assert cp.problems(_tree(tmp_path), allowed={}, bindings=BINDINGS, functions=(), suites=()) == ([], [])


def test_a_case_without_a_node_run_fails(tmp_path):
    found, _ = cp.problems(_tree(tmp_path, node=False), allowed={}, bindings=BINDINGS, functions=(), suites=())
    assert any("no Node conformance run" in f and "before_request, tick" in f for f in found)


def test_an_op_the_node_runner_does_not_dispatch_fails(tmp_path):
    found, _ = cp.problems(_tree(tmp_path, dispatch=("before_request",)), allowed={}, bindings=BINDINGS, functions=(), suites=())
    assert found == ["cc-rules: the Node runner does not dispatch op(s) tick"]


def test_a_binding_method_missing_on_node_fails(tmp_path):
    found, _ = cp.problems(_tree(tmp_path, node_tick=False), allowed={}, bindings=BINDINGS, functions=(), suites=())
    assert found == ["cc-rules: Node NodeEngine lacks Python PyEngine method(s) tick"]


def test_a_node_method_without_its_napi_attribute_is_not_exported(tmp_path):
    tree = _tree(tmp_path)
    node = tree / "node.rs"
    node.write_text(node.read_text(encoding="utf-8").replace("    #[napi]\n    pub fn tick", "    pub fn tick"),
                    encoding="utf-8")
    found, _ = cp.problems(tree, allowed={}, bindings=BINDINGS, functions=(), suites=())
    assert found == ["cc-rules: Node NodeEngine lacks Python PyEngine method(s) tick"]


def test_an_allowed_gap_is_reported_not_failed(tmp_path):
    found, allowed = cp.problems(_tree(tmp_path, node=False), allowed={"cc-rules": "later"}, bindings=BINDINGS, functions=(), suites=())
    assert found == [] and len(allowed) == 1 and "[allowed: later]" in allowed[0]


def test_a_stale_allow_entry_fails(tmp_path):
    found, _ = cp.problems(_tree(tmp_path), allowed={"cc-rules": "later", "cc-gone": "x"}, bindings=BINDINGS, functions=(), suites=())
    assert found == ["cc-rules: listed in ALLOWED but has no Node gap any more; remove the entry",
                     "cc-gone: listed in ALLOWED but has no conformance cases; remove the entry"]


BUDGET_FIXTURE = {"name": "b", "steps": [{"call": "load"}, {"call": "check"}]}
PY_FNS = "#[pyfunction]\npub fn budget_period_of() {}\n/// doc\n#[pyfunction]\npub fn budget_forecast_of() {}\n"
NODE_FNS = "#[napi]\npub fn budget_period_of() {}\n"
SUITES = (("cc-rules", "budget", cp._ops_rules),)
FUNCTIONS = (("cc-rules", "py.rs", "budget_", "node.rs"),)


def _suite_tree(tmp: Path, *, py=True, node=True, rust=True, dispatch=("load", "check")) -> Path:
    tree = _tree(tmp)
    files = {"crates/cc-rules/tests/budget/B01.json": json.dumps(BUDGET_FIXTURE)}
    if rust:
        files["crates/cc-rules/tests/budget.rs"] = 'let dir = root.join("tests").join("budget");\n'
    if py:
        files["python/tests/test_budget_core.py"] = 'F = ROOT / "crates" / "cc-rules" / "tests" / "budget"\n'
    if node:
        files["sdk/nodejs/test/budget-conformance.test.js"] = "path.join(R, 'crates', 'cc-rules', 'tests', 'budget')\n"
    run = tree / "crates/cc-rules/tests/conformance/run.mjs"
    run.write_text(run.read_text(encoding="utf-8") + "".join(f"case '{op}': break\n" for op in dispatch), encoding="utf-8")
    for rel, text in files.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(text, encoding="utf-8")
    return tree


def test_a_fixture_suite_runs_on_every_host(tmp_path):
    assert cp.problems(_suite_tree(tmp_path), allowed={}, bindings=BINDINGS, functions=(), suites=SUITES) == ([], [])


def test_a_fixture_suite_without_a_host_run_fails(tmp_path):
    found, _ = cp.problems(_suite_tree(tmp_path, py=False, node=False, rust=False), allowed={}, bindings=BINDINGS,
                           functions=(), suites=SUITES)
    assert found == ["cc-rules: no Rust run of crates/cc-rules/tests/budget under crates/cc-rules/tests/",
                     "cc-rules: no Python run of crates/cc-rules/tests/budget under python/tests/",
                     "cc-rules: no Node run of crates/cc-rules/tests/budget under sdk/nodejs/test/ (ops: check, load)"]


def test_a_fixture_op_the_node_runner_does_not_dispatch_fails(tmp_path):
    found, _ = cp.problems(_suite_tree(tmp_path, dispatch=("load",)), allowed={"cc-rules": "hides nothing here"},
                           bindings=BINDINGS, functions=(), suites=SUITES)
    # ALLOWED never hides a suite gap
    assert "cc-rules: the Node runner does not dispatch budget op(s) check" in found


def test_a_binding_function_missing_on_node_fails(tmp_path):
    tree = _tree(tmp_path)
    (tree / "py.rs").write_text(PY_BINDING + PY_FNS, encoding="utf-8")
    node = tree / "node.rs"
    node.write_text(node.read_text(encoding="utf-8") + NODE_FNS, encoding="utf-8")
    found, _ = cp.problems(tree, allowed={}, bindings=BINDINGS, functions=FUNCTIONS, suites=())
    assert found == ["cc-rules: Node node.rs lacks Python function(s) budget_forecast_of"]


def test_the_budget_book_is_in_the_tables():
    assert any(b[2] == "PyBudgetBook" and b[4] == "NodeBudgetBook" for b in cp.BINDINGS)
    assert ("cc-rules", "budget") in {(c, s) for c, s, _ in cp.SUITES}
    assert any(f[2] == "budget_" for f in cp.FUNCTIONS)


def test_the_catalog_gap_is_closed():
    """R2 slice 2 bound cc-catalog (contracts 1-3) in Node: no ALLOWED entry, and the repository has no catalog gap."""
    assert "cc-catalog" not in cp.ALLOWED
    assert any(b[0] == "cc-catalog" for b in cp.BINDINGS)
    found, allowed = cp.problems()
    assert [p for p in found + allowed if p.startswith("cc-catalog")] == []


def _bundle(root: Path, hash_: str, app: str, wasm: bytes) -> Path:
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text(f'<script src="/assets/index-{hash_}.js"></script>', encoding="utf-8")
    (root / "assets" / f"index-{hash_}.js").write_text(f'{app};import("./cc_wasm_bg-{hash_}.wasm")', encoding="utf-8")
    (root / "assets" / f"cc_wasm_bg-{hash_}.wasm").write_bytes(wasm)
    return root


def test_a_bundle_differing_only_in_hashes_and_wasm_bytes_matches(tmp_path):
    a = _bundle(tmp_path / "a", "AAAAaaaa", "app()", b"\0asm1")
    b = _bundle(tmp_path / "b", "BB_b-B12", "app()", b"\0asm2")
    assert cb.differences(a, b) == []


def test_a_stale_bundle_is_reported(tmp_path):
    a = _bundle(tmp_path / "a", "AAAAaaaa", "app(1)", b"\0asm")
    b = _bundle(tmp_path / "b", "BBBBbbbb", "app(2)", b"\0asm")
    assert cb.differences(a, b) == ["differs: assets/index-HASH.js"]
    (a / "assets" / "extra-CCCCcccc.css").write_text("x", encoding="utf-8")
    assert "only in the fresh build: assets/extra-HASH.css" in cb.differences(a, b)


def test_a_binding_function_with_attribute_arguments_still_counts(tmp_path):
    """`#[pyfunction(signature = ...)]` exports a function too: Node must have it."""
    tree = _tree(tmp_path)
    (tree / "py.rs").write_text(PY_BINDING + PY_FNS + "#[pyfunction(signature = (now, fail = \"open\"))]\npub fn budget_x() {}\n",
                                encoding="utf-8")
    node = tree / "node.rs"
    node.write_text(node.read_text(encoding="utf-8") + NODE_FNS + "#[napi]\npub fn budget_forecast_of() {}\n", encoding="utf-8")
    found, _ = cp.problems(tree, allowed={}, bindings=BINDINGS, functions=FUNCTIONS, suites=())
    assert found == ["cc-rules: Node node.rs lacks Python function(s) budget_x"]


def test_the_embedded_sdk_is_in_the_tables():
    assert {b[2] for b in cp.BINDINGS if b[0] == "cc-embed"} == {"PyEmbedRuntime", "PyEmbedCall", "PyEmbedTurns"}
    assert any(f[0] == "cc-embed" and f[2] == "embed_" for f in cp.FUNCTIONS)
    assert {s for c, s, _ in cp.SUITES if c == "cc-embed"} == {"conformance/bundle", "conformance/ingest", "conformance/lease", "conformance/tool_execute",
                                                                         "conformance/conversation", "runtime"}
    assert ("cc-identity", "conformance/runtime") in {(c, s) for c, s, _ in cp.SUITES}


def test_a_crate_with_only_suites_still_has_its_bindings_checked(tmp_path):
    tree = _tree(tmp_path)
    (tree / "py.rs").write_text(PY_BINDING + PY_FNS, encoding="utf-8")
    functions = (("cc-budget-only", "py.rs", "budget_", "node.rs"),)
    found, _ = cp.problems(tree, allowed={}, bindings=(), functions=functions,
                           suites=(("cc-budget-only", "x", cp._ops_rules),))
    assert any(p.startswith("cc-budget-only: Node node.rs lacks Python function(s)") for p in found)
