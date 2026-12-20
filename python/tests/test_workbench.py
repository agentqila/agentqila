"""Real adapter calls against a local fake provider; no paid models or live tools."""
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from pathlib import Path
import sys

import pytest

from context_compiler import workbench as wb


@pytest.fixture
def capture():
    return {"schema": 1, "workspace": "ws_test", "source_request_id": "00000000-0000-4000-8000-000000000001", "source_run_id": "00000000-0000-4000-8000-000000000002",
            "author": "alice", "hypothesis": "The answer was removed from context", "input": "What is the code?",
            "units": [{"id": "instructions", "before": "The code is 42. Answer with just the code.", "after": "Answer with just the code."}],
            "preserve_unit": "instructions", "tools": [], "fixtures": [],
            "check": {"type": "exact", "expected": "42"}, "model": "fake-test-model",
            "endpoint": "http://127.0.0.1:12345/v1/chat/completions", "input_usd_per_million": 1.0,
            "output_usd_per_million": 2.0, "max_input_tokens": 8192, "max_run_usd": 1.0,
            "trials": 3, "max_steps": 3, "max_output_tokens": 64}


@pytest.fixture
def provider():
    requests = []
    mode = {"value": "answer"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            messages = body["messages"]
            if mode["value"] == "tool" and messages[-1]["role"] != "tool":
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a"}'}}]}
                finish = "tool_calls"
            else:
                message = {"role": "assistant", "content": "42" if "42" in messages[0]["content"] else "unknown"}
                finish = "stop"
            reply = {"choices": [{"message": message, "finish_reason": finish}],
                     "usage": {"prompt_tokens": 32, "completion_tokens": 4}}
            encoded = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1/chat/completions", requests, mode
    server.shutdown()
    server.server_close()
    thread.join()


def reviewed(capture):
    key = b"k" * 32
    artifact = wb.prepare(capture, key, allow_content=True)
    review = wb.native("review", key, case=artifact["case"], reviewer="bob")
    return artifact["case"], review, key


def test_controlled_trials_real_http_and_honest_gate(capture, provider):
    capture["endpoint"] = provider[0]
    case, review, key = reviewed(capture)
    result = wb.experiment(case, review, key, allow_model_calls=True, allow_content=True)
    assert result["summary"]["finding"] == "candidate_improved_this_case"
    assert result["summary"]["baseline_passed"] == 0
    assert result["summary"]["candidate_passed"] == 3
    assert result["summary"]["independent_cases"] == 1
    assert result["summary"]["promotion_allowed"] is False
    assert result["summary"]["source_evidence"] == "operator_supplied"
    assert len(provider[1]) == 6
    assert [r["arm"] for r in result["trials"]] == ["baseline", "candidate", "candidate", "baseline", "baseline", "candidate"]
    assert all(r["prompt_tokens"] == 32 and r["completion_tokens"] == 4 for r in result["trials"])
    serialized = json.dumps(result)
    assert capture["input"] not in serialized and capture["units"][0]["before"] not in serialized


def with_tool(capture):
    capture["tools"] = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
    capture["fixtures"] = [{"name": "read_file", "arguments": {"path": "a"}, "result": "fixture-only"}]
    return capture


def test_recorded_fixture_replay_matches_real_adapter_without_more_http(capture, provider):
    capture["endpoint"] = provider[0]
    with_tool(capture)
    provider[2]["value"] = "tool"
    case, review, key = reviewed(capture)
    report = wb.experiment(case, review, key, allow_model_calls=True, allow_content=True, record_transcript=True)
    calls = len(provider[1])
    for row in report["trials"]:
        replay = wb.native("replay", key, case=case, review=review, arm=row["arm"], transcript=row["transcript"])
        assert replay["score"] == row["score"]
        assert replay["fixture_calls"] == 1 and replay["network_calls"] == replay["side_effects"] == 0
    assert len(provider[1]) == calls
    report["trials"][0]["transcript"]["fixture_results"][0]["result"] = "tampered"
    receipt = wb.native("case_evidence", key, case=case, review=review, report=report)
    assert "replay_incomplete_or_diverged" in receipt["missing"]


def test_tool_results_only_come_from_exact_fixtures(capture, provider):
    capture["endpoint"] = provider[0]
    provider[2]["value"] = "tool"
    case, review, key = reviewed(with_tool(capture))
    result = wb.experiment(case, review, key, allow_model_calls=True, allow_content=True)
    assert result["summary"]["finding"] == "candidate_improved_this_case"
    assert all(row["fixture_calls"] == 1 and row["model_calls"] == 2 for row in result["trials"])
    assert provider[1][1]["messages"][-1] == {"role": "tool", "tool_call_id": "call_1", "content": "fixture-only"}


@pytest.mark.parametrize("divergence", ["missing", "arguments", "name"])
def test_divergence_stops_before_another_request(capture, provider, divergence):
    capture["endpoint"] = provider[0]
    provider[2]["value"] = "tool"
    with_tool(capture)
    if divergence == "missing":
        capture["fixtures"] = []
    elif divergence == "arguments":
        capture["fixtures"][0]["arguments"] = {"path": "different"}
    else:
        capture["tools"][0]["function"]["name"] = "another_tool"
        capture["fixtures"][0]["name"] = "another_tool"
    case, review, key = reviewed(capture)
    result = wb.experiment(case, review, key, allow_model_calls=True, allow_content=True)
    assert len(provider[1]) == 1
    assert result["trials"][0]["blocked_code"] == "fixture_missing_or_diverged"
    assert result["summary"]["finding"] == "incomplete"


def test_config_mutation_budget_and_opt_in_stop_before_network(capture, provider):
    capture["endpoint"] = provider[0]
    case, review, key = reviewed(capture)
    with pytest.raises(wb.Refused, match="opt_in"):
        wb.experiment(case, review, key, allow_content=True)
    changed = copy.deepcopy(case)
    changed["model"] = "other-model"
    with pytest.raises(ValueError, match="review_invalidated"):
        wb.experiment(changed, review, key, allow_model_calls=True, allow_content=True)
    capture["max_run_usd"] = 0.000001
    case, review, key = reviewed(capture)
    with pytest.raises(ValueError, match="budget_reservation_exceeds_cap"):
        wb.experiment(case, review, key, allow_model_calls=True, allow_content=True)
    assert not provider[1]


def test_endpoint_secret_rules_stop_before_network(capture, provider):
    capture["endpoint"] = provider[0]
    case, review, key = reviewed(capture)
    with pytest.raises(wb.Refused, match="https"):
        wb.experiment(case, review, key, allow_content=True, allow_model_calls=True, api_key="private-token")
    capture["endpoint"] += "?key=do-not-send"
    with pytest.raises(wb.Refused, match="endpoint_configuration"):
        reviewed(capture)
    assert not provider[1]


def test_truncation_unknown_usage_and_step_limit(capture):
    case, review, key = reviewed(capture)
    def truncated(req, **kwargs):
        return json.dumps({"choices": [{"message": {"role": "assistant", "content": "42"}, "finish_reason": "length"}]}).encode()
    result = wb.experiment(case, review, key, allow_content=True, allow_model_calls=True, transport=truncated)
    assert result["summary"]["finding"] == "incomplete"
    assert result["trials"][0]["blocked_code"] == "incomplete_model_response"
    def unmetered(req, **kwargs):
        return json.dumps({"choices": [{"message": {"role": "assistant", "content": "42"}, "finish_reason": "stop"}]}).encode()
    result = wb.experiment(case, review, key, allow_content=True, allow_model_calls=True, transport=unmetered)
    assert all(r["prompt_tokens"] is None and r["completion_tokens"] is None for r in result["trials"])
    assert result["summary"]["promotion_allowed"] is False
    with_tool(capture)
    capture["max_steps"] = 1
    case, review, key = reviewed(capture)
    def tool_only(req, **kwargs):
        return json.dumps({"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a"}'}}]}, "finish_reason": "tool_calls"}]}).encode()
    result = wb.experiment(case, review, key, allow_content=True, allow_model_calls=True, transport=tool_only)
    assert result["trials"][0]["blocked_code"] == "step_limit_reached"
    assert len(result["trials"]) == 1


def test_privacy_opt_in_shared_and_sealed_refused(monkeypatch):
    with pytest.raises(wb.Refused, match="content_opt_in"):
        wb.local_content_gate(False)
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    with pytest.raises(wb.Refused, match="shared_mode"):
        wb.local_content_gate(True)
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    from context_compiler import privacy_mode
    monkeypatch.setattr(privacy_mode, "current_mode", lambda workspace=None: "sealed")
    with pytest.raises(wb.Refused, match="standard_privacy"):
        wb.local_content_gate(True)


def test_prepare_redacts_nested_text_and_never_writes_raw(capture, tmp_path):
    secret = "sk-ant-api03-" + ("0123456789abcdef" * 6)[:93] + "AA"
    capture["hypothesis"] = "Contact alice@example.com with " + secret
    artifact = wb.prepare(capture, b"k" * 32, allow_content=True)
    target = tmp_path / "case.workbench-case.json"
    wb.write_json(target, artifact)
    text = target.read_text()
    assert "alice@example.com" not in text
    assert secret not in text
    with pytest.raises(FileExistsError):
        wb.write_json(target, {"replace": True})


def test_cli_complete_workflow(capture, provider, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.delenv("CC_WORKBENCH_API_KEY", raising=False)
    capture["endpoint"] = provider[0]
    source, key, case, review, report = [tmp_path / n for n in ("input.json", "key", "case.json", "review.json", "report.json")]
    source.write_text(json.dumps(capture))
    base = ["--key", str(key), "--allow-content"]
    assert wb.main(base + ["init-key"]) == 0
    assert wb.main(base + ["prepare", "--input", str(source), "--out", str(case)]) == 0
    assert wb.main(base + ["review", "--case", str(case), "--reviewer", "bob", "--out", str(review)]) == 0
    assert wb.main(base + ["run", "--case", str(case), "--review", str(review), "--out", str(report), "--allow-model-calls"]) == 0
    assert json.loads(report.read_text())["summary"]["candidate_passed"] == 3
    stdout = capsys.readouterr().out
    assert capture["input"] not in stdout
    # Existing output is rejected before model calls, so retry cannot spend again.
    assert wb.main(base + ["run", "--case", str(case), "--review", str(review), "--out", str(report), "--allow-model-calls"]) == 2
    assert len(provider[1]) == 6


def test_canary_artifact_and_evidence_cells(capture, provider, tmp_path):
    root = Path(__file__).resolve().parents[2]
    monkey_path = str(root)
    if monkey_path not in sys.path:
        sys.path.insert(0, monkey_path)
    from scripts.sandbox_e2e.leakage import canary, matrix
    canaries = canary.CanarySet()
    markers = canaries.for_path("workbench")
    capture["endpoint"] = provider[0]
    capture["hypothesis"] = " ".join(markers[k] for k in ("PROMPT", "SECRET", "PII_EMAIL"))
    case, review, key = reviewed(capture)
    result = wb.experiment(case, review, key, allow_content=True, allow_model_calls=True)
    artifact_path = tmp_path / "capture.workbench-case.json"
    evidence_path = tmp_path / "trial.workbench-report.json"
    wb.write_json(artifact_path, case)
    wb.write_json(evidence_path, result)
    matcher = canaries.matcher()
    hits = [{"cls": h.cls} for h in matcher.scan(artifact_path.read_bytes())]
    assert hits and matrix.cell_status("redacted", hits, True) == "PASS"
    assert not matcher.scan(evidence_path.read_bytes())
    assert not matcher.scan(json.dumps(review))
    assert matrix.classify("file", artifact_path.name) == "workbench_artifacts"
    assert matrix.classify("file", evidence_path.name) == "workbench_evidence"
    assert matrix.load()["rows"]["workbench_artifacts"]["baseline"] == "redacted"


def test_invalid_cli_arguments_never_echo_supplied_content(capsys):
    assert wb.main(["--key", "unused", "accidental-private-content"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "accidental-private-content" not in captured.err
    assert json.loads(captured.err) == {"error": "invalid_cli_arguments"}
