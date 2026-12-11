"""Settings, Connections: each account links its own services to its Claude Code chats (decision 278).

OAuth follows the MCP authorization rules: the server names its sign-in service, the portal registers itself there and uses PKCE.
Only the addresses listed in connector_mcp.SERVICES are ever contacted.
"""
import base64
import hashlib
import json
import os
import re
import secrets
import sys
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


def servers(uid: str) -> dict:
    """The MCP servers of one account's chats."""
    try:
        path, names = store(uid), connected(uid)
    except (HTTPException, OSError):
        return {}
    script = INSTALLED if os.path.exists(INSTALLED) else str(Path(__file__).with_name("connector_mcp.py"))
    py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    return {name: {"command": py, "args": [script, name], "env": {"PORTAL_CONNECTORS_FILE": path}} for name in names}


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
    url = SERVICES[service][2]
    resource, meta = discover(url)
    wanted = {"client_name": "Remote Claude", "redirect_uris": [redirect], "grant_types": ["authorization_code", "refresh_token"],
              "response_types": ["code"], "token_endpoint_auth_method": "none"}
    client = _json(meta["registration_endpoint"], wanted)
    entry = {"client_id": client["client_id"], "client_secret": client.get("client_secret"),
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
        return {"google": {"ready": bool(google_client()), "setup": setup}, "services": [{"id": key, "name": name, "kind": kind, "about": about, "host": urllib.parse.urlsplit(url).netloc,
                              "connected": key in mine} for key, (name, kind, url, about) in SERVICES.items()]}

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
