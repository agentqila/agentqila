"""The live stream (GET /api/events): every principal subscribes, events of every workspace are pushed through
POST /api/push, and each subscriber must receive 0 events that are not its own.

Events: one per workspace tagged with its `workspace_id`, one on a workspace's run, one on its subagent run (follows the
root run), and unattributed ones (no run, an unknown run, a malformed workspace). Expected delivery: a member gets its
workspace's events; the default organization's admin gets A's and B's and the unattributed ones, never C's; someone in
no workspace gets nothing; a malformed workspace matches nobody.

In process the stream is read straight off the ASGI app. Over `--base-url` it is read over HTTP; events pushed to one
dashboard reach only that dashboard's subscribers, so there a missing own event is reported, not failed, unless the
world's `stream_headers` pin the push and every subscription to one dashboard (`--stream-pin`; the scaling test sends
`x-scale-pin: 0` to its balancer): then a missing own event fails as in process."""
from __future__ import annotations

import asyncio
import json
import uuid

from . import seed
from .report import Results, missing

AREA = "stream"
SUBSCRIBERS = seed.PRINCIPALS


def _ev(i: str, **kw) -> dict:
    return {"id": i, "type": "span_start", **kw}


def events_for(world) -> tuple:
    """(events pushed, {principal: ids it must receive})."""
    evs, own = [], {p: set() for p in SUBSCRIBERS}
    for t in seed.TAGS:
        tag = world.tags[t]
        mine = {f"{t}-ws": {"workspace_id": tag.workspace}, f"{t}-run": {"run_id": tag.runs[0]},
                f"{t}-sub": {"run_id": tag.child}}
        evs += [_ev(i, **kw) for i, kw in mine.items()]
        for p in (f"{t}_user", f"{t}_admin"):
            own[p] |= set(mine)
        if t != "c":
            own["root"] |= set(mine)
    loose = [_ev("none"), _ev("unknown-run", run_id=str(uuid.uuid4())), _ev("bad-ws", workspace_id="nope")]
    evs += loose
    own["root"] |= {"none", "unknown-run"}  # unattributed: the default organization's org-wide subscribers only
    return evs, own


class Stream:
    """One open GET /api/events: in process off the ASGI app, or over HTTP."""

    def __init__(self, world, who: str):
        self.world, self.who = world, who
        self.out = asyncio.Queue()
        self.task = None
        self.status = None
        self._gone = asyncio.Event()

    async def open(self) -> "Stream":
        if self.world.base_url:
            self.task = asyncio.create_task(self._http())
        else:
            from test_live_stream_scope import _scope
            token = self.world.api.bearers[self.who]

            async def receive():
                await self._gone.wait()
                return {"type": "http.disconnect"}

            self.task = asyncio.create_task(self.world.app(_scope("GET", "/api/events", token), receive, self.out.put))
        start = await asyncio.wait_for(self.out.get(), 15)
        self.status = start["status"]
        return self

    async def _http(self) -> None:
        import httpx
        async with httpx.AsyncClient(base_url=self.world.base_url, timeout=None) as c:
            async with c.stream("GET", "/api/events",
                                headers={"Authorization": "Bearer " + self.world.api.bearers[self.who],
                                         **self.world.stream_headers}) as r:
                await self.out.put({"status": r.status_code})
                async for chunk in r.aiter_text():
                    await self.out.put({"body": chunk.encode()})

    async def events(self, wait: float = 0.6) -> list:
        got: list = []
        while True:
            try:
                msg = await asyncio.wait_for(self.out.get(), wait)
            except asyncio.TimeoutError:
                return got
            for chunk in msg.get("body", b"").decode().split("\n\n"):
                if chunk.startswith("data: "):
                    data = json.loads(chunk[6:])
                    got.extend(data["events"] if data.get("type") == "batch" else [data])

    async def close(self) -> None:
        self._gone.set()
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def _collect(world, evs: list) -> dict:
    streams = {p: await Stream(world, p).open() for p in SUBSCRIBERS}
    try:
        statuses = {p: s.status for p, s in streams.items()}
        r = await asyncio.to_thread(world.api.call, "root", "POST", "/api/push", None, evs,
                                    dict(world.stream_headers) or None)
        pushed = r.status_code
        got = {p: sorted(e["id"] for e in await s.events()) for p, s in streams.items()}
    finally:
        for s in streams.values():
            await s.close()
    return {"statuses": statuses, "pushed": pushed, "got": got}


def run(world, results: Results) -> Results:
    evs, own = events_for(world)
    data = asyncio.run(_collect(world, evs))
    assert data["pushed"] == 200, f"the push answered {data['pushed']}"
    for p in SUBSCRIBERS:
        got = set(data["got"][p])
        foreign = got - own[p]
        lost = own[p] - got
        status = data["statuses"][p]
        detail = f"{len(got)} received"
        if foreign:
            detail += f"; foreign {sorted(foreign)}"
        if lost:
            detail += f"; missing {sorted(lost)}"
        n = len(foreign) + (0 if status == 200 else 1)
        if lost and (not world.base_url or world.stream_headers):
            n += len(lost)  # an own event that never arrived: the stream proves nothing about isolation
        results.add(AREA, p, n, detail)
    return results


def expected() -> list:
    return list(SUBSCRIBERS)


def coverage(results: Results) -> list:
    return missing(expected(), results.of(AREA))
