"""Internal Claude Sonnet (low effort) bridge for the hosted Education portal (/education).

Talks to the claude CLI process through agent_host's stream-json IPC (no -p, no Agent SDK,
no --dangerously-skip-permissions) with all built-in tools disabled (--tools "") and the
owner's personal CLAUDE.md excluded from context.
"""
import asyncio
from collections import deque
import json
import logging
import os
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import agentctl, config, models, personal, providers, usage, usage_stats
from .tasks import keep

log = logging.getLogger(__name__)

TARGET_MODEL = models.LATEST["sonnet"]
TARGET_EFFORT = "low"
CALL_TIMEOUT = 15.0
TURN_TIMEOUT = 90.0
IDLE_TTL = 120.0
HISTORY_SUFFIX = "education-ai"
MAX_SESSIONS = 2

_lock = asyncio.Lock()
_sessions: dict[str, "EduSession"] = {}


class ImageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mime_type: str = Field(min_length=5, max_length=64)
    data: str = Field(min_length=4, max_length=4_000_000)


class AskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str | None = Field(default=None, max_length=64)
    system_prompt: str = Field(default="", max_length=32_000)
    prompt: str = Field(min_length=1, max_length=120_000)
    images: list[ImageIn] = Field(default_factory=list, max_length=6)
    close: bool = True


def workdir() -> Path:
    base = personal.private_dir(config.HOME / ".local" / "state" / "agent-portal" / HISTORY_SUFFIX)
    personal.private_dir(base / "sandbox")
    return base


def _claude_settings() -> str:
    own = str(config.HOME / ".claude" / "CLAUDE.md")
    return json.dumps(
        {
            "autoMemoryEnabled": False,
            "effortLevel": TARGET_EFFORT,
            "disableBypassPermissionsMode": "disable",
            "claudeMdExcludes": sorted({own, os.path.realpath(own)}),
        }
    )


def _pick_sonnet(available: list[dict]) -> str | None:
    if not available:
        return None
    ids = [m.get("value") or m.get("id") for m in available if isinstance(m, dict)]
    ids = [m for m in ids if isinstance(m, str) and m]
    if TARGET_MODEL in ids:
        return TARGET_MODEL
    for cand in ids:
        if "sonnet" in cand.lower():
            return cand
    return None


def _extract_assistant_texts(message: dict) -> list[str]:
    inner = message.get("message")
    if not isinstance(inner, dict):
        return []
    model = inner.get("model")
    if model == "<synthetic>":
        return []
    content = inner.get("content")
    if not isinstance(content, list):
        return []
    out: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                out.append(text)
    return out


