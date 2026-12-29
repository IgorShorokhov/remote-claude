"""Messages that wait for the end of an answer, and the model change that waits with them.

They are kept on the server, one file per chat in the account's own folder: a message goes out when Claude finishes even if the page or the
phone is closed, and every device sees the same list. `advance` is the only place that sends them. It runs at the end of each turn and again
every few seconds, so a restart of the portal or a lost connection delays a message and never loses or doubles it.
"""
import asyncio
import contextlib
import copy
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import agentctl, chat_namer, commands, config, identity, limits, persistent, personal, transcript, users
from .errors import TmuxError
from .history import UUID_RE
from .tasks import keep

log = logging.getLogger(__name__)

MAX_ITEMS = 20
KEEP_EVERY = 3.0
SETTLE = 0.25
STOPPED = "The chat was stopped before these messages were sent"
FAILED = "The last answer ended with an error"
BORN = int(time.time() * 1000)  # a page compares `rev`, so what a restarted portal says is always newer than what the page knew
ITEM_ID = re.compile(r"[0-9a-fA-F-]{8,64}")

_lock = threading.RLock()
_docs: dict[Path, dict] = {}
_running: dict[str, asyncio.Lock] = {}
_notes: dict[str, str] = {}


def _folder() -> Path:
    titles = users.titles_file()
    return titles.parent / (titles.stem + "-queues")


def _path(sid: str) -> Path:
    if not UUID_RE.fullmatch(sid or ""):
        raise ValueError("bad id")
    return _folder() / (sid + ".json")


def _valid(item) -> bool:
    return (isinstance(item, dict) and isinstance(item.get("id"), str) and ITEM_ID.fullmatch(item["id"]) is not None
            and isinstance(item.get("text"), str) and bool(item["text"].strip()))


def _load(sid: str) -> dict:
    path = _path(sid)
    doc = _docs.get(path)
    if doc is None:
        doc = {"items": [], "paused": None, "rev": BORN}
        try:
            if not path.is_symlink():
                data = json.loads(path.read_text())
                items = data.get("items") if isinstance(data, dict) else None
                doc = {"items": [i for i in items if _valid(i)] if isinstance(items, list) else [],
                       "paused": data.get("paused") if isinstance(data.get("paused"), str) else None, "rev": BORN}
        except (OSError, ValueError, AttributeError):
            pass
        _docs[path] = doc
    return doc


def _save(sid: str, doc: dict) -> None:
    path = _path(sid)
    doc["rev"] = max(doc.get("rev", 0) + 1, int(time.time() * 1000))
    if not doc["items"]:
        doc["paused"] = None
        path.unlink(missing_ok=True)
        _docs[path] = doc
        return
    personal.private_dir(path.parent)
    fd, temp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(doc, stream, ensure_ascii=False)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    _docs[path] = doc


@contextlib.contextmanager
def _edit(sid: str):
    """Change a copy and keep it only when it is on the disk: a message the person sees as queued is really saved."""
    with _lock:
        doc = copy.deepcopy(_load(sid))
        yield doc
        try:
            _save(sid, doc)
        except OSError as error:
            raise HTTPException(503, "The queue could not be saved; the message is not queued") from error


def view(sid: str | None) -> dict:
    if not sid or not UUID_RE.fullmatch(sid):
        return {"items": [], "paused": None, "note": None, "rev": 0}
    with _lock:
        doc = _load(sid)
        return {"items": [{"id": i["id"], "text": i["text"], "label": i.get("label") or "", "attach": i.get("attach") or [],
                           "at": i.get("at"), "sending": i.get("state") == "sending"} for i in doc["items"]],
                "paused": doc["paused"], "note": _notes.get(sid) if doc["items"] else None, "rev": doc["rev"]}


def forget(sid: str) -> None:
    """The chat is deleted or cleared: what waited for it goes too."""
    with contextlib.suppress(OSError, ValueError, HTTPException):
        with _edit(sid) as doc:
            doc["items"] = []
    _notes.pop(sid, None)


