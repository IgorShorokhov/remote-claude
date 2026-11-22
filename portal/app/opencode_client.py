import json
import os
import secrets
import threading
from pathlib import Path

import httpx
from fastapi import HTTPException

from . import backup_agent, config, users


PROVIDER = "rustvy"
VERSION = "2.3.2"
_lock = threading.Lock()
_cached = None


def root() -> Path:
    path = Path(os.environ.get("PORTAL_OPENCODE_STATE", str(config.HOME / ".local/state/agent-portal/rustvy-opencode")))
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def private_write(path: Path, text: str) -> None:
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(text)
    os.replace(temp, path)


def password() -> str:
    path = root() / "server-password"
    with _lock:
        if not path.exists():
            private_write(path, secrets.token_urlsafe(36))
        return path.read_text().strip()


def base_url() -> str:
    return os.environ.get("PORTAL_OPENCODE_URL", "http://127.0.0.1:49375").rstrip("/")


def auth() -> tuple[str, str]:
    return "opencode", password()


def client(timeout=30) -> httpx.Client:
    return httpx.Client(base_url=base_url(), auth=auth(), timeout=timeout, trust_env=False, follow_redirects=False)


def error(response: httpx.Response) -> HTTPException:
    try:
        body = response.json()
        detail = body.get("message") or body.get("error") or body.get("detail")
        if isinstance(detail, dict):
            detail = detail.get("message")
    except ValueError:
        detail = None
    if not isinstance(detail, str) or not detail:
        detail = f"OpenCode HTTP {response.status_code}"
    return HTTPException(502 if response.status_code >= 500 else response.status_code, detail[:1200])


def request(method: str, path: str, payload=None, timeout=30, envelope=False):
    try:
        with client(timeout) as c:
            response = c.request(method, path, json=payload)
    except (httpx.HTTPError, OSError):
        raise HTTPException(503, "OpenCode is not running or is not ready yet") from None
    if response.status_code >= 400:
        raise error(response)
    if response.status_code == 204 or not response.content:
        return None
    data = response.json()
    if envelope:
        return data
    return data.get("data", data) if isinstance(data, dict) else data


def ready() -> bool:
    try:
        with client(3) as c:
            return c.get("/api/info").status_code == 200
    except (httpx.HTTPError, OSError, HTTPException):
        return False


def models(directory: str | None = None) -> list[dict]:
    params = {"location[directory]": directory} if directory else None
    path = "/api/model"
    if directory:
        path += "?" + httpx.QueryParams({"location[directory]": directory})
    return request("GET", path)


def model_ref(model: str, effort: str | None) -> dict:
    provider, sep, name = model.partition("/")
    if sep and provider == PROVIDER:
        model = name
    ref = {"providerID": PROVIDER, "id": model}
    if effort:
        ref["variant"] = effort
    return ref


def provider_settings() -> dict:
    config_file = Path(os.environ.get("PORTAL_OPENCODE_CONFIG", str(root() / "config" / "opencode" / "opencode.jsonc")))
    try:
        data = json.loads(config_file.read_text())
        providers = data.get("providers") or {}
        settings = providers.get(PROVIDER, {}).get("settings") or {}
        base = settings.get("baseURL")
        if not isinstance(base, str) or not base.startswith(("https://", "http://127.0.0.1:", "http://localhost:")):
            raise ValueError("baseURL")
        api_key = settings.get("apiKey")
        if not isinstance(api_key, str):
            raise ValueError("apiKey")
        return {"base_url": base, "key_setting": api_key}
    except (OSError, ValueError, TypeError):
        raise HTTPException(503, "OpenCode provider configuration is unavailable") from None


def sync_provider() -> bool:
    settings = provider_settings()
    configured = os.environ["PORTAL_OPENCODE_PROVIDER_URL"] if os.environ.get("PORTAL_OPENCODE_TEST_PROVIDER") == "1" else backup_agent.provider_config()["base_url"]
    if settings["base_url"] != configured:
        raise HTTPException(503, "OpenCode and API Agent use different provider addresses; run the OpenCode service setup again")
    key = backup_agent.transport_key()
    reference = settings["key_setting"]
    if reference.startswith("{env:") and reference.endswith("}"):
        os.environ[reference[5:-1]] = key
        return False
    if reference.startswith("{file:") and reference.endswith("}"):
        path = Path(reference[6:-1])
        try:
            current = path.read_text()
        except OSError:
            current = None
        if current == key:
            return False
        private_write(path, key)
        request("POST", "/api/location/reload", timeout=60)
        return True
    raise HTTPException(503, "OpenCode provider key must be read from an environment variable or protected file")


def active() -> set[str]:
    data = request("GET", "/api/session/active")
    return set(data) if isinstance(data, dict) else set()


def session(sid: str) -> dict:
    return request("GET", f"/api/session/{sid}")


def create_session(title: str, directory: str, model: str, effort: str | None, uid: str, chat_id: str) -> dict:
    payload = {
        "title": title,
        "location": {"directory": directory},
        "model": model_ref(model, effort),
        "metadata": {"portal_uid": uid, "rustvy_opencode_sid": chat_id},
    }
    return request("POST", "/api/session", payload, timeout=60)


def instructions(sid: str, text: str) -> None:
    request("PUT", f"/api/experimental/session/{sid}/instructions/entries/portal", {"value": text})


def messages(sid: str, direction="asc", cursor=None) -> dict:
    params = httpx.QueryParams({"order": direction, "limit": "200"})
    if cursor:
        params = httpx.QueryParams({"cursor": cursor})
    return request("GET", f"/api/session/{sid}/message?{params}", envelope=True)


def all_messages(sid: str) -> list[dict]:
    out, cursor, pages = [], None, 0
    while pages < 50:
        page = messages(sid, cursor=cursor)
        out.extend(page.get("data") or [])
        cursor = (page.get("cursor") or {}).get("next")
        pages += 1
        if not cursor or not page.get("data"):
            break
    return out


def prompt(sid: str, text: str, files: list[dict] | None = None, message_id: str | None = None) -> dict:
    payload = {"text": text, "delivery": "steer", "files": files or [], "metadata": {}}
    if message_id:
        payload["metadata"]["portal_client_id"] = message_id
    return request("POST", f"/api/session/{sid}/prompt", payload, timeout=60)


def stop(sid: str) -> bool:
    data = request("POST", f"/api/session/{sid}/interrupt", {})
    return bool((data or {}).get("interrupted"))


def delete(sid: str) -> None:
    request("DELETE", f"/api/session/{sid}")


def rename(sid: str, title: str) -> None:
    request("PATCH", f"/api/session/{sid}", {"title": title})


def switch_model(sid: str, model: str, effort: str | None) -> None:
    request("POST", f"/api/session/{sid}/model", {"model": model_ref(model, effort)})


def compact(sid: str) -> dict:
    return request("POST", f"/api/session/{sid}/compact", {"delivery": "steer"})


def inbox(sid: str) -> list[dict]:
    return request("GET", f"/api/session/{sid}/inbox") or []
