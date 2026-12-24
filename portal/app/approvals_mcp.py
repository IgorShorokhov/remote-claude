#!/usr/bin/python3
"""Tools for a guest's chat: ask the owner of the server for what only the owner may do (decision 349, approvals.py).

Standard library only: it runs next to the chat, like browser_mcp.py, and speaks to the portal over the same private socket.
"""
import json
import os
import socket
import sys

SOCKET = os.environ.get("PORTAL_BROWSER_SOCK", "/run/agent-portal/browser.sock")
USER = os.environ.get("PORTAL_DEVICE_USER", "")
PROTOCOL = "2025-06-18"
INSTRUCTIONS = (
    "Requests to the owner of this server. Use them yourself, without being asked, whenever the work needs something only the owner may do: put a site or an app online, "
    "install programs, open a closed section. Do the work completely first, then send one request; the owner answers with one tap and the server does the rest."
)
TEXT = {"title": {"type": "string", "description": "What is asked, in a few words, in the person's language. The owner reads it first."},
        "why": {"type": "string", "description": "One to three plain sentences for the owner, in the person's language: what it is, for whom, anything unusual (keeps data, sends mail, calls other services)."}}


def tool(name, description, props=None, required=()):
    return {"name": name, "description": description, "inputSchema": {"type": "object", "properties": props or {}, "required": list(required)}}


TOOLS = [
    tool("publish_site",
         "Put a site or an app of this person online at https://www.<this server's domain>/<name>/. The files are copied now. The first time the owner is asked; a new version of a "
         "published static site goes out at once. It is open to everyone with the link: warn the person when the pages hold private data. Check the site in a browser before sending. "
         "kind=site: a folder with index.html (a built one: dist, build, out); inline scripts, CDN links and localStorage work; use relative links, because the site lives under /<name>/. "
         "kind=app: a program with a web page (Python or Node) that listens on $HOST:$PORT. requirements.txt or package.json is installed by the server; it runs in a sandbox with 400 MB of memory, "
         "keeps its data only in $DATA_DIR, sees the path without /<name> ($BASE_PATH holds it) and reaches the internet but not this server's other services. A .env in the folder goes along and the owner does not see it.",
         {"name": {"type": "string", "description": "The address: 3 to 40 small latin letters, digits, hyphens."},
          "folder": {"type": "string", "description": "The folder to publish, absolute or relative to this chat's folder."},
          "kind": {"type": "string", "enum": ["site", "app"]},
          "start": {"type": "string", "description": "Only for an app: one line, for example `uvicorn main:app --host $HOST --port $PORT` or `node server.js`."}, **TEXT},
         ("name", "folder", "title", "why")),
    tool("request_owner",
         "Ask the owner for something else. packages: programs from the server's apt sources (first check that the program is missing and that a copy in the person's own folder, uv or npm would not do). "
         "section: open a closed section of the portal for this person. other: anything else, the owner reads it and answers in words.",
         {"kind": {"type": "string", "enum": ["packages", "section", "other"]}, "items": {"type": "array", "items": {"type": "string"}, "description": "For packages: exact apt names."},
          "section": {"type": "string", "description": "For section: code, skills, instructions, memory, devices, rustvy, vpn, education, backup or console."}, **TEXT},
         ("kind", "title", "why")),
    tool("my_requests", "This person's recent requests with their answers, and their published sites with addresses."),
    tool("cancel_request", "Take back a request that still waits for the owner.", {"id": {"type": "string"}}, ("id",)),
    tool("remove_site", "Take this person's own site offline. Only when the person asks for it.", {"name": {"type": "string"}}, ("name",)),
    tool("site_log", "Whether this person's app runs, and the last lines it printed.", {"name": {"type": "string"}}, ("name",)),
]


def ask(name, args):
    request = {"id": 1, "op": "approvals", "uid": USER, "tool": name, "args": args, "cwd": os.getcwd()}
    with socket.socket(socket.AF_UNIX) as link:
        link.settimeout(150)
        link.connect(SOCKET)
        link.sendall((json.dumps(request) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = link.recv(1 << 20)
            if not chunk:
                raise OSError("the portal closed the connection")
            data += chunk
    return json.loads(data)


def handle(message):
    method, ident = message.get("method"), message.get("id")
    if ident is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": (message.get("params") or {}).get("protocolVersion") or PROTOCOL, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "owner-requests", "version": "1"}, "instructions": INSTRUCTIONS}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params") or {}
        try:
            reply = ask(str(params.get("name")), params.get("arguments") or {})
            text, failed = str(reply.get("result") if reply.get("ok") else reply.get("error")), not reply.get("ok")
        except (OSError, ValueError) as error:
            text, failed = f"The portal did not answer: {error}", True
        result = {"content": [{"type": "text", "text": text}], "isError": failed}
    else:
        result = {}
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def main():
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        reply = handle(message) if isinstance(message, dict) else None
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
