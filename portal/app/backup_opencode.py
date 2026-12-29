import json
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from . import api_agent_run, backup_agent, config, opencode_chats, opencode_client, outbox, uploads
from .transcript import status as transcript_status


DEFAULT_TITLES = backup_agent.DEFAULT_TITLES


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="New chat", min_length=1, max_length=120)


class ModelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str = Field(default="", max_length=256)
    effort: str | None = Field(default=None, max_length=16)


class MessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=60000)
    model: str = Field(default="", max_length=256)
    effort: str = Field(default="medium", max_length=16)


from . import provider_store
CompactInput = provider_store.CompactInput


def state_dir() -> Path:
    return opencode_chats.folder(
        Path(os.environ.get("PORTAL_BACKUP_OPENCODE_STATE", str(config.HOME / ".local/state/agent-portal/backup-opencode-chats")))
    )


def db_path() -> Path:
    return state_dir() / "chats.sqlite3"


@contextmanager
def database():
    path = db_path()
    opencode_chats.folder(path.parent)
    fresh = not path.exists()
    db = sqlite3.connect(path, timeout=10)
    if fresh:
        os.chmod(path, 0o600)
    db.row_factory = sqlite3.Row
    try:
        db.execute("CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, title TEXT NOT NULL, model TEXT NOT NULL, "
                   "effort TEXT NOT NULL, chosen INTEGER NOT NULL DEFAULT 0, session_id TEXT NOT NULL DEFAULT '', "
                   "client_ids TEXT NOT NULL DEFAULT '{}')")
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


def workspace(sid: str) -> Path:
    return opencode_chats.folder(backup_agent.workspace(sid))


def running(sid: str, active: set[str] | None = None) -> bool:
    with database() as db:
        row = get_chat(db, sid)
    if not row["session_id"]:
        return False
    return row["session_id"] in (active if active is not None else opencode_client.active())


def busy_map() -> dict[str, bool]:
    try:
        active = opencode_client.active()
    except HTTPException:
        active = set()
    with database() as db:
        rows = [dict(row) for row in db.execute("SELECT id,session_id FROM chats")]
    return {row["id"]: bool(row["session_id"]) and row["session_id"] in active for row in rows}


def ensure_session(row: dict) -> dict:
    if row["session_id"]:
        return row
    created = opencode_client.create_session(
        row["title"], str(workspace(row["id"])), row["model"], row["effort"] or "medium", "owner", row["id"], provider="backup"
    )
    with database() as db:
        db.execute("UPDATE chats SET session_id=? WHERE id=?", (created["id"], row["id"]))
    row["session_id"] = created["id"]
    return row


def prepare(row: dict) -> None:
    opencode_client.sync_provider("backup")
    ensure_session(row)
    opencode_client.instructions(row["session_id"], backup_agent.system_prompt(row["id"]))


