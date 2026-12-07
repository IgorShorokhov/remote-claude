import json
import os
import secrets
import threading
from pathlib import Path

import httpx
from fastapi import HTTPException

from . import backup_agent, config, provider_errors, rustvy


PROVIDER = "rustvy"
VERSION = "2.3.2"
_lock = threading.Lock()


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


def _secrets() -> tuple[str, ...]:
    found = []
    for fn in (rustvy.transport_key, backup_agent.transport_key):
        try:
            found.append(fn())
        except HTTPException:
            pass
    return tuple(found)


def error(response: httpx.Response) -> HTTPException:
    code = response.status_code
    if code in (401, 403):
        return HTTPException(502, f"OpenCode refused the portal's own login (HTTP {code}). The rustvy-opencode service needs a restart.")
    body = None
    try:
        body = response.json()
    except ValueError:
        pass
    detail = None
    if isinstance(body, dict):
        detail = body.get("message") or body.get("error") or body.get("detail")
        if isinstance(detail, dict):
            detail = detail.get("message")
    if not isinstance(detail, str) or not detail:
        detail = f"OpenCode HTTP {code}"
    detail = provider_errors.scrub(detail, _secrets())[:1200]
    return HTTPException(502 if code >= 500 else code, detail)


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
    try:
        data = response.json()
    except ValueError:
        raise HTTPException(502, "OpenCode answered in a format the portal does not understand.") from None
    if envelope:
        return data
    return data.get("data", data) if isinstance(data, dict) else data


def ready() -> bool:
    try:
        with client(3) as c:
            return c.get("/api/info").status_code == 200
    except (httpx.HTTPError, OSError, HTTPException):
        return False


def models(directory: str | None = None, provider: str | None = None) -> list[dict]:
    path = "/api/model"
    if directory:
        path += "?" + httpx.QueryParams({"location[directory]": directory})
    items = request("GET", path) or []
    if provider:
        return [m for m in items if isinstance(m, dict) and m.get("providerID") == provider]
    return items


def model_ref(model: str, effort: str | None, provider: str = PROVIDER) -> dict:
    prov, sep, name = model.partition("/")
    if sep and prov == provider:
        model = name
    ref = {"providerID": provider, "id": model}
    if effort:
        ref["variant"] = effort
    return ref


def provider_settings(provider: str = PROVIDER) -> dict:
    config_file = Path(os.environ.get("PORTAL_OPENCODE_CONFIG", str(root() / "config" / "opencode" / "opencode.jsonc")))
    try:
        data = json.loads(config_file.read_text())
        providers = data.get("providers") or {}
        settings = providers.get(provider, {}).get("settings") or {}
        base = settings.get("baseURL")
        if not isinstance(base, str) or not base.startswith(("https://", "http://127.0.0.1:", "http://localhost:")):
            raise ValueError("baseURL")
        api_key = settings.get("apiKey")
        if not isinstance(api_key, str):
            raise ValueError("apiKey")
        return {"base_url": base, "key_setting": api_key}
    except (OSError, ValueError, TypeError):
        raise HTTPException(503, "OpenCode provider configuration is unavailable") from None


def _configured_url(provider: str) -> str:
    test_provider = os.environ.get("PORTAL_OPENCODE_TEST_PROVIDER") == "1"
    if provider == "backup":
        if test_provider and os.environ.get("PORTAL_BACKUP_OPENCODE_PROVIDER_URL"):
            return os.environ["PORTAL_BACKUP_OPENCODE_PROVIDER_URL"]
        return backup_agent.provider_config()["base_url"]
    if test_provider:
        return os.environ["PORTAL_OPENCODE_PROVIDER_URL"]
    return rustvy.provider_config()["base_url"]


def _models_changed(provider: str) -> bool:
    if provider != PROVIDER:
        return False
    config_file = Path(os.environ.get("PORTAL_OPENCODE_CONFIG", str(root() / "config" / "opencode" / "opencode.jsonc")))
    try:
        configured = set(json.loads(config_file.read_text())["providers"][provider]["models"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    listed = {row["id"] for row in rustvy.available()}
    return bool(listed) and listed != configured


def _rebuild_config() -> None:
    from . import opencode_setup
    rows = None
    backup_rows = None
    try:
        rows = rustvy.available() or None
    except HTTPException:
        rows = None
    if backup_agent.key_path().exists():
        try:
            ids = backup_agent.available_models()
            backup_rows = backup_agent.catalog(ids) if ids else None
        except HTTPException:
            backup_rows = None
    opencode_setup.write(rows, backup_rows=backup_rows)


def sync_provider(provider: str = PROVIDER) -> bool:
    store = backup_agent if provider == "backup" else rustvy
    key = store.transport_key()
    configured = _configured_url(provider)
    try:
        settings = provider_settings(provider)
    except HTTPException:
        settings = None
    if settings is None or settings["base_url"] != configured or _models_changed(provider):
        _rebuild_config()
        if ready():
            request("POST", "/api/location/reload", timeout=60)
        return True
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


def create_session(title: str, directory: str, model: str, effort: str | None, uid: str, chat_id: str,
                   provider: str = PROVIDER) -> dict:
    payload = {
        "title": title,
        "location": {"directory": directory},
        "model": model_ref(model, effort, provider=provider),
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


def switch_model(sid: str, model: str, effort: str | None, provider: str = PROVIDER) -> None:
    request("POST", f"/api/session/{sid}/model", {"model": model_ref(model, effort, provider=provider)})


def compact(sid: str) -> dict:
    return request("POST", f"/api/session/{sid}/compact", {"delivery": "steer"})


def inbox(sid: str) -> list[dict]:
    return request("GET", f"/api/session/{sid}/inbox") or []
