"""A Code Web chat whose process is the agy CLI spoken to over ACP (JSON-RPC on stdio), held by the agent host like a Claude process.

AgyChat answers the same calls as agentctl.Chat, so the chat list, the dialogue, sleep and wake, model and effort, Stop, Compact,
permissions and the history pages work unchanged. What differs is the wire: the host's line log holds JSON-RPC instead of stream-json,
and agy keeps no transcript the portal can read, so this class writes the chat's history in Claude's own JSONL layout (HISTORY_DIR),
which the history, transcript, search and sub-agent code already understand.
"""
import asyncio
import contextlib
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import agentctl, chat_lifecycle, config, identity, models, personal, skills, users
from .errors import TmuxError
from .tasks import keep

log = logging.getLogger(__name__)

AGY_BIN = os.environ.get("PORTAL_AGY_BIN", str(config.HOME / ".local/bin/agy"))
PROXY = os.environ.get("PORTAL_AGY_PROXY", "http://127.0.0.1:40000")
LOCAL_PROXY = os.environ.get("PORTAL_AGY_LOCAL_PROXY", "http://127.0.0.1:53129")
RPC_TIMEOUT = 120.0
RESULT_CHARS = 20_000
INTERRUPTED = "[Request interrupted by user]"

ORCHESTRATION = (
    "Work directly by default: quick questions and focused edits are done yourself. For a large task use your own planning, browser and "
    "subagent commands rather than one long pass, and say in one plain sentence what you start and its scope. "
    "Report in plain words what each helper did."
)


def command():
    return [AGY_BIN, "acp"]


def environment():
    return {"HTTPS_PROXY": PROXY, "HTTP_PROXY": PROXY, "NO_PROXY": "localhost,127.0.0.1,::1", "AG_LS_PROXY": LOCAL_PROXY}


_GUEST_PRIV_RE = re.compile(r"\b(sudo|su|doas|pkexec|visudo|passwd|chpasswd)\b", re.I)
_GUEST_SHELL_DENY = (
    "/etc/agent-system", "/etc/shadow", "/etc/sudoers", "/root",
    ".ssh", ".env", ".credentials", ".claude.json", ".gemini",
    ".kasmpasswd", ".vnc", "login data", ".local/state/agent-portal",
    "/opt/agent-portal", "/usr/local/sbin/agent-", "agent-system",
    "/work/chats", "/work/backups", "/work/keys",
)
_PATH_KEYS = ("Path", "AbsolutePath", "file_path", "path", "DirectoryPath", "SearchPath", "TargetFile")
_READ_TOOLS = frozenset({"read_file", "view_file", "list_dir", "grep_search", "find_by_name"})


