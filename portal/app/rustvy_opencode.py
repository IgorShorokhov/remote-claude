import json
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from . import api_agent_tools, config, fsroots, identity, opencode_client, outbox, personal, rustvy, uploads, users
from .transcript import _args as tool_args, status as transcript_status


PAGE_ITEMS = 200
UPLOAD_MAX = 250 * 1024 * 1024
ATTACHMENTS = "attachments"
DEFAULT_MODEL = "kimi-k3.1-pro-highspeed"
DEFAULT_EFFORT = "max"
DEFAULT_TITLES = ("New chat", "New Rustvy Opencode chat")
SHOWN_KINDS = ("user", "assistant", "thinking", "tool", "tool_result", "interrupted")


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="New chat", min_length=1, max_length=120)
    path: str = Field(default="", max_length=4096)


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str = Field(default=DEFAULT_MODEL, max_length=256)
    effort: str = Field(default=DEFAULT_EFFORT, max_length=16)


class MessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=60000)
    model: str = Field(default=DEFAULT_MODEL, max_length=256)
    effort: str = Field(default=DEFAULT_EFFORT, max_length=16)


class CompactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: str = Field(max_length=32)
    confirm_idle: bool = False


def account_allowed() -> None:
    if not users.device_uid():
        raise HTTPException(403, "The portal account is not verified")


def folder(path: Path) -> Path:
    missing, probe = [], path
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    for part in reversed(missing):
        try:
            part.mkdir()
        except FileExistsError:
            pass
        os.chmod(part, 0o700)
    return path


def base_dir() -> Path:
    return users.chat_root().parent / "rustvy-opencode" / users.uid()


def chat_dir(sid: str) -> Path:
    return base_dir() / sid if re.fullmatch(r"[0-9a-f]{32}", sid or "") else base_dir()


def state_dir() -> Path:
    return folder(Path(os.environ.get("PORTAL_RUSTVY_OPENCODE_STATE", str(config.HOME / ".local/state/agent-portal/rustvy-opencode-chats"))))


def db_path() -> Path:
    return state_dir() / (users.uid() + ".sqlite3")


@contextmanager
def database():
    path = db_path()
    folder(path.parent)
    fresh = not path.exists()
    db = sqlite3.connect(path, timeout=10)
    if fresh:
        os.chmod(path, 0o600)
    db.row_factory = sqlite3.Row
    try:
        db.execute("CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, title TEXT NOT NULL, model TEXT NOT NULL, "
                   "effort TEXT NOT NULL, chosen INTEGER NOT NULL DEFAULT 0, session_id TEXT NOT NULL DEFAULT '', "
                   "path TEXT NOT NULL DEFAULT '', client_ids TEXT NOT NULL DEFAULT '{}', uid TEXT NOT NULL DEFAULT 'owner')")
        columns = {row[1] for row in db.execute("PRAGMA table_info(chats)")}
        for name, kind, default in (("session_id", "TEXT", "''"), ("path", "TEXT", "''"), ("client_ids", "TEXT", "'{}'"), ("uid", "TEXT", "'owner'")):
            if name not in columns:
                db.execute(f"ALTER TABLE chats ADD COLUMN {name} {kind} NOT NULL DEFAULT {default}")
        yield db
        db.commit()
    finally:
        db.close()


