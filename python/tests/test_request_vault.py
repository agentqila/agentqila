"""The request vault through the extension (_core.RequestVault, StreamRestorer, restore_text) and the host chores
in context_compiler.vault: the key file, the opt-out, the PII types per client, PiiVault restore counts."""
import json

from context_compiler import _core

KEY = "7" * 64


def test_tokens_round_trip_and_only_this_request_restores():
    v = _core.RequestVault(KEY)
    sent = v.tokenize("mail alice@example.com and card 4111 1111 1111 1111 from 127.0.0.1")
    assert "alice@example.com" not in sent and "4111 1111 1111 1111" not in sent
    assert "127.0.0.1" in sent, "IPv4 is not a default type"
    assert v.minted() == 2
    assert v.restore(sent) == ("mail alice@example.com and card 4111 1111 1111 1111 from 127.0.0.1", 2, 0)
    other = _core.RequestVault(KEY)
    assert other.restore(sent)[0] == sent, "another request's vault restores nothing"


def test_json_restore_escapes_and_stream_matches_whole():
    v = _core.RequestVault(KEY)
    tok = v.tokenize("alice@example.com")
    raw = json.dumps({"to": tok, "body": "hi " + tok})
    out, n, _ = v.restore_json(raw)
    assert json.loads(out) == {"to": "alice@example.com", "body": "hi alice@example.com"} and n == 2
    s = v.stream(True)
    streamed = "".join(s.push(raw[i:i + 3]) for i in range(0, len(raw), 3)) + s.finish()
    assert streamed == out and s.stats() == (2, 0)


def test_restore_text_from_pairs_leaves_unknown_tokens():
    out, restored, unresolved = _core.restore_text("x EMAIL_0123456789ab y qkzrt@hbmw.ezl",
                                                   [("qkzrt@hbmw.ezl", "a@b.io")])
    assert (out, restored, unresolved) == ("x EMAIL_0123456789ab y a@b.io", 1, 1)


def test_request_vault_key_file_and_opt_out(tmp_path, monkeypatch):
    from context_compiler import vault as v
    monkeypatch.delenv("CC_VAULT_KEY", raising=False)
    monkeypatch.setenv("CC_VAULT_KEY_PATH", str(tmp_path / "vault.key"))
    key, source = v.request_vault_key()
    assert key and len(key) == 64 and (tmp_path / "vault.key").exists() and "key file" in source
    assert v.request_vault_key()[0] == key, "the same key on the next start"
    monkeypatch.setenv("CC_VAULT", "0")
    assert v.request_vault_key() == (None, "off (CC_VAULT=0)")
    monkeypatch.delenv("CC_VAULT")
    monkeypatch.setenv("CC_VAULT_KEY", "a" * 64)
    assert v.request_vault_key() == ("a" * 64, "CC_VAULT_KEY")
    assert v.vault_types_for("claude_code") == ("email", "ssn", "credit_card")
    assert "phone_us" in v.vault_types_for("generic")


def test_pii_vault_counts_undecryptable_entries_and_keeps_the_token(monkeypatch):
    from context_compiler.vault import PiiVault
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "9" * 64)
    pv = PiiVault(vault_key=KEY)
    token = pv.tokenize_fpt("email", "alice@example.com")
    pv._store["EMAIL_0123456789ab"] = "not-a-ciphertext"
    out, stats = pv.detokenize_with_stats(f"{token} and EMAIL_0123456789ab")
    assert out == "alice@example.com and EMAIL_0123456789ab"
    assert stats == {"restored": 1, "unresolved": 1, "undecryptable": 1}, "the undecryptable token is left, and counted"


def test_two_vaults_with_one_key_tokenize_the_same_text_the_same_way():
    """Determinism across requests keeps the prompt cache stable: resent history tokenizes byte-identically."""
    text = "mail alice@example.com, card 4111 1111 1111 1111 and ssn 123-45-6789"
    assert _core.RequestVault(KEY).tokenize(text) == _core.RequestVault(KEY).tokenize(text)
    assert _core.RequestVault(KEY).tokenize(text) != _core.RequestVault("8" * 64).tokenize(text)
