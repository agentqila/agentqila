"""Build a frozen regression corpus of up to 20 linked pages per original site."""
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
DEST = ROOT / "extended"
REGIONS = {"python_control": 'div[role="main"]', "rust_ownership": "main",
           "mdn_table": "main", "rfc9110": "body", "wikipedia_earth": "main"}

def candidates():
    pages = []
    for source in json.loads((ROOT / "sources.json").read_text(encoding="utf8")):
        soup = BeautifulSoup((ROOT / "data" / f'{source["name"]}.html').read_bytes(), "html.parser")
        origin = urlsplit(source["final_url"])
        seen = {source["final_url"]}
        selected = []
        def links():
            yield from ((link, source["final_url"]) for link in soup.select("a[href]"))
            for path in sorted((DEST / "data").glob(f'{source["name"]}_*.html')):
                previous = json.loads((DEST / "sources.json").read_text(encoding="utf8"))
                base = next(e.get("final_url", e["url"]) for e in previous if e["name"] == path.stem)
                yield from ((link, base) for link in BeautifulSoup(path.read_bytes(), "html.parser").select("a[href]"))
        for link, base in links():
            url = urlsplit(urljoin(base, link["href"]))
            if url.netloc != origin.netloc or url.scheme != "https" or url.query:
                continue
            path = url.path
            if source["name"] == "rfc9110" and re.fullmatch(r"/info/rfc\d+", path):
                path = path.replace("/info/", "/rfc/") + ".html"
            if source["name"] == "wikipedia_earth":
                allowed = path.startswith("/wiki/") and ":" not in path and not path.endswith("Main_Page")
            elif source["name"] == "mdn_table":
                allowed = path.startswith("/en-US/docs/Web/")
            elif source["name"] == "rfc9110":
                allowed = bool(re.fullmatch(r"/rfc/rfc\d+\.html", path))
            else:
                allowed = path.endswith(".html") and (path.startswith("/3/") if source["name"] == "python_control" else "/book/" in path)
            clean = urlunsplit((url.scheme, url.netloc, path, "", ""))
            if allowed and clean not in seen:
                seen.add(clean)
                selected.append({"name": f'{source["name"]}_{len(selected):02d}', "url": clean,
                                 "reference_region": REGIONS[source["name"]], "site_family": source["name"]})
            if len(selected) == 20:
                break
        pages.extend(selected)
    return pages

def fetch(entry):
    try:
        manifest_path = DEST / "sources.json"
        if manifest_path.exists():
            for previous in json.loads(manifest_path.read_text(encoding="utf8")):
                if previous["name"] == entry["name"] and previous["url"] == entry["url"] and "error" not in previous:
                    return previous
        request = Request(entry["url"], headers={"User-Agent": "ContextCompilerBenchmark/0.1 (HTML extraction evaluation)"})
        with urlopen(request, timeout=30) as response:
            body = response.read(10 * 1024 * 1024 + 1)
            if len(body) > 10 * 1024 * 1024:
                raise ValueError("Page exceeds benchmark download limit")
            body.decode("utf8")
            entry.update(final_url=response.url, fetched_at=datetime.now(timezone.utc).isoformat(),
                         sha256=hashlib.sha256(body).hexdigest(), bytes=len(body))
        (DEST / "data" / f'{entry["name"]}.html').write_bytes(body)
    except Exception as exc:
        entry["error"] = str(exc)
    print(entry["name"], entry.get("error", entry.get("bytes")), flush=True)
    return entry

if __name__ == "__main__":
    (DEST / "data").mkdir(parents=True, exist_ok=True)
    (DEST / "outputs").mkdir(exist_ok=True)
    (DEST / ".gitignore").write_text("/data/\n/outputs/\n", encoding="utf8")
    with ThreadPoolExecutor(max_workers=4) as pool:
        entries = list(pool.map(fetch, candidates()))
    (DEST / "sources.json").write_text(json.dumps(entries, indent=2) + "\n", encoding="utf8")
    print(f'{sum("error" not in e for e in entries)}/{len(entries)} pages fetched')
