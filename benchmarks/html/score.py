"""Independent extraction checks and actual cl100k_base token counts.

No LLM judge or compiler-internal quality score is used. These are lexical and
structural retention checks, not a proof of semantic equivalence or task accuracy.
"""
import hashlib
import json
import platform
import re
import subprocess
from collections import Counter
from pathlib import Path

from markdown_it import MarkdownIt
import sys
import tiktoken
from bs4 import BeautifulSoup, Tag, NavigableString, Comment

BASE = Path(__file__).resolve().parent
ROOT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else BASE
# Reference regions are explicitly chosen from the source sites, not our extractor.
REGIONS = {
    "python_control": 'div[role="main"]',
    "rust_ownership": "main",
    "mdn_table": "main",
    "rfc9110": "body",
    "wikipedia_earth": "main",
}
ANCHORS = {
    "python_control": ["More Control Flow Tools", "Default Argument Values", "Keyword Arguments", "Positional-Only Parameters", "Function Annotations"],
    "rust_ownership": ["Ownership Rules", "There can only be one owner at a time", "When the owner goes out of scope", "Return Values and Scope", "Memory and Allocation"],
    "mdn_table": ["two-dimensional table", "Captions", "Scoping rows and columns", "rowspan", "colspan"],
    "rfc9110": ["HTTP Semantics", "stateless application-level", "MUST NOT", "Content Negotiation", "Security Considerations"],
    "wikipedia_earth": ["third planet from the Sun", "70.8%", "29.2%", "Tectonic plates", "International Space Station"],
}

def normalized(text):
    return " ".join(re.findall(r"\w+|[^\w\s]", text.casefold(), re.UNICODE))

def visible_text(root):
    # Do not invent spaces between inline spans (e.g. phonetics or CO<sub>2</sub>).
    # Block boundaries do separate text. Use the same independent renderer for both sides.
    blocks = {"p", "div", "section", "article", "main", "li", "ul", "ol", "pre", "br",
              "h1", "h2", "h3", "h4", "h5", "h6", "td", "th", "tr", "dt", "dd"}
    pieces = []
    for node in root.descendants:
        if isinstance(node, Tag) and node.name == "img":
            pieces.append(node.get("alt", ""))
        if isinstance(node, Tag) and node.name in blocks:
            pieces.append("\n")
        elif isinstance(node, NavigableString) and not isinstance(node, Comment):
            pieces.append(str(node))
    return "".join(pieces)

def reference(html, name):
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one(REGIONS[name])
    if root is None and REGIONS[name] == "body":
        root = soup  # HTML fragments have an implied body in HTML5 (older RFC pages).
    if root is None:
        raise ValueError(f"Reference region missing for {name}")
    for element in list(root.select("script,style,template,nav,[hidden],[aria-hidden=true]")):
        element.decompose()
    for element in list(root.select("[style]")):
        declarations = dict((k.strip().lower(), v.strip().lower().replace("!important", "").strip())
                            for d in element.get("style", "").split(";") if ":" in d
                            for k, v in [d.split(":", 1)])
        if declarations.get("display") == "none" or declarations.get("visibility") == "hidden":
            element.decompose()
    paragraphs = [normalized(visible_text(p)) for p in root.select("p")]
    paragraphs = [p for p in paragraphs if len(p.split()) >= 8]
    code = [p.get_text().strip("\n") for p in root.select("pre") if p.get_text().strip()]
    return visible_text(root), paragraphs, code

def main():
    sources = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
    timings = json.loads((ROOT / "timings.json").read_text(encoding="utf-8"))
    enc = tiktoken.get_encoding("cl100k_base")
    rows = []
    for source in sources:
        if "error" in source:
            continue
        name = source["name"]
        REGIONS.setdefault(name, source.get("reference_region", "body"))
        raw = (ROOT / "data" / f"{name}.html").read_bytes()
        if hashlib.sha256(raw).hexdigest() != source["sha256"]:
            raise ValueError(f"Snapshot hash mismatch: {name}")
        html = raw.decode("utf-8")
        try:
            text, paragraphs, code = reference(html, name)
        except ValueError as exc:
            rows.append({"page": name, "reference_error": str(exc)})
            continue
        ref_words = Counter(normalized(text).split())
        reference_normalized = normalized(text)
        for anchor in ANCHORS.get(name, []):
            if normalized(anchor) not in reference_normalized:
                raise ValueError(f"Invalid reference anchor for {name}: {anchor}")
        for timing in [t for t in timings if t["page"] == name]:
            if "error" in timing:
                rows.append(timing)
                continue
            output = (ROOT / "outputs" / f'{name}.{timing["variant"]}.md').read_text(encoding="utf-8")
            parser = MarkdownIt("commonmark", {"html": True}).enable("table")
            rendered = BeautifulSoup(parser.render(output), "html.parser")
            out_text = normalized(visible_text(rendered))
            out_words = Counter(out_text.split())
            input_tokens = len(enc.encode(html, disallowed_special=()))
            output_tokens = len(enc.encode(output, disallowed_special=()))
            found = [a for a in ANCHORS.get(name, []) if normalized(a) in out_text]
            # Exact code text must survive in a rendered code block; indentation matters.
            code_output = [token.content.strip("\n") for token in parser.parse(output)
                           if token.type in ("fence", "code_block")]
            code_output.extend(p.get_text().strip("\n") for p in rendered.select("pre"))
            retained_code = sum(c in code_output for c in code)
            retained_paragraphs = sum(p in out_text for p in paragraphs)
            row = dict(timing, source_sha256=source["sha256"], input_tokens=input_tokens, output_tokens=output_tokens,
                       token_ratio=output_tokens / max(input_tokens, 1),
                       token_reduction_pct=100 * (1 - output_tokens / max(input_tokens, 1)),
                       reference_word_recall=sum((ref_words & out_words).values()) / max(sum(ref_words.values()), 1),
                       paragraphs_retained=retained_paragraphs, paragraphs_total=len(paragraphs),
                       paragraph_recall=retained_paragraphs / max(len(paragraphs), 1),
                       code_blocks_exact=retained_code, code_blocks_total=len(code),
                       anchors_found=len(found), anchors_total=len(ANCHORS.get(name, [])),
                       missing_anchors=[a for a in ANCHORS.get(name, []) if a not in found])
            rows.append(row)
            print(f'{name} {timing["variant"]}: {row["token_reduction_pct"]:.1f}% tokens saved, '
                  f'paragraphs {retained_paragraphs}/{len(paragraphs)}, code {retained_code}/{len(code)}, '
                  f'anchors {len(found)}/{len(ANCHORS.get(name, []))}')
    report = {"tokenizer": "cl100k_base", "quality_definition": "Independent lexical/structural retention; not semantic or answer accuracy",
              "platform": platform.platform(), "processor": platform.processor(),
              "rustc": subprocess.check_output(["rustc", "--version"], text=True).strip(),
              "baseline_sha256": hashlib.sha256((BASE / "baseline.rs").read_bytes()).hexdigest(),
              "rows": rows}
    pipeline = ROOT / "pipeline_timings.json"
    if pipeline.exists():
        report["full_pipeline"] = json.loads(pipeline.read_text(encoding="utf-8"))
    (ROOT / "results.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

if __name__ == "__main__":
    main()
