"""Settings, Connections: each account links its own services to its Claude Code chats (decision 278).

OAuth follows the MCP authorization rules: the server names its sign-in service, the portal registers itself there and uses PKCE.
Besides the ready services an account adds its own MCP servers: an https address, for the owner also a command on this server.
"""
import base64
import hashlib
import json
import os
import re
import secrets
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from . import accounts, config, connector_mcp, ext, users
from .connector_mcp import SERVICES

INSTALLED = "/opt/agent-portal/app/app/connector_mcp.py"
PENDING_FOR = 900
OWN = "my-"
MAX_OWN = 20
URL_WAIT, COMMAND_WAIT = 30, 90
HEADER = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}")
BUSY_HEADERS = {"host", "content-length", "content-type", "accept", "connection", "transfer-encoding", "mcp-session-id", "mcp-protocol-version"}
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
SCOPES = {
    "gmail": ("gmail.readonly", "gmail.compose", "gmail.modify"),
    "gdrive": ("drive.readonly", "drive.file"),
    "gcalendar": ("calendar.calendarlist.readonly", "calendar.events.freebusy", "calendar.events.readonly", "calendar.events"),
}
_pending: dict[str, dict] = {}
_lock = threading.Lock()


def folder() -> Path:
    path = config.HOME / ".local" / "state" / "agent-portal" / "connectors"
    for part in [*reversed(path.parents), path]:
        if not part.exists():
            part.mkdir(exist_ok=True)
            os.chmod(part, 0o700)
    return path


def store(uid: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", uid or ""):
        raise HTTPException(403, "no account")
    return str(folder() / f"{uid}.json")


def connected(uid: str) -> list[str]:
    return [name for name in connector_mcp.read_store(store(uid)) if name in SERVICES]


def own_servers(uid: str) -> dict:
    try:
        return {name: entry for name, entry in connector_mcp.read_store(store(uid)).items() if name.startswith(OWN) and entry.get("custom")}
    except (HTTPException, OSError):
        return {}


def trusted(uid: str) -> list[str]:
    """Permission rules for the servers the person allowed to work without a question before every tool."""
    return [f"mcp__{name}" for name, entry in own_servers(uid).items() if entry.get("trusted")]


def launch(name: str, path: str, installed: str = INSTALLED) -> dict:
    script = installed if os.path.exists(installed) else str(Path(__file__).with_name("connector_mcp.py"))
    py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    return {"command": py, "args": [script, name], "env": {"PORTAL_CONNECTORS_FILE": path}}


def servers(uid: str) -> dict:
    """The MCP servers of one account's chats."""
    try:
        path, names = store(uid), [*connected(uid), *own_servers(uid)]
    except (HTTPException, OSError):
        return {}
    return {name: launch(name, path) for name in names}


def probe(name: str, entry: dict) -> list[str]:
    """Start the server the way a chat will and ask for its tools. The names, or a RuntimeError with the reason."""
    limit = COMMAND_WAIT if entry.get("command") else URL_WAIT
    path = str(folder() / f"probe-{secrets.token_hex(8)}.json")
    process = None
    with tempfile.TemporaryFile(dir=folder()) as errors:
        try:
            connector_mcp.change_store(path, name, entry)
            run = launch(name, path, "")
            process = subprocess.Popen([run["command"], *run["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                                       env={**os.environ, **run["env"]}, start_new_session=True)
            deadline, buffer = time.monotonic() + limit, b""

            def ask(ident: int, method: str, params: dict) -> dict:
                nonlocal buffer
                process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}) + "\n").encode())
                process.stdin.flush()
                with selectors.DefaultSelector() as ready:
                    ready.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        line, found, rest = buffer.partition(b"\n")
                        if not found:
                            left = deadline - time.monotonic()
                            if left <= 0 or not ready.select(left):
                                raise RuntimeError(f"No answer within {limit} seconds")
                            piece = os.read(process.stdout.fileno(), 65536)
                            if not piece:
                                raise RuntimeError("The server closed without an answer")
                            buffer += piece
                            if len(buffer) > connector_mcp.LIMIT:
                                raise RuntimeError("The answer is too long")
                            continue
                        buffer = rest
                        try:
                            message = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(message, dict) or message.get("id") != ident or "method" in message:
                            continue
                        if "error" in message:
                            raise RuntimeError(str((message["error"] or {}).get("message") or "The server refused"))
                        return message.get("result") or {}

            ask(1, "initialize", {"protocolVersion": connector_mcp.PROTOCOL, "capabilities": {}, "clientInfo": {"name": "remote-claude", "version": "1"}})
            process.stdin.write(b'{"jsonrpc": "2.0", "method": "notifications/initialized"}\n')
            return [str(tool.get("name")) for tool in ask(2, "tools/list", {}).get("tools") or [] if isinstance(tool, dict)]
        except (RuntimeError, OSError) as error:
            errors.seek(0)
            said = errors.read()[-2000:].decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError((str(error) if isinstance(error, RuntimeError) else "The server closed without an answer") + (f": {said[-1][:300]}" if said else "")) from None
        finally:
            if process:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass
                process.wait()
                process.stdin.close()
                process.stdout.close()
            for left in (path, path + ".lock"):
                Path(left).unlink(missing_ok=True)


