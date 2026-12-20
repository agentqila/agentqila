"""Regenerate dashboard/src/components/ds/widgets/fixtures/curated.json from the Rust core (the authority for the curated dashboards):

    python dashboard/scripts/gen-widget-fixture.py          (needs the built core: python/dev_build_core.py)

defaultDashboards.test.js reads that file, so a change to the curated dashboards in crates/cc-observe/src/widgets.rs shows up as a
failing parity test until the fixture is regenerated and the frontend still covers every Classic element.
python/tests/test_widget_fixture_fresh.py fails when the checked-in file is older than the core."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))
from context_compiler import _core  # noqa: E402


def snapshot() -> dict:
    load = lambda v: json.loads(v) if isinstance(v, str) else v  # noqa: E731
    schema = load(_core.widget_schema())
    return {"curated": load(_core.curated_dashboards()),
            "panels": schema["panels"], "windows": schema["windows"], "pages": schema["pages"]}


if __name__ == "__main__":
    out = ROOT / "dashboard" / "src" / "components" / "ds" / "widgets" / "fixtures" / "curated.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(snapshot(), indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print("wrote", out)
