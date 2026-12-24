#!/usr/bin/python3
"""One connected service of one account, as a local MCP server (decision 278).

Claude starts it with the service name; the account's keys stay in a private file, never in Claude's command line. Requests go on to the
company's own MCP server with a fresh token. Telegram has no official MCP server, so its two tools are implemented here on the Bot API.
"""
import base64
import fcntl
import ipaddress
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SERVICES = {
    "notion": ("Notion", "oauth", "https://mcp.notion.com/mcp", "Pages and databases"),
    "linear": ("Linear", "oauth", "https://mcp.linear.app/mcp", "Issues and projects"),
    "atlassian": ("Atlassian", "oauth", "https://mcp.atlassian.com/v1/mcp", "Jira and Confluence"),
    "gitlab": ("GitLab", "oauth", "https://gitlab.com/api/v4/mcp", "Repositories and merge requests"),
    "github": ("GitHub", "token", "https://api.githubcopilot.com/mcp/", "Repositories, issues, pull requests"),
    "todoist": ("Todoist", "oauth", "https://ai.todoist.net/mcp", "Tasks and lists"),
    "monday": ("monday.com", "oauth", "https://mcp.monday.com/mcp", "Boards and items"),
    "miro": ("Miro", "oauth", "https://mcp.miro.com/", "Boards and diagrams"),
    "canva": ("Canva", "oauth", "https://mcp.canva.com/mcp", "Designs and presentations"),
    "zapier": ("Zapier", "oauth", "https://mcp.zapier.com/api/v1/connect", "Thousands of other apps through your Zaps"),
    "sentry": ("Sentry", "oauth", "https://mcp.sentry.dev/mcp", "Errors of your apps"),
    "supabase": ("Supabase", "oauth", "https://mcp.supabase.com/mcp", "Databases and projects"),
    "cloudflare": ("Cloudflare", "oauth", "https://bindings.mcp.cloudflare.com/mcp", "Workers, storage, databases"),
    "huggingface": ("Hugging Face", "oauth", "https://huggingface.co/mcp", "Models, datasets, papers"),
    "paypal": ("PayPal", "oauth", "https://mcp.paypal.com/mcp", "Invoices and payments"),
    "stripe": ("Stripe", "token", "https://mcp.stripe.com", "Payments (paste an agent API key)"),
    "gmail": ("Gmail", "google", "https://gmailmcp.googleapis.com/mcp/v1self", "Mail: search, read, drafts"),
    "gdrive": ("Google Drive", "google", "https://drivemcp.googleapis.com/mcp/v1self", "Files on your Drive"),
    "gcalendar": ("Google Calendar", "google", "https://calendarmcp.googleapis.com/mcp/v1self", "Events and free time"),
    "telegram": ("Telegram bot", "token", "https://api.telegram.org", "Messages of your own bot, not of your personal account"),
}
LIMIT = 4 * 1024 * 1024
PROTOCOL = "2025-06-18"


