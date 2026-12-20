import json

from context_compiler._core import prompt_score_rules


def test_rules_return_both_dimensions_and_clarity_findings():
    para = "Always run the full test suite before committing any change to the repository."
    out = json.loads(prompt_score_rules("domain", f"{para}\n\n{para}", "", "system", 1_000_000, 1))
    dims = {d["dimension"]: d for d in out["dimensions"]}
    assert set(dims) == {"cost_cache", "compressibility"}
    assert dims["cost_cache"]["score"] == 90
    assert out["clarity_findings"][0]["kind"] == "duplicate"
