"""Static scan: every SQL statement that READS cc_cbe_evaluations must AND in the shared predicate
(`eval_scope.REAL_EVAL_SQL`), the one place that keeps test fixtures and the quality harness (agent_id 'qa-harness-*')
out of production aggregates. A new reader that forgets it fails the build."""
from __future__ import annotations

import ast
import re
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "context_compiler"
READ = re.compile(r"\b(FROM|JOIN)\s+cc_cbe_evaluations\b", re.I)
#: Files that only define or document the predicate.
#: content_backfill.py rewrites stored text under the protection mode: it must visit EVERY row (a harness row's text is
#: protected like any other; skipping it would leave unprotected text behind), so it is not an aggregate reader.
SKIP = {"eval_scope.py", "content_backfill.py"}


def readers_without_predicate(source: str, name: str = "<src>") -> tuple:
    """(number of reading statements found, [where] those missing REAL_EVAL_SQL). A statement is the maximal chain of
    string concatenations (`"..." + REAL_EVAL_SQL + "..."`) or the f-string that holds the read."""
    tree = ast.parse(source)
    parent = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    found, bad, seen = 0, [], set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str) and READ.search(node.value)):
            continue
        if isinstance(parent.get(node), ast.Expr):
            continue  # a docstring or comment-like string statement
        top = node
        while isinstance(parent.get(top), (ast.BinOp, ast.JoinedStr)) and not (
                isinstance(parent[top], ast.BinOp) and not isinstance(parent[top].op, ast.Add)):
            top = parent[top]
        if id(top) in seen:
            continue
        seen.add(id(top))
        # one predicate per read: a statement that reads the table twice (two CTEs) needs it twice
        reads = sum(len(READ.findall(n.value)) for n in ast.walk(top) if isinstance(n, ast.Constant) and isinstance(n.value, str))
        preds = sum(1 for n in ast.walk(top) if isinstance(n, ast.Name) and n.id == "REAL_EVAL_SQL")
        found += reads
        if preds < reads:
            bad.append(f"{name}:{node.lineno}")
    return found, bad


def test_scanner_catches_a_reader_without_the_predicate():
    ok = 'Q = "SELECT AVG(overall_score) FROM cc_cbe_evaluations WHERE x = 1 AND " + REAL_EVAL_SQL + " GROUP BY 1"'
    assert readers_without_predicate(ok) == (1, [])
    bad = 'Q = "SELECT AVG(overall_score) FROM cc_cbe_evaluations WHERE x = 1"'
    assert readers_without_predicate(bad)[1] == ["<src>:1"]
    joined = 'Q = "SELECT 1 FROM a JOIN cc_cbe_evaluations e ON 1=1 WHERE " + REAL_EVAL_SQL'
    assert readers_without_predicate(joined) == (1, [])
    assert readers_without_predicate('def f():\n    """Reads FROM cc_cbe_evaluations."""\n') == (0, [])
    writer = 'Q = "INSERT INTO cc_cbe_evaluations (a) VALUES (1)"'
    assert readers_without_predicate(writer) == (0, [])


def test_every_reader_of_cc_cbe_evaluations_uses_the_shared_predicate():
    total, missing = 0, []
    for path in sorted(PKG.rglob("*.py")):
        if path.name in SKIP:
            continue
        n, bad = readers_without_predicate(path.read_text(encoding="utf-8"), str(path.relative_to(PKG)))
        total += n
        missing += bad
    assert total >= 9, f"the scan found only {total} readers: the scanner is broken or the readers moved"
    assert not missing, f"readers of cc_cbe_evaluations without REAL_EVAL_SQL: {missing}"


def test_predicate_excludes_the_harness_prefix_and_out_of_range_scores():
    from context_compiler.eval_scope import REAL_EVAL_SQL
    assert "qa-harness-" in REAL_EVAL_SQL and "test-agent-" in REAL_EVAL_SQL and "overall_score, 0) <= 1" in REAL_EVAL_SQL
