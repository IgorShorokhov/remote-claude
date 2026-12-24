import json
import os
import re
import stat
import sys

MODES = ("auto", "solo", "subagents", "workflow", "team")
SID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
MAX_STATE_BYTES = 65536
LEAST_FREE_MB, MOST_WAITING = 900, 60.0
DIRECTIVES = {
    "solo": (
        "[helpers: solo, chosen by the person] Do all the work yourself in this chat. Do not start subagents, dynamic workflows or agent teams, "
        "even for a large task; say so if a task would clearly need them."
    ),
    "subagents": (
        "[helpers: subagents, chosen by the person] Split work that can run in parallel across subagents (Agent tool) and keep the main chat for "
        "planning and checking. Say in one plain sentence what each subagent gets. Do not start workflows or agent teams."
    ),
    "workflow": (
        "[helpers: workflow, chosen by the person] Run multi-part work as a dynamic workflow (Workflow tool): stage the job, fan out the pieces, "
        "cross-check the results. Say in one plain sentence what it runs and its scope before starting. If the Workflow tool is not available "
        "in this session, say so in one sentence and use subagents instead."
    ),
    "team": (
        "[helpers: team, chosen by the person] Work as a team: create a team of agents with separate roles that message each other "
        "(agent teams with SendMessage; on Antigravity use its orchestrator and subagent commands), and report what each teammate did. "
        "If agent teams are not available in this session, say so in one sentence and use subagents instead."
    ),
}


def directive(mode):
    return DIRECTIVES.get(mode, "")


def server_load(root="/proc"):
    """A line for the agent when the server is short of memory or processor right now, empty otherwise."""
    try:
        with open(root + "/meminfo") as stream:
            free = next(int(line.split()[1]) // 1024 for line in stream if line.startswith("MemAvailable"))
        with open(root + "/pressure/cpu") as stream:
            waiting = float(re.search(r"avg60=([\d.]+)", stream.readline())[1])
    except (OSError, StopIteration, ValueError, TypeError):
        return ""
    if free >= LEAST_FREE_MB and waiting < MOST_WAITING:
        return ""
    return (f"[server load: {free} MB of memory free, processes wait for the processor {waiting:.0f}% of the time] The server is overloaded right now. Start nothing heavy on it: "
            "use the person's connected computer, or wait and work in small steps.")


def main(argv):
    note = server_load()
    if note:
        print(note)
    try:
        if len(argv) < 2:
            return
        folder = argv[1]
        if not folder or os.path.islink(folder) or os.path.islink(folder.rstrip("/")):
            return
        raw = json.load(sys.stdin)
        if not isinstance(raw, dict):
            return
        sid = raw.get("session_id")
        if not isinstance(sid, str) or not SID.fullmatch(sid):
            return
        path = os.path.join(folder, sid + ".json")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        try:
            stream = os.fdopen(fd, "rb")
        except Exception:
            os.close(fd)
            return
        with stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return
            data = stream.read(MAX_STATE_BYTES + 1)
        if len(data) > MAX_STATE_BYTES:
            return
        state = json.loads(data.decode("utf-8"))
        if not isinstance(state, dict):
            return
        mode = state.get("helpers")
        text = directive(mode)
        if text:
            print(text)
    except Exception:
        return


if __name__ == "__main__":
    main(sys.argv)
