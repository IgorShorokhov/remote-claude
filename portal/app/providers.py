"""One switch per model vendor for the whole portal, for the hours when Anthropic or Google is down.

Off means: no new chat, no waking of a saved one and no new message goes to that vendor, for the owner too. A reply that is already being
written ends by itself, and nothing in the history changes. The switch holds only in the file below; without the file both vendors are on,
so a broken or missing file never stops the portal.
"""
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from . import accounts
from .errors import TmuxError

NAMES = {"claude": "Anthropic", "agy": "Google"}


def _path():
    return accounts.folder() / "providers.json"


def _read() -> dict:
    data = accounts.read_json(_path(), {})
    return data if isinstance(data, dict) else {}


def enabled(engine: str | None) -> bool:
    row = _read().get(engine or "claude")
    return not (isinstance(row, dict) and row.get("on") is False)


def off() -> list[str]:
    return [name for engine, name in NAMES.items() if not enabled(engine)]


def reason(engine: str | None) -> str:
    return f"{NAMES.get(engine or 'claude', 'This provider')} is switched off by the owner for now. Pick another model in a new chat or try later."


def check(engine: str | None) -> None:
    if not enabled(engine):
        raise TmuxError(503, reason(engine))


def view() -> dict:
    data = _read()
    return {"providers": [{"id": engine, "name": name, "on": enabled(engine),
                           "since": (data.get(engine) or {}).get("at") if isinstance(data.get(engine), dict) else None}
                          for engine, name in NAMES.items()]}


class SwitchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/access/providers")
    def listing():
        return view()

    @router.put("/api/access/providers/{engine}")
    def switch(engine: str, body: SwitchIn, request: Request):
        if engine not in NAMES:
            raise HTTPException(404, "No such provider")
        by = request.scope["portal"]["email"]
        data = _read()
        data[engine] = {"on": body.on, "at": int(time.time()), "by": by}
        accounts.write_json(_path(), data)
        accounts.note(by, "", f"{NAMES[engine]} switched {'on' if body.on else 'off'} for everyone")
        return view()

    return router