def _models_payload() -> list[dict]:
    rows = backup_agent.catalog(backup_agent.available_models())
    return [{**row, "efforts": list(api_agent_run.EFFORTS)} for row in rows]


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/backup-opencode")

    @router.get("/status")
    def status():
        state = backup_agent.provider_status()
        available = opencode_client.ready()
        return {
            "provider": state["provider"],
            "ready": state["ready"] and available,
            "provider_status": state["provider_status"] if available else "OpenCode V2 is not running or is not ready",
            "key_status": state["key_status"],
            "opencode": available,
            "version": opencode_client.VERSION,
        }

    @router.get("/models")
    def models():
        opencode_client.sync_provider("backup")
        return {"models": _models_payload(), "efforts": list(api_agent_run.EFFORTS)}

    @router.get("/chats")
    def chats():
        with database() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM chats ORDER BY rowid DESC")]
        busy = busy_map()
        out = [{**row, "model_selected": row["chosen"], "running": busy.get(row["id"], False)} for row in rows]
        return {"chats": out, "last": backup_agent.last_model()}

    @router.post("/chats", status_code=201)
    def create(body: ChatInput):
        sid = uuid.uuid4().hex
        workspace(sid)
        with database() as db:
            db.execute("INSERT INTO chats(id,title,model,effort,chosen,session_id) VALUES (?,?,?, ?,0,'')",
                       (sid, body.title, "", "default"))
        return {"id": sid, "title": body.title, "model": "", "effort": "default", "chosen": 0, "model_selected": 0, "running": False}

    @router.patch("/chats/{sid}")
    def rename(sid: str, body: ChatInput):
        with database() as db:
            row = get_chat(db, sid)
            db.execute("UPDATE chats SET title=? WHERE id=?", (body.title, sid))
        if row["session_id"]:
            opencode_client.rename(row["session_id"], body.title)
        return {**row, "title": body.title, "model_selected": row["chosen"]}

    @router.delete("/chats/{sid}")
    def delete(sid: str):
        with database() as db:
            row = get_chat(db, sid)
        if row["session_id"]:
            if running(sid):
                opencode_client.stop(row["session_id"])
            opencode_client.delete(row["session_id"])
        with database() as db:
            db.execute("DELETE FROM chats WHERE id=?", (sid,))
        shutil.rmtree(workspace(sid), ignore_errors=True)
        return {"ok": True}

    @router.put("/chats/{sid}/model")
    @router.put("/chats/{sid}/settings")
    def select_model(sid: str, body: ModelInput):
        if running(sid):
            raise HTTPException(409, "Stop the task before changing the model")
        if not body.model or body.model not in backup_agent.available_models():
            raise HTTPException(422, "The model is not in the provider list")
        effort = body.effort if body.effort in api_agent_run.EFFORTS + ("default",) else None
        with database() as db:
            row = get_chat(db, sid)
            if effort is None:
                effort = row["effort"] or "default"
            send_effort = "medium" if effort == "default" else effort
            if row["session_id"]:
                opencode_client.sync_provider("backup")
                opencode_client.switch_model(row["session_id"], body.model, send_effort, provider="backup")
            db.execute("UPDATE chats SET model=?,effort=?,chosen=1 WHERE id=?", (body.model, effort, sid))
        backup_agent.remember_model(body.model, effort)
        return {"id": sid, "model": body.model, "effort": effort, "chosen": 1, "model_selected": 1}

    @router.get("/chats/{sid}/transcript")
    def chat_transcript(sid: str, after: int | None = None, before: int | None = None, tail: int = 0, state: str = ""):
        with database() as db:
            row = get_chat(db, sid)
        if not row["session_id"]:
            items, busy = [], False
        else:
            items, busy, _ = opencode_chats.history(row["session_id"])
        visible, start, total = opencode_chats.slice_transcript(items, after, before)
        return {"session_id": sid, "bound": True, "file": True, "size": total, "next": total, "start": start,
                "items": visible, "status": transcript_status(items) if busy else "idle"}

    @router.get("/sessions/{sid}/transcript")
    def session_transcript(sid: str, after: int | None = None, before: int | None = None, tail: int = 0, state: str = ""):
        return chat_transcript(sid, after, before, tail, state)

    @router.get("/chats/{sid}/prompt")
    @router.get("/sessions/{sid}/prompt")
    def session_prompt(sid: str):
        with database() as db:
            get_chat(db, sid)
        return {"prompt": None}

    @router.get("/chats/{sid}/live")
    def live(sid: str):
        with database() as db:
            row = get_chat(db, sid)
        if not row["session_id"]:
            return {"running": False, "events": 0}
        items, busy, usage = opencode_chats.history(row["session_id"])
        text = "\n\n".join(item["text"] for item in items if item["kind"] == "assistant" and not item.get("final")) if busy else ""
        return {"running": busy, "text": text, "events": len(items), "usage": usage, "files": len(outbox.listing(workspace(sid)))}

    @router.post("/chats/{sid}/messages", status_code=202)
    def send(sid: str, body: MessageInput):
        if not backup_agent.provider_status()["ready"]:
            raise HTTPException(503, "provider not connected · no key set")
        if body.effort == "default":
            effort = "medium"
        elif body.effort in api_agent_run.EFFORTS:
            effort = body.effort
        else:
            raise HTTPException(422, "Unknown effort")
        with database() as db:
            row = get_chat(db, sid)
        if not row["chosen"] or not row["model"]:
            raise HTTPException(422, "Choose and save a model before sending")
        if body.model and body.model != row["model"]:
            raise HTTPException(422, "Save the selected model before sending")
        if row["model"] not in backup_agent.available_models():
            raise HTTPException(422, "The selected model is not in the provider list")
        match = re.search(r"\n\n<portal-message-id>([0-9a-f-]{36})</portal-message-id>$", body.text)
        text = body.text[:match.start()] if match else body.text
        client_id = match[1] if match else None
        saved_ids = json.loads(row.get("client_ids") or "{}")
        if client_id and client_id in saved_ids:
            return {"ok": True, "started": False, "duplicate": True, "message_id": saved_ids[client_id]}
        busy = running(sid)
        prepare(row)
        opencode_client.switch_model(row["session_id"], row["model"], effort, provider="backup")
        files = opencode_chats.attached_files(workspace(sid), text)
        message = opencode_client.prompt(row["session_id"], text, files, client_id)
        if client_id:
            saved_ids[client_id] = message["id"]
            saved_ids = dict(list(saved_ids.items())[-100:])
        with database() as db:
            db.execute("UPDATE chats SET effort=?,client_ids=? WHERE id=?", (body.effort, json.dumps(saved_ids), sid))
            if row["title"] in DEFAULT_TITLES:
                title = opencode_chats.short_title(text)
                db.execute("UPDATE chats SET title=? WHERE id=?", (title, sid))
                opencode_client.rename(row["session_id"], title)
        return {"ok": True, "started": not busy, "joined": busy, "model": row["model"], "effort": effort}

    @router.post("/chats/{sid}/stop")
    def stop(sid: str):
        with database() as db:
            row = get_chat(db, sid)
        return {"stopped": bool(row["session_id"]) and opencode_client.stop(row["session_id"])}

    @router.post("/chats/{sid}/compact")
    def compact(sid: str, body: CompactInput):
        if body.confirm != sid or not body.confirm_idle:
            raise HTTPException(400, "Confirm the chat is idle")
        if running(sid):
            raise HTTPException(409, "Stop the task before compacting")
        with database() as db:
            row = get_chat(db, sid)
        if not row["session_id"]:
            raise HTTPException(409, "Nothing to compact yet")
        prepare(row)
        opencode_chats.run_compact(row["session_id"], backup_agent.system_prompt(row["id"]), body.instructions)
        return {"started": True}

    @router.get("/chats/{sid}/outbox")
    def outbox_list(sid: str):
        with database() as db:
            get_chat(db, sid)
        return {"files": outbox.listing(workspace(sid))}

    @router.get("/chats/{sid}/outbox/{name}")
    def outbox_file(sid: str, name: str):
        with database() as db:
            get_chat(db, sid)
        return opencode_chats.stream_outbox(workspace(sid), name)

    @router.get("/chats/{sid}/uploads/raw")
    async def upload_progress(sid: str, upload: str = Query(..., max_length=36)):
        return uploads.received(upload)

    @router.post("/chats/{sid}/uploads/raw", status_code=201)
    async def upload(sid: str, request: Request, name: str = Query(..., max_length=200)):
        with database() as db:
            get_chat(db, sid)
        return await opencode_chats.save_upload(workspace(sid), request, name)

    @router.get("/usage")
    def usage():
        return {"available": False}

    return router
