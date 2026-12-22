"""Private, one-use pairing of a desktop RPC stream and its own SSH relay."""

import asyncio
import secrets
import socket

from aiohttp import WSMsgType, web
from weakref import WeakSet
from storage import Failure


async def until_closed(*streams):
    tasks = [asyncio.create_task(stream) for stream in streams]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def forward(source, target):
    async for message in source:
        if message.type != WSMsgType.BINARY:
            raise ConnectionError("Invalid window stream")
        await target.send_bytes(message.data)
    if source.exception():
        raise ConnectionError("Window stream disconnected")


async def shutdown(app):
    await asyncio.gather(*(ws.close(code=1001) for ws in list(app["window_channels"])))


def register(app):
    app["window_routes"] = {}
    app["window_channels"] = WeakSet()
    app.on_shutdown.append(shutdown)
    app.router.add_get("/desktop/ws4", handle)


async def handle(request):
    if request.transport.get_extra_info("socket").family != socket.AF_UNIX:
        raise Failure(403, "Desktop socket required")
    key = request["key"]
    store = request.app["store"]
    pending = request.app["window_routes"]
    ticket = request.headers.get("X-CodeV-Window")
    ws = web.WebSocketResponse(max_msg_size=256 * 1024, compress=False)
    if ticket is not None:
        entry = pending.get(ticket)
        if not entry or entry[0] != key["id"] or entry[1].done():
            raise Failure(403, "Unknown window")
        _, peer = pending.pop(ticket)
        await ws.prepare(request)
        request.app["window_channels"].add(ws)
        if peer.done():
            await ws.close()
            return ws
        closed = asyncio.Event()
        peer.set_result((ws, closed))
        try:
            await closed.wait()
        finally:
            await ws.close()
        return ws

    with store.db() as db:
        row = db.execute(
            "SELECT name FROM connections WHERE id='builtin-ws4' AND type='agent' "
            "AND provider='ws4' AND enabled=1"
        ).fetchone()
    if not row:
        raise Failure(404, "ws4-CodeX unavailable")
    if key["policy"].get("budget") is not None:
        raise Failure(403, "Agent billing unavailable")
    rid = store.start(key, row["name"])
    ticket = secrets.token_urlsafe(32)
    peer = asyncio.get_running_loop().create_future()
    pending[ticket] = (key["id"], peer)
    status = 503
    try:
        await ws.prepare(request)
        request.app["window_channels"].add(ws)
        await ws.send_str(ticket)
        relay, closed = await asyncio.wait_for(peer, 10)
        try:
            await ws.send_str("ready")
            await until_closed(forward(ws, relay), forward(relay, ws))
            status = 200
        finally:
            closed.set()
    except (TimeoutError, ConnectionError):
        status = 503
    finally:
        pending.pop(ticket, None)
        store.finish(rid, "builtin-ws4", status, {}, None,
                     [{"connection_id": "builtin-ws4", "status": status, "transport": "window"}])
        await ws.close()
    return ws
