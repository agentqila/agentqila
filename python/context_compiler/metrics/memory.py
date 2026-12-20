"""In-memory metrics sink for testing and development."""
from __future__ import annotations
import threading
from typing import List
from context_compiler.metrics.base import TelemetryPacket


class InMemorySink:
    """Stores telemetry packets in a list. Thread-safe."""

    def __init__(self) -> None:
        self._packets: List[TelemetryPacket] = []
        self._lock = threading.Lock()

    @property
    def packets(self) -> List[TelemetryPacket]:
        with self._lock:
            return list(self._packets)

    def emit(self, packet: TelemetryPacket) -> None:
        with self._lock:
            self._packets.append(packet)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def clear(self) -> None:
        with self._lock:
            self._packets.clear()