def read_store(path):
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def change_store(path, service, entry):
    """Write one service under a lock, so two chats refreshing at once do not lose a rotated token. None removes it."""
    with open(path + ".lock", "a") as lock:
        os.chmod(path + ".lock", 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = read_store(path)
        if entry is None:
            data.pop(service, None)
        else:
            data[service] = entry
        temp = f"{path}.{os.getpid()}.tmp"
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as stream:
            json.dump(data, stream)
        os.replace(temp, path)


def check_address(url):
    """Only https and only the open internet: an address a person typed must not reach this server or its network."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("only https addresses are used")
    try:
        found = {row[4][0] for row in socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        raise ValueError(f"{parts.hostname} was not found") from None
    if not all(ipaddress.ip_address(one.split("%")[0]).is_global for one in found):
        raise ValueError(f"{parts.hostname} is an address inside a private network")


class Redirects(urllib.request.HTTPRedirectHandler):
    """The keys of a service go only to the address they were given for."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_address(newurl)
        after = super().redirect_request(req, fp, code, msg, headers, newurl)
        if after and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            after.headers = {key: value for key, value in after.headers.items() if key.lower() in ("accept", "user-agent")}
        return after


def open_url(url, data=None, headers=None, timeout=120):
    check_address(url)
    request = urllib.request.Request(url, data=data, headers={"User-Agent": "remote-claude-connector", **(headers or {})})
    return urllib.request.build_opener(Redirects).open(request, timeout=timeout)


def token_request(entry, fields):
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    fields = {**fields, "client_id": entry["client_id"]}
    secret = entry.get("client_secret")
    if secret and entry.get("auth_method") == "client_secret_basic":
        pair = f"{urllib.parse.quote(entry['client_id'], safe='')}:{urllib.parse.quote(secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    elif secret:
        fields["client_secret"] = secret
    with open_url(entry["token_endpoint"], urllib.parse.urlencode(fields).encode(), headers, 30) as response:
        got = json.loads(response.read(LIMIT))
    lasts = got.get("expires_in")
    return {**entry, "access_token": got["access_token"], "refresh_token": got.get("refresh_token") or entry.get("refresh_token"),
            "expires_at": time.time() + lasts if isinstance(lasts, (int, float)) else None}


def current(path, service, force=False):
    entry = read_store(path).get(service)
    if not entry:
        raise RuntimeError("This service is not connected any more. Connect it in Settings, Connections.")
    expired = entry.get("expires_at") and entry["expires_at"] < time.time() + 60
    if (expired or force) and entry.get("refresh_token"):
        entry = token_request(entry, {"grant_type": "refresh_token", "refresh_token": entry["refresh_token"]})
        change_store(path, service, entry)
    return entry.get("access_token")


class Remote:
    def __init__(self, path, service):
        own = read_store(path).get(service) or {}
        self.path, self.service, self.url = path, service, SERVICES[service][2] if service in SERVICES else own.get("url", "")
        self.own = own.get("headers") or {}
        self.session = None

    def post(self, message, refresh=False):
        token = current(self.path, self.service, refresh)
        headers = {**self.own, **({"Authorization": "Bearer " + token} if token else {}), "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        return open_url(self.url, json.dumps(message).encode(), headers)

    def forward(self, message, out):
        if message.get("method") == "initialize":
            # This bridge only carries requests one way: a server must not be told it may ask Claude something back and wait.
            message = {**message, "params": {**(message.get("params") or {}), "capabilities": {}}}
        try:
            response = self.post(message)
        except urllib.error.HTTPError as error:
            if error.code != 401:
                raise
            response = self.post(message, refresh=True)
        with response:
            self.session = response.headers.get("Mcp-Session-Id") or self.session
            if "text/event-stream" not in response.headers.get("Content-Type", ""):
                body = response.read(LIMIT)
                if body.strip():
                    out(json.loads(body))
                return
            for raw in response:
                if not raw.startswith(b"data:"):
                    continue
                event = json.loads(raw[5:])
                out(event)
                if event.get("id") == message.get("id") and ("result" in event or "error" in event):
                    return


TELEGRAM_TOOLS = [
    {"name": "telegram_updates", "description": "Recent messages people sent to the connected bot, with their chat ids.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "telegram_send", "description": "Send a text message from the connected bot to a chat that has written to it.",
     "inputSchema": {"type": "object", "properties": {"chat_id": {"type": "string"}, "text": {"type": "string"}}, "required": ["chat_id", "text"]}},
]


def telegram_call(token, method, fields=None):
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(fields or {}).encode()
    try:
        with open_url(url, data, {"Content-Type": "application/json"}, 30) as response:
            return json.loads(response.read(LIMIT))["result"]
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Telegram refused the request ({error.code})") from None


def telegram(path, message, out):
    method, ident = message.get("method"), message.get("id")
    if ident is None:
        return
    if method == "initialize":
        result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}}, "serverInfo": {"name": "telegram", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": TELEGRAM_TOOLS}
    elif method == "tools/call":
        params = message.get("params") or {}
        args = params.get("arguments") or {}
        try:
            token = current(path, "telegram")
            if params.get("name") == "telegram_send":
                telegram_call(token, "sendMessage", {"chat_id": args.get("chat_id"), "text": str(args.get("text", ""))[:4096]})
                text = "Sent."
            else:
                found = [u["message"] for u in telegram_call(token, "getUpdates", {"limit": 50, "offset": -50}) if "message" in u]
                text = json.dumps([{"chat_id": str(m["chat"]["id"]), "from": m.get("from", {}).get("first_name"), "date": m.get("date"),
                                    "text": m.get("text") or m.get("caption")} for m in found], ensure_ascii=False)
            result = {"content": [{"type": "text", "text": text}]}
        except (RuntimeError, OSError, ValueError, KeyError) as error:
            result = {"content": [{"type": "text", "text": str(error)}], "isError": True}
    else:
        result = {}
    out({"jsonrpc": "2.0", "id": ident, "result": result})


def run_command(entry, path, env):
    """A server the owner starts on this machine: it takes the place of this process and gets only its own settings."""
    home = env.get("HOME", "/")
    kept = {k: v for k, v in env.items() if k in ("HOME", "USER", "LOGNAME", "LANG", "TERM", "TZ", "TMPDIR") or k.startswith("LC_") or k.lower().endswith("_proxy")}
    cache = os.path.join(os.path.dirname(path), "cache")
    places = [os.path.join(home, "tools/node/bin"), os.path.join(home, ".local/bin"), "/usr/local/bin", "/usr/bin", "/bin"]
    kept.update({"PATH": ":".join(places), "npm_config_cache": cache + "/npm", "UV_CACHE_DIR": cache + "/uv", "UV_TOOL_DIR": cache + "/uv-tools", "XDG_CACHE_HOME": cache})
    command = entry["command"]
    os.execvpe(command[0], command, {**kept, **(entry.get("env") or {})})


def main(argv, env, source, sink):
    service, path = argv[1], env["PORTAL_CONNECTORS_FILE"]
    own = read_store(path).get(service) or {}
    if own.get("command"):
        try:
            run_command(own, path, env)
        except OSError as error:
            sys.exit(f"{own['command'][0]}: {error.strerror}")
    title = SERVICES[service][0] if service in SERVICES else own.get("name", service)

    def out(message):
        sink.write(json.dumps(message) + "\n")
        sink.flush()

    remote = None if service == "telegram" else Remote(path, service)
    for line in source:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        try:
            if remote:
                remote.forward(message, out)
            else:
                telegram(path, message, out)
        except Exception as error:
            if message.get("id") is not None:
                reason = f"HTTP {error.code}" if isinstance(error, urllib.error.HTTPError) else str(error) or type(error).__name__
                out({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32000, "message": f"{title}: {reason}"}})


if __name__ == "__main__":
    main(sys.argv, os.environ, sys.stdin, sys.stdout)
