"""Per-workspace bounded sub-queues for the telemetry writer and the live pusher (C3 R3 SO24 item 5).

One process-wide queue let one workspace's burst fill it and drop every other workspace's rows. Here each workspace
gets its own sub-queue of at most `max ÷ 8` items (at least 256, never more than `max`), the sub-queues are drained
round-robin, and the queue as a whole still holds at most `max` items: a full sub-queue drops its own oldest item;
a full queue drops the oldest item of the longest sub-queue (the noisy one). Drops are counted per workspace.

Workspace `""` (local mode, and unattributed requests in shared mode) is today's single queue: it may hold up to
`max` items and, when full, drops what its owner always dropped (`local_drop`: the new item for the Postgres writer,
the oldest for the pusher), so a local install behaves exactly as before.

The workspace of a row is the request's: the proxy names it for its handler thread (`workspace_scope` /
`set_current_workspace`, ids only); a caller may also pass it explicitly. This is thread and I/O plumbing only:
no decision about a request is made here.
"""
from __future__ import annotations

import queue
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

#: Each workspace's share of the queue: max ÷ SHARE items, at least MIN_PER_WORKSPACE.
SHARE = 8
MIN_PER_WORKSPACE = 256

_current = threading.local()


def current_workspace() -> str:
    """The workspace this thread is serving ("" when none: local mode, unattributed, background work)."""
    return getattr(_current, "workspace", "") or ""


def set_current_workspace(workspace: Optional[str]) -> None:
    """Name the workspace this thread serves (None / "" clears it)."""
    _current.workspace = str(workspace or "")


@contextmanager
def workspace_scope(workspace: Optional[str]) -> Iterator[None]:
    """Rows queued inside belong to `workspace`; the thread's previous workspace is restored after."""
    before = current_workspace()
    set_current_workspace(workspace)
    try:
        yield
    finally:
        set_current_workspace(before)


def per_workspace_cap(max_total: int) -> int:
    """A workspace sub-queue's bound for a queue of `max_total` items."""
    max_total = max(1, int(max_total))
    return min(max_total, max(MIN_PER_WORKSPACE, max_total // SHARE))


class WorkspaceQueue:
    """Thread-safe, never blocks on put. `get` / `get_nowait` raise `queue.Empty` like `queue.Queue`; every item
    taken must be `task_done()`; `unfinished_tasks` counts items put and not yet done (an evicted item is done)."""

    def __init__(self, max_total: int, *, local_drop: str = "new"):
        if local_drop not in ("new", "oldest"):
            raise ValueError("local_drop must be 'new' or 'oldest'")
        self.max_total = max(1, int(max_total))
        self.per_workspace = per_workspace_cap(self.max_total)
        self._local_drop = local_drop
        self._subs: Dict[str, deque] = {}
        self._ring: deque = deque()  # workspaces with items, in drain order
        self._size = 0
        self._unfinished = 0
        self._dropped: Dict[str, int] = {}
        self._cond = threading.Condition()

    # ── put ────────────────────────────────────────────────────────────
    def put(self, workspace: Optional[str], item: Any) -> Tuple[bool, int]:
        """Queue `item` for `workspace`. Returns (accepted, evicted): whether `item` was queued and how many queued
        items were dropped to make room (0 or 1)."""
        ws = str(workspace or "")
        with self._cond:
            sub = self._subs.get(ws)
            cap = self.max_total if ws == "" else self.per_workspace
            evicted = 0
            if sub is not None and len(sub) >= cap:
                if ws == "" and self._local_drop == "new":
                    self._count(ws)
                    return False, 0
                self._evict(ws)
                evicted = 1
            elif self._size >= self.max_total:
                victim = max(self._subs, key=lambda k: len(self._subs[k]))
                if victim == ws == "" and self._local_drop == "new":
                    self._count(ws)
                    return False, 0
                self._evict(victim)
                evicted = 1
            sub = self._subs.get(ws)
            if sub is None:
                sub = self._subs[ws] = deque()
            if not sub:
                self._ring.append(ws)
            sub.append(item)
            self._size += 1
            self._unfinished += 1
            self._cond.notify()
            return True, evicted

    def _evict(self, ws: str) -> None:
        sub = self._subs[ws]
        sub.popleft()
        self._size -= 1
        self._unfinished -= 1
        self._count(ws)
        if not sub:
            self._forget(ws)
        self._cond.notify_all()  # a flush() waiting on unfinished_tasks

    def _count(self, ws: str) -> None:
        self._dropped[ws] = self._dropped.get(ws, 0) + 1

    def _forget(self, ws: str) -> None:
        self._subs.pop(ws, None)
        try:
            self._ring.remove(ws)
        except ValueError:
            pass

    # ── get ────────────────────────────────────────────────────────────
    def _take(self) -> Any:
        ws = self._ring.popleft()
        sub = self._subs[ws]
        item = sub.popleft()
        self._size -= 1
        if sub:
            self._ring.append(ws)  # round-robin: the next item comes from the next workspace
        else:
            self._subs.pop(ws, None)
        return item

    def get_nowait(self) -> Any:
        with self._cond:
            if not self._size:
                raise queue.Empty
            return self._take()

    def get(self, timeout: Optional[float] = None) -> Any:
        end = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            while not self._size:
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    raise queue.Empty
                self._cond.wait(left)
            return self._take()

    def pop_many(self, n: int) -> List[Any]:
        """Up to `n` items, round-robin across workspaces (each must be `task_done()`)."""
        out: List[Any] = []
        with self._cond:
            while self._size and len(out) < n:
                out.append(self._take())
        return out

    def task_done(self, n: int = 1) -> None:
        with self._cond:
            self._unfinished = max(0, self._unfinished - n)
            self._cond.notify_all()

    # ── state ──────────────────────────────────────────────────────────
    @property
    def unfinished_tasks(self) -> int:
        with self._cond:
            return self._unfinished

    def __len__(self) -> int:
        with self._cond:
            return self._size

    def dropped_by_workspace(self) -> Dict[str, int]:
        """Items dropped per workspace ("" = local / unattributed), since start."""
        with self._cond:
            return dict(self._dropped)

    def depth_by_workspace(self) -> Dict[str, int]:
        with self._cond:
            return {k: len(v) for k, v in self._subs.items()}


__all__ = ["MIN_PER_WORKSPACE", "SHARE", "WorkspaceQueue", "current_workspace", "per_workspace_cap",
           "set_current_workspace", "workspace_scope"]
