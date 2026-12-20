"""One price table. cc-rules `data/prices.json` is the source (every Rust cost gate and the Node / WASM hosts read it);
cost_tracker loads it through the core. This pins every model's price with a golden copy, so a change is deliberate:
edit prices.json and python/tests/data/price_table_golden.json together."""
import json
from pathlib import Path

from context_compiler import _core, cost_tracker
from context_compiler.guard import _PRICES_JSON

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "crates" / "cc-rules" / "data" / "prices.json"
GOLDEN = Path(__file__).resolve().parent / "data" / "price_table_golden.json"


def test_the_bundle_the_core_serves_and_the_golden_are_the_same_table():
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert json.loads(BUNDLE.read_text(encoding="utf-8")) == golden
    assert json.loads(_core.price_table()) == golden


def test_every_model_keeps_its_price_and_the_table_order():
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert list(cost_tracker.MODEL_PRICING.items()) == [(k, v) for k, v in golden["models"]]  # order: fuzzy match
    assert cost_tracker.DEFAULT_PRICING == golden["default"]
    assert len(golden["models"]) == 41


def test_the_guard_and_spend_send_the_engine_the_same_table():
    from context_compiler import cache_guard, spend
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert json.loads(_PRICES_JSON) == golden
    assert json.loads(spend.prices_json()) == golden
    assert json.loads(cache_guard._prices_json()) == golden
