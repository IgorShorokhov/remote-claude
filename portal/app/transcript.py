import hashlib
import json
import mmap
import os
import re
import stat
from datetime import datetime
from pathlib import Path

from . import agy_words
from .history import UUID_RE, prompt, round_of, submission, visible

MAX_READ = 1 << 20
# A device keeps the parsed history of its chats. The stamp of a place in the file proves that the kept part is still the same text
# read by the same parser; a chat that grew by more than FAR since then is shown from its end instead of being caught up piece by piece.
FORMAT = hashlib.sha256(b"".join(Path(__file__).with_name(n).read_bytes() for n in ("transcript.py", "history.py"))).digest()
STAMP_BYTES = 4096
FAR = 2 << 20
# Newest-first pages: enough items to fill a screen, read in blocks so huge lines (base64 images) stay whole.
PAGE_ITEMS = 80
KEPT_TURNS = 3
KEPT_ITEMS = 24
KEPT_RECORDS = 600
CONTEXT_READ = 4 * 1024 * 1024
CONTEXT_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
BACK_BLOCK = 256 << 10
EVENT_READ = 256 * 1024
INTERRUPT = "[Request interrupted by user"
AGENT_TOOLS = ("Agent", "Task", "invoke_subagent", "run_workflow")
TURN_READ = 32 << 20
AGY_HELPER_CALL_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:call_")
NOTICE_AGENT_RE = re.compile(r'<summary>\s*Agent "([^"\n]{1,200})"')
TOOL_USE_ID_RE = re.compile(r"<tool-use-id>\s*([^<\s]{1,200})\s*</tool-use-id>")
NOTICE_STATUS_RE = re.compile(r"<status>\s*([a-z_]{1,40})\s*</status>")
NOTICE_DURATION_RE = re.compile(r"<duration_ms>\s*(\d{1,12})\s*</duration_ms>")


def locate(base: Path, sid: str) -> Path | None:
    if not UUID_RE.fullmatch(sid):
        return None
    try:
        dirs = list(os.scandir(base))
    except OSError:
        return None
    for d in dirs:
        if d.is_symlink() or not d.is_dir(follow_symlinks=False):
            continue
        p = Path(d.path) / f"{sid}.jsonl"
        try:
            if p.is_file() and not p.is_symlink():
                return p
        except OSError:
            continue
    return None


def _tool_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _args(name: str, data) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("CommandLine", "Path", "AbsolutePath", "command", "file_path", "pattern", "path", "url", "query", "description", "prompt"):
        if isinstance(data.get(key), str):
            return data[key]
    return json.dumps(data, ensure_ascii=False)


def _unquote(value):
    if isinstance(value, str) and len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except (ValueError, RecursionError):
            pass
    return value


def _agent_fields(name: str, data) -> dict:
    if name not in AGENT_TOOLS or not isinstance(data, dict):
        return {}
    out = {}
    for key, fallback, limit in (("description", "Description" if name == "run_workflow" else "Role", 200), ("subagent_type", "TypeName", 80)):
        value = _unquote(data.get(key))
        if not (isinstance(value, str) and value.strip()):
            value = _unquote(data.get(fallback))
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()[:limit]
    return out


def _agent_result(record: dict, results: int) -> dict:
    tur = record.get("toolUseResult")
    if results != 1 or not isinstance(tur, dict) or not isinstance(tur.get("agentId"), str):
        return {}
    out = {}
    if isinstance(tur.get("status"), str):
        out["status"] = tur["status"][:40]
    duration = tur.get("totalDurationMs")
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration >= 0:
        out["duration_ms"] = int(duration)
    return out


def _notice(text: str) -> dict:
    out = {}
    tool = TOOL_USE_ID_RE.search(text)
    if tool:
        out["tool_id"] = tool.group(1)
    status = NOTICE_STATUS_RE.search(text)
    if status:
        out["status"] = status.group(1)
    duration = NOTICE_DURATION_RE.search(text)
    if duration:
        out["duration_ms"] = int(duration.group(1))
    name = NOTICE_AGENT_RE.search(text)
    if name:
        out["from"] = name.group(1)
    return out