def add(sid: str, item: dict, first: bool = False) -> bool:
    with _edit(sid) as doc:
        if any(i["id"] == item["id"] for i in doc["items"]):
            return False
        if len(doc["items"]) >= MAX_ITEMS:
            raise HTTPException(409, f"The queue is full ({MAX_ITEMS} messages)")
        doc["items"].insert(0, item) if first else doc["items"].append(item)
    return True


def put_first(chat, body: str) -> None:
    """A message written while the model is being changed: it was meant to go at once, so it stands before the ones that wait."""
    found = agentctl.MESSAGE_ID.search(body)
    text = body[:found.start()].rstrip() if found else body
    add(chat_sid(chat), {"id": found[1] if found else uuid.uuid4().hex, "text": text, "label": text, "attach": [], "at": time.time()}, first=True)
    emit(chat)
    schedule(chat)


def pause(sid: str, reason: str | None) -> None:
    with _lock:
        doc = _load(sid)
        if not doc["items"] or doc["paused"] == reason:
            return
    with _edit(sid) as doc:
        doc["paused"] = reason


def is_command(text: str) -> bool:
    return text.lstrip().startswith("/") and not commands.known(text)


def wire(item: dict) -> str:
    text = item["text"].replace("\r\n", "\n").replace("\r", "\n")
    return text if is_command(text) else f"{text}\n\n<portal-message-id>{item['id']}</portal-message-id>"


def chat_sid(chat) -> str | None:
    return chat.meta.get("sid") or chat.session_id


def emit(chat) -> None:
    chat.emit({"type": "agent_state", "sid": chat.session_id})


def acting_as(chat):
    """The queue works without a page, so it takes the account of the chat's owner, as the chat's own requests would."""
    return acting_for(chat.meta.get("owner"), chat.meta.get("login"))


@contextlib.contextmanager
def acting_for(owner, login):
    owner = users.session_owner(owner)
    tokens = [(users.current, users.current.set(owner)), (users.email, users.email.set(users.email_for(owner) or "")),
              (users.login, users.login.set(login or ""))]
    try:
        yield owner
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def _delivered(sid: str, ident: str) -> bool:
    path = transcript.locate(config.HISTORY_DIR, sid)
    return path is not None and bool(transcript.delivered(path, [ident]))


async def arrived(chat, ident: str, again: bool) -> bool:
    """Whether the chat already has this message. A page that lost its connection sends an unconfirmed message once more, and it must not come twice."""
    sid = chat_sid(chat)
    if ident in chat.taken or not sid or not UUID_RE.fullmatch(sid):
        return ident in chat.taken
    with _lock:
        if any(i["id"] == ident for i in _load(sid)["items"]):
            return True
    return again and await asyncio.to_thread(_delivered, sid, ident)


async def _settle_sending(sid: str) -> None:
    """A message marked as going out when the portal stopped: the history says whether it arrived."""
    with _lock:
        stuck = [dict(i) for i in _load(sid)["items"] if i.get("state") == "sending"]
    for item in stuck:
        arrived = is_command(item["text"]) or await asyncio.to_thread(_delivered, sid, item["id"])
        with _edit(sid) as doc:
            if arrived:
                doc["items"] = [i for i in doc["items"] if i["id"] != item["id"]]
            else:
                for one in doc["items"]:
                    if one["id"] == item["id"]:
                        one.pop("state", None)


def _free(chat) -> bool:
    return chat.alive and chat.ready and not chat.working and chat.seq >= chat.live_after


def _note(sid: str, chat, text: str | None) -> None:
    if _notes.get(sid) == text:
        return
    if text is None:
        _notes.pop(sid, None)
    else:
        _notes[sid] = text
    emit(chat)


async def _send(chat, sid: str, item: dict) -> bool:
    with _edit(sid) as doc:
        mine = next((i for i in doc["items"] if i["id"] == item["id"]), None)
        if mine is None:
            return False
        mine["state"] = "sending"
        item = dict(mine)
    try:
        await chat.say(identity.neutralize(wire(item)))
    except TmuxError as error:
        with _edit(sid) as doc:
            for one in doc["items"]:
                if one["id"] == item["id"]:
                    one.pop("state", None)
        _note(sid, chat, error.detail)
        return False
    with _edit(sid) as doc:
        doc["items"] = [i for i in doc["items"] if i["id"] != item["id"]]
    _notes.pop(sid, None)
    if item["text"].startswith(("<portal-answer", "<portal-watch")):  # the feed draws it as a line of the portal, not as a message of the person
        return True
    chat.emit({"type": "queue_sent", "sid": chat.session_id, "id": item["id"], "text": item["text"]})
    with contextlib.suppress(Exception):
        await chat_namer.on_message(sid, item["text"], chat.name)
    return True


