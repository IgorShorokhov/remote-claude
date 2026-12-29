"""What the helpers of a chat did (subagents and workflow agents), read from the files Claude Code keeps beside the transcript."""
import json
import os
import re
import stat
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from . import config

AGENT_ID = re.compile(r"agent-([A-Za-z0-9_-]{1,64})")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
BODY_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]+")
MULTI_NL_RE = re.compile(r"\n{3,}")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
TEAM_KEYS = ("teamName", "team_name", "teammateId", "teammateName")
AGY_SPAWN_TOOLS = ("invoke_subagent", "run_workflow")
AGY_STEP_DETAIL_KEYS = ("toolSummary", "Path", "CommandLine", "file_path", "command", "query", "Recipient", "Role", "Description", "pattern", "url")
AGY_CONV_RE = re.compile(r'"conversationId"\s*:\s*"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"')
TRUNCATED_RE = re.compile(r"\n<truncated \d+ bytes>$")
KEPT_AGENTS = 60
KEPT_STEPS = 80
KEPT_MESSAGES = 120
RECENT = 60 * 60
MESSAGE_TEXT = 700
REPORT_TOOL = "SubagentHandback"
MESSAGE_TOOLS = ("SendMessage", REPORT_TOOL)
TEXT_MAX = 6000
FILE_MAX = 8 * 1024 * 1024
META_MAX = 65536
QUIET_AFTER = 120
CALL_QUIET_AFTER = 1800
RESUMED_AFTER = 5
AGY_QUIET_AFTER = 300
AGY_FLOW_QUIET_AFTER = 900
AGY_OWN_TASK_RE = re.compile(r"\bsender=[0-9a-fA-F-]{36}/task-\d")
AGY_CANCELLED = "have been stopped due to user force cancellation"
AGY_TASK_RE = re.compile(r"task id: [0-9a-fA-F-]{36}/(task-\d{1,6})\b")
AGY_TASK_ABOUT_RE = re.compile(r"^Task Description: (.*)$", re.MULTILINE)
AGY_FLOW_AGENT_RE = re.compile(r"^- \[agent:([^\]\n]{1,80})\] (.{1,300}?): (running|done|error) "
                               r"\(([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\)", re.MULTILINE)


def _clean(value, limit: int) -> str:
    if value is None:
        return ""
    return " ".join(CONTROL_RE.sub(" ", str(value)).split())[:limit]


def _clean_body(value, limit: int) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text = BODY_CONTROL_RE.sub("", text)
    lines = [line.rstrip(" ") for line in text.split("\n")]
    return MULTI_NL_RE.sub("\n\n", "\n".join(lines)).strip()[:limit]


def _open_regular(path: str | Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        return os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise


def _read_tail(path: str, limit: int) -> list[bytes]:
    with _open_regular(path) as stream:
        size = os.fstat(stream.fileno()).st_size
        offset = max(0, size - limit)
        if offset:
            stream.seek(offset)
        lines = stream.read(limit).splitlines()
    return lines[1:] if offset else lines


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p["text"] for p in content if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str))
    return ""


def _step(part: dict) -> dict:
    data = part.get("input") if isinstance(part.get("input"), dict) else {}
    detail = next((data[k] for k in ("description", "command", "file_path", "pattern", "url", "query") if isinstance(data.get(k), str)), "")
    return {"tool": _clean(part.get("name"), 60) or "tool", "detail": _clean(detail, 160)}


def _read(path: Path) -> dict:
    info = os.stat(path, follow_symlinks=False)
    return dict(_parsed(str(path), info.st_mtime_ns, info.st_size))


class _Clock:
    """Work time of a helper from its own records. The wait between a finished answer and the next message is not work."""

    def __init__(self):
        self.first = self.last = self.idle = 0.0
        self.rest = False

    def begin(self, at: float) -> None:
        if at and not self.first:
            self.first = self.last = at

    def tick(self, at: float, asked: bool, said: bool) -> None:
        if at:
            self.begin(at)
            if self.rest and asked:
                self.idle += max(0.0, at - self.last)
            self.last = max(self.last, at)
        self.rest = said

    def fields(self) -> dict:
        return {"started": self.first, "ended": self.last, "idle": self.idle}


def _spent(work: dict, state: str, mtime: float, now: float) -> float | None:
    if not work["started"]:
        return None
    if state == "running":
        end = now
    else:
        end = mtime if work["ended"] <= mtime < work["ended"] + 600 else work["ended"]
    return round(max(0.0, end - work["started"] - work["idle"]), 1)