def _woken(d: dict, content, ts: str | None) -> list[dict] | None:
    """A message that no person wrote (a teammate, the end of background work) starts a turn; None for the words of a person."""
    origin = d.get("origin")
    if d.get("type") != "user" or not isinstance(origin, dict) or origin.get("kind") in (None, "human"):
        return None
    text = _tool_text(content)
    if not text.strip() or round_of(text):
        return None
    sender = next((origin[key] for key in ("name", "from") if isinstance(origin.get(key), str) and origin[key].strip()), "")
    return [{"kind": "wake", "id": f"{d.get('uuid') or ''}:0", "ts": ts, **_notice(text), **({"from": sender.strip()[:80]} if sender else {})}]


def _round(text: str) -> dict:
    client_id = submission(text)[1]
    return {**round_of(text), **({"client_id": client_id} if client_id else {})}


def queued_prompt(d: dict, ts: str | None) -> list[dict]:
    # A message sent while Claude is working is recorded as a queued_command attachment, not as a user entry.
    att = d.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return []
    if att.get("commandMode") == "task-notification" and isinstance(att.get("prompt"), str):
        # A helper that ends in the middle of a turn is reported only here: without it the page counts the helper as working forever.
        notice = _notice(att["prompt"])
        return [{"kind": "wake", "id": f"{d.get('uuid') or ''}:notice", "ts": ts, **notice}] if notice.get("tool_id") else []
    if att.get("commandMode") != "prompt":
        return []
    # Claude Code in the terminal marks the sender (origin.kind); the stream-json process used by agent chats leaves origin out.
    origin = att.get("origin")
    if origin is not None and (not isinstance(origin, dict) or origin.get("kind") != "human"):
        return []
    if not isinstance(att.get("prompt"), str):
        return []
    if round_of(att["prompt"]):
        return [{"kind": "wake", "id": f"{d.get('uuid') or ''}:notice", "ts": ts, **_round(att["prompt"])}]
    text = prompt(att["prompt"])
    if not text:
        return []
    item = {"kind": "user", "id": f"{d.get('uuid') or ''}:queued", "text": text,
            "ts": att.get("timestamp") if isinstance(att.get("timestamp"), str) else ts}
    _, client_id = submission(att["prompt"])
    if client_id:
        item["client_id"] = client_id
    return [item]