def get_chat(db, sid: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{32}", sid or ""):
        raise HTTPException(404, "Chat not found")
    row = db.execute("SELECT * FROM chats WHERE id=?", (sid,)).fetchone()
    if not row:
        raise HTTPException(404, "Chat not found")
    return dict(row)


def workspace(row: dict) -> Path:
    path = Path(row.get("path") or chat_dir(row["id"]))
    return folder(path)


def outbox_dir(row: dict) -> Path:
    return workspace(row) / "outbox"


def attached_files(row: dict, text: str) -> list[dict]:
    first = text.split("\n", 1)[0]
    if not first.startswith("Attached files"):
        return []
    inside = (workspace(row) / ATTACHMENTS).resolve()
    out = []
    for name in re.findall(r"(/[^\s,]+)", first)[:8]:
        target = Path(name)
        try:
            resolved = target.resolve()
            if resolved.parent != inside or not resolved.is_file() or resolved.stat().st_size > 20 * 1024 * 1024:
                continue
            suffix = resolved.suffix.lower()
            if suffix not in api_agent_tools.IMAGE_TYPES and suffix != ".pdf":
                continue
            out.append({"uri": resolved.as_uri(), "name": resolved.name})
        except OSError:
            continue
    return out


def system_prompt(row: dict) -> str:
    owner = (row.get("uid") or users.uid()) == users.primary_id()
    token = users.current.set(row.get("uid") or users.uid())
    try:
        sections = [identity.common(identity.OWNER if owner else identity.GUEST, outbox=True, skills=True)]
        sections += [title + "\n\n" + identity.neutralize(body) for title, body in personal.parts()]
    finally:
        users.current.reset(token)
    note = (
        "\n\nYou are Rustvy Opencode in the web portal: a chat with its own history, running through the OpenCode V2 server. "
        f"Your tools run on this server (Ubuntu VPS), starting in this chat's folder {workspace(row)}. "
        "Read a file before you edit it; prefer the edit tool to rewriting whole files. "
        "Files the account attaches are in ./attachments; their paths are listed in the first line of the message "
        '("Attached files (read them first): ..."); pictures among them are shown to you. '
        f"A file for the account to download must be written to {outbox_dir(row)} — a file left anywhere else in this folder shows no download card."
    )
    if not owner:
        note += ("\n\nThis is a guest account. Work in this chat's folder and the account's own files. Never read, print or copy "
                 "secrets: .env files, ~/.ssh, private keys, OAuth tokens, infra/private, the portal's state folders or other accounts' "
                 "chats. Do not use sudo, do not change the portal, its services, firewall or network, and do not touch the owner's projects.")
    return "\n\n".join(sections) + note


def short_title(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("Attached files")]
    title = re.sub(r"\s+", " ", lines[0] if lines else "Files")
    return title if len(title) <= 60 else title[:57].rsplit(" ", 1)[0] + "…"


def running(sid: str, active: set[str] | None = None) -> bool:
    with database() as db:
        row = get_chat(db, sid)
    if not row["session_id"]:
        return False
    return row["session_id"] in (active if active is not None else opencode_client.active())


def busy_map() -> dict[str, bool]:
    active = opencode_client.active()
    with database() as db:
        rows = [dict(row) for row in db.execute("SELECT id,session_id FROM chats")]
    return {row["id"]: bool(row["session_id"]) and row["session_id"] in active for row in rows}


def tool_text(content) -> str:
    parts = []
    for part in content or []:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type") == "text":
            parts.append(str(part.get("text") or ""))
        elif isinstance(part, dict) and part.get("type") in ("image", "image_url"):
            parts.append("[image returned by tool]")
    return "\n".join(parts)


def error_text(error) -> str:
    if isinstance(error, dict):
        return str(error.get("message") or json.dumps(error, ensure_ascii=False))
    return str(error or "Tool failed")


def project_messages(messages: list[dict], sid: str, active: set[str]) -> list[dict]:
    items = []
    for message in messages:
        kind = message.get("type")
        timestamp = datetime.fromtimestamp((message.get("time") or {}).get("created", 0) / 1000, timezone.utc).isoformat()
        if kind == "user":
            metadata = message.get("metadata") or {}
            item = {"id": message["id"], "kind": "user", "text": message.get("text") or "", "ts": timestamp}
            client_id = metadata.get("portal_client_id")
            if client_id:
                item["client_id"] = client_id
            items.append(item)
            continue
        if kind == "idle":
            if message.get("outcome") == "failed" and message.get("error"):
                items.append({"id": message["id"] + ":error", "kind": "turn_error", "text": error_text(message["error"]),
                              "reason": error_text(message["error"]), "ts": timestamp})
            continue
        if kind != "assistant":
            continue
        for part in message.get("content") or []:
            ptype = part.get("type")
            if ptype == "text" and isinstance(part.get("text"), str) and part["text"].strip():
                items.append({"id": message["id"] + ":text", "kind": "assistant", "text": part["text"],
                              "ts": timestamp, "step": message["id"], "final": False})
            elif ptype == "reasoning" and isinstance(part.get("text"), str) and part["text"].strip():
                items.append({"id": message["id"] + ":reasoning", "kind": "thinking", "text": part["text"],
                              "ts": timestamp, "step": message["id"]})
            elif ptype == "tool":
                state = part.get("state") or {}
                status = state.get("status")
                tool_id = part.get("id") or message["id"]
                items.append({"id": tool_id, "kind": "tool", "name": part.get("name") or "tool",
                              "args": tool_args(part.get("name") or "tool", state.get("input") or {}), "pending": status not in ("completed", "error"), "ts": timestamp})
                if status in ("completed", "error"):
                    text = tool_text(state.get("content")) or (error_text(state.get("error")) if status == "error" else "")
                    items.append({"id": tool_id + ":result", "kind": "tool_result", "tool_id": tool_id,
                                  "text": text, "error": status == "error", "ts": timestamp})
            elif ptype == "patch":
                items.append({"id": message["id"] + ":patch", "kind": "tool", "name": "patch",
                              "args": {"files": part.get("files") or []}, "ts": timestamp})
        if message.get("error"):
            items.append({"id": message["id"] + ":error", "kind": "turn_error", "text": error_text(message["error"]),
                          "reason": error_text(message["error"]), "ts": timestamp})
    last_user = max((i for i, item in enumerate(items) if item["kind"] == "user"), default=None)
    last_user_message = max((i for i, message in enumerate(messages) if message.get("type") == "user"), default=-1)
    last_idle = max((i for i, message in enumerate(messages) if message.get("type") == "idle"), default=-1)
    has_pending_work = 0 <= last_user_message < last_idle < len(messages) - 1
    if sid not in active and last_user is not None and has_pending_work and not any(item["kind"] == "turn_error" for item in items):
        items.append({"id": "cut", "kind": "interrupted", "ts": items[-1]["ts"] if items else datetime.now(timezone.utc).isoformat()})
    if items:
        assistants = [item for item in items if item["kind"] == "assistant"]
        if assistants and sid not in active:
            assistants[-1]["final"] = True
    return items


def history(row: dict, active: set[str] | None = None) -> tuple[list[dict], bool, dict]:
    active = active if active is not None else opencode_client.active()
    if not row["session_id"]:
        return [], False, {"tokens": {}}
    messages = opencode_client.all_messages(row["session_id"])
    busy = row["session_id"] in active
    items = project_messages(messages, row["session_id"], active)
    usage = next((m.get("tokens") for m in reversed(messages) if m.get("type") == "assistant" and m.get("tokens")), {})
    return items, busy, {"tokens": usage}


def ensure_session(row: dict) -> dict:
    if row["session_id"]:
        return row
    created = opencode_client.create_session(row["title"], str(workspace(row)), row["model"] or DEFAULT_MODEL,
                                             row["effort"] or DEFAULT_EFFORT, row.get("uid") or users.uid(), row["id"])
    with database() as db:
        db.execute("UPDATE chats SET session_id=? WHERE id=?", (created["id"], row["id"]))
    row["session_id"] = created["id"]
    return row


def prepare(row: dict) -> None:
    opencode_client.sync_provider()
    ensure_session(row)
    opencode_client.instructions(row["session_id"], system_prompt(row))


def select_model(body_model: str, effort: str, saved: dict, text: str) -> tuple[str, str, str]:
    if body_model != rustvy.AUTO:
        return body_model, rustvy.fit_effort(body_model, effort) or "medium", "fixed"
    if saved["chosen"] and saved["model"]:
        return saved["model"], rustvy.fit_effort(saved["model"], saved["effort"]) or "medium", "chat"
    picked = rustvy.choose(text)
    return picked["model"], picked["effort"] or "medium", picked["source"]


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/rustvy-opencode")

    @router.get("/status")
    def status():
        account_allowed()
        state = rustvy.provider_status()
        available = opencode_client.ready()
        rows = rustvy.available() if state["ready"] and available else []
        return {"ready": state["ready"] and available and bool(rows), "provider": state["provider"], "key_status": state["key_status"],
                "opencode": available, "version": opencode_client.VERSION, "models": rows, "efforts": list(rustvy.EFFORTS),
                "auto": rustvy.decision.available(), "key_note": "The key belongs to API Agent and changes only there"}

    @router.get("/models")
    def model_list():
        account_allowed()
        opencode_client.sync_provider()
        return {"models": rustvy.available(), "efforts": list(rustvy.EFFORTS), "auto": rustvy.decision.available()}

    @router.get("/chats")
    def chats():
        account_allowed()
        with database() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM chats ORDER BY rowid DESC")]
        busy = busy_map()
        return {"chats": [{**row, "running": busy.get(row["id"], False)} for row in rows]}

    @router.post("/chats", status_code=201)
    def create(body: ChatInput):
        account_allowed()
        opencode_client.sync_provider()
        sid = uuid.uuid4().hex
        if body.path:
            info = fsroots.home_path(body.path)
            if not info["exists"]:
                return JSONResponse(status_code=409, content={"error": "missing_path", **info})
            root = Path(info["absolute_path"])
        else:
            root = chat_dir(sid)
        folder(root)
        if DEFAULT_MODEL not in [item["id"] for item in rustvy.available()]:
            raise HTTPException(503, "The default Kimi K3.1 Pro Highspeed model is not listed by the provider")
        row = {"id": sid, "title": body.title, "model": DEFAULT_MODEL, "effort": DEFAULT_EFFORT, "chosen": 1,
               "session_id": "", "path": str(root), "uid": users.uid()}
        created = opencode_client.create_session(body.title, str(root), DEFAULT_MODEL, DEFAULT_EFFORT, users.uid(), sid)
        with database() as db:
            db.execute("INSERT INTO chats(id,title,model,effort,chosen,session_id,path,uid) VALUES (?,?,?,?,?,?,?,?)",
                       (sid, body.title, DEFAULT_MODEL, DEFAULT_EFFORT, 1, created["id"], str(root), users.uid()))
        opencode_client.instructions(created["id"], system_prompt(row | {"session_id": created["id"]}))
        return {**row, "session_id": created["id"], "running": False}

    @router.patch("/chats/{sid}")
    def rename(sid: str, body: ChatInput):
        account_allowed()
        with database() as db:
            row = get_chat(db, sid)
            db.execute("UPDATE chats SET title=? WHERE id=?", (body.title, sid))
        if row["session_id"]:
            opencode_client.rename(row["session_id"], body.title)
        return {**row, "title": body.title}

    @router.delete("/chats/{sid}")
    def delete(sid: str):
        account_allowed()
        with database() as db:
            row = get_chat(db, sid)
        if row["session_id"]:
            if running(sid):
                opencode_client.stop(row["session_id"])
            opencode_client.delete(row["session_id"])
        with database() as db:
            db.execute("DELETE FROM chats WHERE id=?", (sid,))
        folder(chat_dir(sid))
        shutil.rmtree(chat_dir(sid), ignore_errors=True)
        return {"ok": True}

    @router.put("/chats/{sid}/settings")
    def settings(sid: str, body: SettingsInput):
        account_allowed()
        if running(sid):
            raise HTTPException(409, "Stop the task before changing the model")
        if body.effort == "default":
            body.effort = "medium"
        if body.effort not in rustvy.EFFORTS:
            raise HTTPException(422, "Unknown effort")
        with database() as db:
            row = get_chat(db, sid)
        if body.model == rustvy.AUTO:
            with database() as db:
                db.execute("UPDATE chats SET model='',effort=?,chosen=0 WHERE id=?", (body.effort, sid))
            return {"id": sid, "model": "", "effort": body.effort, "chosen": 0}
        if body.model not in [item["id"] for item in rustvy.available()]:
            raise HTTPException(422, "The provider does not list this model")
        effort = rustvy.fit_effort(body.model, body.effort) or "medium"
        if row["session_id"]:
            opencode_client.switch_model(row["session_id"], body.model, effort)
        with database() as db:
            db.execute("UPDATE chats SET model=?,effort=?,chosen=1 WHERE id=?", (body.model, effort, sid))
        return {"id": sid, "model": body.model, "effort": effort, "chosen": 1}

    @router.get("/chats/{sid}/transcript")
    def chat_transcript(sid: str, after: int | None = None, before: int | None = None, tail: int = 0, state: str = ""):
        account_allowed()
        with database() as db:
            row = get_chat(db, sid)
        if not row["session_id"]:
            items, busy = [], False
        else:
            items, busy, _ = history(row)
        total = len(items)
        if before is not None:
            end = max(0, min(before, total))
            start = max(0, end - PAGE_ITEMS)
        elif after is not None:
            start, end = min(max(0, after), total), total
        elif tail:
            start, end = max(0, total - PAGE_ITEMS), total
        else:
            start, end = max(0, total - PAGE_ITEMS), total
        return {"session_id": sid, "bound": True, "file": True, "size": total, "next": total, "start": start,
                "items": items[start:end], "status": transcript_status(items) if busy else "idle"}

    @router.get("/sessions/{sid}/transcript")
    def session_transcript(sid: str, after: int | None = None, before: int | None = None, tail: int = 0, state: str = ""):
        return chat_transcript(sid, after, before, tail, state)

    @router.get("/chats/{sid}/prompt")
    @router.get("/sessions/{sid}/prompt")
    def session_prompt(sid: str):
        account_allowed()
        with database() as db:
            get_chat(db, sid)
        return {"prompt": None}

    @router.get("/chats/{sid}/live")
    def live(sid: str):
        account_allowed()
        with database() as db:
            row = get_chat(db, sid)
        if not row["session_id"]:
            return {"running": False, "events": 0}
        items, busy, usage = history(row)
        text = "\n\n".join(item["text"] for item in items if item["kind"] == "assistant" and not item.get("final")) if busy else ""
        return {"running": busy, "text": text, "events": len(items), "usage": usage, "files": len(outbox.listing(workspace(row)))}

    @router.post("/chats/{sid}/messages", status_code=202)
    def send(sid: str, body: MessageInput):
        account_allowed()
        if not rustvy.provider_status()["ready"]:
            raise HTTPException(503, "provider not connected · no key set")
        if body.effort == "default":
            body.effort = "medium"
        if body.effort not in rustvy.EFFORTS:
            raise HTTPException(422, "Unknown effort")
        with database() as db:
            row = get_chat(db, sid)
        mode = body.model or rustvy.AUTO
        if mode != rustvy.AUTO and mode not in [item["id"] for item in rustvy.available()]:
            raise HTTPException(422, "The provider does not list this model")
        match = re.search(r"\n\n<portal-message-id>([0-9a-f-]{36})</portal-message-id>$", body.text)
        text = body.text[:match.start()] if match else body.text
        client_id = match[1] if match else None
        saved_ids = json.loads(row.get("client_ids") or "{}")
        if client_id and client_id in saved_ids:
            return {"ok": True, "started": False, "duplicate": True, "message_id": saved_ids[client_id]}
        model, effort, source = select_model(mode, body.effort, row, text)
        busy = running(sid)
        prepare(row)
        if not busy or row["model"] != model or row["effort"] != effort:
            opencode_client.switch_model(row["session_id"], model, effort)
        files = attached_files(row, text)
        message = opencode_client.prompt(row["session_id"], text, files, client_id)
        if client_id:
            saved_ids[client_id] = message["id"]
            saved_ids = dict(list(saved_ids.items())[-100:])
        with database() as db:
            db.execute("UPDATE chats SET model=?,effort=?,chosen=1,client_ids=? WHERE id=?",
                       (model, effort, json.dumps(saved_ids), sid))
            if row["title"] in DEFAULT_TITLES:
                title = short_title(text)
                db.execute("UPDATE chats SET title=? WHERE id=?", (title, sid))
                opencode_client.rename(row["session_id"], title)
        return {"ok": True, "started": not busy, "joined": busy, "model": model, "effort": effort, "source": source}

    @router.post("/chats/{sid}/stop")
    def stop(sid: str):
        account_allowed()
        with database() as db:
            row = get_chat(db, sid)
        return {"stopped": bool(row["session_id"]) and opencode_client.stop(row["session_id"])}

    @router.post("/chats/{sid}/compact")
    def compact(sid: str, body: CompactInput):
        account_allowed()
        if body.confirm != sid or not body.confirm_idle:
            raise HTTPException(400, "Confirm the chat is idle")
        if running(sid):
            raise HTTPException(409, "Stop the task before compacting")
        with database() as db:
            row = get_chat(db, sid)
        prepare(row)
        opencode_client.compact(row["session_id"])
        return {"started": True}

    @router.get("/chats/{sid}/outbox")
    def outbox_list(sid: str):
        account_allowed()
        with database() as db:
            row = get_chat(db, sid)
        return {"files": outbox.listing(workspace(row))}

    @router.get("/chats/{sid}/outbox/{name}")
    def outbox_file(sid: str, name: str):
        account_allowed()
        with database() as db:
            row = get_chat(db, sid)
        try:
            fd, size = outbox.open_file(workspace(row), name)
        except outbox.OutboxError as error:
            raise HTTPException(error.status, error.detail) from None
        return StreamingResponse(outbox.stream(fd, size), media_type=outbox.media_type(name), headers=outbox.headers(name, size))

    @router.post("/chats/{sid}/uploads/raw", status_code=201)
    async def upload(sid: str, request: Request, name: str = Query(..., max_length=200)):
        account_allowed()
        with database() as db:
            row = get_chat(db, sid)
        try:
            safe = uploads.clean_name(name)
        except uploads.UploadError as error:
            raise HTTPException(error.status, error.detail) from None
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > UPLOAD_MAX):
            raise HTTPException(413, "File is too large (max 250 MB)")
        place = folder(workspace(row) / ATTACHMENTS)
        stem, dot, ext = uploads.split_name(safe)
        target, attempt = place / safe, 1
        while target.exists():
            attempt += 1
            if attempt > 1000:
                raise HTTPException(409, "Too many files with this name")
            target = place / f"{stem}-{attempt}{dot}{ext}"
        temp, size = place / (".upload-" + uuid.uuid4().hex), 0
        try:
            with open(temp, "wb") as stream:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > UPLOAD_MAX:
                        raise HTTPException(413, "File is too large (max 250 MB)")
                    stream.write(chunk)
            os.chmod(temp, 0o600)
            os.replace(temp, target)
        except OSError:
            raise HTTPException(503, "The file was not saved") from None
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
        return {"path": str(target), "name": target.name, "size": size}

    @router.get("/usage")
    def usage():
        account_allowed()
        return {"available": False}

    return router
