"""Every snippet the Connect page can show (python/context_compiler/connect_catalogue.json) is checked here:
(a) it parses (python: ast, json: json, node: `node --check`, skipped with a reason when node is missing);
(b) the snippets that build a real Anthropic or OpenAI Python client are executed against a live proxy over a FAKE
    provider and the request is seen arriving with the right path and credential;
(c) every context_compiler import, function, keyword argument and `rt.<method>` call in a Python snippet exists with that
    signature, and every Node require of context-compiler/... names exports that exist in sdk/nodejs.
No real provider, key or token is used."""
from __future__ import annotations

import ast
import importlib
import inspect
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import proxy_session as ps
from context_compiler import connect
from context_compiler.trace import TraceWriter

SNIPPETS = connect.snippets()
PY = [s for s in SNIPPETS if s["language"] == "python"]
NODE = [s for s in SNIPPETS if s["language"] == "node"]
NODE_DIR = Path(__file__).resolve().parents[2] / "sdk" / "nodejs"
FAKE_TOKEN = "fake-workspace-token-for-ci"


def _filled(s, proxy_url="http://127.0.0.1:8760"):
    return connect.fill(s["template"], connect.placeholder_values(proxy_url))


def _ids(items):
    return [s["id"] for s in items]


# -- (a) parse ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("s", PY, ids=_ids(PY))
def test_python_snippets_parse(s):
    ast.parse(_filled(s))


@pytest.mark.parametrize("s", [x for x in SNIPPETS if x["language"] == "json"], ids=lambda s: s["id"])
def test_json_snippets_parse(s):
    json.loads(_filled(s))


@pytest.mark.parametrize("s", NODE, ids=_ids(NODE))
def test_node_snippets_parse(s, tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed on this runner; node snippets are not syntax-checked here")
    f = tmp_path / (s["id"] + ".cjs")
    f.write_text(_filled(s), encoding="utf-8")
    r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr[:400]


# -- (b) real clients against a fake provider --------------------------------------------------------------------------

OPENAI_REPLY = {"id": "c1", "object": "chat.completion", "created": 1, "model": "gpt-4o-mini",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "Done."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}


def _live(monkeypatch):
    proxy = ps.load_proxy("cc_proxy_connect_snippets")
    return ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))


@pytest.mark.parametrize("sid,path", [("anthropic_py", "/v1/messages"), ("header_anthropic_py", "/v1/messages"),
                                      ("openai_py", "/v1/chat/completions")])
def test_python_client_snippets_reach_the_fake_provider_through_the_proxy(sid, path, monkeypatch):
    lib = "openai" if sid == "openai_py" else "anthropic"
    pytest.importorskip(lib)
    s = next(x for x in SNIPPETS if x["id"] == sid)
    sess = _live(monkeypatch)
    try:
        if lib == "openai":
            ps.Upstream.next_json.append(OPENAI_REPLY)
        host, port = sess.addr
        code = connect.fill(s["template"], {**connect.placeholder_values(f"http://127.0.0.1:{port}"),
                                            "WORKSPACE_TOKEN": FAKE_TOKEN})
        ns: dict = {}
        exec(compile(code, sid, "exec"), ns)  # noqa: S102 - our own catalogue text, against a local fake
        assert ns["reply"] is not None
        assert sess.settle(1)
        reqs = [r for r in ps.Upstream.requests if r[0] == "POST"]
        assert reqs and reqs[-1][1] == path
        hdrs = {k.lower(): v for k, v in reqs[-1][2]}
        assert FAKE_TOKEN in (hdrs.get("x-api-key", "") + hdrs.get("authorization", ""))  # local mode: forwarded as sent
        if sid == "header_anthropic_py":
            ring = json.loads(sess.get("/__cc_status")[1])["recent_clients"]
            assert ring and ring[-1]["route"] == "/v1/messages"
    finally:
        sess.close()


# -- (c) every name exists, with that signature -------------------------------------------------------------------------

def _resolve(dotted, imported):
    head, *rest = dotted.split(".")
    if head not in imported:
        return None
    obj = imported[head]
    for part in rest:
        obj = getattr(obj, part)  # AttributeError here = a name the snippet uses that does not exist
    return obj


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return ".".join([node.id, *reversed(parts)])
    return None


@pytest.mark.parametrize("s", [x for x in PY if "context_compiler" in x["template"]], ids=lambda s: s["id"])
def test_context_compiler_imports_functions_and_signatures_exist(s):
    tree = ast.parse(_filled(s))
    imported: dict = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("context_compiler"):
            mod = importlib.import_module(n.module)
            for a in n.names:
                assert hasattr(mod, a.name), f"{n.module} has no {a.name}"
                imported[a.asname or a.name] = getattr(mod, a.name)
    assert imported, "the snippet imports nothing from context_compiler"
    from context_compiler.embedded import Runtime
    rt_vars = {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign)
               and isinstance(n.value, ast.Call) and _dotted(n.value.func) in ("Runtime.from_env", "Runtime")
               for t in n.targets if isinstance(t, ast.Name)}
    checked = 0
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        name = _dotted(n.func)
        if not name:
            continue
        target = None
        head = name.split(".")[0]
        if head in imported:
            target = _resolve(name, imported)
        elif head in rt_vars and "." in name:
            target = getattr(Runtime, name.split(".", 1)[1])
        if target is None or not callable(target):
            continue
        try:
            sig = inspect.signature(target)
        except (TypeError, ValueError):
            continue
        skip = 1 if (head in rt_vars and inspect.isfunction(target)) else 0  # unbound method on the class: self
        args = [None] * (len(n.args) + skip)
        kwargs = {k.arg: None for k in n.keywords if k.arg}
        sig.bind(*args, **kwargs)  # TypeError = a keyword or argument count that function does not take
        checked += 1
    assert checked >= 1, "no call of a context_compiler function was checked"


def _node_exports(rel):
    node = shutil.which("node")
    if not node:
        return None
    r = subprocess.run([node, "-e", f"console.log(JSON.stringify(Object.keys(require({json.dumps(str(NODE_DIR / rel))}))))"],
                       capture_output=True, text=True, timeout=60, cwd=str(NODE_DIR))
    assert r.returncode == 0, r.stderr[:400]
    return set(json.loads(r.stdout.strip().splitlines()[-1]))


@pytest.mark.parametrize("s", [x for x in NODE if "context-compiler/" in x["template"]], ids=lambda s: s["id"])
def test_node_context_compiler_requires_name_real_exports(s):
    if not shutil.which("node"):
        pytest.skip("node is not installed on this runner")
    exports = json.loads((NODE_DIR / "package.json").read_text(encoding="utf-8"))["exports"]
    found = 0
    for m in re.finditer(r"const \{([^}]*)\} = require\('context-compiler/([^']+)'\)", s["template"]):
        entry = exports["./" + m.group(2)]
        have = _node_exports(entry["default"])
        for name in [x.strip() for x in m.group(1).split(",") if x.strip()]:
            assert name in have, f"{m.group(2)} does not export {name}"
            found += 1
    assert found
