"""The proxy observes attachments (fake upstream): one ledger row per occurrence and per upload, content-free."""
import base64
import http.client
import json
import struct

import pytest

import proxy_session
from proxy_session import Sink, load_proxy, start
from context_compiler.trace import TraceWriter


class AttSink(Sink):
    def __init__(self):
        super().__init__()
        self.attachments = []

    def emit_attachment_events(self, rows):
        self.attachments.extend(rows)


def png(w, h):
    return b"\x89PNG\r\n\x1a\n\0\0\0\x0dIHDR" + struct.pack(">II", w, h) + bytes([8, 2, 0, 0, 0, 0, 0, 0, 0])


def b64(raw):
    return base64.b64encode(raw).decode()


@pytest.fixture
def live(monkeypatch):
    proxy = load_proxy("cc_proxy_attachments_test")
    sink = AttSink()
    s = start(proxy, monkeypatch, TraceWriter(sink))
    s.sink = sink
    yield s
    s.close()


def _messages(*blocks, model="claude-opus-4-6"):
    return {"model": model, "max_tokens": 10, "messages": [{"role": "user", "content": [
        {"type": "text", "text": "look"}, *blocks]}]}


def test_images_and_documents_are_recorded_without_content(live):
    data = b64(png(1920, 1080))
    status, _ = live.post(_messages(
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
        {"type": "document", "title": "Payroll March", "source": {"type": "file", "file_id": "file_SECRET1"}},
        {"type": "image", "source": {"type": "url", "url": "https://intranet.example/plan.png"}}),
        headers={"x-api-key": "sk-ant-test-key"})
    assert status == 200 and live.settle(1)
    rows = live.sink.attachments
    assert [(r["block"], r["inspection"]) for r in rows] == [
        ("image", "bytes"), ("document", "reference_only"), ("image", "reference_only")]
    assert (rows[0]["est_status"], rows[0]["est_tokens"], rows[0]["width"]) == ("estimated", 1560, 1920)
    assert rows[1]["est_status"] == "unavailable" and rows[1]["est_tokens"] is None
    assert all(r["request_id"] for r in rows)
    text = json.dumps(rows) + json.dumps(live.sink.rows, default=str)
    for secret in ("Payroll", "file_SECRET1", "intranet", "sk-ant-test-key", data[:40]):
        assert secret not in text, secret
    usage = [r for r in live.sink.rows if r["component"] == "usage_record"]
    assert json.loads(usage[0]["detail"])["attachments"]["occurrences"] == 3
    # the request reached the upstream unchanged
    sent = json.loads(proxy_session.Upstream.bodies[-1])
    assert sent["messages"][0]["content"][1]["source"]["data"] == data


def test_a_text_only_request_writes_no_attachment_rows(live):
    assert live.post(_messages())[0] == 200 and live.settle(1)
    assert live.sink.attachments == []


