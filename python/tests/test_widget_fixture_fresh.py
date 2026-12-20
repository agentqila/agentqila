"""The checked-in snapshot of the curated dashboards (read by dashboard/src/components/ds/widgets/defaultDashboards.test.js) equals
what the Rust core serves now. Regenerate with `python dashboard/scripts/gen-widget-fixture.py`."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytest.importorskip("context_compiler._core")


def test_curated_fixture_is_fresh():
    spec = importlib.util.spec_from_file_location("gen_widget_fixture", ROOT / "dashboard" / "scripts" / "gen-widget-fixture.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    path = ROOT / "dashboard" / "src" / "components" / "ds" / "widgets" / "fixtures" / "curated.json"
    assert json.loads(path.read_text(encoding="utf-8")) == json.loads(json.dumps(gen.snapshot())), "curated.json is stale: run dashboard/scripts/gen-widget-fixture.py"
