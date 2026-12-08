"""What the helpers of a chat did (subagents and workflow agents), read from the files Claude Code keeps beside the transcript."""
import json
import re
import time
from pathlib import Path

AGENT_ID = re.compile(r"agent-([A-Za-z0-9_-]{1,64})")
KEPT_AGENTS = 60
KEPT_STEPS = 80
TEXT_MAX = 6000
FILE_MAX = 8 * 1024 * 1024
QUIET_AFTER = 120


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p["text"] for p in content if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str))
    return ""


def _step(part: dict) -> dict:
    data = part.get("input") if isinstance(part.get("input"), dict) else {}
    detail = next((data[k] for k in ("description", "command", "file_path", "pattern", "url", "query") if isinstance(data.get(k), str)), "")
    return {"tool": str(part.get("name") or "tool")[:60], "detail": " ".join(detail.split())[:160]}


def _read(path: Path) -> dict:
    task, result, model, steps = "", "", "", []
    with open(path, "rb") as stream:
        for raw in stream.read(FILE_MAX).splitlines():
            try:
                row = json.loads(raw)
                message = row.get("message")
                content = message.get("content")
            except (ValueError, AttributeError):
                continue
            if row.get("type") == "user" and not task and not row.get("isMeta"):
                task = _text(content)
            elif row.get("type") == "assistant":
                if isinstance(message.get("model"), str) and not message["model"].startswith("<"):
                    model = message["model"]
                result = _text(content) or result
                steps += [_step(p) for p in content if isinstance(p, dict) and p.get("type") == "tool_use"] if isinstance(content, list) else []
    return {"task": task[:TEXT_MAX], "result": result[:TEXT_MAX], "model": model, "steps": steps[-KEPT_STEPS:], "step_count": len(steps)}


def _files(transcript: Path):
    folder = transcript.with_suffix("") / "subagents"
    if not folder.is_dir() or folder.is_symlink():
        return []
    found = [p for p in folder.rglob("agent-*.jsonl") if p.is_file() and not p.is_symlink()]
    return sorted(found, key=lambda p: p.stat().st_mtime)[-KEPT_AGENTS:]


def _meta(path: Path) -> dict:
    side = path.with_name(path.stem + ".meta.json")
    try:
        data = json.loads(side.read_text()) if not side.is_symlink() else {}
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def _summary(path: Path, now: float) -> dict:
    meta = _meta(path)
    name = AGENT_ID.fullmatch(path.stem)
    state = "done" if meta.get("finished") else "running" if now - path.stat().st_mtime < QUIET_AFTER else "stopped"
    return {"id": name[1] if name else path.stem, "title": str(meta.get("description") or "")[:200],
            "type": str(meta.get("agentType") or "")[:80], "workflow": "workflows" in path.parts, "state": state}


def listing(transcript: Path, now=None) -> list[dict]:
    now = time.time() if now is None else now
    out = []
    for path in reversed(_files(transcript)):
        try:
            row, work = _summary(path, now), _read(path)
        except OSError:
            continue
        row["title"] = row["title"] or " ".join(work["task"].split())[:80]
        out.append({**row, "model": work["model"], "step_count": work["step_count"]})
    return out


def detail(transcript: Path, agent: str, now=None) -> dict | None:
    now = time.time() if now is None else now
    for path in _files(transcript):
        if path.stem == f"agent-{agent}":
            row, work = _summary(path, now), _read(path)
            row["title"] = row["title"] or " ".join(work["task"].split())[:80]
            return {**row, **work}
    return None