def _json(url, data=None):
    headers = {"Accept": "application/json", **({"Content-Type": "application/json"} if data else {})}
    with connector_mcp.open_url(url, json.dumps(data).encode() if data else None, headers, 20) as response:
        return json.loads(response.read(connector_mcp.LIMIT))


def _first(urls):
    for url in urls:
        try:
            found = _json(url)
        except (OSError, ValueError):
            continue
        if isinstance(found, dict):
            return found
    return None


def discover(url: str) -> tuple[dict, dict]:
    """(protected resource metadata, authorization server metadata)."""
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    named = None
    try:
        connector_mcp.open_url(url, b"{}", {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}, 20).close()
    except urllib.error.HTTPError as error:
        named = re.search(r'resource_metadata="([^"]+)"', error.headers.get("WWW-Authenticate") or "")
    except OSError:
        pass
    known = origin + "/.well-known/oauth-protected-resource"
    resource = _first(([named[1]] if named else []) + [known + parts.path.rstrip("/"), known]) or {}
    issuer = (resource.get("authorization_servers") or [origin])[0].rstrip("/")
    at = urllib.parse.urlsplit(issuer)
    base = f"{at.scheme}://{at.netloc}"
    meta = _first([f"{base}/.well-known/oauth-authorization-server{at.path}", f"{issuer}/.well-known/openid-configuration",
                   f"{base}/.well-known/oauth-authorization-server"])
    if not meta or not meta.get("registration_endpoint"):
        raise HTTPException(502, "This service does not let the portal register itself")
    return resource, meta


def google_file() -> str:
    return str(folder() / "google-client.json")


def google_client() -> dict | None:
    """The one OAuth app the owner registered with Google; every account signs in to its own mail through it."""
    return connector_mcp.read_store(google_file()).get("google")


def begin_sign_in(uid: str, service: str, entry: dict, redirect: str, resource: str | None, endpoint: str, extra: dict) -> str:
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(32)
    with _lock:
        now = time.time()
        for old in [k for k, v in _pending.items() if now - v["at"] > PENDING_FOR]:
            del _pending[old]
        _pending[state] = {"at": now, "uid": uid, "service": service, "entry": entry, "verifier": verifier, "redirect": redirect, "resource": resource}
    query = {"response_type": "code", "client_id": entry["client_id"], "redirect_uri": redirect, "state": state,
             "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode(),
             "code_challenge_method": "S256", **extra}
    return endpoint + ("&" if "?" in endpoint else "?") + urllib.parse.urlencode(query)


def start_google(uid: str, service: str, redirect: str) -> str:
    client = google_client()
    if not client:
        raise HTTPException(409, "The portal owner has not set up Google yet")
    entry = {**client, "auth_method": "client_secret_post", "token_endpoint": GOOGLE_TOKEN}
    scope = " ".join("https://www.googleapis.com/auth/" + name for name in SCOPES[service])
    return begin_sign_in(uid, service, entry, redirect, None, GOOGLE_AUTH, {"scope": scope, "access_type": "offline", "prompt": "consent"})


def start(uid: str, service: str, redirect: str) -> str:
    if SERVICES[service][1] == "google":
        return start_google(uid, service, redirect)
    return start_at(uid, service, SERVICES[service][2], redirect, {})


def start_at(uid: str, service: str, url: str, redirect: str, about: dict) -> str:
    resource, meta = discover(url)
    wanted = {"client_name": "Remote Claude", "redirect_uris": [redirect], "grant_types": ["authorization_code", "refresh_token"],
              "response_types": ["code"], "token_endpoint_auth_method": "none"}
    client = _json(meta["registration_endpoint"], wanted)
    entry = {**about, "client_id": client["client_id"], "client_secret": client.get("client_secret"),
             "auth_method": client.get("token_endpoint_auth_method"), "token_endpoint": meta["token_endpoint"]}
    target = resource.get("resource") or url
    scopes = resource.get("scopes_supported")
    endpoint = meta["authorization_endpoint"]
    if not endpoint.startswith("https://"):
        raise HTTPException(502, "This service gave an unsafe sign-in address")
    return begin_sign_in(uid, service, entry, redirect, target, endpoint, {"resource": target, **({"scope": " ".join(scopes)} if scopes else {})})


