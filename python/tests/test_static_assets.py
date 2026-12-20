"""The dashboard's /assets: content-hashed bundle files carry a year-long immutable Cache-Control and are gzip-compressed once per
file version for a browser that accepts it; everything else about the answer (type, body, 404) is unchanged. JSON answers of the
app are compressed too, the live stream is not."""
from __future__ import annotations

import gzip

import pytest

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard.static_assets import HashedAssets, IMMUTABLE  # noqa: E402

JS = ("export const x = 'a long enough bundle body';\n" * 200).encode()


@pytest.fixture()
def client(tmp_path):
    (tmp_path / "index-abc12345.js").write_bytes(JS)
    (tmp_path / "tiny-abc12345.js").write_bytes(b"x=1")
    (tmp_path / "pic-abc12345.png").write_bytes(b"\x89PNG" + b"\0" * 4000)
    app = FastAPI()
    app.mount("/assets", HashedAssets(directory=str(tmp_path)), name="assets")
    return TestClient(app)


def test_hashed_asset_is_immutable_and_gzip_when_accepted(client):
    r = client.get("/assets/index-abc12345.js", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == IMMUTABLE and "immutable" in IMMUTABLE
    assert r.headers["content-encoding"] == "gzip" and r.headers["vary"] == "Accept-Encoding"
    assert int(r.headers["content-length"]) < len(JS) // 4
    assert r.content == JS  # the client decodes it: the bytes are the file's


def test_without_accept_encoding_the_file_is_sent_as_is(client):
    r = client.get("/assets/index-abc12345.js", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in r.headers and r.headers["cache-control"] == IMMUTABLE
    assert r.headers["vary"] == "Accept-Encoding"
    assert r.content == JS


def test_tiny_files_and_images_are_not_compressed(client):
    for name in ("tiny-abc12345.js", "pic-abc12345.png"):
        r = client.get("/assets/" + name, headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200 and "content-encoding" not in r.headers


def test_a_missing_file_is_still_404_and_not_cached(client):
    r = client.get("/assets/nope-abc12345.js", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 404 and "immutable" not in r.headers.get("cache-control", "")


def test_compressed_copy_is_made_once_per_file_version(client):
    app_mount = next(r for r in client.app.routes if getattr(r, "name", None) == "assets").app
    client.get("/assets/index-abc12345.js", headers={"Accept-Encoding": "gzip"})
    client.get("/assets/index-abc12345.js", headers={"Accept-Encoding": "gzip"})
    assert len(app_mount._gz) == 1
    body = next(iter(app_mount._gz.values()))
    assert gzip.decompress(body) == JS