def entries(d: dict) -> list[dict]:
    if not isinstance(d, dict) or d.get("isSidechain") or d.get("isCompactSummary"):
        return []
    kind = d.get("type")
    ts = d.get("timestamp") if isinstance(d.get("timestamp"), str) else None
    woken = _woken(d, d["message"].get("content"), ts) if isinstance(d.get("message"), dict) else None
    if woken is not None:
        return woken
    if d.get("isMeta"):
        return []
    if kind == "attachment":
        return queued_prompt(d, ts)
    if kind == "system" and d.get("subtype") == "compact_boundary":
        meta = d.get("compactMetadata") if isinstance(d.get("compactMetadata"), dict) else {}
        sizes = {out: meta[key] for key, out in (("preTokens", "before"), ("postTokens", "after")) if type(meta.get(key)) is int and meta[key] > 0}
        return [{"kind": "compacted", "id": str(d.get("uuid") or ""), "ts": ts, "auto": meta.get("trigger") == "auto", **sizes}]
    if kind == "system" and d.get("subtype") == "turn_duration":
        return [{"kind": "turn_end", "id": str(d.get("uuid") or ""), "ts": ts}]
    msg = d.get("message")
    if kind not in ("user", "assistant") or not isinstance(msg, dict):
        return []
    uid = str(d.get("uuid") or "")
    content = msg.get("content")
    if kind == "assistant" and d.get("isApiErrorMessage"):
        # The reason is right here ("Failed to authenticate: OAuth session expired…") and used to be thrown away, so the
        # dialogue could only say "Check Console". It travels with the item and is shown as the marker's own text.
        reason = " ".join(part["text"] for part in content if isinstance(part, dict)
                          and part.get("type") == "text" and isinstance(part.get("text"), str)).strip() if isinstance(content, list) else ""
        return [{"kind": "turn_error", "id": uid, "ts": ts, **({"reason": reason[:600]} if reason else {})}]
    if (kind == "assistant" and msg.get("model") == "<synthetic>"
            and content == [{"type": "text", "text": "No response requested."}]):
        return [{"kind": "turn_unanswered", "id": uid, "ts": ts}]
    out = []
    if kind == "user":
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            return []
        user = None
        raw_text = "\n".join(p["text"] for p in content if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str))
        _, client_id = submission(raw_text)
        results = sum(1 for p in content if isinstance(p, dict) and p.get("type") == "tool_result")
        for i, part in enumerate(content):
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                text = part["text"]
                if text.startswith(INTERRUPT):
                    out.append({"kind": "interrupted", "id": f"{uid}:{i}", "ts": ts})
                elif round_of(text):
                    out.append({"kind": "wake", "id": f"{uid}:{i}", "ts": ts, **_round(raw_text)})
                elif prompt(text):
                    if user is None:
                        user = {"kind": "user", "id": f"{uid}:{i}", "text": "", "ts": ts}
                        if client_id:
                            user["client_id"] = client_id
                        out.append(user)
                    user["text"] = (user["text"] + "\n" + prompt(text)).strip()
                elif text.lstrip().startswith("<task-notification>"):
                    out.append({"kind": "wake", "id": f"{uid}:{i}", "ts": ts, **_notice(text)})
            elif part.get("type") == "tool_result":
                if d.get("version") == "agy" and AGY_HELPER_CALL_RE.match(str(part.get("tool_use_id"))):
                    continue
                out.append({"kind": "tool_result", "tool_id": str(part.get("tool_use_id") or ""),
                            "text": _tool_text(part.get("content")),
                            "error": bool(part.get("is_error")), "ts": ts, **_agent_result(d, results)})
        return out
    if not isinstance(content, list):
        return []
    mid = {"mid": msg["id"][:120]} if isinstance(msg.get("id"), str) and msg["id"] else {}
    for i, part in enumerate(content):
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str) and part["text"].strip():
            shown = visible(part["text"])
            out.append({"kind": "assistant", "id": f"{uid}:{i}", "text": shown, "ts": ts, **mid} if shown else {"kind": "turn_end", "id": f"{uid}:{i}", "ts": ts})
        elif part.get("type") == "thinking" and isinstance(part.get("thinking"), str) and part["thinking"].strip():
            out.append({"kind": "thinking", "id": f"{uid}:{i}", "text": part["thinking"].strip(), "ts": ts, **mid})
        elif part.get("type") == "tool_use":
            if d.get("version") == "agy" and AGY_HELPER_CALL_RE.match(str(part.get("id"))):
                continue
            name, given = str(part.get("name") or "Tool"), part.get("input")
            if d.get("version") == "agy":
                name, given = agy_words.spoken(name, given)
            name = name[:80]
            out.append({"kind": "tool", "id": str(part.get("id") or f"{uid}:{i}"), "name": name,
                        "args": _args(name, given), "ts": ts, **_agent_fields(name, given)})
    if msg.get("stop_reason") == "end_turn" and out and out[-1]["kind"] not in ("thinking", "turn_end"):
        out[-1]["final"] = True
    return out


def status(items: list[dict], prev: str = "unknown") -> str:
    state = prev
    pending: set[str] = set()
    for it in items:
        k = it["kind"]
        if k in ("user", "wake"):
            state = "running" if k == "wake" and pending else "thinking"
        elif k == "tool":
            pending.add(it["id"])
            state = "running"
        elif k == "tool_result":
            pending.discard(it["tool_id"])
            state = "running" if pending else "thinking"
        elif k == "turn_end":
            pending.clear()
            if state != "stopped":
                state = "idle"
        elif k in ("interrupted", "turn_unanswered", "turn_error"):
            pending.clear()
            state = "stopped"
        elif k == "assistant":
            state = "idle" if it.get("final") else ("running" if pending else "thinking")
    return state


