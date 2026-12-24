"""Folders of the chat list: each account keeps its own, and every device of the account sees the same ones.

A folder holds chat ids in the order the person gave them. A chat lives in one folder at most; a chat without a folder stays in the common list by date."""
import re
import unicodedata

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import prefs, temporary, userstore
from .history import UUID_RE

FILE = "folders.json"
MAX_BYTES = 1024 * 1024
MAX_FOLDERS = 100
MAX_CHATS = 2000
MAX_NAME = 60
ID = re.compile(r"[0-9a-f]{32}")


class CreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    name: str = Field(max_length=200)
    chat: str | None = Field(default=None, max_length=36)


class ChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=200)
    move: bool = False
    before: str | None = Field(default=None, max_length=36)


class PlaceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chat: str = Field(max_length=36)
    folder: str | None = Field(default=None, max_length=32)
    before: str | None = Field(default=None, max_length=36)


def clean_name(value: str) -> str:
    text = " ".join("".join(" " if unicodedata.category(c)[0] == "C" else c for c in value).split())[:MAX_NAME].strip()
    if not text:
        raise HTTPException(422, "Give the folder a name")
    return text


def _valid(data: dict) -> list[dict]:
    out, seen, used = [], set(), set()
    rows = data.get("folders")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not ID.fullmatch(row["id"]) or row["id"] in used:
            continue
        chats = []
        for sid in row.get("chats") if isinstance(row.get("chats"), list) else []:
            if isinstance(sid, str) and UUID_RE.fullmatch(sid) and sid not in seen:
                seen.add(sid)
                chats.append(sid)
        used.add(row["id"])
        name = row.get("name")
        out.append({"id": row["id"], "name": name if isinstance(name, str) and name else "Folder", "chats": chats})
    return out


def load() -> list[dict]:
    """An unreadable file must not take the chat list with it."""
    try:
        with userstore.store(prefs.FOLDER) as fd:
            return _valid(prefs._read(fd, FILE, MAX_BYTES))
    except (HTTPException, OSError):
        return []


def _change(step) -> list[dict]:
    with userstore.store(prefs.FOLDER) as fd:
        folders = _valid(prefs._read(fd, FILE, MAX_BYTES))
        step(folders)
        prefs._write(fd, {"folders": folders}, FILE)
        return folders


def _find(folders: list[dict], fid: str) -> dict:
    row = next((f for f in folders if f["id"] == fid), None)
    if row is None:
        raise HTTPException(404, "This folder no longer exists")
    return row


def _chat(sid: str) -> str:
    if not UUID_RE.fullmatch(sid):
        raise HTTPException(400, "bad id")
    if temporary.is_temporary(sid):
        raise HTTPException(409, "The temporary chat stays outside folders")
    return sid


def _take(folders: list[dict], sid: str) -> None:
    for row in folders:
        if sid in row["chats"]:
            row["chats"].remove(sid)


def create(fid: str, name: str, chat: str | None = None) -> list[dict]:
    name = clean_name(name)
    sid = _chat(chat) if chat else None

    def step(folders):
        if any(f["id"] == fid for f in folders):
            return
        if len(folders) >= MAX_FOLDERS:
            raise HTTPException(409, f"There can be at most {MAX_FOLDERS} folders")
        if sid:
            _take(folders, sid)
        folders.insert(0, {"id": fid, "name": name, "chats": [sid] if sid else []})
    return _change(step)


def change(fid: str, body: ChangeIn) -> list[dict]:
    name = clean_name(body.name) if body.name is not None else None

    def step(folders):
        row = _find(folders, fid)
        if name is not None:
            row["name"] = name
        if body.move and body.before != fid:
            folders.remove(row)
            at = next((i for i, f in enumerate(folders) if f["id"] == body.before), len(folders))
            folders.insert(at, row)
    return _change(step)


def remove(fid: str) -> list[dict]:
    """Only the folder goes; its chats return to the common list."""
    return _change(lambda folders: folders.remove(_find(folders, fid)))


def place(sid: str, folder: str | None, before: str | None) -> list[dict]:
    sid = _chat(sid)

    def step(folders):
        target = _find(folders, folder) if folder else None
        if target is None:
            _take(folders, sid)
            return
        if before == sid:
            return
        if sid not in target["chats"] and len(target["chats"]) >= MAX_CHATS:
            raise HTTPException(409, "This folder is full")
        _take(folders, sid)
        chats = target["chats"]
        chats.insert(chats.index(before) if before in chats else len(chats), sid)
    return _change(step)


def forget(sid: str) -> None:
    try:
        if any(sid in f["chats"] for f in load()):
            _change(lambda folders: _take(folders, sid))
    except (HTTPException, OSError):
        pass


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/prefs/folders")
    def read():
        return {"folders": load()}

    @router.post("/api/prefs/folders", status_code=201)
    def add(body: CreateIn):
        return {"folders": create(body.id, body.name, body.chat)}

    @router.put("/api/prefs/folders/place")
    def put(body: PlaceIn):
        return {"folders": place(body.chat, body.folder, body.before)}

    @router.patch("/api/prefs/folders/{fid}")
    def patch(fid: str, body: ChangeIn):
        return {"folders": change(fid, body)}

    @router.delete("/api/prefs/folders/{fid}")
    def delete(fid: str):
        return {"folders": remove(fid)}

    return router
