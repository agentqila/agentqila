"""In-memory content store for development/demo — stores original vs compressed text."""
from __future__ import annotations
import threading
from collections import OrderedDict
from dataclasses import dataclass


@dataclass
class ContentPair:
    """Original and compressed text for one interception."""
    packet_id: str
    source_type: str
    source_name: str
    original: str
    compressed: str
    original_tokens: int
    compressed_tokens: int


class ContentStore:
    """Thread-safe in-memory store for before/after content pairs.

    Bounded to max_entries to prevent unbounded memory growth.
    """

    def __init__(self, max_entries: int = 500):
        self._store: OrderedDict[str, ContentPair] = OrderedDict()
        self._max = max_entries
        self._lock = threading.Lock()

    def store(self, pair: ContentPair) -> None:
        with self._lock:
            self._store[pair.packet_id] = pair
            while len(self._store) > self._max:
                self._store.popitem(last=False)

    def get(self, packet_id: str) -> ContentPair | None:
        with self._lock:
            return self._store.get(packet_id)

    def get_by_span(self, packet_ids: list[str]) -> list[ContentPair]:
        with self._lock:
            return [self._store[pid] for pid in packet_ids if pid in self._store]

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._store)