@lru_cache(maxsize=256)
def _parsed(name: str, modified: int, size: int) -> dict:
    task, result, model, steps = "", "", "", []
    waiting = False
    clock = _Clock()
    if size > FILE_MAX:
        with _open_regular(name) as stream:
            head_lines = stream.read(min(size, 262144)).splitlines()
        for raw in head_lines:
            try:
                row = json.loads(raw)
                message = row.get("message")
                content = message.get("content")
            except (ValueError, AttributeError, TypeError, RecursionError):
                continue
            clock.begin(_seconds(row.get("timestamp")))
            if row.get("type") == "user" and not task and not row.get("isMeta"):
                task = _text(content)
                break
        tail_lines = _read_tail(name, FILE_MAX)
    else:
        with _open_regular(name) as stream:
            tail_lines = stream.read(FILE_MAX).splitlines()
    for raw in tail_lines:
        try:
            row = json.loads(raw)
            message = row.get("message")
            content = message.get("content")
        except (ValueError, AttributeError, TypeError, RecursionError):
            continue
        calls = [p for p in content if isinstance(p, dict) and p.get("type") == "tool_use"] if isinstance(content, list) else []
        report = next((_text(p["input"].get("message")) for p in calls if p.get("name") == REPORT_TOOL and isinstance(p.get("input"), dict)), "")
        said = row.get("type") == "assistant" and (bool(report) or not calls)
        asked = row.get("type") == "user" and bool(_text(content))
        if row.get("type") in ("user", "assistant"):
            waiting = row["type"] == "assistant" and not said
        clock.tick(_seconds(row.get("timestamp")), asked, said)
        if row.get("type") == "user" and not task and not row.get("isMeta"):
            task = _text(content)
        elif row.get("type") == "assistant":
            if isinstance(message.get("model"), str) and not message["model"].startswith("<"):
                model = message["model"]
            result = report or _text(content) or result
            if isinstance(content, list):
                steps += [_step(p) for p in content if isinstance(p, dict) and p.get("type") == "tool_use"]
    return {"task": task[:TEXT_MAX], "result": result[:TEXT_MAX], "model": model, "steps": steps[-KEPT_STEPS:], "step_count": len(steps), "waiting": waiting, **clock.fields()}


def _seconds(stamp) -> float:
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0.0


def _message_text(data: dict) -> str:
    for key in ("message", "content", "summary", "text"):
        value = data.get(key)
        if isinstance(value, dict):
            value = value.get("text") or value.get("content") or value.get("message")
        if isinstance(value, str):
            cleaned = _clean_body(value, MESSAGE_TEXT)
            if cleaned:
                return cleaned
    return ""


@lru_cache(maxsize=256)
def _sent_cached(name: str, modified: int, size: int) -> tuple[tuple[str, str, float], ...]:
    found = []
    for raw in _read_tail(name, FILE_MAX):
        if not any(tool.encode() in raw for tool in MESSAGE_TOOLS):
            continue
        try:
            row = json.loads(raw)
            content = row["message"]["content"]
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("type") != "assistant" or not isinstance(content, list):
            continue
        for part in content:
            data = part.get("input") if isinstance(part, dict) and part.get("type") == "tool_use" and part.get("name") in MESSAGE_TOOLS else None
            if not isinstance(data, dict):
                continue
            to = "main" if part["name"] == REPORT_TOOL else data.get("to") or data.get("recipient") or data.get("target")
            text = _message_text(data)
            if text:
                found.append((_clean(to or "everyone", 80) or "everyone", text, _seconds(row.get("timestamp"))))
    return tuple(found)


def _sent(path: Path, sender: str) -> list[dict]:
    try:
        info = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return []
        rows = _sent_cached(str(path), info.st_mtime_ns, info.st_size)
    except OSError:
        return []
    clean_sender = _clean(sender, 80) or "helper"
    return [{"from": clean_sender, "to": to, "text": text, "at": at} for to, text, at in rows]


