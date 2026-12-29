"""What the chat list shows beside a chat: it works, it asks, or its answer is ready and nobody has looked at it yet (decision 348).

"Ready" is kept on the server, so an answer read on the phone is not marked on the computer."""
import asyncio
import json
import logging
import os
import threading
import time

from fastapi import APIRouter, HTTPException

from . import agentctl, config, persistent, temporary, users
from .history import UUID_RE

log = logging.getLogger(__name__)
KEPT = 300
_lock = threading.RLock()
_unread: dict[str, dict[str, float]] | None = None


def _file():
    return config.HOME / ".local" / "state" / "agent-portal" / "unread.json"


def _all() -> dict[str, dict[str, float]]:
    global _unread
    if _unread is None:
        try:
            data = json.loads(_file().read_text())
        except (OSError, ValueError):
            data = {}
        _unread = {uid: {sid: at for sid, at in rows.items() if UUID_RE.fullmatch(sid) and isinstance(at, (int, float))}
                   for uid, rows in (data.items() if isinstance(data, dict) else ()) if isinstance(rows, dict)}
    return _unread


def _save() -> None:
    path = _file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(".unread.tmp")
        temp.write_text(json.dumps(_all()))
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except OSError:
        log.warning("the list of unread answers could not be saved")


def ready(uid: str, sid: str | None) -> None:
    if not sid or not UUID_RE.fullmatch(sid):
        return
    with _lock:
        rows = {**_all().get(uid, {}), sid: time.time()}
        _all()[uid] = dict(sorted(rows.items(), key=lambda row: row[1])[-KEPT:])
        _save()


def looked(uid: str, sid: str) -> None:
    with _lock:
        if _all().get(uid, {}).pop(sid, None) is not None:
            _save()


def of(uid: str) -> dict[str, str]:
    with _lock:
        out = {sid: "ready" for sid in _all().get(uid, {}) if not temporary.is_temporary(sid)}
    for chat in agentctl.hub.visible():
        sid = chat.meta.get("sid") or chat.session_id
        if not sid:
            continue
        if chat.requests:
            out[sid] = "asks"
        elif chat.working or persistent.quiet(chat) or getattr(chat, "waiting", None) is not None or getattr(chat, "helpers", None):
            out[sid] = "works"
    return out


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/chats/marks")
    async def read():
        return {"marks": of(users.uid())}

    @router.post("/api/chats/{sid}/seen")
    async def seen(sid: str):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, "bad id")
        await asyncio.to_thread(looked, users.uid(), sid)
        return {"ok": True}

    return router