def _open(path: Path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None, None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        return None, None
    return os.fdopen(fd, 'rb'), info


def _boundary(record) -> bool:
    return isinstance(record, dict) and record.get("type") == "system" and record.get("subtype") == "compact_boundary"


def last_event(path, fallback):
    """Time of the newest timestamped record: Claude rewrites untimed metadata (titles, modes) while idle, so mtime is not activity."""
    try:
        with open(path, 'rb') as stream:
            size = os.fstat(stream.fileno()).st_size
            stream.seek(max(0, size - EVENT_READ))
            lines = stream.read().splitlines()
    except OSError:
        return fallback
    for raw in reversed(lines):
        if b'"timestamp"' not in raw:
            continue
        try:
            value = json.loads(raw).get('timestamp')
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except (ValueError, AttributeError, TypeError, RecursionError):
            continue
    return fallback


COMPACT_ECHO = ("<command-name>/compact</command-name>", "<local-command-stdout>Compacted", "<local-command-stderr>Error during compaction")


def _spoken(record) -> bool:
    """A word of the person, of Claude or of a tool. A compaction writes its own records, and they are nobody's activity."""
    if not isinstance(record, dict) or record.get("type") not in ("user", "assistant") or record.get("isMeta") or record.get("isCompactSummary"):
        return False
    content = (record.get("message") or {}).get("content") if isinstance(record.get("message"), dict) else None
    return not (isinstance(content, str) and content.lstrip().startswith(COMPACT_ECHO))


def last_spoken(path, fallback):
    """Time of the newest message or answer. Compacting a quiet chat does not make it active, so it does not move this time."""
    for reach in (EVENT_READ, CONTEXT_READ):
        try:
            with open(path, 'rb') as stream:
                size = os.fstat(stream.fileno()).st_size
                stream.seek(max(0, size - reach))
                lines = stream.read().splitlines()
        except OSError:
            return fallback
        for raw in reversed(lines):
            if b'"timestamp"' not in raw or (b'"user"' not in raw and b'"assistant"' not in raw):
                continue
            try:
                record = json.loads(raw)
                if _spoken(record):
                    return datetime.fromisoformat(record["timestamp"].replace('Z', '+00:00')).timestamp()
            except (ValueError, AttributeError, TypeError, KeyError, RecursionError):
                continue
        if size <= reach:
            break
    return last_event(path, fallback)


def context_tokens(path: Path) -> tuple[int, str]:
    """Tokens in the model's context after the latest answer, and that answer's id; (0, "") after a compaction or if unknown."""
    f, info = _open(path)
    if f is None:
        return 0, ""
    with f:
        f.seek(max(0, info.st_size - CONTEXT_READ))
        lines = f.read().splitlines()
    for raw in reversed(lines):
        if b'"usage"' not in raw and b'"compact_boundary"' not in raw:
            continue
        try:
            record = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            continue
        if _boundary(record):
            return 0, ""
        if not isinstance(record, dict) or record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        message = record.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict):
            continue
        if record.get("version") == "agy":
            # agy sums every request of a turn into its usage; only the context size it reports itself is the context.
            total = usage.get("context_tokens") if type(usage.get("context_tokens")) is int else 0
            return (total, str(record.get("uuid") or "")) if total > 0 else (0, "")
        total = sum(value for value in (usage.get(key) for key in CONTEXT_KEYS) if isinstance(value, int))
        if total > 0:
            return total, str(record.get("uuid") or "")
    return 0, ""


def delivered(path: Path, ids: list[str]) -> list[str]:
    """Which of these portal message ids Claude saved as a user message anywhere in the history, not only in the pages the page has read."""
    wanted = [i for i in dict.fromkeys(ids) if UUID_RE.fullmatch(i)]
    if not wanted:
        return []
    f, info = _open(path)
    if f is None or not info.st_size:
        if f is not None:
            f.close()
        return []
    found = []
    with f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        for one in wanted:
            tag = f"<portal-message-id>{one}</portal-message-id>".encode()
            at = data.rfind(tag)
            while at >= 0:
                lo = data.rfind(b"\n", 0, at) + 1
                hi = data.find(b"\n", at)
                try:
                    record = json.loads(data[lo:hi if hi >= 0 else len(data)])
                except (ValueError, UnicodeError, RecursionError):
                    record = None
                if isinstance(record, dict) and record.get("type") == "user" and any(
                        item.get("kind") == "user" and item.get("client_id") == one for item in entries(record)):
                    found.append(one)
                    break
                at = data.rfind(tag, 0, lo) if lo > 0 else -1
    return found


def stamp(path: Path, at: int) -> str:
    f, info = _open(path)
    if f is None:
        return ""
    with f:
        if not 0 <= at <= info.st_size:
            return ""
        start = max(0, at - STAMP_BYTES)
        f.seek(start)
        return hashlib.sha256(FORMAT + str(at).encode() + b":" + f.read(at - start)).hexdigest()[:20]