def _unquote(value):
    if not isinstance(value, str) or not value.startswith('"'):
        return value
    if len(value) >= 2 and value.endswith('"'):
        try:
            decoded = json.loads(value, strict=False)
            if isinstance(decoded, str):
                return decoded
        except (ValueError, RecursionError):
            return value
    if TRUNCATED_RE.search(value):
        body = TRUNCATED_RE.sub("", value)
        for cut in range(7):
            candidate = (body[:-cut] if cut else body) + '"'
            try:
                decoded = json.loads(candidate, strict=False)
                if isinstance(decoded, str):
                    return decoded + "…"
            except (ValueError, RecursionError):
                continue
    return value


def _agy_brain_root(brain_dir: Path | None) -> Path:
    return brain_dir if brain_dir is not None else config.HOME / ".gemini" / "antigravity-cli" / "brain"


def _agy_log_path(root: Path, cid: str):
    if not isinstance(cid, str) or not UUID_RE.fullmatch(cid):
        return None
    path = root / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not _no_symlink_in_tree(path, root):
        return None
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return path, info


def _agy_step(tc: dict) -> dict:
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    detail = ""
    for key in AGY_STEP_DETAIL_KEYS:
        val = _unquote(args.get(key))
        if isinstance(val, str) and val.strip():
            detail = val
            break
    return {"tool": _clean(tc.get("name"), 60) or "tool", "detail": _clean(detail, 160)}


@lru_cache(maxsize=256)
def _agy_parsed(name: str, modified: int, size: int) -> dict:
    task, result, model, steps = "", "", "", []
    step_count = 0
    last_row = None
    pending_spawns = []
    pending_flows = []
    spawns = {}
    flows = []
    sent = []
    stopped_at = 0.0
    clock = _Clock()
    if size > FILE_MAX:
        with _open_regular(name) as stream:
            head_lines = stream.read(min(size, 262144)).splitlines()
        for raw in head_lines:
            try:
                row = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            clock.begin(_seconds(row.get("created_at")))
            if row.get("type") in ("SYSTEM_MESSAGE", "USER_INPUT") and not task and isinstance(row.get("content"), str) and row["content"].strip():
                task = row["content"]
                break
        tail_lines = _read_tail(name, FILE_MAX)
    else:
        with _open_regular(name) as stream:
            tail_lines = stream.read(FILE_MAX).splitlines()
    for raw in tail_lines:
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        last_row = row
        kind = row.get("type")
        row_at = _seconds(row.get("created_at"))
        # The end of its own background command is not a new message: waiting for that command was work.
        asked = kind == "USER_INPUT" or kind == "SYSTEM_MESSAGE" and not AGY_OWN_TASK_RE.search(str(row.get("content"))[:1000])
        clock.tick(row_at, asked, kind == "PLANNER_RESPONSE" and not row.get("tool_calls"))
        if kind in ("SYSTEM_MESSAGE", "USER_INPUT"):
            content = row.get("content")
            if kind == "SYSTEM_MESSAGE" and isinstance(content, str) and AGY_CANCELLED in content:
                stopped_at = max(stopped_at, row_at)
            if not task and isinstance(content, str) and content.strip():
                task = content
        elif kind == "PLANNER_RESPONSE":
            row_model = row.get("model")
            if isinstance(row_model, str) and row_model.strip():
                model = row_model.strip()
            content = row.get("content")
            if isinstance(content, str) and content.strip():
                result = content
            tcs = row.get("tool_calls")
            if isinstance(tcs, list):
                at = row_at
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    tname = tc.get("name")
                    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    step_count += 1
                    steps.append(_agy_step(tc))
                    if tname in AGY_SPAWN_TOOLS:
                        role = _unquote(args.get("Role") or args.get("role") or args.get("Name") or args.get("name") or "")
                        t_type = _unquote(args.get("TypeName") or args.get("typeName") or args.get("subagent_type") or args.get("Workflow") or args.get("workflow") or "")
                        prompt = _unquote(args.get("Prompt") or args.get("prompt") or args.get("Description") or args.get("description") or "")
                        flow = tname == "run_workflow"
                        wf = flow or (isinstance(t_type, str) and t_type.strip().lower() == "workflow")
                        (pending_flows if flow else pending_spawns).append({
                            "role": role if isinstance(role, str) else "",
                            "type": t_type if isinstance(t_type, str) else "",
                            "prompt": prompt if isinstance(prompt, str) else "",
                            "workflow": wf,
                        })
                    elif tname == "send_message":
                        recipient = _unquote(args.get("Recipient") or args.get("recipient") or args.get("to") or "")
                        msg = _unquote(args.get("Message") or args.get("message") or args.get("content") or args.get("text") or "")
                        cleaned = _clean_body(msg, MESSAGE_TEXT)
                        if cleaned:
                            to_raw = recipient.strip() if isinstance(recipient, str) else ""
                            sent.append((to_raw, cleaned, at))
                    elif tname == "finish":
                        report = _unquote(args.get("result"))
                        if isinstance(report, str) and report.strip():
                            result = report
        elif kind == "GENERIC":
            content = row.get("content")
            if isinstance(content, str):
                is_noise = (
                    "exit_code" in row
                    or "Command output:" in content
                    or "Showing lines " in content
                    or "active subagent(s):" in content
                )
                started_task = None if is_noise else AGY_TASK_RE.search(content)
                if started_task and pending_flows:
                    about = AGY_TASK_ABOUT_RE.search(content)
                    about = _clean(about.group(1), 60) if about else ""
                    for index, flow in enumerate(pending_flows):
                        if not flow["prompt"] or _clean(flow["prompt"], 60) == about:
                            flows.append((started_task.group(1), row_at))
                            pending_flows.pop(index)
                            break
                elif not is_noise and ("Created the following subagent:" in content or ((pending_spawns or pending_flows) and "conversationId" in content)):
                    queue = pending_spawns if "Created the following subagent:" in content or not pending_flows else pending_flows
                    match = AGY_CONV_RE.search(content)
                    if match:
                        sub_cid = match.group(1)
                        meta = queue.pop(0) if queue else {}
                        prev = spawns.get(sub_cid, {})
                        spawns[sub_cid] = {
                            "role": meta.get("role") or prev.get("role", ""),
                            "type": meta.get("type") or prev.get("type", ""),
                            "prompt": meta.get("prompt") or prev.get("prompt", ""),
                            "workflow": bool(meta.get("workflow") or prev.get("workflow")),
                        }
                    elif queue:
                        queue.pop(0)
                elif not is_noise and row.get("status") == "ERROR":
                    if pending_flows and "workflow" in content.lower():
                        pending_flows.pop(0)
                    elif pending_spawns and "subagent" in content.lower():
                        pending_spawns.pop(0)
    state_done = (
        isinstance(last_row, dict)
        and last_row.get("type") == "PLANNER_RESPONSE"
        and last_row.get("status") == "DONE"
        and not last_row.get("tool_calls")
    )
    return {
        "task": task[:TEXT_MAX],
        "result": result[:TEXT_MAX],
        "model": model,
        "steps": tuple(steps[-KEPT_STEPS:]),
        "step_count": step_count,
        "state_done": state_done,
        "spawns": tuple(spawns.items()),
        "flows": tuple(flows),
        "stopped_at": stopped_at,
        **clock.fields(),
        "sent": tuple(sent),
    }