async def advance(chat) -> None:
    """Do the next thing that waited for the end of the answer: first the model change, then one message, then the next round of
    persistent work."""
    sid = chat_sid(chat)
    if not sid or not UUID_RE.fullmatch(sid):
        return
    async with _running.setdefault(chat.name, asyncio.Lock()):
        if not _free(chat):
            return
        with acting_as(chat):
            if chat.switch and chat.switch["phase"] == "waiting":
                await chat.run_switch()
                if not _free(chat):
                    return
            await _settle_sending(sid)
            with _lock:
                doc = _load(sid)
                item = dict(doc["items"][0]) if doc["items"] and not doc["paused"] else None
            if item is None:
                await persistent.step(chat)
                return
            reason = await asyncio.to_thread(limits.block_reason) if await asyncio.to_thread(limits.limited) else None
            if reason:
                _note(sid, chat, reason)
                return
            if _free(chat):
                await _send(chat, sid, item)


def turn_over(chat, failed: bool, service: bool) -> None:
    """Called for every finished turn that is not replayed from the log."""
    sid = chat_sid(chat)
    if not sid or not UUID_RE.fullmatch(sid):
        return
    if not service:
        with contextlib.suppress(HTTPException):
            with acting_as(chat):
                pause(sid, FAILED if failed else None)
        from . import assistant
        if chat.seq > chat.live_after:
            assistant.finished(chat)
    schedule(chat, SETTLE)


def chat_ended(chat) -> None:
    sid = chat_sid(chat)
    if not sid or not UUID_RE.fullmatch(sid):
        return
    with contextlib.suppress(HTTPException):
        with acting_as(chat):
            pause(sid, STOPPED)


def schedule(chat, delay: float = 0.0):
    async def later():
        if delay:
            await asyncio.sleep(delay)
        try:
            await advance(chat)
        except Exception:
            log.exception("the queue of %s did not move", chat.name)
    try:
        return keep(asyncio.get_running_loop().create_task(later()))
    except RuntimeError:
        return None


def _waits(chat) -> bool:
    if chat.switch and chat.switch["phase"] == "waiting":
        return True
    sid = chat_sid(chat)
    if not sid or not UUID_RE.fullmatch(sid):
        return False
    if persistent.holds_awake(sid):
        return True
    with acting_as(chat), _lock:
        doc = _load(sid)
        return bool(doc["items"]) and not doc["paused"]


async def _watch(chat) -> None:
    async with _running.setdefault(chat.name, asyncio.Lock()):
        if chat.alive and chat.working:
            with acting_as(chat):
                await persistent.watch(chat)


async def _guarded(work):
    try:
        await work
    except Exception:
        log.exception("persistent work")


async def _keep_moving():
    while True:
        await asyncio.sleep(KEEP_EVERY)
        try:
            for chat in agentctl.hub.visible(all_users=True):
                if _free(chat) and _waits(chat):
                    schedule(chat)
                elif chat.working and chat.seq >= chat.live_after and persistent.quiet(chat):
                    keep(asyncio.create_task(_guarded(_watch(chat))))
            if agentctl.hub.connected:
                await persistent.tend({chat_sid(c) for c in agentctl.hub.visible(all_users=True) if c.alive})
        except Exception:
            log.exception("queue keeper")


@contextlib.asynccontextmanager
async def lifespan():
    task = asyncio.create_task(_keep_moving())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class Attached(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str = Field(max_length=300)
    file: str = Field(max_length=300)
    dir: str = Field(max_length=4096)
    path: str | None = Field(default=None, max_length=4096)
    pct: float = 100


class QueueIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[0-9a-fA-F-]{8,64}$")
    text: str = Field(min_length=1, max_length=70000)
    label: str = Field(default="", max_length=70000)
    attach: list[Attached] = Field(default_factory=list, max_length=50)


class TextIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=70000)
    label: str = Field(default="", max_length=70000)


class OrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[str] = Field(max_length=MAX_ITEMS)


def _check_text(text: str) -> None:
    from .agent_ws import valid_text
    if not valid_text(text):
        raise HTTPException(400, "This message cannot be queued")


def chat_of(sid: str):
    if not UUID_RE.fullmatch(sid):
        raise HTTPException(400, "bad id")
    return next((c for c in agentctl.hub.visible() if chat_sid(c) == sid and c.alive), None)


def build_router() -> APIRouter:
    router = APIRouter()

    def answer(sid: str, chat) -> dict:
        if chat is not None:
            emit(chat)
        return view(sid)

    @router.get("/api/chats/{sid}/queue")
    async def listing(sid: str):
        chat_of(sid)
        return view(sid)

    @router.post("/api/chats/{sid}/queue", status_code=201)
    async def put(sid: str, body: QueueIn):
        chat = chat_of(sid)
        if chat is None:
            raise HTTPException(409, "This chat is not running: send the message as usual")
        _check_text(wire({"id": body.id, "text": body.text}))
        if await arrived(chat, body.id, True):
            return answer(sid, chat)
        add(sid, {"id": body.id, "text": body.text, "label": body.label, "attach": [a.model_dump() for a in body.attach], "at": time.time()})
        schedule(chat)
        return answer(sid, chat)

    @router.patch("/api/chats/{sid}/queue/{ident}")
    async def change(sid: str, ident: str, body: TextIn):
        chat = chat_of(sid)
        _check_text(wire({"id": ident, "text": body.text}))
        with _edit(sid) as doc:
            item = next((i for i in doc["items"] if i["id"] == ident and i.get("state") != "sending"), None)
            if item is None:
                raise HTTPException(409, "This message has already been sent")
            item.update(text=body.text, label=body.label)
        return answer(sid, chat)

    @router.delete("/api/chats/{sid}/queue/{ident}")
    async def drop(sid: str, ident: str):
        chat = chat_of(sid)
        with _edit(sid) as doc:
            left = [i for i in doc["items"] if i["id"] != ident or i.get("state") == "sending"]
            if len(left) == len(doc["items"]):
                raise HTTPException(409, "This message has already been sent")
            doc["items"] = left
        return answer(sid, chat)

    @router.post("/api/chats/{sid}/queue/order")
    async def order(sid: str, body: OrderIn):
        chat = chat_of(sid)
        with _edit(sid) as doc:
            place = {ident: n for n, ident in enumerate(body.ids)}
            doc["items"].sort(key=lambda i: (i.get("state") != "sending", place.get(i["id"], len(place))))
        return answer(sid, chat)

    @router.post("/api/chats/{sid}/queue/resume")
    async def resume(sid: str):
        chat = chat_of(sid)
        if chat is None:
            raise HTTPException(409, "This chat is not running: send a message to wake it")
        pause(sid, None)
        _notes.pop(sid, None)
        schedule(chat)
        return answer(sid, chat)

    @router.post("/api/chats/{sid}/queue/{ident}/now")
    async def now(sid: str, ident: str):
        """Do not wait for the end of the answer: Claude reads the message between its steps."""
        chat = chat_of(sid)
        if chat is None:
            raise HTTPException(409, "This chat is not running: send a message to wake it")
        if chat.switching:
            raise HTTPException(409, "The model is being changed; the message goes right after that")
        await asyncio.to_thread(limits.check)
        async with _running.setdefault(chat.name, asyncio.Lock()):
            with _lock:
                item = next((dict(i) for i in _load(sid)["items"] if i["id"] == ident and i.get("state") != "sending"), None)
            if item is None:
                raise HTTPException(409, "This message has already been sent")
            if not await _send(chat, sid, item):
                raise HTTPException(409, _notes.get(sid) or "The message was not sent")
            pause(sid, None)
        return answer(sid, chat)

    return router
