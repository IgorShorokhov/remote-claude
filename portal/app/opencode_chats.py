import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from fastapi.responses import StreamingResponse

from . import api_agent_tools, opencode_client, outbox, provider_errors, provider_store, uploads
from .transcript import _args as tool_args


PAGE_ITEMS = 200


class CompactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: str = Field(max_length=32)
    confirm_idle: bool = False
    instructions: str = Field(default="", max_length=200)
UPLOAD_MAX = 250 * 1024 * 1024
ATTACHMENTS = "attachments"
DEFAULT_TITLES = ("New chat", "New Rustvy Opencode chat", "New API Agent chat")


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


def short_title(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("Attached files")]
    title = re.sub(r"\s+", " ", lines[0] if lines else "Files")
    return title if len(title) <= 60 else title[:57].rsplit(" ", 1)[0] + "…"


def attached_files(root: Path, text: str) -> list[dict]:
    first = text.split("\n", 1)[0]
    if not first.startswith("Attached files"):
        return []
    inside = (root / ATTACHMENTS).resolve()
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
        text = str(error.get("message") or json.dumps(error, ensure_ascii=False))
    else:
        text = str(error or "Tool failed")
    return provider_errors.scrub(text, opencode_client._secrets())


def project_messages(messages: list[dict], sid: str, active: set[str]) -> tuple[list[dict], bool]:
    items = []
    compacting = False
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
        if kind == "compaction":
            status = message.get("status")
            if status == "running":
                compacting = True
            elif status == "failed":
                msg = error_text(message.get("error") or "Compaction failed")
                items.append({"id": str(message.get("id") or "") + ":error", "kind": "turn_error", "text": msg, "reason": msg, "ts": timestamp})
            elif "summary" in message and not str(message.get("summary") or "").strip():
                msg = "Compaction returned an empty summary"
                items.append({"id": str(message.get("id") or "") + ":error", "kind": "turn_error", "text": msg, "reason": msg, "ts": timestamp})
            else:
                items.append({"kind": "compact", "id": str(message.get("id") or ""), "ts": timestamp})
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
                              "args": tool_args(part.get("name") or "tool", state.get("input") or {}),
                              "pending": status not in ("completed", "error"), "ts": timestamp})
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
    if sid not in active and not compacting and last_user is not None and has_pending_work and not any(item["kind"] == "turn_error" for item in items):
        items.append({"id": "cut", "kind": "interrupted", "ts": items[-1]["ts"] if items else datetime.now(timezone.utc).isoformat()})
    if items:
        assistants = [item for item in items if item["kind"] == "assistant"]
        if assistants and sid not in active and not compacting:
            assistants[-1]["final"] = True
    return items, compacting


def history(session_id: str, active: set[str] | None = None) -> tuple[list[dict], bool, dict]:
    active = active if active is not None else opencode_client.active()
    if not session_id:
        return [], False, {"tokens": {}}
    messages = opencode_client.all_messages(session_id)
    items, compacting = project_messages(messages, session_id, active)
    busy = (session_id in active) or compacting
    usage = next((m.get("tokens") for m in reversed(messages) if m.get("type") == "assistant" and m.get("tokens")), {})
    return items, busy, {"tokens": usage}


def slice_transcript(items: list[dict], after: int | None, before: int | None) -> tuple[list[dict], int, int]:
    total = len(items)
    floor = max((i for i, item in enumerate(items) if item["kind"] == "compact"), default=0)
    if before is not None:
        end = max(floor, min(before, total))
        start = max(floor, end - PAGE_ITEMS)
    elif after is not None:
        raw_start = min(max(0, after), total)
        start = floor if floor > 0 and raw_start <= floor else raw_start
        end = total
    else:
        start = max(floor, total - PAGE_ITEMS)
        end = total
    page_start = 0 if start <= floor else start
    return items[start:end], page_start, total


clean_instructions = provider_store.clean_instructions


def run_compact(session_id: str, base_prompt: str, instructions: str) -> None:
    clean = clean_instructions(instructions)
    if clean:
        opencode_client.instructions(session_id, base_prompt + "\n\nWhen compacting this conversation, keep in the summary: " + clean)
    opencode_client.compact(session_id)


def stream_outbox(root: Path, name: str) -> StreamingResponse:
    try:
        fd, size = outbox.open_file(root, name)
    except outbox.OutboxError as error:
        raise HTTPException(error.status, error.detail) from None
    return StreamingResponse(outbox.stream(fd, size), media_type=outbox.media_type(name), headers=outbox.headers(name, size))


async def save_upload(root: Path, request: Request, name: str) -> dict:
    try:
        safe = uploads.clean_name(name)
    except uploads.UploadError as error:
        raise HTTPException(error.status, error.detail) from None
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > UPLOAD_MAX):
        raise HTTPException(413, "File is too large (max 250 MB)")
    place = folder(root / ATTACHMENTS)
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
            async for chunk in uploads.arriving(request):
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