class EduSession:
    """Minimal Hub.chats-compatible listener for a single isolated education conversation."""

    def __init__(self, sid: str, proc_name: str, prompt_file: Path):
        self.sid = sid
        self.name = proc_name
        self.prompt_file = prompt_file
        self.cwd = str(prompt_file.parent)
        self.meta = {"owner": "__education__", "service": "education", "model": TARGET_MODEL, "effort": TARGET_EFFORT}
        self.pid: int | None = None
        self.alive = True
        self.code: int | None = None
        self.seq = 0
        self.futures: dict[str, asyncio.Future] = {}
        self.models: list[dict] = []
        self.current_model = TARGET_MODEL
        self.errors: deque = deque(maxlen=20)
        self.last_used = time.monotonic()
        self.lock = asyncio.Lock()
        self.turn_done: asyncio.Event | None = None
        self.turn_texts: list[str] = []
        self.seen_msg_ids: set[str] = set()
        self.turn_result_text = ""
        self.turn_error: str | None = None
        self.initialized = False
        self.exposed = False

    def _refuse_tools(self, what) -> None:
        self.exposed = True
        self.turn_error = "Education assistant isolation check failed"
        log.error("education_ai refused a session that has tools: %s", str(what)[:300])
        if self.turn_done:
            self.turn_done.set()

    def ended(self, code) -> None:
        self.alive = False
        self.code = code
        for fut in self.futures.values():
            if not fut.done():
                fut.set_exception(HTTPException(503, "Claude process stopped unexpectedly"))
        self.futures.clear()
        if self.turn_done and not self.turn_done.is_set():
            self.turn_error = self.turn_error or (self.errors[-1] if self.errors else "Claude exited before replying")
            self.turn_done.set()

    def apply(self, seq: int, d: str, line: str) -> None:
        if seq <= self.seq:
            return
        self.seq = seq
        if d == "err":
            self.errors.append(line[:300])
            return
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(msg, dict):
            return
        kind = msg.get("type")
        if kind == "control_response":
            resp = msg.get("response") or {}
            fut = self.futures.pop(resp.get("request_id"), None)
            if fut and not fut.done():
                if resp.get("subtype") == "error":
                    fut.set_exception(HTTPException(502, str(resp.get("error") or "Claude rejected control request")[:200]))
                else:
                    fut.set_result(resp.get("response") or {})
        elif kind == "control_request":
            req_id = msg.get("request_id")
            if isinstance(req_id, str):
                keep(asyncio.create_task(self._deny_tool(req_id)))
        elif kind == "system" and msg.get("subtype") == "init":
            if msg.get("tools") or msg.get("mcp_servers"):
                self._refuse_tools({"tools": msg.get("tools"), "mcp_servers": msg.get("mcp_servers")})
                return
            m = msg.get("model")
            if isinstance(m, str) and m:
                self.current_model = m
        elif kind == "assistant":
            inner = msg.get("message") or {}
            mid = msg.get("uuid") or inner.get("id")
            if isinstance(mid, str) and mid in self.seen_msg_ids:
                return
            if isinstance(mid, str):
                self.seen_msg_ids.add(mid)
            blocks = inner.get("content") if isinstance(inner.get("content"), list) else []
            used = [b.get("name") for b in blocks if isinstance(b, dict) and str(b.get("type", "")).endswith("tool_use")]
            if used:
                self._refuse_tools({"used": used})
                return
            texts = _extract_assistant_texts(msg)
            if texts:
                self.turn_texts.extend(texts)
        elif kind == "result":
            if msg.get("is_error") or str(msg.get("subtype") or "").startswith("error"):
                self.turn_error = str(msg.get("result") or msg.get("error") or "Claude error")[:300]
            else:
                res_text = msg.get("result")
                if isinstance(res_text, str) and res_text.strip():
                    self.turn_result_text = res_text.strip()
            if self.turn_done:
                self.turn_done.set()

    async def _deny_tool(self, rid: str) -> None:
        try:
            await agentctl.hub.call(
                {
                    "op": "write",
                    "name": self.name,
                    "line": json.dumps(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "success",
                                "request_id": rid,
                                "response": {"behavior": "deny", "message": "Tools are disabled in Education assistant"},
                            },
                        },
                        ensure_ascii=False,
                    ),
                }
            )
        except Exception:
            pass

    async def write_msg(self, payload: dict) -> None:
        line = json.dumps(payload, ensure_ascii=False)
        reply = await agentctl.hub.call({"op": "write", "name": self.name, "line": line})
        if not reply.get("ok"):
            raise HTTPException(502, "Failed to write to Claude session: " + str(reply.get("error")))

    async def request(self, subtype: str, timeout: float = CALL_TIMEOUT, **fields) -> dict:
        rid = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        self.futures[rid] = fut
        try:
            await self.write_msg({"type": "control_request", "request_id": rid, "request": {"subtype": subtype, **fields}})
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise HTTPException(504, f"Claude control request {subtype} timed out")
        finally:
            self.futures.pop(rid, None)

    async def setup(self) -> None:
        if self.initialized:
            return
        reply = await self.request("initialize")
        self.models = [m for m in reply.get("models", []) if isinstance(m, dict)]
        picked = _pick_sonnet(self.models)
        if picked and picked != self.current_model:
            try:
                await self.request("set_model", model=picked)
                self.current_model = picked
            except HTTPException as exc:
                log.warning("education_ai set_model %s failed: %s", picked, exc.detail)
        try:
            await self.request("apply_flag_settings", settings={"effortLevel": TARGET_EFFORT})
        except HTTPException as exc:
            log.warning("education_ai effort %s failed: %s", TARGET_EFFORT, exc.detail)
        self.initialized = True

    async def ask(self, prompt: str, images: list[ImageIn]) -> str:
        async with self.lock:
            self.last_used = time.monotonic()
            await self.setup()
            self.turn_done = asyncio.Event()
            self.turn_texts = []
            self.seen_msg_ids = set()
            self.turn_result_text = ""
            self.turn_error = None
            content: str | list[dict]
            if images:
                content = [{"type": "text", "text": prompt}]
                for img in images:
                    content.append(
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": img.mime_type, "data": img.data},
                        }
                    )
            else:
                content = prompt
            await self.write_msg({"type": "user", "message": {"role": "user", "content": content}})
            try:
                await asyncio.wait_for(self.turn_done.wait(), TURN_TIMEOUT)
            except asyncio.TimeoutError:
                raise HTTPException(504, "Claude did not answer in time")
            self.last_used = time.monotonic()
            if self.exposed:
                raise HTTPException(503, "Education assistant isolation check failed")
            if self.turn_error:
                raise HTTPException(502, self.turn_error)
            text = "\n\n".join(self.turn_texts).strip() or self.turn_result_text
            if not text:
                err_hint = self.errors[-1] if self.errors else "Empty response from Claude"
                raise HTTPException(502, err_hint)
            return text


def _cleanup_history() -> None:
    try:
        leftovers = list(config.HISTORY_DIR.glob(f"*-{HISTORY_SUFFIX}/*.jsonl"))
    except OSError:
        return
    if not leftovers:
        return
    try:
        usage_stats.record_general(leftovers)
    except Exception:
        log.debug("education_ai usage_stats failed", exc_info=True)
    for leftover in leftovers:
        try:
            leftover.unlink(missing_ok=True)
        except OSError:
            pass


