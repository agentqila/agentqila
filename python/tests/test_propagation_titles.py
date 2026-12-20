"""Propagation boundaries 6 and 7: run titles, turn titles and the span-start prompt preview carry no PII (Rust
cc_runs::text::title with the `pii` feature)."""
from context_compiler import runs
from context_compiler.run_timeline import turn_title


def test_titles_and_previews_redact_pii_one_way():
    msg = {"role": "user", "content": "mail alice@example.com, SSN 123-45-6789, key AKIA" + "ABCDEFGHIJKLMNOP"}
    t = runs.title_of(msg)
    assert "alice@example.com" not in t and "123-45-6789" not in t and "AKIAABCDEFGHIJKLMNOP" not in t
    assert "[EMAIL_1]" in t
    assert "alice@example.com" not in turn_title("ask alice@example.com")


def test_agent_labels_redact_pii():
    name, _ = runs.agent_label({"description": "email bob@example.org the report", "subagent_type": "general"})
    assert "bob@example.org" not in name
