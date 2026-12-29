"""WebSocket of an agent-mode chat: the same events the terminal bridge gives the chat view, without a terminal.

Server to client: {"v": 1, "type": "code_events", "events": [...]}, with transcript_ready (the saved reply is ready to fetch),
terminal_preview (the reply as it is being written) and agent_state (working, waiting for an answer, stopped).
Client to server: {"type": "message", "text": "..."}.
"""
import asyncio
import json

from fastapi import HTTPException, WebSocket, WebSocketDisconnect

from . import agentctl, chat_namer, chat_queue, chat_runtime, config, identity, limits, persistent, users
from .errors import TmuxError

MAX_MESSAGE = 16372
PREVIEW_EVERY = 0.08
_active = 0


def valid_text(text):
    if not isinstance(text, str) or not text.strip():
        return False
    if any((ord(ch) < 32 and ch not in "\n\t") or 127 <= ord(ch) <= 159 for ch in text):
        return False
    return len(text.encode("utf-8")) <= MAX_MESSAGE


def state_event(chat):
    event = {"type": "agent_state", "sid": chat.session_id or chat.meta.get("sid"), "status": chat.status(), "alive": chat.alive,
             "prompt": bool(chat.requests), "compacting": bool(chat.compacting)}
    if chat.compacting and chat.compact_info:
        event["compact"] = chat.compact_info
    helpers = getattr(chat, "helpers", None) or set()
    # Work that goes on while the main agent is silent: without it the page would call the plan paused.
    event["helpers"] = len(helpers)
    event["commands"] = len((getattr(chat, "background", None) or set()) - helpers)
    event["switch"] = chat.switch_view()
    event["queue"] = chat_queue.view(chat_queue.chat_sid(chat))
    event["persistent"] = persistent.view(chat_queue.chat_sid(chat))
    if event["status"] == "idle" and persistent.moving(chat_queue.chat_sid(chat)):
        event["status"] = "thinking"
    tool = getattr(chat, "active_tool", None)
    if tool:
        event["tool"] = tool
    return event


async def bridge(ws: WebSocket, name: str) -> None:
    global _active
    chat = agentctl.hub.get(name)
    if chat is None or chat not in agentctl.hub.visible():
        await ws.close(code=1008)
        return
    if _active >= config.MAX_TERM_CLIENTS:
        await ws.close(code=1013)
        return
    _active += 1
    sub = chat.subscribe()
    try:
        await ws.accept()
        initial = [state_event(chat), {"type": "transcript_ready", "sid": chat.session_id, "turn_id": chat.turn_id}]
        shown = chat.preview_version
        shown_thinking = getattr(chat, "thinking_version", 0)
        if chat.busy:
            thinking_preview = getattr(chat, "thinking_preview", None)
            if thinking_preview:
                initial.append(thinking_preview)
            if chat.preview:
                initial.append(chat.preview)
        await ws.send_json({"v": 1, "type": "code_events", "events": initial})

        async def pump_out():
            nonlocal shown, shown_thinking
            while True:
                if agentctl.hub.get(name) is not chat:
                    return  # the process was stopped or replaced: the page must reconnect, not keep writing to it
                try:
                    await asyncio.wait_for(sub.wake.wait(), 1.0)
                except asyncio.TimeoutError:
                    continue
                sub.wake.clear()
                events = []
                while sub.events:
                    events.append(sub.events.popleft())
                previews = []
                thinking_version = getattr(chat, "thinking_version", 0)
                thinking_preview = getattr(chat, "thinking_preview", None)
                if thinking_version != shown_thinking and thinking_preview:
                    shown_thinking = thinking_version
                    previews.append(thinking_preview)
                if chat.preview_version != shown and chat.preview and (chat.busy or chat.preview.get("turn_id") == chat.turn_id):
                    shown = chat.preview_version
                    previews.append(chat.preview)
                if previews:
                    await ws.send_json({"v": 1, "type": "code_events", "events": previews})
                if events:
                    events = [event for event in events if event.get("type") != "agent_state"]
                    events.append(state_event(chat))
                    await ws.send_json({"v": 1, "type": "code_events", "events": events})
                if previews and chat.busy:
                    await asyncio.sleep(PREVIEW_EVERY)
                    sub.wake.set()

        async def pump_in():
            while True:
                incoming = await ws.receive()
                if not ws.scope.get("portal_valid", lambda: True)() or incoming["type"] == "websocket.disconnect":
                    return
                text = incoming.get("text")
                if text is None:
                    continue
                if len(text) > 70000:
                    return
                try:
                    request = json.loads(text)
                except ValueError:
                    continue
                if isinstance(request, dict) and request.get("type") == "ping":
                    await ws.send_json({"v": 1, "type": "pong"})
                    continue
                if not isinstance(request, dict) or request.get("type") != "message":
                    continue
                body = request.get("text")
                if not valid_text(body):
                    await ws.send_json({"v": 1, "type": "code_events", "events": [{"type": "agent_error", "sid": chat.session_id, "detail": "Unsupported message"}]})
                    continue
                found = agentctl.MESSAGE_ID.search(body)
                taken = {"v": 1, "type": "code_events", "events": [{"type": "message_taken", "sid": chat.session_id, "id": found[1]}]} if found else None
                if found and await chat_queue.arrived(chat, found[1], request.get("again") is True):
                    await ws.send_json(taken)
                    continue
                if await asyncio.to_thread(limits.blocked):
                    reason_fn = getattr(limits, "block_reason", None)
                    detail = (await asyncio.to_thread(reason_fn) if callable(reason_fn) else None) or limits.SPENT
                    await ws.send_json({"v": 1, "type": "code_events", "events": [{"type": "agent_error", "sid": chat.session_id, "detail": detail}]})
                    continue
                try:
                    if chat.switching:
                        # The chat is being compacted for another model: the message goes to that model, right after the change.
                        chat_queue.put_first(chat, body)
                        if taken:
                            await ws.send_json(taken)
                        continue
                    await chat.say(identity.neutralize(body.replace("\r\n", "\n").replace("\r", "\n")))
                    if taken:
                        chat.taken.append(found[1])
                        await ws.send_json(taken)
                    await chat_namer.on_message(chat.meta.get("sid") or chat.session_id, body, chat.name)
                except HTTPException as error:
                    await ws.send_json({"v": 1, "type": "code_events", "events": [{"type": "agent_error", "sid": chat.session_id, "detail": str(error.detail)}]})
                except TmuxError as error:
                    await ws.send_json({"v": 1, "type": "code_events", "events": [{"type": "agent_error", "sid": chat.session_id, "detail": error.detail}]})

        async def validate_connection():
            while ws.scope.get("portal_valid", lambda: True)():
                await asyncio.sleep(2)

        tasks = [asyncio.create_task(t()) for t in (pump_out, pump_in, validate_connection)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except WebSocketDisconnect:
        pass
    finally:
        _active -= 1
        chat.unsubscribe(sub)
        try:
            await ws.close()
        except Exception:
            pass