async def _destroy_session(session: EduSession) -> None:
    try:
        if agentctl.hub.connected:
            await agentctl.hub.call({"op": "kill", "name": session.name})
            deadline = time.monotonic() + 5.0
            while session.alive and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            await agentctl.hub.call({"op": "forget", "name": session.name})
    except Exception:
        pass
    agentctl.hub.chats.pop(session.name, None)
    await asyncio.to_thread(session.prompt_file.unlink, missing_ok=True)
    await asyncio.to_thread(_cleanup_history)


async def _reap_idle() -> None:
    now = time.monotonic()
    stale: list[EduSession] = []
    async with _lock:
        for sid, sess in list(_sessions.items()):
            if not sess.alive or now - sess.last_used > IDLE_TTL:
                stale.append(_sessions.pop(sid))
    for sess in stale:
        await _destroy_session(sess)


async def _create_session(system_prompt: str) -> EduSession:
    await _reap_idle()
    async with _lock:
        if len(_sessions) >= MAX_SESSIONS:
            # Each process takes hundreds of megabytes of the memory the owner's chats live in: never evict a busy one.
            idle = [k for k, v in _sessions.items() if not v.lock.locked()]
            if not idle:
                raise HTTPException(429, "The assistant is busy, try again in a minute")
            evicted = _sessions.pop(min(idle, key=lambda k: _sessions[k].last_used))
        else:
            evicted = None
    if evicted is not None:
        await _destroy_session(evicted)

    sid = uuid.uuid4().hex
    claude_sid = str(uuid.uuid4())
    proc_name = f"edu_{sid[:16]}"
    folder = await asyncio.to_thread(workdir)
    prompt_file = folder / f"prompt-{sid}.md"

    def write_prompt() -> None:
        prompt_file.touch(mode=0o600)
        prompt_file.write_text(system_prompt or "Ты — полезный учебный ИИ-помощник.", encoding="utf-8")
        os.chmod(prompt_file, 0o600)

    await asyncio.to_thread(write_prompt)
    try:
        binary = usage.claude_bin()
    except ValueError as exc:
        await asyncio.to_thread(prompt_file.unlink, missing_ok=True)
        raise HTTPException(503, str(exc))

    sandbox = folder / "sandbox"
    argv = [
        binary,
        "--output-format", "stream-json",
        "--verbose",
        "--input-format", "stream-json",
        "--include-partial-messages",
        "--permission-prompt-tool=stdio",
        "--model", TARGET_MODEL,
        "--restricted",
        "--tools", "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--setting-sources", "",
        "--system-prompt-snapshot", "off",
        "--system-prompt-file", str(prompt_file),
        "--settings", _claude_settings(),
        "--session-id", claude_sid,
    ]
    sess = EduSession(sid, proc_name, prompt_file)
    try:
        await agentctl.hub.ensure()
        reply = await agentctl.hub.call(
            {
                "op": "spawn",
                "name": proc_name,
                "argv": argv,
                "cwd": str(sandbox),
                "env": {"PORTAL_USER": "__education__", "CLAUDE_CODE_ENTRYPOINT": "claude-vscode"},
                "meta": sess.meta,
            }
        )
        if not reply.get("ok"):
            raise HTTPException(503, "Claude could not start: " + str(reply.get("error")))
        sess.pid = reply.get("pid")
        agentctl.hub.chats[proc_name] = sess
        att = await agentctl.hub.call({"op": "attach", "name": proc_name, "after": 0})
        if not att.get("ok"):
            raise HTTPException(503, "Could not attach to Claude process")
    except Exception:
        await _destroy_session(sess)
        raise

    async with _lock:
        _sessions[sid] = sess
    return sess


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/education/ai")

    @router.get("/health")
    async def health():
        try:
            await agentctl.hub.ensure()
            host_ok = agentctl.hub.connected and providers.enabled("claude")
        except Exception:
            host_ok = False
        return {"ok": host_ok, "model": TARGET_MODEL, "effort": TARGET_EFFORT}

    @router.post("/ask")
    async def ask(body: AskIn):
        if not providers.enabled("claude"):
            raise HTTPException(503, providers.reason("claude"))
        created = False
        if body.session_id:
            async with _lock:
                sess = _sessions.get(body.session_id)
            if sess is None or not sess.alive:
                raise HTTPException(409, "Education AI session expired")
        else:
            sess = await _create_session(body.system_prompt)
            created = True

        try:
            reply_text = await sess.ask(body.prompt, body.images)
        except Exception:
            async with _lock:
                _sessions.pop(sess.sid, None)
            await _destroy_session(sess)
            raise

        if body.close:
            async with _lock:
                _sessions.pop(sess.sid, None)
            await _destroy_session(sess)
            sid_out = None
        else:
            sid_out = sess.sid

        return {
            "session_id": sid_out,
            "created": created,
            "reply": reply_text,
            "model": sess.current_model,
            "effort": TARGET_EFFORT,
        }

    @router.delete("/session/{sid}")
    async def close_session(sid: str):
        async with _lock:
            sess = _sessions.pop(sid, None)
        if sess is not None:
            await _destroy_session(sess)
        return {"closed": sess is not None}

    return router