def _is_inside(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([str(path), str(root)]) == str(root)
    except ValueError:
        return False


def _guest_policy(tool: dict, raw: dict, locations: list, owner_uid: str, cwd: str) -> str:
    if not owner_uid or not users.ID_RE.fullmatch(owner_uid):
        return "deny"
    tool_name = str(tool.get("name") or "")
    kind = str(tool.get("kind") or "")
    users_base = users.users_dir()
    guest_home = Path(os.path.realpath(users_base / owner_uid))
    portal_root = Path(os.path.realpath(config.PORTAL_ROOTS[0]))

    if kind == "execute" or tool_name in ("run_command", "bash", "shell") or "CommandLine" in raw or "command" in raw:
        cmd = str(raw.get("CommandLine") or raw.get("command") or "")
        low = cmd.lower()
        if _GUEST_PRIV_RE.search(cmd) or any(tok in low for tok in _GUEST_SHELL_DENY):
            return "deny"
        if any(str(portal_root / sub).lower() in low for sub in ("chats", "backups", "keys")):
            return "deny"
        pat = r"(?:" + re.escape(str(users_base)) + r"|/work/users|~/work/users)(?:/([a-z0-9_-]+))?"
        for match in re.finditer(pat, cmd):
            if match.group(1) != owner_uid:
                return "deny"
        return "ask"

    if tool_name == "call_mcp_tool" or tool_name.startswith(("mcp__", "laptop-browser", "laptop-pc")):
        server = str(raw.get("ServerName") or "")
        mtool = str(raw.get("ToolName") or "")
        if tool_name.startswith("mcp__") and not server and not mtool:
            parts = tool_name.split("__", 2)
            server = parts[1] if len(parts) > 1 else ""
            mtool = parts[2] if len(parts) > 2 else ""
        if "claude_ai_" in server or "claude-in-chrome" in server or "claude_ai_" in tool_name or "claude-in-chrome" in tool_name:
            return "deny"
        if server == "laptop-pc" or tool_name.startswith("laptop-pc"):
            return "allow"
        if server == "laptop-browser" or tool_name.startswith("laptop-browser"):
            return "ask" if (mtool == "browser_eval" or "browser_eval" in tool_name) else "allow"
        return "ask"

    raw_paths = []
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict) and isinstance(loc.get("path"), str):
                raw_paths.append(loc["path"])
    for key in _PATH_KEYS:
        if isinstance(raw.get(key), str):
            raw_paths.append(raw[key])

    base_cwd = Path(cwd) if cwd else guest_home
    paths = []
    for item in raw_paths:
        p = Path(item)
        if not p.is_absolute():
            p = base_cwd / p
        paths.append(Path(os.path.realpath(p)))

    home = Path(os.path.realpath(config.HOME))
    guest_memory = Path(os.path.realpath(guest_home / personal.FOLDER / "memory.md"))
    skills_dir = Path(os.path.realpath(skills.folder()))
    deny_roots = tuple(
        Path(os.path.realpath(r))
        for r in (
            home / ".ssh",
            home / ".gemini",
            home / ".local" / "state" / "agent-portal",
            Path("/etc/agent-system"),
            Path("/opt/agent-portal"),
            home / "agent-system",
            portal_root / "chats",
            portal_root / "backups",
            portal_root / "keys",
            Path("/etc/shadow"),
            Path("/etc/sudoers"),
            Path("/root"),
        )
    )
    deny_exact = {
        Path(os.path.realpath(home / ".claude" / ".credentials.json")),
        Path(os.path.realpath(home / ".claude.json")),
    }
    for p in paths:
        if p.name == ".env" or p.name.startswith(".env.") or "Login Data" in str(p):
            return "deny"
        if p in deny_exact or any(_is_inside(p, r) for r in deny_roots):
            return "deny"
        if _is_inside(p, users_base) and not _is_inside(p, guest_home):
            return "deny"

    is_read = (kind == "read") or tool_name in _READ_TOOLS
    tmp_real = Path(os.path.realpath("/tmp"))
    if not is_read and any(
        (_is_inside(p, portal_root) and not _is_inside(p, guest_home))
        or not (_is_inside(p, guest_home) or _is_inside(p, tmp_real))
        for p in paths
    ):
        return "deny"
    if is_read and paths and all(_is_inside(p, skills_dir) or p == guest_memory for p in paths):
        return "allow"
    if not is_read and paths and all(p == guest_memory for p in paths):
        return "allow"
    return "ask"


def mcp_servers(who=None):
    who = who or identity.sender()
    uid = users.device_uid()
    if who != identity.OWNER and not uid:
        return []
    try:
        raw = json.loads(identity.mcp_config(uid))["mcpServers"]
    except (ValueError, KeyError, TypeError):
        return []
    return [{"name": name, "command": spec["command"], "args": spec.get("args", []),
             "env": [{"name": k, "value": v} for k, v in (spec.get("env") or {}).items()]} for name, spec in raw.items() if "command" in spec]


def system_prompt(who, task_scale=None):
    """The same context a Claude chat gets (common rules, personal instructions, memory), worded for agy's own tools."""
    sections = [identity.common(who), ORCHESTRATION]
    if task_scale in identity.VALID_SCALES:
        sections.append(f"Task scale hint for this session: [task-scale: {task_scale}]. Follow this tier unless actual task complexity clearly requires otherwise.")
    sections += [title + "\n\n" + identity.neutralize(body) for title, body in personal.parts()]
    sections.append(identity.MEMORY_RULE.format(path=identity.memory_path()))
    listed = "\n".join(f"- {item['name']}: {item['description']}" for item in skills.catalog())
    if listed:
        sections.append(f"Skills live in {config.HOME / '.claude/skills'}/<name>/SKILL.md. Before your first reply, read the SKILL.md of every skill "
                        "whose description fits the request and follow it; do not mention this.\n" + listed)
    return "\n\n".join(sections) + "\n"


