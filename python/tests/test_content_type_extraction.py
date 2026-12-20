"""Tests for process()'s content-type-aware structural extraction step
(JSON -> TOON, logs -> log_extract, HTML -> html_extract), which runs
before the lossy dict/shorthand passes and is safe even for "tool"-sourced
content since it re-encodes/compacts structure rather than substituting
words.
"""
import json

from context_compiler._core import process


def test_json_tool_output_converted_to_toon():
    data = json.dumps([{"name": f"file{i}.py", "size": 1024 * i} for i in range(20)])
    r = process(data, "tool", "list_files", "O2", redact_pii=False)
    assert r["extract_applied"] == "toon"
    assert r["tokens_saved_by_extract"] > 0
    assert len(r["output"]) < len(data)


def test_access_log_noise_is_collapsed_in_order():
    data = "\n".join(f'INFO:     127.0.0.1:{5000 + i} - "GET /api/spans?limit=20 HTTP/1.1" 200 OK' for i in range(50))
    data += '\nERROR:    Exception in ASGI application\nINFO:     127.0.0.1:6000 - "GET /x HTTP/1.1" 500 Internal Server Error'
    r = process(data, "tool", "Bash", "O2", redact_pii=False, dict_compress_enabled=False, shorthand_enabled=False)
    assert r["extract_applied"] == "log_collapse"
    assert r["tokens_saved_by_extract"] > 0
    out = r["output"]
    # Failures kept verbatim and still after the collapsed noise.
    assert out.index("ERROR:    Exception in ASGI application") > out.index("more similar lines")
    assert '"GET /x HTTP/1.1" 500 Internal Server Error' in out


def test_passing_tests_collapse_but_every_failure_line_survives():
    lines = ["============================= test session starts ============================="]
    lines += [f"tests/test_a.py::test_case_{i} PASSED [{i}%]" for i in range(40)]
    lines += ["tests/test_a.py::test_broken FAILED [41%]",
              "Traceback (most recent call last):",
              '  File "app.py", line 8, in <module>',
              "AssertionError: expected 3, got 4"]
    lines += [f"tests/test_b.py::test_case_{i} PASSED [{50 + i}%]" for i in range(40)]
    lines += ["FAILED tests/test_a.py::test_broken - AssertionError: expected 3, got 4",
              "========================= 1 failed, 80 passed in 2.31s ========================="]
    data = "\n".join(lines)
    r = process(data, "tool", "Bash", "O2", redact_pii=False, dict_compress_enabled=False, shorthand_enabled=False)
    assert r["extract_applied"] == "log_collapse"
    out_lines = r["output"].splitlines()
    kept = [l for l in lines if "PASSED" not in l]
    # Every non-noise line is present, unchanged and in the original order.
    positions = [out_lines.index(l) for l in kept]
    assert positions == sorted(positions)
    assert len(r["output"]) < len(data) * 0.5


def test_compiler_warnings_are_never_collapsed():
    data = "\n".join(f"   Compiling crate{i} v0.1.{i}" for i in range(30))
    data += "\n" + "\n".join(f"warning: unused variable: `x{i}`" for i in range(10))
    r = process(data, "tool", "Bash", "O2", redact_pii=False, dict_compress_enabled=False, shorthand_enabled=False)
    for i in range(10):
        assert f"warning: unused variable: `x{i}`" in r["output"]
    assert "Compiling crate29 v0.1.29" in r["output"]  # last line of a collapsed run is kept


def test_tool_output_is_not_rewritten_by_the_compiler_step():
    # Seen on real traffic: the O2 compiler step stripped indentation and
    # dropped repeated lines from file reads. Tool output must come back
    # byte-identical unless an extractor deliberately changed it.
    data = "\n".join([
        "   10\tdef handler(event):",
        "   11\t    if event:",
        "   12\t        return {",
        "   13\t            'ok': True,",
        "   14\t        }",
        "   15\t    return {",
        "   16\t            'ok': True,",
        "   17\t        }",
        "    + CategoryInfo          : NotSpecified: (:) [], MethodInvocationException",
    ])
    for name in ("Read", "Bash", "PowerShell"):
        r = process(data, "tool", name, "O2", redact_pii=False, dict_compress_enabled=False, shorthand_enabled=False)
        assert r["output"].rstrip("\n") == data, (name, r["output"])
        # The compiler only scans tool output for safety; its rewrite is never used.
        assert r["compile_method"] == "scan_only", r["compile_method"]


def test_short_noise_runs_are_left_alone():
    data = "\n".join([f"test t{i} ... ok" for i in range(4)] + ["test result: ok. 4 passed"] * 1 + ["done"] * 20)
    r = process(data, "tool", "Bash", "O2", redact_pii=False, dict_compress_enabled=False, shorthand_enabled=False)
    for i in range(4):
        assert f"test t{i} ... ok" in r["output"]


