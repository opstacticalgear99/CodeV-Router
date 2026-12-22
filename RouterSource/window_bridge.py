"""Keep the SSH process and both ends of the Router channel local to this window."""

import asyncio
import os
import signal
import sqlite3
import sys
from pathlib import Path


def internal_router(root):
    database = root / "router.sqlite3"
    if not database.exists():
        return False
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_meta'").fetchone():
            return False
        settings = dict(db.execute("SELECT name,value FROM desktop_meta"))
    enabled = os.getenv("CODETUBE_ROUTER_ENABLED", settings.get("enabled"))
    return enabled == "1" and not settings.get("endpoint")


async def send(reader, channel):
    while data := await reader.read(65536):
        await channel.send_bytes(data)


async def receive(channel, writer):
    from aiohttp import WSMsgType

    async for message in channel:
        if message.type != WSMsgType.BINARY:
            raise ConnectionError("Router message format error")
        writer.write(message.data)
        await writer.drain()
    raise ConnectionError("Window connection to Router has been lost")


async def run_bridge(path, key, command):
    from aiohttp import ClientSession, UnixConnector
    from window_route import until_closed

    loop = asyncio.get_running_loop()
    endpoint = "http://localhost/desktop/ws4"
    headers = {"Authorization": "Bearer " + key}
    async with ClientSession(connector=UnixConnector(path=str(path)), headers=headers) as client:
        async with client.ws_connect(endpoint) as window:
            ticket = await window.receive_str(timeout=10)
            async with client.ws_connect(endpoint, headers={"X-CodeV-Window": ticket}) as relay:
                if await window.receive_str(timeout=10) != "ready":
                    raise ConnectionError("Router is not bound to the current window")
                reader = asyncio.StreamReader()
                await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
                transport, protocol = await loop.connect_write_pipe(
                    asyncio.streams.FlowControlMixin, sys.stdout.buffer
                )
                writer = asyncio.StreamWriter(transport, protocol, None, loop)
                ssh = await asyncio.create_subprocess_exec(
                    *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
                )
                try:
                    await until_closed(send(reader, window), receive(relay, ssh.stdin),
                                       send(ssh.stdout, relay), receive(window, writer))
                finally:
                    if ssh.returncode is None:
                        try:
                            ssh.terminate()
                        except ProcessLookupError:
                            pass
                        await ssh.wait()


async def main(command):
    import desktop
    from keyring.backends.macOS import Keyring

    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    await asyncio.wait_for(desktop.call({"op": "catalog"}), 30)
    key = Keyring().get_password(desktop.KEY_SERVICE, "client")
    if not key:
        raise RuntimeError("Unable to read Router client key")
    await run_bridge(desktop.SOCKET, key, command)


if __name__ == "__main__":
    command = sys.argv[1:]
    if not internal_router(Path.home() / "Library/Application Support/CodeVRouter"):
        os.execv(command[0], command)
    try:
        asyncio.run(main(command))
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        reason = {403: "Window authorization denied", 404: "Check that ws4-CodeX is enabled and the Router version",
                  401: "Router client authentication failed"}.get(getattr(exc, "status", None))
        if not reason:
            reason = str(exc) if isinstance(exc, (RuntimeError, ConnectionError)) else type(exc).__name__
        print("ws4 window relay connection failed ·", reason, file=sys.stderr)
        sys.exit(1)