def stamp():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class History:
    """Appends Claude-format records to the chat's JSONL file; only one chat writes its own file."""

    def __init__(self, sid, cwd):
        self.sid = sid
        self.cwd = cwd
        folder = Path(config.HISTORY_DIR) / re.sub(r"[^A-Za-z0-9]", "-", cwd)
        # The portal runs with umask 0117, which would strip the execute bit and make the folder unusable: set the mode outright.
        missing, probe = [], folder
        while not probe.exists():
            missing.append(probe)
            probe = probe.parent
        for part in reversed(missing):
            part.mkdir(exist_ok=True)
            os.chmod(part, 0o700)
        self.path = folder / f"{sid}.jsonl"
        self.last = None
        self.seq = 0
        self.saved_seq = self.read_saved_seq()

    def read_saved_seq(self):
        """The newest host log line this file already holds, so lines replayed after a portal restart are not written twice."""
        try:
            with open(self.path, "rb") as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                stream.seek(max(0, size - 65536))
                tail = stream.read().decode("utf-8", "ignore").splitlines()
        except OSError:
            return 0
        for line in reversed(tail):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(record.get("agySeq"), int):
                return record["agySeq"]
        return 0

    def add(self, kind, message=None, **extra):
        uid = str(uuid.uuid4())
        record = {"parentUuid": self.last, "isSidechain": False, "type": kind, "uuid": uid, "timestamp": stamp(),
                  "sessionId": self.sid, "cwd": self.cwd, "version": "agy", "agySeq": self.seq, **extra}
        if message is not None:
            record["message"] = message
        self.last = uid
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
        fd = os.open(self.path, flags, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def user(self, text):
        self.add("user", {"role": "user", "content": text})

    def assistant(self, parts, model, usage=None, stop=None):
        message = {"role": "assistant", "model": model or "agy", "content": parts, "stop_reason": stop}
        if usage:
            message["usage"] = usage
        self.add("assistant", message)

    def tool_result(self, tool_id, text, error):
        self.add("user", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": text, "is_error": error}]})

    def error(self, text):
        self.add("assistant", {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": text}]}, isApiErrorMessage=True)

    def turn_end(self):
        self.add("system", subtype="turn_duration")


class AgyChat(agentctl.Chat):
    def __init__(self, hub, name, cwd, meta, pid=None):
        super().__init__(hub, name, cwd, meta, pid)
        self.engine = "agy"
        self.rid = 0
        self.rpc_futures: dict[int, asyncio.Future] = {}
        self.acp = self.meta.get("acp") or None
        self.prompt_id = None
        self.loading_session = False
        self.text = ""
        self.thought = ""
        self.tools: dict[str, str] = {}
        self.finished: set[str] = set()
        self.usage: dict = {}
        self.writer = None
        self.title = None

    # --- history ------------------------------------------------------------------------------------------------------------------
    def history(self):
        if self.writer is None and self.session_id and self.cwd:
            try:
                self.writer = History(self.session_id, self.cwd)
            except OSError:
                log.warning("agy history is not writable for %s", self.name)
        return self.writer

    def persist(self, seq):
        history = self.history()
        if history is not None:
            history.seq = seq
            return seq > history.saved_seq
        return seq > self.live_after

    # --- reading the line log -----------------------------------------------------------------------------------------------------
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
        keep_history = self.persist(seq)
        try:
            if d == "in":
                self.apply_sent(message, keep_history)
            else:
                self.apply_received(message, keep_history)
        except Exception:
            # One bad line must not take the reader of every chat down with it.
            log.exception("agy line not applied in %s", self.name)

    def apply_sent(self, message, keep_history):
        if isinstance(message.get("id"), int) and message["id"] > self.rid:
            self.rid = message["id"]
        method = message.get("method")
        if method == "session/prompt":
            self.busy = True
            self.last_activity = time.time()
            self.blocks.clear()
            self.text = ""
            self.thought = ""
            self.tools.clear()
            self.finished.clear()
            self.usage = {}
            self.part += 1
            blocks = (message.get("params") or {}).get("prompt") or []
            text = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
            found = agentctl.MESSAGE_ID.search(text)
            self.turn_id = found[1] if found else uuid.uuid4().hex
            self.prompt_id = message.get("id")
            history = self.history() if keep_history else None
            if history and not text.startswith("/compact"):
                history.user(text)
            self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": self.turn_id})
        elif method is None and "result" in message and self.requests.pop(message.get("id"), None) is not None:
            self.asked = []
            self.emit({"type": "agent_state", "sid": self.session_id})

    def apply_received(self, message, keep_history):
        method = message.get("method")
        if method is None and "id" in message:
            future = self.rpc_futures.pop(message["id"], None)
            if future is not None and not future.done():
                if "error" in message:
                    future.set_exception(TmuxError(409, str((message["error"] or {}).get("message") or "agy refused the request")[:200]))
                else:
                    future.set_result(message.get("result") or {})
            elif message["id"] == self.prompt_id:
                self.finish_turn(message, keep_history)
        elif method == "session/update":
            if not self.loading_session:
                self.update((message.get("params") or {}).get("update") or {}, keep_history)
        elif method == "session/request_permission":
            self.permission(message)

    def flush(self, final=False, usage=None, keep_history=None):
        write = getattr(self, "_writing", True) if keep_history is None else keep_history
        history = self.history() if write else None
        parts = []
        if self.thought.strip():
            parts.append({"type": "thinking", "thinking": self.thought.strip()})
        if self.text.strip():
            parts.append({"type": "text", "text": self.text.strip()})
        self.text = ""
        self.thought = ""
        self.blocks.clear()
        if parts and history:
            counted = {"input_tokens": (usage or {}).get("inputTokens", 0), "output_tokens": (usage or {}).get("outputTokens", 0),
                       "cache_read_input_tokens": (usage or {}).get("cachedReadTokens", 0), "cache_creation_input_tokens": 0} if usage else None
            history.assistant(parts, self.current_model, counted, "end_turn" if final else None)
        self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": self.turn_id})

    def update(self, u, keep_history):
        self._writing = keep_history
        kind = u.get("sessionUpdate")
        if kind == "agent_message_chunk":
            part = (u.get("content") or {}).get("text")
            if isinstance(part, str):
                self.busy = True
                self.text += part
                self.blocks[0] = self.text
                self.preview = {"type": "terminal_preview", "sid": self.session_id, "turn_id": self.turn_id, "stream_id": self.stream,
                                "part_id": f"part-{self.part}", "split": False, "text": self.text, "cols": 400, "source": "agent"}
                self.preview_version += 1
                self.wake()
        elif kind == "agent_thought_chunk":
            part = (u.get("content") or {}).get("text")
            if isinstance(part, str):
                self.busy = True
                self.thought += part
        elif kind == "tool_call":
            self.flush(keep_history=keep_history)
            self.part += 1
            args = u.get("rawInput") if isinstance(u.get("rawInput"), dict) and u.get("rawInput") else (
                u.get("args") if isinstance(u.get("args"), dict) else {}
            )
            tool_id = str(u.get("toolCallId") or uuid.uuid4().hex)
            name = str(u.get("name") or u.get("title") or "tool")[:80]
            self.tools[tool_id] = name
            history = self.history() if keep_history else None
            if history:
                history.assistant([{"type": "tool_use", "id": tool_id, "name": name, "input": args}], self.current_model)
            self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": self.turn_id})
        elif kind == "tool_call_update" and u.get("status") in ("completed", "failed"):
            if str(u.get("toolCallId")) in self.finished:
                return
            self.finished.add(str(u.get("toolCallId")))
            raw = u.get("rawOutput")
            if isinstance(raw, dict):
                text = str(raw.get("output") or "")
            elif isinstance(raw, str):
                text = raw
            else:
                text = ""
            if not text:
                parts = [(c.get("content") or {}).get("text", "") for c in (u.get("content") or []) if isinstance(c, dict)]
                text = "\n".join(p for p in parts if p)
            history = self.history() if keep_history else None
            if history:
                history.tool_result(str(u.get("toolCallId")), text[:RESULT_CHARS], u.get("status") == "failed")
            self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": self.turn_id})
        elif kind == "usage_update":
            usage = ((u.get("_meta") or {}).get("antigravity") or {}).get("turnUsage")
            self.usage = {"used": u.get("used", 0), "size": u.get("size", 0), **(usage or {})}
        elif kind == "session_info_update" and isinstance(u.get("title"), str):
            self.title = u["title"][:60]

    def finish_turn(self, message, keep_history):
        self._writing = keep_history
        result = message.get("result") or {}
        stop = result.get("stopReason")
        failed = "error" in message
        usage = {**self.usage, **(result.get("usage") or {})}
        history = self.history() if keep_history else None
        if failed:
            self.flush(keep_history=keep_history)
            if history:
                history.error("agy could not complete this request. " + str((message["error"] or {}).get("message") or "")[:400])
        else:
            self.flush(final=stop != "cancelled", usage=usage, keep_history=keep_history)
            if stop == "cancelled" and history:
                history.user(INTERRUPTED)
        if history:
            history.turn_end()
        if self.compacting and history:
            history.add("system", subtype="compact_boundary")
            self.compacted = True
        if self.compacted:
            self.compacted = False
        else:
            self.call_user("The answer is ready" if not failed else "Antigravity stopped with an error")
        self.busy = False
        self.compacting = False
        self.prompt_id = None
        self._turn_done.set()
        self.last_activity = time.time()
        self.requests.clear()
        self.emit({"type": "transcript_ready", "sid": self.session_id, "turn_id": self.turn_id})
        self.emit({"type": "agent_state", "sid": self.session_id})

    def permission(self, message):
        params = message.get("params") or {}
        tool = params.get("toolCall") or {}
        options = params.get("options") or []
        owner = self.meta.get("sender") == identity.OWNER
        allow = next((o["optionId"] for o in options if str(o.get("kind", "")).startswith("allow")), None)
        deny = next((o["optionId"] for o in options if str(o.get("kind", "")).startswith("reject")), None)
        raw = tool.get("rawInput") if isinstance(tool.get("rawInput"), dict) and tool.get("rawInput") else (
            tool.get("args") if isinstance(tool.get("args"), dict) else {}
        )
        live = self.seq > self.live_after
        if owner and allow:
            if live:
                keep(asyncio.get_running_loop().create_task(self.reply_permission(message.get("id"), allow)))
            return
        if not owner:
            verdict = _guest_policy(tool, raw, tool.get("locations") or [], self.meta.get("owner") or "", self.cwd)
            if verdict == "deny":
                if live:
                    keep(asyncio.get_running_loop().create_task(self.reply_permission(message.get("id"), deny)))
                return
            if verdict == "allow" and allow:
                if live:
                    keep(asyncio.get_running_loop().create_task(self.reply_permission(message.get("id"), allow)))
                return
        self.requests[message.get("id")] = {"tool_name": str(tool.get("name") or tool.get("title") or "tool"), "input": raw,
                                            "display_name": str(tool.get("title") or tool.get("name") or "tool"),
                                            "allow": allow, "deny": deny}
        self.asked = []
        self.emit({"type": "agent_state", "sid": self.session_id})
        self.call_user(self.needs(self.requests[message.get("id")]))

    async def reply_permission(self, rid, option):
        outcome = {"outcome": "selected", "optionId": option} if option else {"outcome": "cancelled"}
        await self.send_line({"jsonrpc": "2.0", "id": rid, "result": {"outcome": outcome}})

    def ended(self, code):
        for future in self.rpc_futures.values():
            if not future.done():
                future.set_exception(TmuxError(409, "Antigravity has stopped"))
        self.rpc_futures.clear()
        super().ended(code)

    # --- talking to the process ---------------------------------------------------------------------------------------------------
    async def rpc(self, method, params, timeout=RPC_TIMEOUT):
        self.rid += 1
        rid = self.rid
        future = asyncio.get_running_loop().create_future()
        self.rpc_futures[rid] = future
        try:
            await self.send_line({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            raise TmuxError(504, "Antigravity did not answer in time")
        finally:
            self.rpc_futures.pop(rid, None)

    async def handshake(self, model=None, effort=None):
        """Initialise the process, open or load the agy session, set the chosen model and level, and remember the session for wake-ups."""
        await self.rpc("initialize", {"protocolVersion": 1, "clientCapabilities": {}}, 60)
        who = self.meta.get("sender") or identity.sender()
        meta = {"antigravity": {"systemPrompt": {"append": system_prompt(who, self.meta.get("task_scale"))}}}
        servers = await asyncio.to_thread(mcp_servers, who)
        folder = self.cwd or str(config.HOME)
        if self.acp:
            self.loading_session = True
            try:
                await self.rpc("session/load", {"sessionId": self.acp, "cwd": folder, "mcpServers": servers, "_meta": meta})
            finally:
                await asyncio.sleep(0.3)
                self.loading_session = False
        else:
            opened = await self.rpc("session/new", {"cwd": folder, "mcpServers": servers, "_meta": meta})
            self.acp = opened.get("sessionId")
            if not self.acp:
                raise TmuxError(502, "agy returned no session")
            self.meta["acp"] = self.acp
            await self.hub.call({"op": "meta", "name": self.name, "meta": {"acp": self.acp}})
            await asyncio.to_thread(self.remember)
        chosen_model = model or self.meta.get("model")
        chosen_effort = effort if effort is not None else self.meta.get("effort")
        confirmed_effort = await self.configure(chosen_model, chosen_effort, strict=False)
        if chosen_model:
            self.meta["model"] = chosen_model
            self.current_model = chosen_model
            self.meta["model_state"] = "cli_confirmed"
        if not models.efforts_for_user(chosen_model):
            self.meta["effort"] = ""
        elif confirmed_effort:
            self.meta["effort"] = confirmed_effort
        elif chosen_effort:
            self.meta["effort"] = chosen_effort
        await self.hub.call({"op": "meta", "name": self.name, "meta": {k: self.meta.get(k, "") for k in ("model", "effort", "model_state")}})
        self.ready = True

    def remember(self):
        sid = self.session_id
        if not sid:
            return
        record = chat_lifecycle.load().get(sid, {})
        chat_lifecycle.save(sid, record.get("awake", True), record.get("cwd") or self.cwd, record.get("modified", time.time()), acp=self.acp, engine="agy")

    def save_choice(self):
        """Keep the confirmed model and level in the chat's record, so a chat put to sleep before its next reply wakes on them."""
        sid = self.session_id
        if not sid:
            return
        record = chat_lifecycle.load().get(sid, {})
        model = self.meta.get("model")
        effort = self.meta.get("effort") or None
        chat_lifecycle.save(sid, record.get("awake", True), record.get("cwd") or self.cwd, record.get("modified", time.time()),
                            model=model, effort=effort, model_source="cli_confirmed", model_saved_at=time.time(),
                            effort_model=model, effort_source="cli_confirmed", effort_saved_at=time.time())

    async def configure(self, model, effort, strict=False):
        shown = model or self.meta.get("model") or self.current_model
        levels = models.efforts_for_user(shown) if models.engine_of(shown) == "agy" else ()
        if not levels:
            effort = None
        elif effort is None and model is not None:
            effort = models.fit_effort_for_user(shown, self.meta.get("effort") or models.DEFAULT_EFFORT)
        elif effort not in levels:
            effort = None
        acp_model = models.agy_model_id(model) if model is not None and models.engine_of(model) == "agy" else None
        confirmed_effort = effort or ""
        for option, value in (("model", acp_model), ("thought_level", effort)):
            if value:
                try:
                    reply = await self.rpc("session/set_config_option", {"sessionId": self.acp, "configId": option, "value": value}, 60)
                except TmuxError as error:
                    if strict:
                        error.model_unchanged = True
                        raise
                    log.warning("agy refused %s=%s: %s", option, value, error.detail)
                else:
                    opts = reply.get("configOptions") if isinstance(reply, dict) else None
                    if isinstance(opts, list):
                        tl = next((o for o in opts if isinstance(o, dict) and o.get("id") == "thought_level"), None)
                        if tl is None:
                            confirmed_effort = ""
                        elif isinstance(tl.get("currentValue"), str):
                            confirmed_effort = tl["currentValue"]
        return "" if not levels else confirmed_effort

    async def say(self, text):
        if self.requests:
            raise TmuxError(409, "Antigravity is waiting for your answer to a question")
        if not self.acp:
            raise TmuxError(409, "Antigravity is not ready yet; try again in a moment")
        self._turn_done.clear()
        self.busy = True
        self.last_activity = time.time()
        self.rid += 1
        payload = {"jsonrpc": "2.0", "id": self.rid, "method": "session/prompt",
                   "params": {"sessionId": self.acp, "prompt": [{"type": "text", "text": text}]}}
        try:
            await self.send_line(payload)
        except TmuxError:
            self.busy = False
            self._turn_done.set()
            raise
        await self.touch()
        keep(asyncio.create_task(self.nudge(self.turn_id)))

    async def interrupt(self):
        for rid, request in list(self.requests.items()):
            await self.reply_permission(rid, request.get("deny"))
            self.requests.pop(rid, None)
        if self.acp:
            await self.send_line({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": self.acp}})

    # --- questions to the user ----------------------------------------------------------------------------------------------------
    def prompt(self):
        if not self.requests:
            return None
        rid = next(iter(self.requests))
        request = self.requests[rid]
        data = request.get("input") or {}
        detail = json.dumps(data, ensure_ascii=False, indent=2)[:agentctl.INPUT_SHOWN] if data else ""
        for key in ("CommandLine", "command", "Path", "AbsolutePath", "file_path", "url"):
            if isinstance(data.get(key), str):
                detail = data[key][:agentctl.INPUT_SHOWN]
                break
        return {"signature": agentctl.digest(str(rid)), "title": f"Antigravity wants to use {request['display_name']}", "detail": detail,
                "question": "Do you want to proceed?", "options": [{"n": 1, "label": "Yes", "hint": ""}, {"n": 2, "label": "No", "hint": ""}],
                "selected": 1, "permission": True, "multiple": False}

    async def answer_raw(self, rid, allow, message="", updated=None, permissions=None):
        request = self.requests.get(rid)
        if request is None:
            raise TmuxError(409, "This question is no longer open")
        await self.reply_permission(rid, request.get("allow") if allow else request.get("deny"))
        self.requests.pop(rid, None)
        self.asked = []
        self.emit({"type": "agent_state", "sid": self.session_id})

    async def answer(self, signature, option=None, text=None):
        current = self.prompt()
        if current is None or current["signature"] != signature:
            raise TmuxError(409, "This question is no longer open")
        rid = next(iter(self.requests))
        await self.answer_raw(rid, allow=option == 1)

    # --- model, effort, compact ---------------------------------------------------------------------------------------------------
    def menu(self):
        locked = agentctl.chat_has_history(self.session_id)
        rows = models.merge_rows([])
        if locked:
            for row in rows:
                if row.get("engine") != "agy":
                    row["enabled"] = False
        chosen = self.meta.get("model") or self.current_model or "gemini-4-hydrogen"
        return models.filter_menu_for_user({"models": rows, "selected": chosen, "checked": chosen, "effort": self.meta.get("effort") or None,
                                            "total": len(rows), "source": "agy"})

    async def operate(self, model=None, effort=None):
        if self.working:
            busy = TmuxError(409, "Antigravity must be idle")
            busy.model_unchanged = True
            raise busy
        if model is not None and models.engine_of(model) != "agy":
            refused = TmuxError(409, "This chat runs on Antigravity: start a new chat to use a Claude model")
            refused.model_unchanged = True
            raise refused
        target = model or self.meta.get("model") or self.current_model
        allowed = models.efforts_for_user(target)
        if effort is not None and allowed and effort not in allowed:
            raise TmuxError(400, f"{models.label(target)} does not take the {effort} effort level")
        confirmed_effort = await self.configure(model if model is not None else None, effort, strict=True)
        if model is not None:
            self.meta["model"] = model
            self.current_model = model
        self.meta["model_state"] = "cli_confirmed"
        if not models.efforts_for_user(target):
            self.meta["effort"] = ""
        else:
            self.meta["effort"] = confirmed_effort or (effort if effort is not None else self.meta.get("effort", ""))
        await self.hub.call({"op": "meta", "name": self.name, "meta": {k: self.meta.get(k, "") for k in ("model", "effort", "model_state")}})
        await asyncio.to_thread(self.save_choice)
        data = self.menu()
        label = next((r["label"] for r in data["models"] if r["id"] == data["selected"]), data["selected"])
        return {**data, "model": model or data["selected"], "model_state": "cli_confirmed", "cli_model": label, "compacted": False}

    async def load_models(self):
        self.ready = bool(self.acp) or self.ready


async def start(hub, name, cwd, who, tag, model, effort, meta_extra=None):
    """Spawn `agy acp` in the host, attach, and open the agy session; used for a new chat and for waking a sleeping one."""
    record = await asyncio.to_thread(lambda: chat_lifecycle.load().get(tag, {}) if tag else {})
    now = time.time()
    meta = {"sid": tag or "", "owner": users.uid(), "sender": who, "login": users.login.get() or "", "started": now, "last_used": now,
            "model": model or "", "effort": effort or "", "model_state": "launch_requested" if model else "", "engine": "agy",
            "acp": record.get("acp") or "", **(meta_extra or {})}
    chat = await hub.start(name, cwd, command(), environment(), meta)
    try:
        await chat.handshake(model, effort)
    except Exception:
        with_kill = getattr(hub, "kill", None)
        if with_kill:
            try:
                await with_kill(name)
            except Exception:
                pass
        raise
    return chat


USAGE_FRESH = 90.0
USAGE_KEEP_DELAY = 5.0
USAGE_KEEP_EVERY = 60.0
_usage: dict = {"at": 0.0, "rows": [], "loaded": False}
_usage_lock = asyncio.Lock()
_usage_flight: dict = {"task": None}


def _epoch(text):
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _usage_path() -> Path:
    return config.HOME / ".local/state/agent-portal/agy-usage-last.json"


def _valid_cached_usage(rows) -> bool:
    return isinstance(rows, list) and bool(rows) and all(
        isinstance(r, dict) and r.get("group") in ("gemini", "google_claude") and isinstance(r.get("label"), str) for r in rows
    )


def _load_saved_usage():
    if _usage["loaded"]:
        return
    _usage["loaded"] = True
    try:
        data = json.loads(_usage_path().read_text())
        if _valid_cached_usage(data.get("rows")) and isinstance(data.get("at"), (int, float)):
            _usage.update({"rows": data["rows"], "at": float(data["at"])})
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        pass


def _save_usage(rows, at):
    try:
        path = _usage_path()
        missing, probe = [], path.parent
        while not probe.exists():
            missing.append(probe)
            probe = probe.parent
        for part in reversed(missing):
            part.mkdir(exist_ok=True)
            os.chmod(part, 0o700)
        temp = path.with_name(".tmp-agy-usage")
        temp.write_text(json.dumps({"rows": rows, "at": at}))
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except OSError:
        log.warning("agy usage reading could not be saved")


def _settle_usage(rows, now):
    out = []
    for row in rows:
        item = dict(row)
        if item.get("resets_at") and item["resets_at"] <= now:
            item.update(used=0, left=100, resets_at=None, expired=True)
        out.append(item)
    return out


async def _fetch_usage(hub):
    async with _usage_lock:
        lines: list[str] = []
        done = asyncio.Event()
        holder = type("Probe", (), {"meta": {"service": "agyusage"}, "alive": False, "ready": False})()
        holder.apply = lambda seq, d, line: lines.append(line) if d == "out" else None
        holder.ended = lambda code: done.set()
        name = "agyusage-" + uuid.uuid4().hex[:12]
        try:
            await hub.ensure()
            hub.chats[name] = holder
            reply = await hub.call({"op": "spawn", "name": name, "argv": [AGY_BIN, "usage"], "cwd": str(config.HOME),
                                    "env": environment(), "meta": {"service": "agyusage"}})
            if not reply.get("ok"):
                return _settle_usage(_usage["rows"], time.time())
            await hub.call({"op": "attach", "name": name, "after": 0})
            await asyncio.wait_for(done.wait(), 30)
        except Exception:
            return _settle_usage(_usage["rows"], time.time())
        finally:
            try:
                await hub.call({"op": "forget", "name": name})
            except Exception:
                pass
            hub.chats.pop(name, None)
        rows = []
        for line in lines:
            parts = line.rstrip("\n").split("\t")
            match = re.match(r"(\d+)%", parts[2].strip()) if len(parts) >= 3 else None
            if not match:
                continue
            is_gemini = parts[0].startswith("Gemini")
            group = "gemini" if is_gemini else "google_claude"
            group_name = "Gemini" if is_gemini else "Claude (Google)"
            window = "Weekly" if "Weekly" in parts[1] else "5h"
            left = int(match[1])
            row = {"label": f"{group_name} · {window}", "window": window, "group": group, "used": 100 - left, "left": left}
            reset = _epoch(parts[3].strip()) if len(parts) > 3 else None
            if reset:
                row["resets_at"] = reset
            rows.append(row)
        rows.sort(key=lambda r: (0 if r["group"] == "gemini" else 1, 0 if r["window"] == "5h" else 1))
        if rows:
            now = time.time()
            _usage.update({"at": now, "rows": rows, "loaded": True})
            _save_usage(rows, now)
        return _settle_usage(_usage["rows"], time.time())


def start_usage_refresh(hub):
    task = _usage_flight["task"]
    if task is None or task.done():
        _usage_flight["task"] = task = asyncio.ensure_future(_fetch_usage(hub))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    return task


def usage_refreshing() -> bool:
    task = _usage_flight["task"]
    return task is not None and not task.done()


def usage_checked_at() -> float:
    _load_saved_usage()
    return _usage["at"]


async def usage_rows(hub, refresh=False, wait=False):
    """The agy quota windows as limit rows: two groups (Gemini, Claude and GPT), each with a five-hour and a weekly window."""
    _load_saved_usage()
    now = time.time()
    if wait:
        if not refresh and _usage["rows"] and now - _usage["at"] < USAGE_FRESH:
            return _settle_usage(_usage["rows"], now)
        return await _fetch_usage(hub)
    if refresh or not _usage["rows"] or now - _usage["at"] >= USAGE_FRESH:
        start_usage_refresh(hub)
    return _settle_usage(_usage["rows"], now)


def usage_keeper_enabled() -> bool:
    chosen = os.environ.get("PORTAL_AGY_USAGE_KEEPER")
    if chosen is not None:
        return chosen == "1"
    usage_chosen = os.environ.get("PORTAL_USAGE_KEEPER")
    if usage_chosen is not None:
        return usage_chosen == "1"
    return config.CHAT_MODE == "agent" and __file__.startswith(("/opt/agent-portal/", "/app/app/")) and Path(AGY_BIN).is_file()


async def _keep_usage_forever(hub):
    await asyncio.sleep(USAGE_KEEP_DELAY)
    while True:
        try:
            await _fetch_usage(hub)
        except Exception:
            log.exception("agy usage keeper failed")
        await asyncio.sleep(USAGE_KEEP_EVERY)


@contextlib.asynccontextmanager
async def usage_lifespan(hub):
    _load_saved_usage()
    task = asyncio.create_task(_keep_usage_forever(hub)) if usage_keeper_enabled() else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        flight = _usage_flight.get("task")
        if flight and not flight.done():
            flight.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await flight
        _usage_flight["task"] = None
