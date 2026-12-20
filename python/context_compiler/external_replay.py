"""Execute approved pinned-image adapters with bounded pipes and no host command or network fallback."""
import json
import re
import queue
import subprocess
import threading
import time
import uuid

from context_compiler.assurance import Refused, native


class DockerRunner:
    """The daemon is a trusted operator dependency. Agent output is untrusted and retained only in memory."""

    def __init__(self, executable="docker"):
        self.executable = executable

    def _control(self, argv, *, limit=1 << 20):
        process = None
        try:
            process = subprocess.Popen([self.executable, *argv], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            output = queue.Queue(maxsize=1)
            def read_control():
                try:
                    output.put(process.stdout.read(limit+1))
                except OSError:
                    output.put(None)
            reader = threading.Thread(target=read_control,daemon=True)
            reader.start()
            try:
                raw = output.get(timeout=15)
            except queue.Empty:
                raise Refused("replay_sandbox_unavailable") from None
            if raw is None or len(raw)>limit:
                raise Refused("replay_sandbox_unavailable")
            process.wait(timeout=15)
            if process.returncode:
                raise Refused("replay_sandbox_unavailable")
            return raw
        except (OSError, subprocess.SubprocessError):
            raise Refused("replay_sandbox_unavailable") from None
        finally:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                process.stdout.close()

    def execute(self, profile, input_document, expected_events):
        execution = str(uuid.uuid4())
        plan = native("replay_plan", image=profile["image"], timeout_s=profile["timeout_s"], execution_id=execution)
        payload = json.dumps(input_document, allow_nan=False).encode("utf-8")
        if len(payload) > 4 * 1024 * 1024:
            raise Refused("replay_input_limit")
        container, process, outgoing, reader, writer = None, None, None, None, None
        try:
            # The returned ID belongs to this successful create. A failed create never removes a name collision.
            created = self._control(plan["argv"], limit=256).decode("ascii", errors="strict").strip()
            if not re.fullmatch(r"[a-f0-9]{64}", created):
                raise Refused("replay_sandbox_unavailable")
            container = created
            inspected = json.loads(self._control(["inspect", container]))
            if not isinstance(inspected, list) or len(inspected) != 1:
                raise Refused("replay_sandbox_not_confirmed")
            sandbox = native("replay_sandbox_check", image=profile["image"], inspection=inspected[0])
            process = subprocess.Popen([self.executable,"start","--attach","--interactive",container],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            incoming, outgoing = queue.Queue(maxsize=16), queue.Queue(maxsize=16)
            overflow, io_error = threading.Event(), threading.Event()
            def read():
                size = 0
                try:
                    while True:
                        line = process.stdout.readline(plan["max_stdout_bytes"]+1)
                        if not line:
                            incoming.put(None, timeout=0.2)
                            return
                        size += len(line)
                        if size > plan["max_stdout_bytes"]:
                            overflow.set()
                            return
                        incoming.put(line, timeout=0.2)
                except (OSError, queue.Full):
                    overflow.set()
            def write():
                try:
                    while True:
                        packet = outgoing.get()
                        if packet is None:
                            process.stdin.close()
                            return
                        process.stdin.write(packet)
                        process.stdin.flush()
                except (OSError, ValueError):
                    io_error.set()
            reader = threading.Thread(target=read, daemon=True)
            writer = threading.Thread(target=write, daemon=True)
            reader.start(); writer.start()
            # Future tape operations and responses stay on the host; the agent gets only its approved starting input.
            outgoing.put(json.dumps({"protocol":"cc-external-replay-v1","input":input_document},allow_nan=False).encode()+b"\n")
            deadline = time.monotonic() + plan["timeout_s"]
            index, complete, events = 0, False, []
            while True:
                if overflow.is_set():
                    raise Refused("replay_output_limit")
                if time.monotonic() >= deadline:
                    raise Refused("replay_timeout")
                try:
                    line = incoming.get(timeout=0.05)
                except queue.Empty:
                    continue
                if line is None:
                    break
                if complete:
                    raise Refused("replay_agent_diverged")
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    raise Refused("replay_adapter_protocol_required") from None
                decision = native("replay_step",events=expected_events,index=index,event=event)
                events.append(event)
                index, complete = decision["next_index"], decision["complete"]
                if complete:
                    outgoing.put(b'{"kind":"replay_complete"}\n',timeout=0.2)
                    outgoing.put(None,timeout=0.2)
                else:
                    response = decision["response"]
                    events.append(response)
                    outgoing.put(json.dumps(response,allow_nan=False).encode()+b"\n",timeout=0.2)
            if not complete or io_error.is_set():
                raise Refused("replay_tape_incomplete")
            try:
                process.wait(timeout=max(0.001,deadline-time.monotonic()))
            except subprocess.TimeoutExpired:
                raise Refused("replay_timeout") from None
            actual = {"protocol":"cc-external-replay-v1","events":events}
            verified = native("replay_compare", expected_events=expected_events, actual=actual, exit_code=process.returncode)
            # The caller encrypts the transcript before persistence. Native comparison alone is not an isolation proof.
            return {"execution_id":execution,"image":profile["image"],"sandbox":sandbox,"verification":verified,
                "transcript":actual,"source_evidence":"isolated_recorded_agent_execution","promotion_allowed":False}
        except (OSError, ValueError, subprocess.SubprocessError, queue.Full) as error:
            if isinstance(error, Refused):
                raise
            raise Refused("replay_sandbox_unavailable") from None
        finally:
            if container is not None:
                try:
                    self._control(["rm","--force",container],limit=256)
                except Refused:
                    pass  # auto-remove may already have deleted a completed container
            if process is not None:
                if process.poll() is None:
                    process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if outgoing is not None:
                try:
                    outgoing.put_nowait(None)
                except queue.Full:
                    while True:
                        try:
                            outgoing.get_nowait()
                        except queue.Empty:
                            break
                    outgoing.put_nowait(None)
            for thread in (reader,writer):
                if thread is not None:
                    thread.join(timeout=1)
