"""Copy into an approved agent image. Transport only: the AQ host verifies every operation in Rust.

All stdout belongs to this JSON-lines channel. Send agent logs to stderr. The image receives no future tape.
"""
import json
import sys


class RecordedAdapter:
    def __init__(self):
        start = json.loads(sys.stdin.readline())
        if start.get("protocol") != "cc-external-replay-v1":
            raise RuntimeError("replay protocol required")
        self.input = start["input"]

    def _exchange(self, event):
        sys.stdout.write(json.dumps(event, separators=(",", ":")) + "\n")
        sys.stdout.flush()
        return json.loads(sys.stdin.readline())

    def model(self, request):
        return self._exchange({"kind":"model_request","request":request})["response"]

    def tool(self, call_id, name, arguments):
        return self._exchange({"kind":"tool_request","tool_call_id":call_id,"name":name,"arguments":arguments})["result"]

    def finish(self, result):
        self._exchange({"kind":"final_result","result":result})
