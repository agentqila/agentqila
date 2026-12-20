import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / 'python')):
    if p not in sys.path:
        sys.path.insert(0, p)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _embedded_hooks_start_and_end_clean():
    """The egress tripwire and the governed client constructors are process-wide: no test starts or ends with them on."""
    def _reset():
        mod = sys.modules.get('context_compiler.embedded_auto')
        if mod is not None:
            mod.reset()
    _reset()
    yield
    _reset()