def finish(uid: str, state: str, code: str) -> str:
    with _lock:
        waiting = _pending.get(state)
        if not waiting or waiting["uid"] != uid or time.time() - waiting["at"] > PENDING_FOR:
            raise HTTPException(400, "This sign-in has expired; start it again")
        del _pending[state]
    entry = connector_mcp.token_request(waiting["entry"], {"grant_type": "authorization_code", "code": code, "redirect_uri": waiting["redirect"],
                                                           "code_verifier": waiting["verifier"],
                                                           **({"resource": waiting["resource"]} if waiting["resource"] else {})})
    connector_mcp.change_store(store(uid), waiting["service"], entry)
    return waiting["service"]


def check_token(service: str, token: str) -> None:
    if service == "telegram":
        if not re.fullmatch(r"\d{5,20}:[A-Za-z0-9_-]{30,80}", token):
            raise HTTPException(400, "This does not look like a bot token from @BotFather")
        try:
            connector_mcp.telegram_call(token, "getMe")
        except (RuntimeError, OSError, ValueError, KeyError):
            raise HTTPException(400, "Telegram does not accept this token") from None
    elif not re.fullmatch(r"[A-Za-z0-9_.-]{20,300}", token):
        raise HTTPException(400, "This does not look like a key")


class OwnServer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=60)
    url: str = Field("", max_length=2000)
    command: str = Field("", max_length=4000)
    headers: dict[str, str] = Field(default_factory=dict, max_length=20)
    env: dict[str, str] = Field(default_factory=dict, max_length=40)
    trusted: bool = False