def _agy_read(path: Path, info=None) -> dict:
    if info is None:
        info = os.stat(path, follow_symlinks=False)
    data = _agy_parsed(str(path), info.st_mtime_ns, info.st_size)
    return {**data, "steps": list(data["steps"])}


@lru_cache(maxsize=128)
def _agy_flow_parsed(name: str, modified: int, size: int) -> tuple[tuple[str, str, str], ...]:
    found = {}
    text = b"\n".join(_read_tail(name, FILE_MAX)).decode("utf-8", "replace")
    for kind, role, state, cid in AGY_FLOW_AGENT_RE.findall(text):
        found[cid] = (role, state)
    return tuple((cid, role, state) for cid, (role, state) in found.items())


def _agy_flow_agents(root: Path, acp: str, task: str) -> tuple[tuple[str, str, str], ...]:
    """Agents of one run_workflow call. agy keeps them out of the subagent list and writes their names and states to the log of the task."""
    path = root / acp / ".system_generated" / "tasks" / f"{task}.log"
    if not _no_symlink_in_tree(path, root):
        return ()
    try:
        info = os.stat(path, follow_symlinks=False)
        return _agy_flow_parsed(str(path), info.st_mtime_ns, info.st_size) if stat.S_ISREG(info.st_mode) else ()
    except OSError:
        return ()


