"""
Live updates. PostgreSQL announces changes (NOTIFY freight_changes, see schema.sql); one listener per
web process passes them to every open page over Server-Sent Events. The page then reloads only its
live parts (htmx). Bursts (the collector updating many rows) are merged into one event per second.
"""
import asyncio
import logging

import psycopg

from . import config

log = logging.getLogger("live")
_clients: set[asyncio.Queue] = set()
_task: asyncio.Task | None = None


def subscribe() -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=5)
    _clients.add(q)
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    _clients.discard(q)


def _broadcast(what: str) -> None:
    for q in list(_clients):
        if q.empty():                 # one pending event per page is enough
            q.put_nowait(what)


KEEPALIVE = 30          # seconds without changes before the connection is checked (SELECT 1)


async def _listen() -> None:
    """v5.3.12: waits with notifies(timeout=1) - the wait ends by itself, nothing is cancelled. (Before: asyncio.wait_for
    cancelled the wait, which closed the listener: it reconnected after every quiet 30 s and after every change, and a
    change in that second was missed.) Changes are also caught by a handler while the keep-alive query runs."""
    delay = 1
    while True:
        try:
            async with await psycopg.AsyncConnection.connect(config.DATABASE_URL, autocommit=True) as conn:
                pending: set[str] = set()
                conn.add_notify_handler(lambda n: pending.add(n.payload))
                await conn.execute("LISTEN freight_changes")
                log.info("Listening for changes")
                delay = 1
                quiet = 0.0
                while True:
                    async for n in conn.notifies(timeout=1.0):
                        pending.add(n.payload)
                    if pending:
                        _broadcast(",".join(sorted(pending)))
                        pending.clear()
                        quiet = 0.0
                    else:
                        quiet += 1.0
                        if quiet >= KEEPALIVE:
                            await conn.execute("SELECT 1")     # the connection is still alive (a dead one raises)
                            quiet = 0.0
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("Live updates listener: %r (retrying in %ss)", e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


def start() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_listen())


async def stop() -> None:
    if _task:
        _task.cancel()


async def stream(request):
    """The /events response body: a 'change' event when data changed, a comment every 25 s to keep it open."""
    q = subscribe()
    try:
        yield "retry: 5000\n\n"
        while True:
            if await request.is_disconnected():
                break
            try:
                what = await asyncio.wait_for(q.get(), timeout=25)
                yield f"event: change\ndata: {what}\n\n"
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"
    finally:
        unsubscribe(q)
