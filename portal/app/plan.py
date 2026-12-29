"""The plan of a long task: what Claude writes with its task list tools, as steps the chat can show.

Claude Code keeps the list itself (TaskCreate, TaskUpdate; TodoWrite in older versions), so the plan outlives a compaction and a restart.
The history file is read once and then only its new part."""
import json
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path

TOOLS = frozenset({"TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "TodoWrite"})
MARKS = (b'"TaskCreate"', b'"TaskUpdate"', b'"TodoWrite"')
STATES = {"pending": "next", "in_progress": "now", "completed": "done"}
NUMBER = re.compile(r"#(\w+)")
KEPT = 60
MOST = 40
CHUNK = 4 << 20


class Plan:
    def __init__(self):
        self.key = None
        self.offset = 0
        self.steps: OrderedDict[str, dict] = OrderedDict()
        self.waiting: dict[str, dict] = {}
        self.began = None
        self.rev = 0

    def feed(self, record):
        if not isinstance(record, dict) or record.get("isSidechain"):
            return
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        ts = record.get("timestamp") if isinstance(record.get("timestamp"), str) else None
        for part in content if isinstance(content, list) else ():
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use" and part.get("name") in TOOLS and isinstance(part.get("input"), dict):
                self.call(part["name"], str(part.get("id") or ""), part["input"], ts)
            elif part.get("type") == "tool_result" and part.get("tool_use_id") in self.waiting:
                self.created(part, record.get("toolUseResult"), ts)

    def fresh(self, ts):
        """A new list starts when nothing of the old one is left to do."""
        if self.steps and all(s["state"] == "done" for s in self.steps.values()):
            self.steps.clear()
        if not self.steps:
            self.began = ts

    def call(self, name, tool_id, given, ts):
        if name == "TaskCreate":
            self.waiting[tool_id] = given
        elif name == "TaskUpdate":
            number = str(given.get("taskId") or given.get("id") or given.get("task_id") or "")
            step = self.steps.get(number)
            if step is None:
                return
            if given.get("status") == "deleted":
                del self.steps[number]
            else:
                self.write(step, given.get("subject"), given.get("activeForm") or given.get("active_form"), given.get("description"), given.get("status"), ts)
                if isinstance(given.get("owner"), str):
                    step["who"] = given["owner"].strip()[:40]
            self.rev += 1
        elif name == "TodoWrite" and isinstance(given.get("todos"), list):
            rows = [r for r in given["todos"] if isinstance(r, dict) and isinstance(r.get("content"), str) and r["content"].strip()]
            known = {s["title"]: s for s in self.steps.values()}
            if not any(r["content"].strip()[:200] in known for r in rows):
                self.steps.clear()
            self.fresh(ts)
            self.steps = OrderedDict()
            for n, row in enumerate(rows, 1):
                step = known.get(row["content"].strip()[:200]) or self.blank()
                self.write(step, row["content"], row.get("activeForm"), None, row.get("status"), ts)
                self.steps[str(n)] = step
            self.rev += 1

    def created(self, part, result, ts):
        given = self.waiting.pop(part["tool_use_id"])
        if part.get("is_error"):
            return
        task = result.get("task") if isinstance(result, dict) else None
        number = str(task.get("id") or "") if isinstance(task, dict) else ""
        if not number:
            text = part.get("content")
            if isinstance(text, list):
                text = " ".join(p.get("text", "") for p in text if isinstance(p, dict) and isinstance(p.get("text"), str))
            found = NUMBER.search(text) if isinstance(text, str) else None
            number = found.group(1) if found else ""
        if not number:
            return
        self.fresh(ts)
        step = self.steps[number] = self.blank()
        self.write(step, given.get("subject"), given.get("activeForm") or given.get("active_form"), given.get("description"), "pending", ts)
        self.rev += 1

    @staticmethod
    def blank():
        return {"title": "", "doing": "", "detail": "", "state": "next", "began": None, "ended": None}

    @staticmethod
    def write(step, title, doing, detail, status, ts):
        for key, value, limit in (("title", title, 200), ("doing", doing, 200), ("detail", detail, 600)):
            if isinstance(value, str) and value.strip():
                step[key] = value.strip()[:limit]
        state = STATES.get(status) if isinstance(status, str) else None
        if state is None or state == step["state"]:
            return
        step["state"] = state
        if state == "now":
            step["began"], step["ended"] = ts, None
        elif state == "done":
            step["ended"] = ts

    def view(self):
        rows = list(self.steps.items())[:MOST]
        if len(rows) < 2:
            return None
        return {"id": f"{self.began or ''}/{rows[0][0]}", "rev": self.rev, "steps": [{"id": number, **{k: v for k, v in step.items() if v}} for number, step in rows]}


_plans: OrderedDict[str, Plan] = OrderedDict()
_lock = threading.Lock()


def view(path: Path | None) -> dict | None:
    if path is None:
        return None
    with _lock:
        plan = _plans.pop(str(path), None) or Plan()
        _plans[str(path)] = plan
        while len(_plans) > KEPT:
            _plans.popitem(last=False)
        try:
            with open(path, "rb") as stream:
                info = os.fstat(stream.fileno())
                if plan.key != info.st_ino or info.st_size < plan.offset:
                    plan.__init__()
                    plan.key = info.st_ino
                stream.seek(plan.offset)
                read(plan, stream)
        except OSError:
            return None
        return plan.view()


def read(plan, stream):
    rest = b""
    while True:
        block = stream.read(CHUNK)
        if not block:
            return
        rows = (rest + block).split(b"\n")
        rest = rows.pop()
        for raw in rows:
            plan.offset += len(raw) + 1
            if not any(mark in raw for mark in MARKS) and not (plan.waiting and b'"tool_result"' in raw):
                continue
            try:
                plan.feed(json.loads(raw))
            except (ValueError, RecursionError):
                continue