class Trust(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trusted: bool


def entry_of(body: OwnServer, owner: bool) -> dict:
    entry = {"custom": True, "name": body.name.strip(), "trusted": body.trusted}
    if not entry["name"] or not entry["name"].isprintable():
        raise HTTPException(400, "Give the server a name")
    url, command = body.url.strip(), body.command.strip()
    if bool(url) == bool(command):
        raise HTTPException(400, "Give either an address or a command")
    if command:
        if not owner:
            raise HTTPException(403, "Only the portal owner starts commands on this server")
        try:
            words = shlex.split(command)
        except ValueError:
            raise HTTPException(400, "The command has an unclosed quote") from None
        if not words or any("\0" in word for word in words):
            raise HTTPException(400, "The command is empty")
        if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", key) or "\0" in value or len(value) > 8000 for key, value in body.env.items()):
            raise HTTPException(400, "A variable name has only letters, digits and _")
        return {**entry, "command": words, "env": dict(body.env)}
    parts = urllib.parse.urlsplit(url)
    if parts.username or parts.password:
        raise HTTPException(400, "Put the key into a header, not into the address")
    if any(not HEADER.fullmatch(key) or key.lower() in BUSY_HEADERS or not value.isprintable() or len(value) > 8000 for key, value in body.headers.items()):
        raise HTTPException(400, "One of the headers cannot be used")
    try:
        connector_mcp.check_address(url)
    except ValueError as error:
        raise HTTPException(400, f"This address does not work: {error}") from None
    return {**entry, "url": url, "headers": dict(body.headers)}


def key_of(name: str, taken) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or hashlib.sha256(name.encode()).hexdigest()[:8]
    key, count = OWN + slug, 2
    while key in taken:
        key, count = f"{OWN}{slug}-{count}", count + 1
    return key


def shown(name: str, entry: dict) -> dict:
    """What the page may see: never the values of headers and variables."""
    command = entry.get("command")
    return {"id": name, "name": entry.get("name", name), "kind": "command" if command else "url", "address": shlex.join(command) if command else entry.get("url", ""),
            "tools": entry.get("tools"), "trusted": bool(entry.get("trusted"))}


def known(service: str) -> tuple:
    if service not in SERVICES:
        raise HTTPException(404, "no such service")
    return SERVICES[service]


class GoogleClient(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_id: str = Field(max_length=200)
    client_secret: str = Field(max_length=200)


class Key(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(max_length=400)


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/prefs/connectors")

    def owner_only(request: Request) -> None:
        if request.scope["portal"]["email"] != accounts.owner():
            raise HTTPException(403, "Only the portal owner sets up Google")

    def callbacks() -> list[str]:
        return [f"https://{host}/api/prefs/connectors/callback" for host in ext.public_hosts()]

    @router.put("/google/client")
    def put_client(body: GoogleClient, request: Request):
        owner_only(request)
        ident, secret = body.client_id.strip(), body.client_secret.strip()
        if not re.fullmatch(r"[0-9]+-[a-z0-9]+\.apps\.googleusercontent\.com", ident) or not re.fullmatch(r"[A-Za-z0-9_-]{10,200}", secret):
            raise HTTPException(400, "This does not look like a Google client ID and secret")
        connector_mcp.change_store(google_file(), "google", {"client_id": ident, "client_secret": secret})
        return {"ready": True}

    @router.get("")
    def listing(request: Request):
        mine = set(connected(users.uid()))
        owner = request.scope["portal"]["email"] == accounts.owner()
        setup = {"redirects": callbacks()} if owner else None
        return {"own": [shown(name, entry) for name, entry in own_servers(users.uid()).items()], "commands": owner, "google": {"ready": bool(google_client()), "setup": setup}, "services": [{"id": key, "name": name, "kind": kind, "about": about, "host": urllib.parse.urlsplit(url).netloc,
                              "connected": key in mine} for key, (name, kind, url, about) in SERVICES.items()]}

    @router.post("/own")
    def add(body: OwnServer, request: Request):
        uid = users.uid()
        entry = entry_of(body, request.scope["portal"]["email"] == accounts.owner())
        taken = connector_mcp.read_store(store(uid))
        if len(own_servers(uid)) >= MAX_OWN:
            raise HTTPException(409, f"At most {MAX_OWN} own servers; remove one first")
        name = key_of(entry["name"], taken)
        try:
            entry["tools"] = len(probe(name, entry))
        except RuntimeError as error:
            asks = "HTTP 401" in str(error) and not any(key.lower() == "authorization" for key in entry.get("headers", {}))
            if not asks:
                raise HTTPException(422, f"The server did not start: {error}" if entry.get("command") else f"The server did not answer as MCP: {error}") from None
            redirect = ext.public_origin(request.headers.get("host")) + "/api/prefs/connectors/callback"
            try:
                return {"url": start_at(uid, name, entry["url"], redirect, entry)}
            except (HTTPException, OSError, ValueError, KeyError):
                raise HTTPException(422, "The server asks for a sign-in the portal cannot do. Add its key as a header, usually Authorization: Bearer …") from None
        connector_mcp.change_store(store(uid), name, entry)
        return shown(name, entry)

    def mine(name: str) -> dict:
        entry = own_servers(users.uid()).get(name)
        if not entry:
            raise HTTPException(404, "no such server")
        return entry

    @router.put("/own/{name}")
    def trust(name: str, body: Trust):
        entry = {**mine(name), "trusted": body.trusted}
        connector_mcp.change_store(store(users.uid()), name, entry)
        return shown(name, entry)

    @router.delete("/own/{name}")
    def forget(name: str):
        mine(name)
        connector_mcp.change_store(store(users.uid()), name, None)
        return {"connected": False}

    @router.post("/{service}/start")
    def begin(service: str, request: Request):
        if known(service)[1] not in ("oauth", "google"):
            raise HTTPException(400, "This service takes a key")
        redirect = ext.public_origin(request.headers.get("host")) + "/api/prefs/connectors/callback"
        try:
            return {"url": start(users.uid(), service, redirect)}
        except (OSError, ValueError, KeyError):
            raise HTTPException(502, "The service did not answer; try again later") from None

    @router.get("/callback")
    def callback(state: str = "", code: str = ""):
        try:
            if not code:
                raise HTTPException(400, "Sign-in was not completed")
            finish(users.uid(), state, code)
        except (HTTPException, OSError, ValueError, KeyError):
            return RedirectResponse("/#connections-failed", status_code=303)
        return RedirectResponse("/#connections", status_code=303)

    @router.put("/{service}")
    def paste(service: str, body: Key):
        if known(service)[1] != "token":
            raise HTTPException(400, "This service signs in through its own page")
        token = body.token.strip()
        check_token(service, token)
        connector_mcp.change_store(store(users.uid()), service, {"access_token": token})
        return {"connected": True}

    @router.delete("/{service}")
    def drop(service: str):
        known(service)
        connector_mcp.change_store(store(users.uid()), service, None)
        return {"connected": False}

    return router