def test_html_tool_output_stripped():
    data = "<html><body>" + "".join(f"<p>Paragraph {i}.</p>" for i in range(10)) + "<script>x()</script></body></html>"
    r = process(data, "tool", "fetch_page", "O2", redact_pii=False)
    assert r["extract_applied"] == "html_extract"
    assert "<script>" not in r["output"]
    assert len(r["output"]) < len(data)


def test_system_reminder_tags_are_not_html():
    # Claude Code wraps instructions in XML-style tags. Seen in real proxied
    # traffic being sent through the HTML stripper.
    data = (
        "<system-reminder>\nAlways read a file before editing it.\n"
        "Never commit unless the user asks.\n</system-reminder>\n" * 3
    )
    r = process(data, "tool", "system", "O2", redact_pii=False)
    assert r["content_type"] != "html"
    assert r["extract_applied"] == "none"


def test_line_numbered_file_read_is_code():
    # Read tool output: line numbers + tab. JSX in it must not look like HTML.
    data = "\n".join(
        f"{60 + i}\t      <tr className=\"row\"><td>{{r.span_id}}</td></tr>" for i in range(20)
    )
    r = process(data, "tool", "Read", "O2", redact_pii=False)
    assert r["content_type"] == "code"
    assert r["extract_applied"] == "none"


def test_test_run_output_is_not_log_collapsed():
    # Passing lines may collapse, but the traceback must stay whole and in order.
    tb = ["Traceback (most recent call last):",
          '  File "app.py", line 8, in <module>',
          "    main()",
          "ERROR ValueError: bad input"]
    data = "\n".join(["ERROR collecting tests/test_y.py"] + ["tests/test_x.py::test_case PASSED"] * 30 + tb)
    r = process(data, "tool", "Bash", "O2", redact_pii=False, dict_compress_enabled=False, shorthand_enabled=False)
    assert "\n".join(tb) in r["output"]
    assert r["output"].startswith("ERROR collecting tests/test_y.py")


def test_compiler_warnings_are_not_log_collapsed():
    data = "ERROR: build had warnings\n" + "\n".join(
        "warning: unused variable: `x`\n  --> crates/a/src/lib.rs:12:9" for _ in range(20)
    )
    r = process(data, "tool", "Bash", "O2", redact_pii=False, dict_compress_enabled=False, shorthand_enabled=False)
    assert r["extract_applied"] == "none"


def test_real_html_page_is_still_stripped():
    data = "<!DOCTYPE html>\n<html><head><style>p{}</style></head><body>" + "<div><p>Text.</p></div>" * 10 + "</body></html>"
    r = process(data, "tool", "WebFetch", "O2", redact_pii=False)
    assert r["extract_applied"] == "html_extract"


def test_code_content_is_not_extracted():
    data = "def foo():\n    return 1\n\nclass Bar:\n    def baz(self):\n        pass\n"
    r = process(data, "tool", "read_file", "O2", redact_pii=False)
    assert r["content_type"] == "code"
    assert r["extract_applied"] == "none"
    assert r["output"].strip() == data.strip()


def test_plain_prose_is_not_extracted():
    data = "Just a normal sentence with no structure to exploit here at all."
    r = process(data, "llm_call", "user_message", "O2", redact_pii=False)
    assert r["extract_applied"] == "none"


def test_extraction_runs_at_o0():
    # Lossless and cheap: the extractors run at every level; the level gates only lossy/expensive stages.
    data = json.dumps([{"a": 1, "b": 2}, {"a": 3, "b": 4}])
    r = process(data, "tool", "list_files", "O0", redact_pii=False)
    assert r["extract_applied"] == "toon"
    assert r["compile_method"] == "scan_only"


def test_malformed_json_falls_back_gracefully():
    # Starts with '{' (detected as json) but isn't valid JSON — must not
    # raise, just skip extraction.
    data = "{not actually json, just text that starts with a brace"
    r = process(data, "tool", "weird_output", "O2", redact_pii=False)
    assert r["extract_applied"] == "none"
    assert r["output"]  # still produced some output, didn't blow up


def test_tiny_json_not_worth_extracting_is_left_alone_or_shrunk():
    # A single small object: TOON may or may not be shorter, but the
    # output must never be used if it isn't actually smaller (guarded by
    # the `toon.len() < current.len()` check in process()).
    data = json.dumps({"ok": True})
    r = process(data, "tool", "status", "O2", redact_pii=False)
    assert len(r["output"]) <= len(data) + 10  # never-grow guard / extract guard keeps this bounded
