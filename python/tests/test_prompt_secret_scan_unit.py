"""Task 8b review fixes without a database: the access audit's path redaction (`access._redacted_path`), the override
warning in the docs and the Settings text, and the params scan naming the user's own field."""
from __future__ import annotations

from pathlib import Path

import pytest

from context_compiler.dashboard import access

AWS = "AK" + "IAQWERTYUIOPASDFGH"
KEY_LABEL = "sk-" + "abcdefghij0123456789ab"
ROOT = Path(__file__).resolve().parents[2]


def test_redacted_path_hides_only_flagged_segments():
    assert access._redacted_path(f"/api/prompts/greeter/labels/{KEY_LABEL}") == "/api/prompts/greeter/labels/[REDACTED_SECRET]"
    assert access._redacted_path(f"/api/x/{AWS}/y") == "/api/x/[REDACTED_SECRET]/y"


@pytest.mark.parametrize("path", [
    "/api/runs/123e4567-e89b-12d3-a456-426614174000",
    "/api/prompts/greeter/versions/e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "/api/assets/asset_4d651be57242bba6/grants",
    "/api/w/ws_default/catalogs/cat_finance/namespaces/ns_a9e709e6bf1f22f0",
    "/api/blobs/QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0NTY3ODk",  # a long base64-alphabet id that decodes to no key
    "/api/prompts/greeter/labels/production",
    "/",
])
def test_redacted_path_keeps_ordinary_ids(path):
    assert access._redacted_path(path) == path


def test_redacted_path_with_an_old_core_is_the_path(monkeypatch):
    from context_compiler import _core
    monkeypatch.delattr(_core, "safety_secret_findings", raising=False)
    assert access._redacted_path(f"/api/x/{AWS}") == f"/api/x/{AWS}"


WARNING_WORDS = ("stored", "resolve", "x-aq-prompt")


def test_the_docs_say_the_override_stores_the_key():
    doc = (ROOT / "docs" / "prompt-registry.md").read_text(encoding="utf-8").lower()
    i = doc.index("**override.**")
    section = doc[i:i + 1200]
    assert all(w in section for w in WARNING_WORDS), section
    assert "never hold" in section
    for gap in ("known gaps", "passphrases", "three or more lines", "confusable"):
        assert gap in doc, gap


def test_the_setting_text_says_the_override_stores_the_key():
    from context_compiler import config_overview, instance_settings
    label = instance_settings.defs()["CC_PROMPT_SECRET_SCAN_OVERRIDE"]["label"].lower()
    assert all(w in label for w in WARNING_WORDS), label
    row = [r for r in config_overview.__dict__.values() if isinstance(r, (list, tuple))
           for r in r if isinstance(r, tuple) and r and r[0] == "CC_PROMPT_SECRET_SCAN_OVERRIDE"]
    assert row and "stored" in row[0][1].lower()


FALSE_POSITIVES = [
    "Request id 123e4567-e89b-12d3-a456-426614174000 was retried.",
    "sha256: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "Set your key like sk-xxxxxxxxxxxxxxxxxxxxxxxx in the docs example.",
    "Use sk-... or sk-your-key-here as the placeholder.",
    "Authorization: Bearer <your-token>",
    "token: eyJ.placeholder.jwt and password: \"{{pw}}\"",
    "Explain our password policy: passwords need 12 characters.",
]


@pytest.mark.parametrize("text", FALSE_POSITIVES)
def test_false_positive_corpus_is_not_flagged(text):
    from context_compiler import prompt_registry
    assert prompt_registry.secret_findings(text) == []