def test_one_upload_referenced_in_twenty_requests(live, monkeypatch):
    def upstream(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        proxy_session.Upstream.bodies.append(raw)
        out = (json.dumps({"id": "file_up1", "type": "file"}) if self.path.startswith("/v1/files")
               else json.dumps(proxy_session.REPLY)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    monkeypatch.setattr(proxy_session.Upstream, "do_POST", upstream)
    body = (b"--B\r\nContent-Disposition: form-data; name=\"file\"; filename=\"Board Q3.png\"\r\n"
            b"Content-Type: image/png\r\n\r\n" + png(1000, 1000) + b"\r\n--B--\r\n")
    c = http.client.HTTPConnection(*live.addr, timeout=30)
    c.request("POST", "/v1/files", body=body, headers={"Content-Type": "multipart/form-data; boundary=B",
                                                         "x-api-key": "sk-ant-test-key", "anthropic-version": "2023-06-01"})
    assert c.getresponse().status == 200
    c.close()
    for _ in range(20):
        live.post(_messages({"type": "image", "source": {"type": "file", "file_id": "file_up1"}}),
                  headers={"x-api-key": "sk-ant-test-key"})
    assert live.settle(21, timeout=20)
    rows = live.sink.attachments
    uploads = [r for r in rows if r["event"] == "upload"]
    inclusions = [r for r in rows if r["event"] == "inclusion"]
    assert (len(uploads), len(inclusions)) == (1, 20)
    assert sum(r["repeat"] for r in inclusions) == 19
    assert {r["resolution"] for r in inclusions} == {"mapped"}
    assert {r["est_tokens"] for r in inclusions} == {1296}
    assert {r["attachment_id"] for r in rows} == {uploads[0]["attachment_id"]}
    assert "Board" not in json.dumps(rows)
    st = json.loads(live.get("/__cc_status")[1])["attachments"]
    assert st["stats"]["uploads"] == 1 and st["stats"]["inclusions"] == 20
    assert st["capabilities"]["version"] == "2026-10-17.1"


def test_switched_off_nothing_is_observed(live, monkeypatch):
    monkeypatch.setattr(live.proxy, "ATTACHMENTS", None)
    live.post(_messages({"type": "image", "source": {"type": "url", "url": "https://x/y.png"}}))
    assert live.settle(1) and live.sink.attachments == []
    assert json.loads(live.get("/__cc_status")[1])["attachments"] == {"enabled": False}


def test_openai_requests_are_observed_and_priced_by_their_model(live):
    payload = {"model": "gpt-4o", "messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64(png(512, 512))}}]}]}
    assert live.post(payload, path="/v1/chat/completions")[0] == 200 and live.settle(1)
    (row,) = live.sink.attachments
    assert (row["api"], row["block"], row["est_reason"]) == ("openai", "image_url", "method_not_implemented")


def _upload_and_delete_upstream(monkeypatch, deletes):
    def post(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        proxy_session.Upstream.bodies.append(raw)
        out = (json.dumps({"id": "file_up1", "type": "file"}) if self.path.startswith("/v1/files")
               else json.dumps(proxy_session.REPLY)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def delete(self):
        deletes.append((self.path, self.headers.get("x-api-key")))
        status = 200 if self.path.endswith("file_up1") else 404
        out = json.dumps({"id": self.path.rsplit("/", 1)[-1], "type": "file_deleted"}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    monkeypatch.setattr(proxy_session.Upstream, "do_POST", post)
    monkeypatch.setattr(proxy_session.Upstream, "do_DELETE", delete, raising=False)


def _delete(live, path):
    c = http.client.HTTPConnection(*live.addr, timeout=30)
    try:
        c.request("DELETE", path, headers={"x-api-key": "sk-ant-test-key", "anthropic-version": "2023-06-01"})
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


def test_delete_files_is_forwarded_and_drops_the_mapping(live, monkeypatch):
    deletes = []
    _upload_and_delete_upstream(monkeypatch, deletes)
    body = (b"--B\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.png\"\r\n"
            b"Content-Type: image/png\r\n\r\n" + png(1000, 1000) + b"\r\n--B--\r\n")
    c = http.client.HTTPConnection(*live.addr, timeout=30)
    c.request("POST", "/v1/files", body=body, headers={"Content-Type": "multipart/form-data; boundary=B",
                                                         "x-api-key": "sk-ant-test-key"})
    assert c.getresponse().status == 200
    c.close()
    ref = _messages({"type": "image", "source": {"type": "file", "file_id": "file_up1"}})
    live.post(ref, headers={"x-api-key": "sk-ant-test-key"})
    # an unknown id: the upstream's 404 is relayed and the mapping stays
    status, out = _delete(live, "/v1/files/file_nope")
    assert status == 404 and b"file_deleted" in out
    live.post(ref, headers={"x-api-key": "sk-ant-test-key"})
    # the real delete: forwarded unchanged (path and credential), upstream status relayed
    status, out = _delete(live, "/v1/files/file_up1")
    assert status == 200 and json.loads(out)["id"] == "file_up1"
    assert deletes == [("/v1/files/file_nope", "sk-ant-test-key"), ("/v1/files/file_up1", "sk-ant-test-key")]
    live.post(ref, headers={"x-api-key": "sk-ant-test-key"})
    assert live.settle(4, timeout=20)
    inclusions = [r for r in live.sink.attachments if r["event"] == "inclusion"]
    assert [r["resolution"] for r in inclusions] == ["mapped", "mapped", "unresolved"]


def test_openai_path_usage_is_priced_with_its_own_model(live):
    import time
    payload = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello"}]}
    assert live.post(payload, path="/v1/chat/completions")[0] == 200 and live.settle(1)
    pg = live.proxy.pg_sink
    end = time.time() + 5
    while not pg.usage and time.time() < end:
        time.sleep(0.02)
    assert pg.usage and pg.usage[0]["model"] == "gpt-4o"