def _agy_card(root: Path, acp: str, cid: str) -> dict:
    """The name agy itself gave a subagent and whether it was stopped."""
    path = root / acp / ".system_generated" / "subagents" / f"{cid}.json"
    if not _no_symlink_in_tree(path, root):
        return {}
    try:
        with _open_regular(path) as stream:
            data = json.loads(stream.read(META_MAX).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return {}
    about = data.get("subagentDescriptor") if isinstance(data, dict) else None
    if not isinstance(about, dict):
        return {}
    return {"role": about.get("role") if isinstance(about.get("role"), str) else "",
            "type": about.get("typeName") if isinstance(about.get("typeName"), str) else "",
            "killed": data.get("state") == "SUBAGENT_STATE_KILLED"}


def _agy_spawns(acp: str | None, brain_dir: Path | None):
    if not acp or not isinstance(acp, str) or not UUID_RE.fullmatch(acp):
        return None, None, (), []
    root = _agy_brain_root(brain_dir)
    found = _agy_log_path(root, acp)
    if found is None:
        return root, None, (), []
    parent_path, parent_info = found
    try:
        parent = _agy_read(parent_path, parent_info)
    except OSError:
        return root, None, (), []
    spawns = {}
    for sub_cid, meta in parent["spawns"]:
        card = _agy_card(root, acp, sub_cid)
        if card.get("role") and meta.get("role") and card["role"].strip() != meta["role"].strip():
            meta = {"workflow": False}
        spawns[sub_cid] = {**meta, **{key: value for key, value in card.items() if value}}
    for task, _ in parent["flows"]:
        for sub_cid, role, state in _agy_flow_agents(root, acp, task):
            spawns[sub_cid] = {"role": role, "type": "", "prompt": "", "workflow": True, "flow": state}
    items = []
    for sub_cid, meta in spawns.items():
        sub_found = _agy_log_path(root, sub_cid)
        if sub_found is None:
            continue
        sub_path, sub_info = sub_found
        items.append((sub_cid, {**meta, "stopped_at": parent["stopped_at"]}, sub_path, sub_info))
    items.sort(key=lambda item: item[3].st_mtime)
    return root, parent, tuple(spawns.items()), items[-KEPT_AGENTS:]


def _agy_state(meta: dict, work: dict, mtime: float, now: float) -> str:
    flow = meta.get("flow")
    if flow == "done" or (not flow and work["state_done"]):
        return "done"
    if flow == "error" or meta.get("killed") or mtime < meta.get("stopped_at", 0.0):
        return "stopped"
    return "running" if now - mtime < (AGY_FLOW_QUIET_AFTER if flow else AGY_QUIET_AFTER) else "stopped"


def _agy_summary(sub_cid: str, meta: dict, work: dict, mtime: float, now: float) -> dict:
    task = (meta.get("prompt") or work["task"])[:TEXT_MAX]
    title = _clean(meta.get("role"), 200) or _clean(task, 80) or _clean(meta.get("type"), 200)
    state = _agy_state(meta, work, mtime, now)
    return {
        "id": sub_cid,
        "title": title,
        "type": _clean(meta.get("type"), 80),
        "workflow": bool(meta.get("workflow")),
        "role": _role(bool(meta.get("workflow")), {}),
        "call": "",
        "state": state,
        "started": work["started"],
        "spent": _spent(work, state, mtime, now),
    }


def _agy_listing(now: float, acp: str | None, brain_dir: Path | None) -> list[dict]:
    _, _, _, items = _agy_spawns(acp, brain_dir)
    out = []
    for sub_cid, meta, sub_path, sub_info in reversed(items):
        try:
            work = _agy_read(sub_path, sub_info)
        except OSError:
            continue
        mtime = sub_info.st_mtime
        row = _agy_summary(sub_cid, meta, work, mtime, now)
        last = work["steps"][-1] if work["steps"] else None
        out.append({
            **row,
            "model": work["model"],
            "step_count": work["step_count"],
            "updated": mtime,
            "last": f"{last['tool']} {last['detail']}".strip() if last else "",
        })
    return out


def _agy_detail(agent: str, now: float, acp: str | None, brain_dir: Path | None) -> dict | None:
    if not isinstance(agent, str) or not UUID_RE.fullmatch(agent):
        return None
    _, _, _, items = _agy_spawns(acp, brain_dir)
    for sub_cid, meta, sub_path, sub_info in reversed(items):
        if sub_cid.lower() == agent.lower():
            try:
                work = _agy_read(sub_path, sub_info)
            except OSError:
                continue
            row = _agy_summary(sub_cid, meta, work, sub_info.st_mtime, now)
            task = (meta.get("prompt") or work["task"])[:TEXT_MAX]
            return {
                **row,
                "task": task,
                "result": work["result"],
                "model": work["model"],
                "steps": work["steps"],
                "step_count": work["step_count"],
            }
    return None


def _agy_messages(acp: str | None, brain_dir: Path | None) -> list[dict]:
    if not acp or not isinstance(acp, str) or not UUID_RE.fullmatch(acp):
        return []
    _, parent, all_spawns, items = _agy_spawns(acp, brain_dir)
    if parent is None:
        return []
    names = {acp.lower(): "main"}
    for sub_cid, meta in all_spawns:
        names[sub_cid.lower()] = _clean(meta.get("role") or meta.get("type"), 80) or sub_cid[:8]

    def resolve_to(raw_to: str) -> str:
        if not raw_to:
            return "everyone"
        hit = names.get(raw_to.lower())
        if hit:
            return hit
        if UUID_RE.fullmatch(raw_to):
            return raw_to[:8]
        return _clean(raw_to, 80) or "everyone"

    out = []
    for to_raw, text, at in parent["sent"]:
        out.append({"from": "main", "to": resolve_to(to_raw), "text": text, "at": at})
    for sub_cid, meta, sub_path, sub_info in items:
        try:
            sub_work = _agy_read(sub_path, sub_info)
        except OSError:
            continue
        sender = names.get(sub_cid.lower()) or sub_cid[:8]
        for to_raw, text, at in sub_work["sent"]:
            out.append({"from": sender, "to": resolve_to(to_raw), "text": text, "at": at})
    return out


def messages(transcript: Path | None, acp: str | None = None, brain_dir: Path | None = None) -> list[dict]:
    out = []
    if transcript is not None:
        out += _sent(transcript, "main")
        for path in _files(transcript):
            meta = _meta(path)
            sender = _clean(meta.get("name") or meta.get("description") or meta.get("agentType") or path.stem.removeprefix("agent-"), 80) or "helper"
            out += _sent(path, sender)
    out += _agy_messages(acp, brain_dir)
    out.sort(key=lambda m: m["at"])
    return out[-KEPT_MESSAGES:]


def _no_symlink_in_tree(path: Path, root: Path) -> bool:
    cur = path
    while True:
        if cur.is_symlink():
            return False
        if cur == root:
            return True
        if cur.parent == cur:
            return False
        cur = cur.parent


def _all_files(transcript: Path) -> list[tuple[Path, float]]:
    side = transcript.with_suffix("")
    if side.is_symlink() or not side.is_dir():
        return []
    folder = side / "subagents"
    if folder.is_symlink() or not folder.is_dir():
        return []
    found = []
    try:
        candidates = list(folder.rglob("agent-*.jsonl"))
    except OSError:
        return []
    for p in candidates:
        if not AGENT_ID.fullmatch(p.stem) or p.is_symlink() or not _no_symlink_in_tree(p, side):
            continue
        try:
            st = os.stat(p, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            found.append((p, st.st_mtime))
    found.sort(key=lambda item: item[1])
    return found


def newest(transcript: Path) -> float:
    """When any helper of the chat last wrote something; 0 for a chat without helpers."""
    found = _all_files(transcript)
    return found[-1][1] if found else 0.0


def _files_with_mtime(transcript: Path) -> list[tuple[Path, float]]:
    return _all_files(transcript)[-KEPT_AGENTS:]


def _files(transcript: Path):
    return [p for p, _ in _files_with_mtime(transcript)]


def _meta(path: Path) -> dict:
    side = path.with_name(path.stem + ".meta.json")
    try:
        with _open_regular(side) as stream:
            raw = stream.read(META_MAX + 1)
        if len(raw) > META_MAX:
            return {}
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _state(path: Path, meta: dict, work: dict, mtime: float, now: float) -> str:
    """Claude writes the finish flag together with the last record, so a later record means the helper was given more work."""
    quiet = now - mtime
    if meta.get("finished"):
        try:
            marked = os.stat(path.with_name(path.stem + ".meta.json"), follow_symlinks=False).st_mtime
        except OSError:
            marked = mtime
        if mtime - marked > RESUMED_AFTER and quiet < QUIET_AFTER:
            return "running"
        return "stopped" if meta.get("stoppedByUser") else "done"
    # A long command or a test run writes nothing until it ends: an open tool call is work, not silence.
    return "running" if quiet < (CALL_QUIET_AFTER if work["waiting"] else QUIET_AFTER) else "stopped"


def _role(workflow: bool, meta: dict) -> str:
    """An agent works on its own beside the chat (a member of a workflow or a teammate); a subagent does one errand for whoever called it."""
    return "agent" if workflow or any(meta.get(key) for key in ("name", *TEAM_KEYS)) else "subagent"


def _summary(path: Path, now: float, mtime: float, work: dict) -> dict:
    meta = _meta(path)
    name = AGENT_ID.fullmatch(path.stem)
    workflow = "workflows" in path.parts
    call = meta.get("toolUseId")
    return {"id": name[1] if name else path.stem, "title": _clean(meta.get("description"), 200) or _clean(work["task"], 80),
            "name": _clean(meta.get("name"), 80), "type": _clean(meta.get("agentType"), 80), "workflow": workflow, "role": _role(workflow, meta),
            "call": call if isinstance(call, str) else "", "state": _state(path, meta, work, mtime, now)}


def total(transcript: Path | None, acp: str | None = None, brain_dir: Path | None = None) -> int:
    """How many helpers the chat ever had; the lists keep only the newest ones."""
    count = len(_all_files(transcript)) if transcript is not None else 0
    return count + (len(_agy_spawns(acp, brain_dir)[2]) if acp else 0)


def listing(transcript: Path | None, now=None, acp: str | None = None, brain_dir: Path | None = None, awake: bool = True) -> list[dict]:
    """awake=False: the chat's process is gone, and no helper can work without it."""
    now = time.time() if now is None else now
    out = []
    if transcript is not None:
        for path, mtime in reversed(_files_with_mtime(transcript)):
            try:
                work = _read(path)
                row = _summary(path, now, mtime, work)
            except OSError:
                continue
            row["started"] = work["started"]
            row["spent"] = _spent(work, row["state"], mtime, now)
            last = work["steps"][-1] if work["steps"] else None
            out.append({**row, "model": work["model"], "step_count": work["step_count"], "updated": mtime,
                        "last": f"{last['tool']} {last['detail']}".strip() if last else ""})
    if acp:
        out.extend(_agy_listing(now, acp, brain_dir))
        if transcript is not None:
            out.sort(key=lambda row: row.get("updated", 0.0), reverse=True)
            out = out[:KEPT_AGENTS]
    # Newest first by the start and not by the last record: with two busy helpers the last record changes sides every second.
    out.sort(key=lambda row: (-(row["started"] or row["updated"]), row["id"]))
    if not awake:
        for row in out:
            if row["state"] == "running":
                ended = row["updated"] - row["started"] if row["started"] else None
                row.update(state="stopped", spent=None if ended is None or row["spent"] is None else round(min(row["spent"], max(0.0, ended)), 1))
    return out


def detail(transcript: Path | None, agent: str, now=None, acp: str | None = None, brain_dir: Path | None = None) -> dict | None:
    now = time.time() if now is None else now
    if transcript is not None:
        for path, mtime in reversed(_files_with_mtime(transcript)):
            if path.stem == f"agent-{agent}":
                try:
                    work = _read(path)
                    row = _summary(path, now, mtime, work)
                except OSError:
                    continue
                return {**row, "started": work["started"], "spent": _spent(work, row["state"], mtime, now),
                        **{key: work[key] for key in ("task", "result", "model", "steps", "step_count")}}
    if acp:
        return _agy_detail(agent, now, acp, brain_dir)
    return None


def swarm(transcript: Path | None, now=None, acp: str | None = None, brain_dir: Path | None = None, awake: bool = True) -> dict:
    now = time.time() if now is None else now
    return {"agents": listing(transcript, now, acp=acp, brain_dir=brain_dir, awake=awake), "total": total(transcript, acp, brain_dir),
            "messages": messages(transcript, acp=acp, brain_dir=brain_dir), "now": now}


def recent(found: dict, since: float) -> dict:
    """The helpers of the present work: the ones that work now or ended after `since`. The records of the older ones stay on the disk, and a
    card in the feed still opens them."""
    rows = [row for row in found["agents"] if row["state"] == "running" or (row.get("updated") or 0.0) >= since]
    if len(rows) == len(found["agents"]):
        return found
    out = {**found, "agents": rows, "total": len(rows)}
    if "messages" in found:
        out["messages"] = [m for m in found["messages"] if m["at"] >= since]
    return out
