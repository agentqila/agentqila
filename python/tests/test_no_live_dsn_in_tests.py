"""No test may take its database from a product DSN variable.

CC_METRICS_DSN and CC_PROXY_DSN name the database a running install uses. A test that falls back to one of them
applies the schema to, and deletes from, real data on any machine where the product is configured. Tests that need
Postgres read CC_TEST_POSTGRES_DSN (or use _scratch_pg) and skip when it is absent. Setting, deleting or popping a
product variable is fine; reading its value is not.
"""
from __future__ import annotations

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
PRODUCT_VARS = ("CC_METRICS_DSN", "CC_PROXY_DSN")

_NAMES = "|".join(PRODUCT_VARS)
# os.environ.get("X"...), os.getenv("X"...), os.environ["X"] that is not an assignment target.
_READ = re.compile(
    r"""(?:environ\.get|getenv)\(\s*["'](?:%s)["']|environ\[\s*["'](?:%s)["']\s*\](?!\s*=[^=])""" % (_NAMES, _NAMES))

# (file name, variable): a read that is not a connection source. Keep this list short and explain each entry.
ALLOWED = {
    # Source text of a child process that prints the sentinel value the test tool put in its environment.
    ("test_test_tools_round3.py", "CC_PROXY_DSN"),
}


def _offences(path: Path, text: str) -> list[str]:
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        m = _READ.search(line)
        if not m:
            continue
        if line.lstrip().startswith("assert not "):  # asserting the variable is absent connects to nothing
            continue
        var = next(v for v in PRODUCT_VARS if v in m.group(0))
        if (path.name, var) in ALLOWED:
            continue
        found.append(f"{path}:{n}: reads {var}")
    return found


def _test_files():
    for root in (HERE, REPO / "tests"):
        if root.is_dir():
            yield from (p for p in root.rglob("*.py") if p.resolve() != Path(__file__).resolve())


def test_no_test_reads_a_product_dsn_variable():
    offences = []
    for p in _test_files():
        offences += _offences(p, p.read_text(encoding="utf-8", errors="replace"))
    assert not offences, (
        "tests must get Postgres from CC_TEST_POSTGRES_DSN and skip without it, never from a product variable:\n"
        + "\n".join(offences))


def test_the_check_recognises_a_fallback_and_ignores_writes():
    name = PRODUCT_VARS[0]
    p = Path("test_x.py")
    bad = [f'DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "") or os.environ.get("{name}", "")',
           f"dsn = os.getenv('{name}')", f'dsn = os.environ["{name}"]', f'if os.environ["{name}"] == other:']
    for line in bad:
        assert _offences(p, line), line
    ok = [f'os.environ["{name}"] = dsn', f'os.environ.pop("{name}", None)', f'monkeypatch.delenv("{name}")',
          f'monkeypatch.setenv("{name}", dsn)', f'    assert not os.environ.get("{name}")']
    for line in ok:
        assert not _offences(p, line), line
