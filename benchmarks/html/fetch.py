"""Download public HTML snapshots; preserve bytes and record provenance."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
DEST = ROOT / "data"
PAGES = {
    "python_control": "https://docs.python.org/3/tutorial/controlflow.html",
    "rust_ownership": "https://doc.rust-lang.org/book/ch04-01-what-is-ownership.html",
    "mdn_table": "https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Elements/table",
    "rfc9110": "https://www.rfc-editor.org/rfc/rfc9110.html",
    "wikipedia_earth": "https://en.wikipedia.org/wiki/Earth",
}

def main():
    DEST.mkdir(parents=True, exist_ok=True)
    manifest = []
    for name, url in PAGES.items():
        path = DEST / f"{name}.html"
        request = Request(url, headers={"User-Agent": "ContextCompilerBenchmark/0.1 (public HTML extraction evaluation)"})
        try:
            with urlopen(request, timeout=45) as response:
                body = response.read()
                final_url = response.url
                charset = response.headers.get_content_charset() or "utf-8"
            # Keep exact downloaded bytes. All benchmark pages should be UTF-8.
            body.decode("utf-8")
            path.write_bytes(body)
            entry = {"name": name, "url": url, "final_url": final_url,
                     "fetched_at": datetime.now(timezone.utc).isoformat(),
                     "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body),
                     "charset": charset}
            manifest.append(entry)
            print(f"{name}: {len(body)} bytes", flush=True)
        except Exception as exc:
            manifest.append({"name": name, "url": url, "error": str(exc)})
            print(f"{name}: FAILED: {exc}", flush=True)
    (ROOT / "sources.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    if any("error" in entry for entry in manifest):
        raise SystemExit(1)

if __name__ == "__main__":
    main()
