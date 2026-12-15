"""Browser push when Claude needs the person: a question, a permission, or a finished answer (decision 275).

The push itself is empty, so nothing about a chat passes through Google or Apple: the service worker asks this portal for the text.
A push needs only a VAPID signature (RFC 8292), which the system openssl makes, so there is no new dependency.
"""
import base64
import json
import logging
import os
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import config, users

PUSH_HOSTS = re.compile(r"(fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com|([a-z0-9-]+\.)*push\.apple\.com|([a-z0-9-]+\.)*notify\.windows\.com)")
KEPT_DEVICES = 8
WATCHING_FOR = 45
BODY_MAX = 180
log = logging.getLogger("portal.notify")
_lock = threading.RLock()
_latest: dict[str, dict] = {}
_watching: dict[str, dict[str, float]] = {}


def folder():
    path = config.HOME / ".local" / "state" / "agent-portal" / "notify"
    for part in [*reversed(path.parents), path]:
        if not part.exists():
            part.mkdir(exist_ok=True)
            os.chmod(part, 0o700)
    return path


def _openssl(*args, data=None) -> bytes:
    return subprocess.run(["openssl", *args], input=data, capture_output=True, check=True, timeout=20).stdout


def key_file():
    path = folder() / "vapid.pem"
    with _lock:
        if not path.exists():
            pem = _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(pem)
    return path


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def public_key() -> str:
    return encode(_openssl("ec", "-in", str(key_file()), "-pubout", "-outform", "DER")[-65:])


def raw_signature(der: bytes) -> bytes:
    at = 2 if der[1] < 0x80 else 2 + (der[1] & 0x7F)
    parts = []
    for _ in range(2):
        size = der[at + 1]
        parts.append(der[at + 2:at + 2 + size].lstrip(b"\0").rjust(32, b"\0"))
        at += 2 + size
    return b"".join(parts)


def token(endpoint: str, now=None) -> str:
    parts = urlsplit(endpoint)
    claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int(now or time.time()) + 12 * 3600,
              "sub": "https://" + (config.PORTAL_HOST or "localhost")}
    signed = encode(json.dumps({"typ": "JWT", "alg": "ES256"}).encode()) + "." + encode(json.dumps(claims).encode())
    return signed + "." + encode(raw_signature(_openssl("dgst", "-sha256", "-sign", str(key_file()), data=signed.encode())))


def valid_endpoint(endpoint: str) -> bool:
    try:
        parts = urlsplit(endpoint)
        return parts.scheme == "https" and parts.port in (None, 443) and not parts.username and bool(PUSH_HOSTS.fullmatch(parts.hostname or ""))
    except ValueError:
        return False


def _load() -> dict[str, list[str]]:
    try:
        data = json.loads((folder() / "devices.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    path = folder() / "devices.json"
    temp = path.with_name(".devices.tmp")
    temp.write_text(json.dumps(data))
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def devices(uid: str) -> list[str]:
    return list(_load().get(uid, []))


def forget(endpoint: str, uid: str | None = None) -> None:
    with _lock:
        data = _load()
        for owner, found in data.items():
            if uid is None or owner == uid:
                data[owner] = [e for e in found if e != endpoint]
        _save(data)


def remember(uid: str, endpoint: str) -> None:
    with _lock:
        forget(endpoint)
        data = _load()
        data[uid] = [*data.get(uid, []), endpoint][-KEPT_DEVICES:]
        _save(data)


def seen(uid: str, client: str, focused: bool, now=None) -> None:
    clients = _watching.setdefault(uid, {})
    if focused:
        clients[client] = now or time.time()
    else:
        clients.pop(client, None)


def watching(uid: str, now=None) -> bool:
    now = now or time.time()
    return any(now - at < WATCHING_FOR for at in _watching.get(uid, {}).values())


def post(endpoint: str) -> int:
    headers = {"Authorization": f"vapid t={token(endpoint)}, k={public_key()}", "TTL": "86400", "Urgency": "high"}
    with httpx.Client(timeout=15, follow_redirects=False) as client:
        return client.post(endpoint, headers=headers).status_code


def push(uid: str, title: str, body: str, url: str, tag: str, even_if_watching=False) -> int:
    """Returns how many devices accepted the push."""
    if not even_if_watching and watching(uid):
        return 0
    # Kept even with no browser subscribed: the Mac app asks for it itself.
    _latest[uid] = {"title": title[:80], "body": " ".join(body.split())[:BODY_MAX], "url": url, "tag": tag, "at": time.time()}
    found = devices(uid)
    sent = 0
    for endpoint in found:
        try:
            status = post(endpoint)
        except (OSError, httpx.HTTPError, subprocess.SubprocessError):
            log.warning("a notification could not be sent")
            continue
        if status in (404, 410):
            forget(endpoint, uid)
        elif status < 300:
            sent += 1
        else:
            log.warning("the push service refused a notification: %s", status)
    log.info("notification %s: accepted by %d of %d devices", tag.split("-")[0], sent, len(found))
    return sent


def later(uid: str, title: str, body: str, url: str, tag: str, even_if_watching=False) -> None:
    threading.Thread(target=push, args=(uid, title, body, url, tag, even_if_watching), name="notify", daemon=True).start()


class Device(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint: str = Field(max_length=1000)


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/prefs/notifications")

    @router.get("")
    def overview(endpoint: str = ""):
        return {"key": public_key(), "subscribed": endpoint in devices(users.uid()), "devices": len(devices(users.uid()))}

    @router.post("")
    def subscribe(body: Device):
        if not valid_endpoint(body.endpoint):
            raise HTTPException(400, "This browser's push service is not supported")
        remember(users.uid(), body.endpoint)
        return {"subscribed": True}

    @router.delete("")
    def unsubscribe(body: Device):
        forget(body.endpoint, users.uid())
        return {"subscribed": False}

    @router.post("/test")
    def test():
        if not push(users.uid(), "Claude", "Notifications work", "/#settings", "test", even_if_watching=True):
            raise HTTPException(409, "No device accepted the notification")
        return {"ok": True}

    @router.get("/latest")
    def latest():
        return {"message": _latest.get(users.uid())}

    return router
