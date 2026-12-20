"""The built dashboard's /assets: content-hashed files served with a year-long immutable Cache-Control and gzip.

Vite names every bundle file after its content (`index-p91lousA.js`), so a changed file always has a new URL and an
unchanged one may be cached for good: a returning visit fetches nothing but index.html (which stays no-cache). The text
bundles and the WebAssembly module compress to a quarter of their size; the compressed bytes are made once per file
version and kept in memory (a few MB), so a request costs a dictionary lookup, not a compression."""
from __future__ import annotations

import gzip
from pathlib import Path

from starlette.responses import Response
from starlette.staticfiles import StaticFiles

COMPRESSIBLE = {".js", ".mjs", ".css", ".wasm", ".json", ".svg", ".map", ".html", ".txt"}
IMMUTABLE = "public, max-age=31536000, immutable"
MIN_BYTES = 1024            # below this the header costs more than it saves
MAX_CACHED_BYTES = 64 << 20  # the in-memory compressed copies; the oldest go first beyond this


class HashedAssets(StaticFiles):
    """StaticFiles for a directory of content-hashed build output."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._gz: dict = {}   # (path, mtime_ns, size) -> compressed bytes
        self._gz_bytes = 0

    def _compressed(self, full_path: str, st) -> bytes:
        key = (full_path, st.st_mtime_ns, st.st_size)
        hit = self._gz.get(key)
        if hit is not None:
            return hit
        data = gzip.compress(Path(full_path).read_bytes(), compresslevel=6, mtime=0)
        while self._gz and self._gz_bytes + len(data) > MAX_CACHED_BYTES:
            old = next(iter(self._gz))
            self._gz_bytes -= len(self._gz.pop(old))
        self._gz[key] = data
        self._gz_bytes += len(data)
        return data

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code not in (200, 304):
            return response
        response.headers["Cache-Control"] = IMMUTABLE
        if response.status_code != 200 or scope.get("method") != "GET":
            return response
        full_path = getattr(response, "path", None)
        stat = getattr(response, "stat_result", None)
        if not full_path or stat is None or Path(full_path).suffix.lower() not in COMPRESSIBLE or stat.st_size < MIN_BYTES:
            return response
        response.headers["Vary"] = "Accept-Encoding"
        accepted = ""
        for k, v in scope.get("headers", ()):
            if k == b"accept-encoding":
                accepted = v.decode("latin-1").lower()
                break
        if "gzip" not in accepted:
            return response
        body = self._compressed(full_path, stat)
        headers = {k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "content-encoding")}
        headers["Content-Encoding"] = "gzip"
        return Response(body, status_code=200, headers=headers, media_type=response.media_type)
