"""The fixture generator proves compression is the only difference for the COMPRESSED entries, or exits non-zero."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "goldens_to_fixtures", Path(__file__).resolve().parents[2] / "scripts" / "goldens_to_fixtures.py")
g = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(g)

REQ = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello   world"}, {"role": "tool", "content": "x" * 50}]}


def test_compression_only_yields_the_client_body():
    fwd = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello world\n"}, {"role": "tool", "content": "x~50"}]}
    assert g._strip_compiler_newline(fwd, REQ, "e19") == REQ


@pytest.mark.parametrize("fwd", [
    {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello world"}]},  # a message dropped
    {"model": "gpt-4o", "messages": REQ["messages"], "extra": 1},  # a key added
    {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello   world"}, {"role": "tool", "content": "[BLOCKED by guardrail]"}]},
    {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello   world"}, {"role": "tool", "content": {"withheld_by_content_moderation": "secret"}}]},
    {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hello world\n"}, {"role": "tool", "content": "x~50"}]},
    {"model": "gpt-4o", "messages": [{"role": "system", "content": "hello world\n"}, {"role": "tool", "content": "x~50"}]},
    {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello world\n"}, {"role": "tool", "content": "[REDACTED:aws]"}]},
    {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello world\n"}, {"role": "tool", "content": "EMAIL_ab12cd34ef56"}]},
    {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello world\n"}, {"role": "tool", "content": "[unavailable: redaction failed]"}]},
    REQ,  # compression changed nothing
])
def test_anything_but_compression_exits_non_zero(fwd):
    with pytest.raises(SystemExit):
        g._strip_compiler_newline(fwd, REQ, "e22")


def test_other_entries_keep_the_recorded_body():
    fwd = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello   world\n"}]}
    assert g._strip_compiler_newline(fwd, {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello   world"}]}, "e01") \
        == {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello   world"}]}
