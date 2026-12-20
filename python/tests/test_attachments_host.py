"""attachments.AttachmentHost: which path is which API, the key file, the account scope, the switch."""
from context_compiler.attachments import AttachmentHost, api_of, is_upload, upstream_provider


def test_paths_and_providers_are_routed():
    assert api_of("/v1/messages") == ("anthropic", "anthropic")
    assert api_of("/v1/messages/count_tokens") is None
    assert api_of("/v1/chat/completions?x=1") == ("openai", "openai")
    assert api_of("/v1/responses") == ("openai", "openai")
    assert is_upload("/v1/files") and not is_upload("/v1/files/file_1")
    assert upstream_provider("https://api.anthropic.com") == "anthropic"
    assert upstream_provider("https://api.openai.com") == "openai"


def test_the_host_creates_its_key_file_once_and_can_be_switched_off(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_ATTACH_KEY_PATH", str(tmp_path / "attach.key"))
    h1, h2 = AttachmentHost.from_env(), AttachmentHost.from_env()
    assert h1 is not None and (tmp_path / "attach.key").exists()
    assert h1.account({"x-api-key": "k"}, "anthropic") == h2.account({"X-Api-Key": "k"}, "anthropic")
    assert h1.account({}, "anthropic") == ""
    monkeypatch.setenv("CC_PROXY_ATTACHMENTS", "0")
    assert AttachmentHost.from_env() is None


def test_a_panic_report_with_a_null_summary_is_tolerated(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    monkeypatch.setenv("CC_ATTACH_KEY_PATH", str(tmp_path / "attach.key"))
    h = AttachmentHost.from_env()

    class Panicking:
        def observe_request(self, *a):
            return json.dumps({"error": "panic", "summary": None, "rows": []})

        def observe_upload(self, *a):
            return json.dumps({"error": "panic", "summary": None, "rows": [{"event": "upload"}]})

        def account_scope(self, *a):
            return "acct"

    h.observer = Panicking()
    trace = SimpleNamespace(request_id="r1", run_id=None, usage_detail={}, attachment_rows=[])
    assert h.request(trace, "/v1/messages", b"{}", "m", {"x-api-key": "k"})["error"] == "panic"
    assert trace.attachment_rows == [] and trace.usage_detail == {}
    assert h.upload(trace, "/v1/files", {}, b"", b"", 200, "anthropic")["error"] == "panic"
    assert len(trace.attachment_rows) == 1 and trace.usage_detail["attachments"]["decision"] == ""


def test_the_suite_never_touches_the_home_directory_key():
    from pathlib import Path
    from context_compiler.attachments import default_key_path
    p = default_key_path()
    assert p.name == "attach.key" and Path.home() / ".context-compiler" not in p.parents
