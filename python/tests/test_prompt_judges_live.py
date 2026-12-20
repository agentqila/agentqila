"""Live check against a local Ollama judge (spec §9). Skipped unless Ollama answers
at localhost:11435 within 2 s and lists the default judge model, so it never runs
in CI or on machines without the model. Select or deselect with `-m ollama`."""
import httpx
import pytest

from context_compiler.prompt_scoring.config import PromptScoringConfig
from context_compiler.prompt_scoring.judges import OllamaJudge

URL = "http://localhost:11435"
MODEL = PromptScoringConfig().judge_model


def _ollama_has_model() -> bool:
    try:
        r = httpx.get(f"{URL}/api/tags", timeout=2.0, trust_env=False)
        r.raise_for_status()
        return any(m.get("name") == MODEL or m.get("model") == MODEL for m in r.json().get("models", []))
    except Exception:
        return False


pytestmark = [
    pytest.mark.ollama,
    pytest.mark.skipif(not _ollama_has_model(), reason=f"Ollama at {URL} with {MODEL} not available"),
]


def test_questions_against_live_ollama():
    out = OllamaJudge(URL, MODEL).questions("fix it", "", timeout=120)
    assert isinstance(out, dict)
    assert isinstance(out["clarity"], int) and 0 <= out["clarity"] <= 100
    assert isinstance(out["questions"], list) and all(isinstance(q, str) for q in out["questions"])
