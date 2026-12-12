import asyncio
import fcntl
import getpass
import os
import pty
import signal
import socket
import termios
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict
from starlette.requests import HTTPConnection

from . import accounts
from .term import MAX_FRAME, _parse_paste, _parse_resize, _winsize

WHITELIST_UNITS = (
    "agent-portal",
    "agent-host",
    "caddy",
    "kasmvnc",
    "kasmvnc-chat",
    "chat-desktop",
    "kasmvnc-antigravity",
    "antigravity-desktop",
    "oauth2-proxy",
    "syncthing@claude",
)


def _require_owner(conn: HTTPConnection) -> None:
    info = conn.scope.get("portal") or {}
    if info.get("role") != "admin" or info.get("email") != accounts.owner():
        raise HTTPException(403, "Owner access required")


class ServiceAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit: str
    action: Literal["restart", "start", "stop"]


def _os_name() -> str:
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return "Ubuntu"


def _uptime_seconds() -> int:
    try:
        raw = Path("/proc/uptime").read_text(encoding="ascii").split()[0]
        return int(float(raw))
    except (OSError, ValueError, IndexError):
        return 0


def _memory_stats() -> dict[str, int]:
    vals: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii", errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].rstrip(":") in ("MemTotal", "MemAvailable"):
                vals[parts[0].rstrip(":")] = int(parts[1]) * 1024
    except (OSError, ValueError):
        pass
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", 0)
    return {"total_bytes": total, "available_bytes": avail, "used_bytes": max(0, total - avail)}


def _disk_stats() -> dict[str, int]:
    try:
        st = os.statvfs("/")
        total = st.f_frsize * st.f_blocks
        avail = st.f_frsize * st.f_bavail
        used = max(0, total - st.f_frsize * st.f_bfree)
        return {"total_bytes": total, "available_bytes": avail, "used_bytes": used}
    except OSError:
        return {"total_bytes": 0, "available_bytes": 0, "used_bytes": 0}


async def _units_status() -> list[dict[str, str]]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "is-active", *WHITELIST_UNITS,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=4.0)
        lines = out.decode("utf-8", "replace").splitlines()
    except (OSError, asyncio.TimeoutError):
        lines = []
    out_list = []
    for idx, name in enumerate(WHITELIST_UNITS):
        state = lines[idx].strip() if idx < len(lines) and lines[idx].strip() else "unknown"
        out_list.append({"name": name, "state": state})
    return out_list


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/ubuntu/status", dependencies=[Depends(_require_owner)])
    async def ubuntu_status():
        units = await _units_status()
        return {
            "host": socket.gethostname(),
            "os": _os_name(),
            "uptime_sec": _uptime_seconds(),
            "user": getpass.getuser(),
            "home": str(Path.home()),
            "can_restart": os.geteuid() == 0,
            "memory": _memory_stats(),
            "disk": _disk_stats(),
            "units": units,
        }

    @router.post("/api/ubuntu/service", dependencies=[Depends(_require_owner)])
    async def ubuntu_service(body: ServiceAction):
        if body.unit not in WHITELIST_UNITS:
            raise HTTPException(400, "Unknown systemd unit")
        if os.geteuid() != 0:
            raise HTTPException(
                501,
                f"Service control is disabled inside the portal sandbox. Run in SSH: sudo systemctl {body.action} {body.unit}",
            )
        proc = await asyncio.create_subprocess_exec(
            "systemctl", body.action, body.unit,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        if proc.returncode != 0:
            raise HTTPException(500, err.decode("utf-8", "replace").strip() or f"systemctl {body.action} failed")
        return {"ok": True, "unit": body.unit, "action": body.action}

    @router.websocket("/api/ubuntu/term")
    async def ubuntu_term(ws: WebSocket):
        info = ws.scope.get("portal") or {}
        if info.get("role") != "admin" or info.get("email") != accounts.owner():
            await ws.close(code=1008)
            return
        await ws.accept()
        master, slave = -1, -1
        proc = None
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=64)
        reading = {"on": False}

        def on_read():
            try:
                chunk = os.read(master, 16384)
            except OSError:
                chunk = b""
            if not chunk:
                try:
                    loop.remove_reader(master)
                except Exception:
                    pass
                reading["on"] = False
                try:
                    q.put_nowait(None)
                except asyncio.QueueFull:
                    pass
                return
            try:
                q.put_nowait(chunk)
            except asyncio.QueueFull:
                try:
                    loop.remove_reader(master)
                except Exception:
                    pass
                reading["on"] = False

        def start_reading():
            if not reading["on"] and master >= 0:
                loop.add_reader(master, on_read)
                reading["on"] = True

        try:
            master, slave = pty.openpty()
            _winsize(master, 80, 24)
            shell_env = {
                "HOME": os.environ.get("HOME", str(Path.home())),
                "USER": getpass.getuser(),
                "TERM": "xterm-256color",
                "COLORTERM": "truecolor",
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
            }

            def setup_tty():
                os.setsid()
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)

            proc = await asyncio.create_subprocess_exec(
                "/bin/bash",
                "-l",
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=shell_env["HOME"],
                env=shell_env,
                preexec_fn=setup_tty,
            )
            os.close(slave)
            slave = -1
            os.set_blocking(master, False)
            start_reading()

            async def pump_out():
                while True:
                    data = await q.get()
                    if data is None:
                        return
                    await ws.send_bytes(data)
                    if not reading["on"] and q.qsize() < 8:
                        start_reading()

            async def pump_in():
                while True:
                    msg = await ws.receive()
                    if not ws.scope.get("portal_valid", lambda: True)():
                        return
                    if msg["type"] == "websocket.disconnect":
                        return
                    data = msg.get("bytes")
                    text = msg.get("text")
                    if text is not None:
                        if len(text.encode("utf-8")) > MAX_FRAME:
                            return
                        try:
                            data = _parse_paste(text)
                        except (ValueError, UnicodeError):
                            return
                        size = _parse_resize(text) if len(text) < 200 else None
                        if size:
                            try:
                                _winsize(master, *size)
                            except OSError:
                                return
                    if data is not None:
                        if len(data) > MAX_FRAME:
                            return
                        view = memoryview(data)
                        tries = 0
                        while view:
                            try:
                                n = os.write(master, view)
                                view = view[n:]
                            except BlockingIOError:
                                tries += 1
                                if tries > 200:
                                    return
                                await asyncio.sleep(0.01)
                            except OSError:
                                return

            async def watch_valid():
                while ws.scope.get("portal_valid", lambda: True)():
                    await asyncio.sleep(2)

            tasks = {asyncio.create_task(pump_out()), asyncio.create_task(pump_in()), asyncio.create_task(watch_valid())}
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except WebSocketDisconnect:
            pass
        finally:
            if master >= 0:
                try:
                    loop.remove_reader(master)
                except Exception:
                    pass
            if proc is not None and proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGHUP)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await proc.wait()
            for fd in (master, slave):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            try:
                await ws.close()
            except Exception:
                pass

    return router
