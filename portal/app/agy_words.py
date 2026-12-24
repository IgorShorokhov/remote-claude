"""Antigravity's tool calls in the words the portal knows from Claude.

agy hides an MCP tool behind call_mcp_tool, names an always loaded one mcp_<server>_<tool>, and keeps its plan with update_steps. The history,
the statuses in the chat, the plan above the message field and the permission rules read Claude's names, so the names change in one place, here.
"""
SERVERS = ("laptop-browser", "laptop-pc", "server-screen", "planner", "owner-requests")
OWN_NOTES = ("toolSummary", "toolAction")  # agy's own remarks about a call, never an argument of ours
STATES = {"done": "completed"}


def spoken(name, args, servers=()):
    """The tool's name and arguments as Claude would write them; everything else comes back unchanged."""
    name, args = str(name or ""), args if isinstance(args, dict) else {}
    if name.startswith("mcp_") or name == "call_mcp_tool":
        args = {k: v for k, v in args.items() if k not in OWN_NOTES}
    if name == "call_mcp_tool":
        server, tool, given = args.get("ServerName"), args.get("ToolName"), args.get("Arguments")
        if isinstance(server, str) and server and isinstance(tool, str) and tool:
            return f"mcp__{server}__{tool}", given if isinstance(given, dict) else {}
    elif name.startswith("mcp_") and not name.startswith("mcp__"):
        for server in sorted({*SERVERS, *servers}, key=len, reverse=True):
            head = f"mcp_{server}_"
            if name.startswith(head) and len(name) > len(head):
                return f"mcp__{server}__{name[len(head):]}", args
    elif name == "update_steps" and isinstance(args.get("steps"), list):
        rows = [r for r in args["steps"] if isinstance(r, dict) and isinstance(r.get("title"), str)]
        return "TodoWrite", {"todos": [{"content": r["title"], "status": STATES.get(r.get("status"), r.get("status") or "pending")} for r in rows]}
    return name, args