def page(path: Path, after: int | None = None, tail: bool = False, before: int | None = None, stop: int = 0, seen: str | None = None) -> dict:
    """One answer for a chat page. `seen` is the stamp of `after` in a history kept on the device: when it no longer fits, or the chat
    went far ahead, the answer is the end of the chat with `stale`, and the page starts from it."""
    if before is not None:
        return read_back(path, before, stop)
    if tail and after is None:
        res = _end(path)
    else:
        res = read(path, after)
        if seen and after is not None:
            stale = "changed" if seen != stamp(path, after) else "far" if res["size"] - after > FAR else ""
            if stale:
                res = {**_end(path), "stale": stale}
            elif not any(turn_begins(item) or turn_ends(item) for item in res["items"]):
                res["turn_started"] = turn_started(path, after)
    res["stamp"] = stamp(path, res["next"])
    return res


def _end(path: Path) -> dict:
    res = read_back(path)
    if res["start"] and not any(turn_begins(item) or turn_ends(item) for item in res["items"]):
        res["turn_started"] = turn_started(path, res["start"])
    return res


def read_back(path: Path, before: int | None = None, stop: int = 0) -> dict:
    """Whole records ending at `before` (default: end of file), read backwards until a page is full or the record at `stop` is reached.

    `start` is where the page begins: pass it as the next `before`; 0 means the first record is included.
    `next` is where forward reading continues, so a record still being written stays with the forward reader.
    """
    f, info = _open(path)
    if f is None:
        return {"items": [], "start": 0, "next": before or 0, "size": 0}
    with f:
        size = info.st_size
        end = size if before is None or not 0 <= before <= size else before
        items: list[dict] = []
        buf, lo, start, nxt = b'', end, end, end
        while start > stop and len(items) < PAGE_ITEMS:
            cut = buf.rfind(b'\n', 0, max(0, len(buf) - 1))
            if cut < 0 and lo > 0:
                lo, prev = max(0, lo - max(BACK_BLOCK, len(buf))), lo
                f.seek(lo)
                buf = f.read(prev - lo) + buf
                continue
            line, buf = buf[cut + 1:], buf[:cut + 1]
            start -= len(line)
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                if start + len(line) == size and not line.endswith(b'\n'):
                    nxt = start
                continue
            items[:0] = entries(record)
        return {"items": items, "start": start, "next": nxt, "size": size}


TURN_MARKS = (b'"user"', b'"end_turn"', b'"turn_duration"', b'"isApiErrorMessage"', b'"<synthetic>"')


def turn_begins(item: dict) -> bool:
    return item["kind"] in ("user", "wake") and not str(item.get("id")).endswith((":queued", ":notice"))


def turn_ends(item: dict) -> bool:
    return bool(item.get("final")) or item["kind"] in ("turn_end", "interrupted", "turn_unanswered", "turn_error")


def turn_started(path: Path, before: int) -> str | None:
    """When the turn still open at `before` began; None when the answer above it is finished. A long turn pushes its start out of the
    first page, and the page counts the work time from it. Messages added while Claude works belong to the turn."""
    f, info = _open(path)
    if f is None:
        return None
    with f:
        end = min(before, info.st_size)
        floor = max(0, end - TURN_READ)
        buf = b''
        while end > floor:
            lo = max(floor, end - BACK_BLOCK)
            f.seek(lo)
            lines = (f.read(end - lo) + buf).split(b'\n')
            buf = lines.pop(0) if lo > floor else b''
            end = lo
            for raw in reversed(lines):
                if b'"tool_result"' in raw or not any(mark in raw for mark in TURN_MARKS):
                    continue
                try:
                    items = entries(json.loads(raw))
                except (ValueError, UnicodeError, RecursionError):
                    continue
                for item in reversed(items):
                    if turn_ends(item):
                        return None
                    if turn_begins(item) and item.get("ts"):
                        return item["ts"]
    return None


def read(path: Path, after: int | None) -> dict:
    f, info = _open(path)
    if f is None:
        return {"items": [], "next": after or 0, "size": 0}
    with f:
        size = info.st_size
        start = after if after is not None and 0 <= after <= size else 0
        f.seek(start)
        items = []
        while f.tell() < size and f.tell() - start < MAX_READ:
            position = f.tell()
            raw = f.readline(size - position)
            try:
                record = json.loads(raw)
            except (ValueError, UnicodeError, RecursionError):
                if not raw.endswith(b'\n'):
                    f.seek(position)
                    break
                continue
            items.extend(entries(record))
        return {"items": items, "next": f.tell(), "size": size}
