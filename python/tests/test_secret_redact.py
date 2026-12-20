"""Secrets must never be persisted: not in cc_content, not in the debug log.

Seen in practice: an OAuth token printed by one tool call was stored 1,080
times, because Claude Code resends the whole conversation every turn and each
resend was stored again in full.
"""
from context_compiler.secret_redact import redact_secrets

# Built by concatenation so this file holds no literal token.
ANTHROPIC = "sk-" + "ant-" + "oat01-" + "Wq6SdvJuRvulqXiil2cW" * 4
OPENAI = "sk-" + "proj-" + "abcDEF123456" * 4
AWS = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
GITHUB = "gh" + "p_" + "a1B2c3D4e5" * 4


def test_known_token_formats_are_redacted():
    for secret in (ANTHROPIC, OPENAI, AWS, GITHUB):
        out = redact_secrets(f"value={secret} end")
        assert secret not in out
        assert out.startswith("value=[REDACTED") and out.endswith(" end")


def test_auth_headers_are_redacted_whatever_the_token():
    text = "HEADERS: {'Authorization': 'Bearer abc.def.ghi-opaque', 'x-api-key': 'k-123456789'}"
    out = redact_secrets(text)
    assert "abc.def.ghi-opaque" not in out
    assert "k-123456789" not in out
    assert "'Authorization'" in out  # the key name stays, only the value goes


def test_plain_text_is_untouched():
    text = "Ask the sk team about the bearer bonds. Authorization is required."
    assert redact_secrets(text) == text
    assert redact_secrets("") == ""


def test_postgres_sink_redacts_before_storing():
    from context_compiler.metrics.postgres import PostgresSink

    captured = {}

    class _Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def executemany(self, sql, rows): captured.update(list(rows)[0])

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return _Cur()
        def commit(self): pass

    class _Pool:
        def connection(self): return _Conn()
        def close(self): pass

    sink = PostgresSink("postgresql://unused", pool=_Pool())
    sink.emit_content("p1", "tool", "Bash", f"token {ANTHROPIC}", f"token {ANTHROPIC}", 10, 10)
    assert sink.flush(5.0)  # writes happen on the sink's writer thread
    sink.close()
    assert ANTHROPIC not in captured["original"]
    assert ANTHROPIC not in captured["compressed"]


def _redact_without_prefilters(text):
    """The redaction as it was before the literal prefilters: every regex, always."""
    from context_compiler import secret_redact as sr
    if not text:
        return text
    for kind, rx, _ in sr._PATTERNS:
        text = rx.sub(f"[REDACTED:{kind}]", text)
    return sr._HEADER.sub(lambda m: m.group(1) + "[REDACTED:auth]", text)


def test_prefilters_never_change_the_result():
    samples = [
        "", "plain text", "through the right gh_ path", f"value={ANTHROPIC} end", f"k={OPENAI}",
        f"{AWS} and {GITHUB}", "HEADERS: {'Authorization': 'Bearer abc.def.ghi-opaque'}",
        "AUTHORIZATION: basic zzz", "X-Api-Key: k-123456789", "proxy-authorization=abc",
        "Ünïcode Authorization: Bearer tok3n", "\u212a header x-api-\u212aey: v",  # Kelvin sign K
        "sk-short", "AKIA too short", "ghp_short",
    ]
    for s in samples:
        assert redact_secrets(s) == _redact_without_prefilters(s), s
