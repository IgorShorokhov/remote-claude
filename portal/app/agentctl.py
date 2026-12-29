"""Agent mode: chats are Claude Code processes spoken to in stream-json (the way the VS Code extension does), not tmux terminals.

The processes live in the agent host service (agent_host.py) so a portal restart does not stop them. This module is the portal's side:
it keeps a Chat per process, rebuilds its state from the host's numbered line log, and offers what the tmux backend offered
(list, kill, interrupt, model switch, compact, permission answers) without reading a screen.
"""
import asyncio
import contextlib
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections import deque

from . import commands, config, models, notify, persistent, providers, transcript, users
from .errors import TmuxError
from .tasks import keep

log = logging.getLogger(__name__)

LINE_LIMIT = 1 << 26
CALL_TIMEOUT = 15.0
RECONNECT_EVERY = 3.0
WARM_UP = 8.0
# The host answers an attach by queueing every line it still keeps, and it drops a connection whose queue (4096 messages) overflows.
# So only the newest lines of a long log are asked for; the rest of a chat's state comes from its history file.
REPLAY_LINES = 2000
MESSAGE_ID = re.compile(r"<portal-message-id>([0-9a-fA-F-]{8,64})</portal-message-id>\s*$")
INPUT_SHOWN = 6000
RATE_KINDS = {"five_hour": "five_hour", "seven_day": "seven_day"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# The instructions and tools of a chat alone take 40 thousand tokens and more, and a summary comes on top of them: below this a compaction
# would free next to nothing, so the model is changed at once.
COMPACT_SWITCH_TOKENS = 80_000
COMPACT_SWITCH_TIMEOUT = 900.0
# A change that needs no compaction ends within this time and is answered at once; a longer one goes on by itself and reports its steps.
SWITCH_ANSWER = 2.5
CACHE_HOT_WINDOW = 58 * 60
# Commands that only look after the chat: their end is not an answer, so it calls nobody.
QUIET_COMMAND = re.compile(r"\s*/(?:compact|clear|context|usage|cost|model|status)(?:\s|$)")
# How long a turn that left its own background work running stays silent before the person is told anyway.
BACKGROUND_WAIT = 30 * 60
HELPER_TASKS = ("local_agent", "remote_agent", "local_workflow", "workflow")
# Processes of other services (the Education assistant) live in the same host but are not Code Web chats.
SERVICES = ("education", "agyusage")


def chat_has_history(sid: str | None) -> bool:
    if not sid:
        return False
    path = transcript.locate(config.HISTORY_DIR, sid)
    if path is None:
        return False
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _model_rank(model_id: str | None) -> int:
    canon = (models.canonical(model_id) or "").lower() if model_id else ""
    if "fable" in canon or "mythos" in canon:
        return 4
    if "opus" in canon:
        return 3
    if "haiku" in canon:
        return 1
    return 2


# Tokens a model can hold, learned from Claude's own results; until then the current generation has a million and older models 200 thousand.
WINDOWS: dict[str, int] = {}
WINDOW_SHARE = 0.8


def window_of(model_id: str | None) -> int:
    canon = models.observed(models.canonical(model_id)) or ""
    if canon in WINDOWS:
        return WINDOWS[canon]
    match = models.FULL_RE.fullmatch(canon)
    return 200_000 if match and int(match[2]) < 5 else 1_000_000


def context_of(sid: str | None) -> tuple[int, float]:
    """Tokens in the chat's context and the time of its latest record."""
    path = transcript.locate(config.HISTORY_DIR, sid) if sid else None
    return (transcript.context_tokens(path)[0], transcript.last_event(path, 0.0)) if path is not None else (0, 0.0)


def compact_before(sid: str | None, current: str | None, target: str | None) -> bool:
    """Whether a chat is compacted on its present model before another one must read all of it.

    The saved cache belongs to one model. While it is hot, a summary costs little on the present model; a dearer model always pays for the
    whole history; and a history that does not fit the new model cannot be read by it at all."""
    if not current or not target or current == target:
        return False
    tokens, last = context_of(sid)
    if tokens > window_of(target) * WINDOW_SHARE:
        return True
    if tokens <= COMPACT_SWITCH_TOKENS:
        return False
    return (time.time() - last) <= CACHE_HOT_WINDOW or _model_rank(target) > _model_rank(current)


def mode() -> str:
    return config.CHAT_MODE


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class Sub:
    """One listener of a chat (a WebSocket bridge). Discrete events queue up; the live preview is coalesced by the listener."""

    def __init__(self):
        self.events: deque = deque(maxlen=512)
        self.wake = asyncio.Event()

    def push(self, event):
        self.events.append(event)
        self.wake.set()


class Chat:
    engine = "claude"
    switch: dict | None = None
    compact_info: dict | None = None
    compact_done = 0

    def __init__(self, hub, name, cwd, meta, pid=None):
        self.hub = hub
        self.name = name
        self.cwd = cwd
        self.meta = dict(meta)
        self.pid = pid
        self.alive = True
        self.code = None
        self.seq = 0
        self.ready = False
        self.taken: deque[str] = deque(maxlen=300)  # the ids of messages that already went to the agent
        self.busy = False
        self.compacting = False
        self.requests: dict[str, dict] = {}
        self.futures: dict[str, asyncio.Future] = {}
        self.models: list[dict] = []
        self.current_model = self.meta.get("model")
        self.session_id = self.meta.get("sid")
        self.subs: set[Sub] = set()
        self.turn_id = None
        self.stream = uuid.uuid4().hex
        self.part = 0
        self.blocks: dict[int, str] = {}
        self.thinking_blocks: dict[int, str] = {}
        self.block_kinds: dict[int, str] = {}
        self.thinking_tokens = 0
        self.preview = None
        self.preview_version = 0
        self.thinking_preview = None
        self.thinking_version = 0
        self.active_tool: str | None = None
        self.running_tools: dict[str, str] = {}
        self.errors: deque = deque(maxlen=20)
        self.last_activity = float(self.meta.get("started") or time.time())
        self.asked: list[tuple[str, str]] = []
        self.loading = False
        self.live_after = 0
        self.compacted = False
        self.background: set[str] = set()
        self.earlier: set[str] = set()
        self.helpers: set[str] = set()
        self.tasks_listed = False
        self.turning = False
        self.stream_turn = None
        self.message_id: str | None = None
        self.late = False
        self.told = False
        self.quiet = False
        self.stopped = False
        self.person = False
        self.waiting: threading.Timer | None = None
        # How the last turn ended ({"text", "failed", "aborted"}), for persistent work; None while a turn runs.
        self.ending: dict | None = None
        self.last_text = ""
        self.blocked_until: float | None = None
        self._turn_done = asyncio.Event()
        self._turn_done.set()
        wanted = self.meta.get("switch")
        if isinstance(wanted, dict) and (wanted.get("model") or wanted.get("effort")):
            self.switch = self._new_switch(wanted.get("model"), wanted.get("effort"))

    # --- reading the line log -------------------------------------------------------------------------------------------------
    def apply(self, seq, d, line):
        if seq <= self.seq:
            return
        self.seq = seq
        if d == "err":
            self.errors.append(line[:300])
            return
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if d == "in":
            self.apply_in(kind, message)
        else:
            self.apply_out(kind, message)

    def apply_in(self, kind, message):
        if kind == "user":
            self.busy = True
            self.ending = None
            self.last_activity = time.time()
            self.late = self.turning
            if not self.turning:
                self.last_text = ""
                self.blocks.clear()
                self.thinking_blocks.clear()
                self.block_kinds.clear()
                self.thinking_tokens = 0
                self.preview = None
                self.thinking_preview = None
                self.active_tool = None
                self.running_tools.clear()
                self.part += 1
            self.turning = True
            content = (message.get("message") or {}).get("content")
            text = content if isinstance(content, str) else ""
            found = MESSAGE_ID.search(text)
            self.turn_id = found[1] if found else uuid.uuid4().hex
            self.taken.append(self.turn_id)
            self.quiet = QUIET_COMMAND.match(text) is not None
            self.stopped = False
            if self.compact_info is None and not self.late and re.match(r"^/compact(?:\s|$)", text.lstrip()):
                # A portal that restarted reads this in the log: without it the page would say that the context is full.
                self.compact_info = {"why": "switch" if self.switch else "manual", "since": time.time()}
            if not self.quiet:
                # One "ready" per message of the person; work that was already running is not part of this answer.
                self.earlier = set(self.background) - (set() if self.told else self.helpers)
                self.person, self.told = True, False
                self.stop_waiting()
        elif kind == "control_request" and (message.get("request") or {}).get("subtype") == "interrupt":
            self.stopped = True
        elif kind == "control_response":
            answered = (message.get("response") or {}).get("request_id")
            if self.requests.pop(answered, None) is not None:
                self.asked = []
                self.emit({"type": "agent_state", "sid": self.session_id})

    def apply_out(self, kind, message):
        if message.get("parent_tool_use_id") and kind in ("assistant", "user", "stream_event"):
            return
        if kind == "control_response":
            response = message.get("response") or {}
            future = self.futures.pop(response.get("request_id"), None)
            if future is None and isinstance(response.get("response"), dict) and isinstance(response["response"].get("models"), list):
                self.models = [m for m in response["response"]["models"] if isinstance(m, dict)]
                self.ready = True
            if future and not future.done():
                if response.get("subtype") == "error":
                    future.set_exception(TmuxError(409, str(response.get("error") or "Claude refused the request")[:200]))
                else:
                    future.set_result(response.get("response") or {})
        elif kind == "control_request":
            request = message.get("request") or {}
            if request.get("subtype") == "can_use_tool" and isinstance(message.get("request_id"), str):
                self.requests[message["request_id"]] = request
                self.asked = []
                self.emit({"type": "agent_state", "sid": self.session_id})
                self.call_user(self.needs(request))
        elif kind == "system":
            sub = message.get("subtype")
            if sub == "init":
                model = message.get("model")
                if isinstance(model, str):
                    self.current_model = model
                if isinstance(message.get("session_id"), str):
                    self.session_id = message["session_id"]
                self.ready = True
            elif sub == "status":
                status = message.get("status")
                was_compacting = self.compacting
                # Claude says "requesting" once more before its first "compacting": a compaction the portal asked for has not ended there.
                asked = was_compacting and status == "requesting" and (self.compact_info or {}).get("why") not in (None, "auto")
                self.compacting = status == "compacting" or asked
                if self.compacting and self.compact_info is None:
                    self.compact_info = {"why": "auto", "since": time.time()}
                elif was_compacting and not self.compacting:
                    self.compact_info = None
                if status in ("requesting", "compacting"):
                    self.busy = True
                    # Claude writes the user's message to the history just before it asks the model: tell the page to look.
                    self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": self.turn_id})
                if self.compacting != was_compacting:
                    self.emit({"type": "agent_state", "sid": self.session_id})
            elif sub == "background_tasks_changed":
                tasks = message.get("tasks")
                tasks = [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []
                self.tasks_listed = True
                self.background = {str(t.get("task_id")) for t in tasks}
                self.helpers = {str(t.get("task_id")) for t in tasks if t.get("task_type") in HELPER_TASKS}
                self.emit({"type": "agent_state", "sid": self.session_id})
            elif sub == "task_progress":
                if self.live_after and not self.tasks_listed and message.get("subagent_type") and message.get("task_id"):
                    known = str(message["task_id"]) in self.helpers
                    self.background.add(str(message["task_id"]))
                    self.helpers.add(str(message["task_id"]))
                    if not known:
                        self.emit({"type": "agent_state", "sid": self.session_id})
            elif sub == "task_notification":
                self.background.discard(str(message.get("task_id")))
                self.helpers.discard(str(message.get("task_id")))
                self.emit({"type": "agent_state", "sid": self.session_id})
            elif sub == "compact_boundary":
                self.compacted = True
                self.compact_done += 1
                self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": self.turn_id})
        elif kind == "stream_event":
            self.apply_stream(message.get("event") or {})
        elif kind == "assistant":
            model = (message.get("message") or {}).get("model")
            if isinstance(model, str) and model != "<synthetic>":
                self.current_model = model
            parts = (message.get("message") or {}).get("content")
            said = "\n\n".join(p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)) if isinstance(parts, list) else ""
            self.last_text = said or self.last_text
            self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": self.turn_id})
        elif kind == "user":
            self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": self.turn_id})
            content = (message.get("message") or {}).get("content")
            for part in content if isinstance(content, list) else []:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    self.running_tools.pop(str(part.get("tool_use_id")), None)
            still = next(reversed(self.running_tools.values()), None)
            if self.active_tool and still != self.active_tool:
                self.active_tool = still
                self.emit({"type": "agent_state", "sid": self.session_id, **({"tool": still} if still else {})})
        elif kind == "result":
            service = self.quiet or (self.compacted and not self.person)
            aborted = self.stopped or str(message.get("terminal_reason") or "").startswith("aborted")
            self.compacted = self.quiet = self.stopped = self.person = False
            self.turning = False
            origin = message.get("origin")
            if self.told and self.late and not (isinstance(origin, dict) and origin.get("kind") not in (None, "human")):
                self.told = self.late = False
            for used, info in (message.get("modelUsage") or {}).items() if isinstance(message.get("modelUsage"), dict) else ():
                if isinstance(info, dict) and type(info.get("contextWindow")) is int and info["contextWindow"] > 0:
                    WINDOWS[models.observed(used)] = info["contextWindow"]
            if not service:
                said = message["result"] if isinstance(message.get("result"), str) and message["result"].strip() else self.last_text
                self.ending = {"text": said, "aborted": aborted, "failed": bool(message.get("is_error")) or said.startswith("You've hit your ")}
            if not service and not aborted:
                self.answered(bool(message.get("is_error")))
            self.busy = False
            self.compacting = False
            self.compact_info = None
            done = getattr(self, "_turn_done", None)
            if done is not None:
                done.set()
            self.turn_over(bool(message.get("is_error")) and not aborted, service)
            self._finish_thinking_preview()
            self.blocks.clear()
            self.thinking_blocks.clear()
            self.block_kinds.clear()
            self.active_tool = None
            self.running_tools.clear()
            self.last_activity = time.time()
            self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": self.turn_id})
            self.emit({"type": "agent_state", "sid": self.session_id})
        elif kind == "rate_limit_event":
            info = message.get("rate_limit_info")
            if isinstance(info, dict):
                ends = info.get("resetsAt")
                self.blocked_until = float(ends) if info.get("status") == "rejected" and isinstance(ends, (int, float)) else None
            # A line replayed from the log after a restart is an old figure; noting it would date it as of now.
            if self.seq > self.live_after:
                self.hub.note_rate(info)

    def turn_over(self, failed, service):
        if self.seq > self.live_after:
            from . import chat_queue
            chat_queue.turn_over(self, failed, service)

    @staticmethod
    def needs(request) -> str:
        tool = request.get("tool_name") or "tool"
        data = request.get("input") if isinstance(request.get("input"), dict) else {}
        if tool == "AskUserQuestion":
            questions = [q for q in data.get("questions", []) if isinstance(q, dict)]
            return "Question: " + str(questions[0].get("question", "")) if questions else "Claude has a question"
        return f"Claude asks permission to use {request.get('display_name') or tool}"

    def answered(self, failed):
        """Tell the person once that their message is answered: not while this answer still waits for its own background work, and
        not again for the turns Claude starts by itself after that."""
        self.stop_waiting()
        from . import assistant
        if self.told or persistent.quiet(self) or assistant.quiet(self):
            return
        if not failed and self.background - self.earlier:
            if self.seq > self.live_after:
                self.waiting = threading.Timer(BACKGROUND_WAIT, self.tell, args=("The answer is ready",))
                self.waiting.daemon = True
                self.waiting.start()
            return
        self.tell("Claude stopped with an error" if failed else "The answer is ready")

    def tell(self, text):
        self.stop_waiting()
        if not self.told:
            self.told = True
            self.answer_ready()
            self.call_user(text)

    def stop_waiting(self):
        if self.waiting is not None:
            self.waiting.cancel()
            self.waiting = None

    def answer_ready(self):
        if self.seq > self.live_after:
            from . import marks
            marks.ready(users.session_owner(self.meta.get("owner")), self.meta.get("sid") or self.session_id)

    def call_user(self, text):
        """Push to the chat's owner, but not for lines replayed from the log after a restart."""
        if self.seq > self.live_after:
            notify.later(users.session_owner(self.meta.get("owner")), str(self.meta.get("title") or "Claude Code"), text,
                         "/#code", self.name)

    def _set_thinking_preview(self, done=False):
        text = "\n\n".join(self.thinking_blocks[i] for i in sorted(self.thinking_blocks) if self.thinking_blocks[i])
        self.thinking_preview = {
            "type": "thinking_preview",
            "sid": self.session_id,
            "turn_id": self.stream_turn or self.turn_id,
            **({"mid": self.message_id} if self.message_id else {}),
            "stream_id": self.stream,
            "part_id": f"part-{self.part}",
            "text": text,
            "done": done,
            "tokens": self.thinking_tokens,
        }
        self.thinking_version += 1

    def _finish_thinking_preview(self):
        if self.thinking_preview and not self.thinking_preview.get("done"):
            self.thinking_preview = {**self.thinking_preview, "done": True}
            self.thinking_version += 1
            return True
        return False

    def apply_stream(self, event):
        what = event.get("type")
        if what == "message_start":
            self.stop_waiting()
            self.busy = self.turning = True
            self.ending = None
            self.stream_turn = self.turn_id
            ident = (event.get("message") or {}).get("id")
            self.message_id = ident if isinstance(ident, str) else None
            self.blocks.clear()
            self.thinking_blocks.clear()
            self.block_kinds.clear()
            self.thinking_tokens = 0
            self.preview = None
            self.thinking_preview = None
            self.part += 1
            self.running_tools.clear()
            if self.active_tool:
                self.active_tool = None
                self.emit({"type": "agent_state", "sid": self.session_id})
        elif what == "content_block_start":
            index = event.get("index")
            block = event.get("content_block") or {}
            btype = block.get("type")
            if isinstance(index, int) and not isinstance(index, bool) and isinstance(btype, str):
                self.block_kinds[index] = btype
                if btype == "thinking":
                    initial = block.get("thinking") if isinstance(block.get("thinking"), str) else ""
                    self.thinking_blocks[index] = initial
                    self._set_thinking_preview(done=False)
                    self.wake()
            if btype == "tool_use" and isinstance(block.get("name"), str):
                self._finish_thinking_preview()
                self.active_tool = block["name"]
                self.running_tools[str(block.get("id") or block["name"])] = block["name"]
                self.emit({"type": "agent_state", "sid": self.session_id, "tool": self.active_tool})
        elif what == "content_block_delta":
            delta = event.get("delta") or {}
            index = event.get("index")
            dtype = delta.get("type")
            if dtype == "thinking_delta":
                tokens = delta.get("estimated_tokens")
                if isinstance(tokens, int) and not isinstance(tokens, bool):
                    self.thinking_tokens = max(self.thinking_tokens, tokens)
                if isinstance(delta.get("thinking"), str) and isinstance(index, int) and not isinstance(index, bool):
                    self.thinking_blocks[index] = self.thinking_blocks.get(index, "") + delta["thinking"]
                self._set_thinking_preview(done=False)
                self.wake()
            elif dtype == "text_delta" and isinstance(delta.get("text"), str) and isinstance(index, int) and not isinstance(index, bool):
                self._finish_thinking_preview()
                self.blocks[index] = self.blocks.get(index, "") + delta["text"]
                text = transcript.visible("\n\n".join(self.blocks[i] for i in sorted(self.blocks)), live=True)
                self.preview = {"type": "terminal_preview", "sid": self.session_id, "turn_id": self.stream_turn or self.turn_id, "stream_id": self.stream,
                                "part_id": f"part-{self.part}", "split": False, "text": text, "cols": 400, "source": "agent",
                                **({"mid": self.message_id} if self.message_id else {})}
                self.preview_version += 1
                self.wake()
        elif what == "content_block_stop":
            index = event.get("index")
            if isinstance(index, int) and not isinstance(index, bool) and self.block_kinds.get(index) == "thinking":
                if self._finish_thinking_preview():
                    self.wake()

    def ended(self, code):
        self.stop_waiting()
        self.alive = False
        self.code = code
        self.busy = self.turning = False
        self.helpers.clear()
        self.background.clear()
        self.compacting = False
        self.compact_info = None
        if self.switch and self.switch["phase"] != "failed":
            self.switch = {**self.switch, "phase": "failed", "error": "Claude has stopped, the model was not changed"}
        from . import chat_queue
        chat_queue.chat_ended(self)
        self._finish_thinking_preview()
        self.active_tool = None
        self.running_tools.clear()
        done = getattr(self, "_turn_done", None)
        if done is not None:
            done.set()
        self.requests.clear()
        for future in self.futures.values():
            if not future.done():
                future.set_exception(TmuxError(409, "Claude has stopped"))
        self.futures.clear()
        self.emit({"type": "agent_state", "sid": self.session_id})

    # --- listeners ------------------------------------------------------------------------------------------------------------
    def emit(self, event):
        for sub in list(self.subs):
            sub.push(event)

    def wake(self):
        for sub in list(self.subs):
            sub.wake.set()

    def subscribe(self) -> Sub:
        sub = Sub()
        self.subs.add(sub)
        return sub

    def unsubscribe(self, sub):
        self.subs.discard(sub)

    # --- state seen by the HTTP layer -----------------------------------------------------------------------------------------
    @property
    def working(self):
        return self.alive and (self.busy or self.compacting or bool(self.requests))

    @property
    def switching(self):
        """The model is being changed right now, or the change is next and nothing else runs: messages wait for it on the server."""
        if not self.switch or self.switch["phase"] == "failed":
            return False
        return self.switch_phase != "waiting" or not self.working

    @property
    def switch_phase(self):
        """A portal that restarted in the middle of a change finds the chat still being compacted for it."""
        phase = self.switch["phase"]
        return "compacting" if phase == "waiting" and self.compacting and (self.compact_info or {}).get("why") == "switch" else phase

    def status(self):
        if not self.alive:
            return "stopped"
        if self.requests:
            return "running"
        if self.compacting or self.busy:
            return "thinking"
        return "idle"

    def item(self):
        return {"name": self.name, "path": self.cwd, "activity": int(self.last_activity), "attached": 0,
                "created": int(self.meta.get("started") or self.last_activity), "login": self.meta.get("login", ""),
                "started": float(self.meta.get("started") or self.last_activity)}

    def option(self, key):
        table = {"@resume_sid": "sid", "@portal_title": "title", "@portal_model": "model", "@portal_effort": "effort",
                 "@portal_model_state": "model_state", "@portal_user": "owner", "@portal_sender": "sender", "@portal_login": "login",
                 "@portal_last_used": "last_used", "@portal_started_at": "started"}
        value = self.meta.get(table.get(key, ""))
        return None if value in (None, "") else str(value)

    # --- talking to the process -----------------------------------------------------------------------------------------------
    async def send_line(self, payload):
        if not self.alive:
            raise TmuxError(409, "Claude has stopped; wake the chat")
        reply = await self.hub.call({"op": "write", "name": self.name, "line": json.dumps(payload, ensure_ascii=False)})
        if not reply.get("ok"):
            raise TmuxError(409, "Could not reach Claude: " + str(reply.get("error")))

    async def request(self, subtype, timeout=CALL_TIMEOUT, **fields):
        rid = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.futures[rid] = future
        try:
            await self.send_line({"type": "control_request", "request_id": rid, "request": {"subtype": subtype, **fields}})
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            raise TmuxError(504, "Claude did not answer in time")
        finally:
            self.futures.pop(rid, None)

    async def say(self, text):
        if self.requests:
            raise TmuxError(409, "Claude is waiting for your answer to a question")
        providers.check("claude")
        done = getattr(self, "_turn_done", None)
        if done is not None:
            done.clear()
        self.busy = True
        self.last_activity = time.time()
        try:
            await self.send_line({"type": "user", "message": {"role": "user", "content": commands.for_claude(text)}})
        except TmuxError:
            self.busy = False
            if done is not None:
                done.set()
            raise
        persistent.heard(self, text)
        await self.touch()
        # The page confirms delivery by finding the message in the saved history; do not leave that to the first reply.
        # Claude saves it a few seconds later (2.8 s measured, longer on a big context), so keep telling the page for half a minute.
        keep(asyncio.create_task(self.nudge(self.turn_id)))

    async def nudge(self, turn):
        await asyncio.sleep(0.4)
        for _ in range(30):
            if self.turn_id != turn or not self.alive:
                return
            self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": turn})
            await asyncio.sleep(1.0)

    async def touch(self):
        self.meta["last_used"] = str(time.time())

    async def interrupt(self):
        if self.requests:
            await self.answer_raw(next(iter(self.requests)), allow=False, message="The user stopped this request")
        await self.request("interrupt")

    # --- questions to the user (tool permissions, AskUserQuestion) ------------------------------------------------------------
    def prompt(self):
        if not self.requests:
            return None
        rid = next(iter(self.requests))
        request = self.requests[rid]
        tool = request.get("tool_name") or "tool"
        data = request.get("input") if isinstance(request.get("input"), dict) else {}
        if tool == "AskUserQuestion":
            questions = [q for q in data.get("questions", []) if isinstance(q, dict)]
            index = len(self.asked)
            if index >= len(questions):
                return None
            q = questions[index]
            options = [{"n": n, "label": str(o.get("label", ""))[:200], "hint": str(o.get("description", ""))[:300]}
                       for n, o in enumerate((o for o in q.get("options", []) if isinstance(o, dict)), 1)]
            options.append({"n": len(options) + 1, "label": "Type something else", "hint": "", "free": True})
            note = " (pick one)" if q.get("multiSelect") else ""
            return {"signature": digest(rid + str(index)), "title": str(q.get("header") or "Question")[:80], "detail": "",
                    "question": str(q.get("question", ""))[:600] + note, "options": options, "selected": 1, "permission": False, "multiple": False}
        detail = json.dumps(data, ensure_ascii=False, indent=2)[:INPUT_SHOWN] if data else ""
        for key in ("command", "file_path", "url", "pattern"):
            if isinstance(data.get(key), str):
                detail = data[key][:INPUT_SHOWN] + (("\n\n" + str(request.get("description") or "")) if request.get("description") else "")
                break
        options = [{"n": 1, "label": "Yes", "hint": ""}]
        if request.get("permission_suggestions"):
            options.append({"n": 2, "label": "Yes, and don't ask again for this kind of action in this chat", "hint": ""})
        options.append({"n": len(options) + 1, "label": "No", "hint": ""})
        return {"signature": digest(rid), "title": f"Claude wants to use {request.get('display_name') or tool}", "detail": detail,
                "question": "Do you want to proceed?", "options": options, "selected": 1, "permission": True, "multiple": False}

    async def answer_raw(self, rid, allow, message="", updated=None, permissions=None):
        request = self.requests.get(rid)
        if request is None:
            raise TmuxError(409, "This question is no longer open")
        if allow:
            body = {"behavior": "allow", "updatedInput": updated if updated is not None else request.get("input") or {}}
            if permissions:
                body["updatedPermissions"] = permissions
        else:
            body = {"behavior": "deny", "message": message or "The user declined"}
        await self.send_line({"type": "control_response", "response": {"subtype": "success", "request_id": rid, "response": body}})
        if allow is False or updated is not None or not self.is_ask(request):
            self.requests.pop(rid, None)
            self.asked = []
            self.emit({"type": "agent_state", "sid": self.session_id})

    @staticmethod
    def is_ask(request):
        return request.get("tool_name") == "AskUserQuestion"

    async def answer(self, signature, option=None, text=None):
        current = self.prompt()
        if current is None or current["signature"] != signature:
            raise TmuxError(409, "This question is no longer open")
        rid = next(iter(self.requests))
        request = self.requests[rid]
        if option is None:
            await self.answer_raw(rid, allow=False, message="The user dismissed the question")
            return
        chosen = next((o for o in current["options"] if o["n"] == option), None)
        if chosen is None or bool(text) != bool(chosen.get("free")):
            raise TmuxError(400, "This answer does not fit the question")
        if self.is_ask(request):
            data = request.get("input") or {}
            questions = [q for q in data.get("questions", []) if isinstance(q, dict)]
            question = questions[len(self.asked)]
            self.asked.append((question.get("question", ""), (text or chosen["label"]).strip()))
            if len(self.asked) < len(questions):
                self.emit({"type": "agent_state", "sid": self.session_id})
                return
            answers = dict(self.asked)
            await self.answer_raw(rid, allow=True, updated={**data, "answers": answers})
            return
        if option == len(current["options"]):
            await self.answer_raw(rid, allow=False, message="The user denied this action")
        elif option == 2 and len(current["options"]) == 3:
            await self.answer_raw(rid, allow=True, permissions=request.get("permission_suggestions"))
        else:
            await self.answer_raw(rid, allow=True)

    # --- model, effort, compact -----------------------------------------------------------------------------------------------
    def menu(self):
        rows = models.merge_rows(self.models)
        if not any(r.get("id") == models.OPUSPLAN for r in rows):
            try:
                cat_ids = {m["id"] for m in models.catalog()["models"]}
            except Exception:
                cat_ids = set()
            if models.OPUSPLAN in cat_ids:
                opus_row = {"id": models.OPUSPLAN, "label": models.label(models.OPUSPLAN), "position": len(rows) + 1,
                            "enabled": True, "efforts": list(models.efforts_for(models.OPUSPLAN)),
                            "engine": "claude", "group": "Anthropic"}
                if models.OPUSPLAN in models.NOTES:
                    opus_row["note"] = models.NOTES[models.OPUSPLAN]
                at = next((i for i, r in enumerate(rows) if r.get("engine") == "agy"), len(rows))
                rows.insert(at, opus_row)
                for idx, row in enumerate(rows, 1):
                    row["position"] = idx
        if chat_has_history(getattr(self, "session_id", None) or self.meta.get("sid")):
            for row in rows:
                if row.get("engine") == "agy":
                    row["enabled"] = False
        chosen = self.meta.get("model") or self.current_model or "default"
        # A process started before a model was retired still runs on it: the menu names it, so the person can switch away.
        if models.retired(chosen) and not any(r.get("id") == chosen for r in rows):
            at = next((i for i, r in enumerate(rows) if r.get("engine") == "agy"), len(rows))
            rows.insert(at, {"id": chosen, "label": models.label(chosen), "enabled": True,
                             "efforts": list(models.efforts_for(chosen)), "engine": "claude", "group": "Anthropic"})
            for index, row in enumerate(rows, 1):
                row["position"] = index
        effort = self.meta.get("effort") or None
        return models.filter_menu_for_user({"models": rows, "selected": chosen, "checked": chosen, "effort": effort, "total": len(rows), "source": "claude_agent"})

    def _should_compact_before_switch(self, current: str | None, target: str | None) -> bool:
        return compact_before(getattr(self, "session_id", None) or self.meta.get("sid"), current, target)

    # A change of the model or the effort asked while Claude works is remembered here and done by chat_queue at the end of the answer. The
    # wish is also in the host's meta, so a restarted portal still knows it.
    @staticmethod
    def _new_switch(model, effort) -> dict:
        return {"id": uuid.uuid4().hex, "model": model, "effort": effort, "label": models.label(model) if model else None,
                "phase": "waiting", "at": time.time()}

    def switch_view(self) -> dict | None:
        s = self.switch
        return {**{k: s[k] for k in ("id", "model", "effort", "label", "at", "tokens", "error") if s.get(k) is not None}, "phase": self.switch_phase} if s else None

    def _stage(self, phase, **extra):
        if self.switch:
            self.switch = {**self.switch, "phase": phase, **extra}
            self.emit({"type": "agent_state", "sid": self.session_id})

    @staticmethod
    def _switch_root(s: dict) -> str:
        return s.get("chain") or s["id"]

    async def plan_switch(self, model, effort):
        planned = self._new_switch(model, effort) if model or effort else None
        self.switch = planned
        meta_switch = {"model": model, "effort": effort} if planned else {}
        self.meta["switch"] = meta_switch
        await self.hub.call({"op": "meta", "name": self.name, "meta": {"switch": meta_switch}})
        self.emit({"type": "agent_state", "sid": self.session_id})
        return planned

    def check_change(self, model, effort):
        if model is not None and models.engine_of(model) != self.engine:
            refused = TmuxError(409, "This chat runs on Claude: start a new chat to use a Google model" if self.engine == "claude"
                                else "This chat runs on Antigravity: start a new chat to use a Claude model")
            refused.model_unchanged = True
            raise refused
        target = model or self.meta.get("model") or self.current_model
        allowed = models.efforts_for_user(target)
        if effort is not None and allowed and effort not in allowed:
            raise TmuxError(400, f"{models.label(target)} does not take the {effort} effort level")

    async def change(self, model, effort):
        """Change the model now, or after the answer that is being written. Never refused because Claude is busy."""
        self.check_change(model, effort)
        if not self.alive:
            raise TmuxError(409, "Claude has stopped; wake the chat")
        give_up = time.monotonic() + CALL_TIMEOUT + 1
        while self.switch and self.switch_phase == "switching":
            if time.monotonic() > give_up:
                busy = TmuxError(409, "The model is already being changed")
                busy.model_unchanged = True
                raise busy
            await asyncio.sleep(0.05)
        if self.switch and self.switch_phase == "compacting":
            new_id = uuid.uuid4().hex
            chain = self._switch_root(self.switch)
            self.switch = {k: v for k, v in self.switch.items() if k != "cancelled"} | {
                "id": new_id, "chain": chain, "model": model, "effort": effort, "label": models.label(model) if model else None
            }
            meta_switch = {"model": model, "effort": effort}
            self.meta["switch"] = meta_switch
            self.emit({"type": "agent_state", "sid": self.session_id})
            if self.switch and self.switch.get("id") == new_id:
                await self.hub.call({"op": "meta", "name": self.name, "meta": {"switch": meta_switch}})
            return {**self.menu(), "switch": self.switch_view()}
        if self.working and model == (self.meta.get("model") or self.current_model) and effort in (None, self.meta.get("effort") or None):
            await self.plan_switch(None, None)
            return self.menu()
        planned = await self.plan_switch(model, effort)
        ident = planned["id"] if planned else None
        if not self.working:
            from . import chat_queue
            task = chat_queue.schedule(self)
            await asyncio.wait({task}, timeout=SWITCH_ANSWER)
            if self.switch is None:
                data = self.menu()
                label = next((r["label"] for r in data["models"] if r["id"] == data["selected"]), data["selected"])
                return {**data, "model": data["selected"], "model_state": "cli_confirmed", "cli_model": label, "compacted": False}
            if ident and self.switch["id"] == ident and self.switch["phase"] == "failed":
                failed = TmuxError(409, self.switch.get("error") or "The model was not changed")
                failed.model_unchanged = True
                self.switch = None
                raise failed
        return {**self.menu(), "switch": self.switch_view()}

    async def cancel_switch(self):
        s = self.switch
        phase = self.switch_phase if s else None
        if not s or phase in ("waiting", "failed"):
            await self.plan_switch(None, None)
        elif phase == "compacting":
            self.switch = {**s, "cancelled": True}
            await self.interrupt()
        else:
            raise TmuxError(409, "The model is already being changed")

    def _wanted(self, model, effort):
        """What to set after the compaction: the person may have picked another model meanwhile."""
        s = self.switch
        if s and self.switch_phase == "compacting":
            return (s["model"] if s.get("model") is not None else model, s.get("effort"))
        return (model, effort)

    async def run_switch(self):
        wanted = self.switch
        if not wanted:
            return
        root = self._switch_root(wanted)
        # Taken before anything is awaited: a second wish in the same moment would replace this one, and the chat would say "switching" for ever.
        self._stage("switching")
        try:
            await self.operate(wanted["model"], wanted["effort"])
        except Exception as error:
            if not isinstance(error, TmuxError):
                log.exception("model switch failed unexpectedly in %s", self.name)
            detail = error.detail if isinstance(error, TmuxError) else str(error)[:200] or "The model was not changed"
            if self.switch and self._switch_root(self.switch) == root:
                gone = self.switch.get("cancelled")
                self.meta["switch"] = {}
                self.switch = None if gone else {**self.switch, "phase": "failed", "error": detail}
                try:
                    await self.hub.call({"op": "meta", "name": self.name, "meta": {"switch": {}}})
                except TmuxError:
                    pass
                self.emit({"type": "agent_state", "sid": self.session_id})
            return
        try:
            # Saved at once: a chat that goes to sleep before the next answer must wake on the model that was picked.
            from . import chat_models
            await chat_models.remember_session(self.name, confirmed=True)
        except Exception:
            log.warning("the picked model of %s was not saved", self.name)
        if self.switch and self._switch_root(self.switch) == root:
            await self.plan_switch(None, None)

    async def _compact_for_switch(self) -> bool:
        tokens = (await asyncio.to_thread(context_of, getattr(self, "session_id", None) or self.meta.get("sid")))[0]
        self._stage("compacting", tokens=tokens)
        before = self.compact_done
        await self.compact_and_wait()
        if self.switch and self.switch.get("cancelled"):
            raise TmuxError(409, "The change of the model was cancelled")
        if not self.alive:
            raise TmuxError(409, "Claude has stopped, the model was not changed")
        return self.compact_done > before

    async def compact_and_wait(self, instructions="", timeout: float = COMPACT_SWITCH_TIMEOUT, why="switch") -> bool:
        done = getattr(self, "_turn_done", None)
        if done is None:
            done = self._turn_done = asyncio.Event()
            done.set()
        await self.compact(instructions, why)
        try:
            await asyncio.wait_for(asyncio.shield(done.wait()), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            # Claude is still compacting: switching now would change the model under a running request, so the switch is refused
            # and the chat keeps showing the compaction until Claude itself reports the end.
            log.warning("Pre-switch compaction still running after %.1fs; model not switched", timeout)
            refused = TmuxError(409, "Claude is still compacting the chat, switch again when it finishes")
            refused.model_unchanged = True
            raise refused from None

    async def operate(self, model=None, effort=None):
        if self.working:
            busy = TmuxError(409, "Claude must be idle")
            busy.model_unchanged = True  # nothing was sent: the page keeps showing the model that is in use
            raise busy
        # A level the model does not take is refused here, before the CLI is asked: the CLI would answer with its own error.
        self.check_change(model, effort)
        current_raw = self.meta.get("model") or self.current_model
        current_canon = models.canonical(current_raw) if current_raw not in (None, "default") else None
        target_canon = models.canonical(model) if model not in (None, "default") else None
        model_changed = model is not None and (current_canon is None or target_canon != current_canon)
        compacted = False
        if model_changed:
            if current_canon and target_canon and await asyncio.to_thread(self._should_compact_before_switch, current_canon, target_canon):
                compacted = await self._compact_for_switch()
                model, effort = self._wanted(model, effort)
                self._stage("switching")
                if model is not None and not compacted and await asyncio.to_thread(lambda: context_of(self.session_id)[0]) > window_of(model) * WINDOW_SHARE:
                    raise TmuxError(409, f"The chat is too long for {models.label(model)} and could not be compacted")
            if model is not None:
                self._stage("switching")
                await self.request("set_model", model=model)
                self.meta["model"] = model
                self.meta["model_state"] = "cli_confirmed"
                self.current_model = model
        elif model is not None:
            self.meta["model_state"] = "cli_confirmed"
        if effort is not None:
            await self.request("apply_flag_settings", settings={"effortLevel": effort})
            self.meta["effort"] = effort
        else:
            self.meta["effort"] = self.meta.get("effort", "")
        await self.hub.call({"op": "meta", "name": self.name, "meta": {k: self.meta.get(k, "") for k in ("model", "effort", "model_state")}})
        data = self.menu()
        label = next((r["label"] for r in data["models"] if r["id"] == data["selected"]), data["selected"])
        return {**data, "model": model or data["selected"], "model_state": "cli_confirmed", "cli_model": label, "compacted": compacted}

    async def compact(self, instructions="", why="manual"):
        if self.working:
            raise TmuxError(409, "Claude must be idle")
        self.compacting = True
        self.compact_info = {"why": why, "since": time.time()}
        self.busy = True
        sid = getattr(self, "session_id", None)
        used = self.meta.get("last_used")
        if getattr(self, "subs", None) is not None:
            self.emit({"type": "agent_state", "sid": sid})
        try:
            await self.say("/compact" + (" " + instructions if instructions else ""))
            if why == "idle":
                if used is not None:
                    self.meta["last_used"] = used
                else:
                    self.meta.pop("last_used", None)
        except Exception:
            self.compacting = False
            self.compact_info = None
            self.busy = False
            if getattr(self, "subs", None) is not None:
                self.emit({"type": "agent_state", "sid": sid})
            raise

    async def load_models(self):
        if self.loading:
            return
        self.loading = True
        try:
            reply = await self.request("initialize")
        except TmuxError as error:
            log.warning("agent initialize failed: %s", error.detail)
            return
        finally:
            self.loading = False
        self.models = [m for m in reply.get("models", []) if isinstance(m, dict)]
        self.ready = True


class Hub:
    def __init__(self):
        self.chats: dict[str, Chat] = {}
        self.reader = None
        self.writer = None
        self.connected = False
        self.known = False  # connected, and every running chat is already picked up
        self.waiting: dict[int, asyncio.Future] = {}
        self.counter = 0
        self.lock = asyncio.Lock()
        self.rate: dict[str, dict] = {}
        self.task = None
        self.keeper = None
        self.tried = 0.0

    # --- connection ------------------------------------------------------------------------------------------------------------
    async def ensure(self):
        if self.connected and self.known:
            return
        async with self.lock:
            if self.connected:
                return
            # One attempt at a time and not more often than every few seconds: a connection that keeps breaking must not turn
            # every waiting request into a reconnect of its own.
            if time.monotonic() - self.tried < RECONNECT_EVERY:
                raise TmuxError(503, "The agent host is not answering; try again in a few seconds")
            self.tried = time.monotonic()
            writer = None
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(config.AGENT_HOST_SOCKET, limit=LINE_LIMIT), 3)
                hello = json.loads(await asyncio.wait_for(reader.readline(), 3))
            except (OSError, asyncio.TimeoutError, ValueError):
                if writer is not None:
                    writer.close()
                raise TmuxError(503, "The agent host is not running")
            if not isinstance(hello, dict) or hello.get("ev") != "hello" or hello.get("protocol") != 1:
                writer.close()
                raise TmuxError(503, "The agent host speaks another protocol version")
            self.reader, self.writer, self.connected, self.known = reader, writer, True, False
            self.task = asyncio.create_task(self.read(reader, writer))
            if self.keeper is None:
                self.keeper = asyncio.create_task(self.keep())
            # Still under the lock, and through send() rather than call(): a connection lost here ends the attempt instead of starting another.
            reply = await self.send({"op": "list"})
            if not reply.get("ok"):
                self.known = True
                return
            procs = [info for info in reply.get("procs", []) if isinstance(info, dict) and isinstance(info.get("name"), str)]
            # A restarted host has lost its processes: chats it no longer lists are gone, not running.
            listed = {info["name"] for info in procs}
            for name in [n for n in self.chats if n not in listed]:
                self.over(self.chats.pop(name), None)
            for info in procs:
                if not self.connected:
                    return
                service = (info.get("meta") or {}).get("service")
                if service in SERVICES:
                    continue
                try:
                    await self.adopt(info)
                except TmuxError:
                    raise
                except Exception:
                    log.exception("could not pick up %s", info["name"])  # the other chats must not wait for this one
            self.known = True

    async def warm(self):
        """Before the first request: a page that asks in the second when the chats are not picked up yet would take its chat for a closed one."""
        with contextlib.suppress(TmuxError, asyncio.TimeoutError):
            await asyncio.wait_for(self.ensure(), WARM_UP)
        if not self.connected:
            self.tried = 0.0

    async def keep(self):
        while True:
            await asyncio.sleep(5)
            if not self.connected:
                try:
                    await self.ensure()
                except TmuxError:
                    pass

    def over(self, chat, code):
        """One chat that cannot be closed cleanly must not cut the link of all the others."""
        try:
            chat.ended(code)
        except Exception:
            log.exception("could not finish %s", chat.name)

    async def adopt(self, info):
        name = info["name"]
        chat = self.chats.get(name)
        if chat is not None and chat.pid != info.get("pid"):
            self.over(chat, None)
            chat = None
        if chat is None:
            chat = chat_class(info.get("meta") or {})(self, name, info.get("cwd") or "", info.get("meta") or {}, info.get("pid"))
            self.chats[name] = chat
            chat.ready = True
        chat.alive = bool(info.get("alive"))
        chat.pid = info.get("pid")
        newest = info.get("seq") if isinstance(info.get("seq"), int) else 0
        chat.live_after = newest
        reply = await self.send({"op": "attach", "name": name, "after": max(chat.seq, newest - REPLAY_LINES)})
        if reply.get("ok") and chat.alive and not chat.models and not chat.loading:
            keep(asyncio.create_task(chat.load_models()))

    async def read(self, reader, writer):
        why = "closed by the host"
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message:
                    future = self.waiting.pop(message["id"], None)
                    if future and not future.done():
                        future.set_result(message)
                    continue
                chat = self.chats.get(message.get("name"))
                if chat is None:
                    continue
                if message.get("ev") == "line":
                    try:
                        chat.apply(message["seq"], message.get("d", "out"), message.get("line", ""))
                    except Exception:
                        log.exception("could not apply a line of %s", message.get("name"))
                elif message.get("ev") == "exit":
                    self.over(chat, message.get("code"))
                elif message.get("ev") == "gap":
                    chat.errors.append("some earlier output was no longer available")
        except asyncio.CancelledError:
            why = "the portal stops"
            raise
        except Exception as error:
            why = f"{type(error).__name__}: {error}"
        finally:
            log.warning("the link to the agent host ended: %s", why)
            writer.close()
            if self.reader is reader:
                self.connected = self.known = False
                for future in self.waiting.values():
                    if not future.done():
                        future.set_result({"ok": False, "error": "host connection lost"})
                self.waiting.clear()

    async def call(self, payload):
        await self.ensure_connected()
        return await self.send(payload)

    async def send(self, payload):
        if not self.connected:
            raise TmuxError(503, "The agent host did not answer")
        self.counter += 1
        rid = self.counter
        future = asyncio.get_running_loop().create_future()
        self.waiting[rid] = future
        try:
            self.writer.write((json.dumps({**payload, "id": rid}, ensure_ascii=False) + "\n").encode())
            await self.writer.drain()
            return await asyncio.wait_for(future, CALL_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            raise TmuxError(503, "The agent host did not answer")
        finally:
            self.waiting.pop(rid, None)

    async def ensure_connected(self):
        if not (self.connected and self.known):
            await self.ensure()

    # --- usage limits seen in rate_limit_event ---------------------------------------------------------------------------------
    def note_rate(self, info):
        if not isinstance(info, dict):
            return
        kind = info.get("rateLimitType")
        if kind in RATE_KINDS and isinstance(info.get("utilization"), (int, float)):
            self.rate[kind] = {"used_percentage": info["utilization"] * (100 if info["utilization"] <= 1 else 1),
                               "resets_at": info.get("resetsAt"), "seen": time.time()}
            from . import usage
            if time.time() - usage._mem["at"] > 30:
                best = usage.freshest()
                if best and best[2] == "claude_agent":
                    usage.remember(best[0])

    # --- the operations the rest of the portal uses ---------------------------------------------------------------------------
    def visible(self, all_users=False):
        return [
            c for c in self.chats.values()
            if c.meta.get("service") not in SERVICES
            and (all_users or users.owns_session(c.meta.get("owner", "")))
        ]

    async def start(self, name, cwd, argv, env, meta):
        reply = await self.call({"op": "spawn", "name": name, "argv": argv, "cwd": cwd, "env": env, "meta": meta})
        if not reply.get("ok"):
            raise TmuxError(500 if reply.get("error") != "already running" else 409, "Claude could not be started: " + str(reply.get("error")))
        chat = chat_class(meta)(self, name, cwd, meta, reply.get("pid"))
        chat.ready = False
        self.chats[name] = chat
        await self.call({"op": "attach", "name": name, "after": 0})
        keep(asyncio.create_task(chat.load_models()))
        return chat

    def get(self, name):
        return self.chats.get(name)

    async def kill(self, name):
        chat = self.chats.get(name)
        if chat is None:
            raise TmuxError(404, "no such session")
        await self.call({"op": "kill", "name": name})
        deadline = time.monotonic() + 12
        while chat.alive and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        reply = await self.call({"op": "forget", "name": name})
        if not reply.get("ok") and reply.get("error") == "still running":
            raise TmuxError(504, "Claude did not stop in time; try again")
        self.chats.pop(name, None)


def chat_class(meta):
    """Claude's chat object, or the agy one for a process the portal started with `engine: agy` in its meta."""
    if (meta or {}).get("engine") == "agy":
        from .agy_chat import AgyChat
        return AgyChat
    return Chat


hub = Hub()


def has(name):
    return name in hub.chats


async def refresh():
    """Connect to the host when agent mode is on; the tmux code paths keep working when it is down."""
    if config.CHAT_MODE != "agent" and not hub.chats:
        return
    try:
        await hub.ensure()
    except TmuxError:
        pass


def chat_for(name) -> Chat:
    chat = hub.chats.get(name)
    if chat is None or not users.owns_session(chat.meta.get("owner", "")):
        raise TmuxError(404, "no such session")
    return chat


def usage_now():
    """Limits from the newest rate_limit_event of any chat, in the shape usage.py serves."""
    return dict(hub.rate)
