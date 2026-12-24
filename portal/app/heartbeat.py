"""Tells systemd that the portal is alive. The portal arms the watchdog itself, so a rollback to a release without this module is not killed."""
import asyncio
import contextlib
import os
import socket

HANG_SECONDS = 90
BEAT_SECONDS = 15


def _address() -> str | None:
    value = os.environ.get("NOTIFY_SOCKET") or ""
    return "\0" + value[1:] if value.startswith("@") else value or None


def _tell(channel: socket.socket, message: str) -> None:
    with contextlib.suppress(OSError):
        channel.send(message.encode())


async def _beat(channel: socket.socket) -> None:
    _tell(channel, f"WATCHDOG_USEC={HANG_SECONDS * 1_000_000}")
    while True:
        _tell(channel, "WATCHDOG=1")
        await asyncio.sleep(BEAT_SECONDS)


@contextlib.asynccontextmanager
async def lifespan():
    address = _address()
    if not address:
        yield
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        channel.setblocking(False)
        try:
            channel.connect(address)
        except OSError:
            yield
            return
        task = asyncio.create_task(_beat(channel))
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
