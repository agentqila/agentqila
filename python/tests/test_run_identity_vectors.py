"""The committed golden vectors must equal what the current Python run tracker produces."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gen_run_identity_vectors as gen  # noqa: E402


def test_committed_vectors_match_the_python_run_tracker():
    committed = json.loads(gen.VECTORS_PATH.read_text(encoding="utf-8"))
    assert json.loads(gen.dumps(gen.collect())) == committed


def test_vectors_are_deterministic_and_big_enough():
    assert gen.dumps(gen.collect()) == gen.dumps(gen.collect())
    data = json.loads(gen.VECTORS_PATH.read_text(encoding="utf-8"))
    assert len(data["helpers"]) >= 60 and len(data["scenarios"]) >= 11


def test_the_generator_refuses_to_overwrite_the_python_vectors_when_rust_backed(monkeypatch, capsys):
    assert not gen.python_backed()
    writes = []
    monkeypatch.setattr(type(gen.VECTORS_PATH), "write_text", lambda self, *a, **k: writes.append(self))
    assert gen.main([]) == 2 and gen.main(["--perf"]) == 2
    assert writes == [] and "--force-rust" in capsys.readouterr().err


def test_perf_request_shape():
    req = gen.build_perf_request()
    assert len(req["messages"]) == 800 and req == gen.build_perf_request()
