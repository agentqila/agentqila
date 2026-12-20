"""The committed dashboard bundle (python/context_compiler/dashboard/static) matches a fresh build of dashboard/.

Usage (CI, after `npm ci` and the WASM build in dashboard/):
    (cd dashboard && npx vite build --outDir "$RUNNER_TEMP/bundle" --emptyOutDir)
    python scripts/check_dashboard_bundle.py "$RUNNER_TEMP/bundle"     # exit 0 when they match, 1 and a report otherwise

What is compared: every file, with Vite's content hashes in file names and references (`name-XXXXXXXX.ext`) replaced
by a placeholder, except the bytes of the `.wasm` file(s), which only have to exist on both sides. The Vite build is
byte-for-byte reproducible across machines (same package-lock, same WASM in), but the WASM is not: rustc embeds the
builder's absolute Cargo registry paths (the committed one carries `C:\\Users\\...\\.cargo\\registry\\...`) and its own
commit hash in panic locations, so any other machine's WASM differs, and with it every content hash that depends on
it. The check therefore catches a stale or hand-edited JS/CSS/HTML bundle, not a stale WASM build (the Rust side of
the WASM is covered by the cc-wasm and dashboard rule tests). Standard library only."""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMITTED = ROOT / "python" / "context_compiler" / "dashboard" / "static"
#: Vite's default asset names: `[name]-[hash].[ext]`, an 8-character base64url hash.
HASHED = re.compile(r"(?P<name>[A-Za-z0-9_.]+)-[A-Za-z0-9_-]{8}\.(?P<ext>js|css|wasm|svg|png|woff2?)\b")


def _norm_name(rel: str) -> str:
    return HASHED.sub(lambda m: f"{m['name']}-HASH.{m['ext']}", rel)


def snapshot(root: Path) -> dict:
    """{normalized relative path: sorted normalized bodies} (Vite can emit two chunks with one name, e.g. the WASM
    glue and its re-export, told apart only by hash); a WASM body is b"<wasm>"."""
    out: dict = {}
    for p in sorted(q for q in root.rglob("*") if q.is_file()):
        key = _norm_name(p.relative_to(root).as_posix())
        if p.suffix == ".wasm":
            body = b"<wasm>"
        else:
            body = HASHED.sub(lambda m: f"{m['name']}-HASH.{m['ext']}", p.read_text(encoding="utf-8")).encode()
        out.setdefault(key, []).append(body)
    return {k: sorted(v) for k, v in out.items()}


def differences(built: Path, committed: Path = COMMITTED) -> list:
    a, b = snapshot(built), snapshot(committed)
    out = [f"only in the fresh build: {k}" for k in sorted(set(a) - set(b))]
    out += [f"only in the committed bundle: {k}" for k in sorted(set(b) - set(a))]
    out += [f"differs: {k}" for k in sorted(set(a) & set(b)) if a[k] != b[k]]
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__.split("\n\n")[1])
        return 2
    found = differences(Path(argv[0]))
    for line in found:
        print(line)
    if found:
        print("the committed dashboard bundle is stale: run `cd dashboard && npm run build` and commit "
              "python/context_compiler/dashboard/static")
        return 1
    print("dashboard bundle matches the build (WASM bytes not compared)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
