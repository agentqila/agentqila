"""`context_compiler.auto` is deprecated in favour of `import context_compiler.autowire` (ten-minute setup, Task 2.3): importing it
warns once, with the new line, in a category Python shows by default, and it still works as before."""
from __future__ import annotations

import os
import subprocess
import sys

LINE = "import context_compiler.autowire"


def _child(code: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300, env=env)


def test_importing_auto_warns_once_with_the_autowire_line_and_still_works():
    """In a child process: importing `auto` here would patch THIS process's provider clients for every later test."""
    code = ("import warnings, importlib\n"
            "with warnings.catch_warnings(record=True) as rec:\n"
            "    warnings.simplefilter('always')\n"
            "    import context_compiler.auto as a\n"
            "    importlib.reload(a)\n"
            "w = [x for x in rec if 'autowire' in str(x.message)]\n"
            "print(len(w), w[0].category.__name__, 'import context_compiler.autowire' in str(w[0].message), 'patched', a._patched)")
    p = _child(code)
    assert p.returncode == 0, p.stderr[-400:]
    assert p.stdout.strip().splitlines()[-1] == "1 FutureWarning True patched True"  # once, even across a reload; still patches


def test_autowire_itself_does_not_warn():
    p = _child("import warnings\nwarnings.simplefilter('error')\nimport context_compiler.autowire\nprint('ok')")
    assert p.returncode == 0 and "ok" in p.stdout, p.stderr[-400:]
