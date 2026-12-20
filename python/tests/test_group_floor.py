"""privacy_stage.floor_rows: thin wrapper over the Rust group floor (no DB)."""
from context_compiler import _core, privacy_stage


def _row(key, people, cost, parent=None):
    return {"key": key, "people": people, "values": {"cost": cost}, "parent": parent}


def test_wrapper_returns_rust_result():
    rows = [_row("a", 50, 100.0), _row("b", 30, 50.0), _row("c", 4, 4.0), _row("d", 3, 3.0)]
    out = privacy_stage.floor_rows(rows, 10)
    assert out["suppressed_all"] is False
    assert [r["key"] for r in out["rows"]] == ["a", "b"]
    assert out["rows"][0]["values"]["cost"] == 107.0


def test_small_workspace_shows_nothing():
    out = privacy_stage.floor_rows([_row("solo", 1, 5.0), _row("pair", 2, 5.0)], 10)
    assert out["rows"] == [] and out["suppressed_all"] is True


def test_fails_closed_and_counts(monkeypatch):
    before = privacy_stage.status()["floor_failures"]

    def boom(_):
        raise RuntimeError("binding gone")

    monkeypatch.setattr(_core, "privacy_group_floor", boom)
    assert privacy_stage.floor_rows([_row("a", 50, 1.0)], 10)["suppressed_all"] is True
    assert privacy_stage.status()["floor_failures"] == before + 1


def test_bad_output_fails_closed(monkeypatch):
    monkeypatch.setattr(_core, "privacy_group_floor", lambda _: "not json")
    assert privacy_stage.floor_rows([_row("a", 50, 1.0)], 10)["suppressed_all"] is True


def test_real_binding_garbage_json_is_an_error():
    import pytest
    with pytest.raises(Exception):
        _core.privacy_group_floor("{not json")


def test_real_binding_overflow_and_nonfinite_sums():
    big = 4294967295
    out = privacy_stage.floor_rows([_row("a", big, 1.0), _row("a", big, 1.0), _row("b", big, 1.0)], 10)
    assert out["suppressed_all"] is False and out["rows"]
    out = privacy_stage.floor_rows([_row("a", 50, 1e308), _row("a", 50, 1e308), _row("b", 50, 1.0)], 10)
    assert out == {"rows": [], "suppressed_all": True, "hidden_keys": [], "folded_into": {}}


def test_garbage_row_shape_fails_closed_on_the_real_binding():
    before = privacy_stage.status()["floor_failures"]
    out = privacy_stage.floor_rows([{"key": 5, "people": "x"}], 10)
    assert out["suppressed_all"] is True and out["rows"] == []
    assert privacy_stage.status()["floor_failures"] == before + 1


def test_interrupts_are_not_swallowed(monkeypatch):
    import pytest

    def stop(_):
        raise KeyboardInterrupt()

    monkeypatch.setattr(_core, "privacy_group_floor", stop)
    with pytest.raises(KeyboardInterrupt):
        privacy_stage.floor_rows([_row("a", 50, 1.0)], 10)


def test_base_exception_panic_style_fails_closed(monkeypatch):
    class Panic(BaseException):
        pass

    def boom(_):
        raise Panic()

    monkeypatch.setattr(_core, "privacy_group_floor", boom)
    assert privacy_stage.floor_rows([_row("a", 50, 1.0)], 10)["suppressed_all"] is True
