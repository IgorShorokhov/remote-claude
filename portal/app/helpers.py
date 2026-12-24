"""Helpers mode of a chat: who may start subagents, dynamic workflows and agent teams.

`auto` leaves the decision to the Auto model (decision.py, the task-scale hint). The other modes are the person's choice: the rule
reaches Claude with every prompt through a UserPromptSubmit hook (so a change applies at once), and the start of the process closes or
opens the tools themselves.
"""
import contextlib
import shlex
import sys
from pathlib import Path

from . import chat_lifecycle
from .helpers_hook import DIRECTIVES, MODES, directive

DEFAULT = "auto"
CLOSED_TOOLS = {
    "solo": ("Agent", "Task", "Workflow", "TeamCreate", "TeamDelete", "SendMessage"),
    "subagents": ("Workflow", "TeamCreate", "TeamDelete"),
    "workflow": ("TeamCreate", "TeamDelete"),
}
# A running chat keeps this path for hours, while an install deletes the older releases: it must go through the link that always points at the current one.
INSTALLED = Path("/opt/agent-portal")


def lasting(path: Path) -> Path:
    with contextlib.suppress(ValueError):
        return INSTALLED / "app" / Path(*path.relative_to(INSTALLED / "releases").parts[1:])
    return path


HOOK_SCRIPT = lasting(Path(__file__).with_name("helpers_hook.py"))

__all__ = ["DEFAULT", "DIRECTIVES", "MODES", "directive", "valid", "mode_of", "flags", "env", "hook_command", "set_mode"]


def valid(value) -> bool:
    return isinstance(value, str) and value in MODES


def mode_of(record) -> str:
    value = record.get("helpers") if isinstance(record, dict) else None
    return value if valid(value) else DEFAULT


def flags(mode: str) -> list[str]:
    tools = CLOSED_TOOLS.get(mode)
    return ["--disallowedTools", ",".join(tools)] if tools else []


def env(mode: str) -> dict:
    return {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"} if mode == "team" else {}


def hook_command() -> str:
    python = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
    return shlex.join([python, "-I", str(HOOK_SCRIPT), str(chat_lifecycle.directory())])


def set_mode(sid: str, record: dict, mode: str) -> None:
    chat_lifecycle.save(sid, bool(record.get("awake", False)), record["cwd"], record["modified"], helpers=mode)
