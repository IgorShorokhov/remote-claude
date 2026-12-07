"""VPN section (decision 244): the Happ subscription of the server's VPN for every account, and the owner's WARP switch.

Tailscale is gone from the section: it is blocked in Russia. The VPN is Xray on the portal's own server: Reality entries plus two TLS entries behind the site (Hysteria2 was removed).
- The subscription address is written by the VPN script (vpn-play2go sub) to SUBSCRIPTION, readable by the agent-portal group;
  the master copy next to the keys stays root's. Without the file the section says the VPN is not set up on this server.
- The WARP switch sends the VPN clients' traffic out through Cloudflare WARP instead of the server's own address. The portal runs with
  NoNewPrivileges, so it cannot sudo: it writes one word (on|off|status) to REQUEST, a root path unit (vpn-play2go portal-request)
  applies it and publishes STATUS. Only the owner sees the switch and its journal; other accounts get the subscription and the steps.
"""
import asyncio
import json
import os
import time
import uuid
from pathlib import Path

from . import config

SUBSCRIPTION = Path(os.environ.get("PORTAL_VPN_SUBSCRIPTION", "/etc/agent-system/vpn-subscription.url"))
STATUS = Path(os.environ.get("PORTAL_VPN_STATUS", "/run/agent-status/vpn/vpn.json"))
REQUEST = Path(os.environ.get("PORTAL_VPN_REQUEST", str(config.HOME / ".local" / "state" / "agent-portal" / "vpn-request")))
JOURNAL = Path(os.environ.get("PORTAL_VPN_JOURNAL", str(config.HOME / ".local" / "state" / "agent-portal" / "vpn-journal.jsonl")))
SERVERS = (
    {"name": "VPS-XHTTP-Reality", "about": "основной: VLESS через TCP 443, начни с него"},
    {"name": "VPS-Vision-Reality", "about": "запасной: VLESS Vision на порту 2053, самый простой и понятный для любых приложений"},
    {"name": "VPS-XHTTP-TLS", "about": "запасной: обычный HTTPS к сайту портала по настоящему сертификату, порт 443"},
    {"name": "VPS-WS-TLS", "about": "запасной: WebSocket через HTTPS к сайту, подойдёт почти любому приложению"},
)
HAPP = "https://www.happ.su/"
ACTIONS = ("on", "off")
CONFIRM = "route-vpn"
STALE_SECONDS = 180
WAIT_SECONDS = 25.0
POLL = 0.5
JOURNAL_SHOW = 20
JOURNAL_TAIL = 65536
NO_HELPER = "WARP switch status unavailable (run vpn-play2go portal on the server)"

_switch = asyncio.Lock()


class VpnError(Exception):
    def __init__(self, status, detail):
        self.status = status
        self.detail = detail


def subscription() -> str | None:
    try:
        url = SUBSCRIPTION.read_text().strip()
    except OSError:
        return None
    return url if url.startswith("https://") and "\n" not in url and len(url) < 512 else None


def read_status():
    try:
        data = json.loads(STATUS.read_bytes()[:262144])
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _switch_view(sw):
    if not isinstance(sw, dict) or sw.get("saved") not in ACTIONS:
        return None
    return {"saved": sw["saved"], "warp_ok": sw.get("warp_proxy_ok") is True, "warp_ip": str(sw.get("warp_ip") or "")[:64]}


def snapshot(owner: bool, now=None):
    url = subscription()
    out = {"ready": url is not None, "subscription": url, "servers": list(SERVERS), "happ": HAPP, "owner": owner}
    if not owner:
        return out
    now = time.time() if now is None else now
    out.update({"switch": None, "checked": None, "errors": [], "journal": read_journal()})
    data = read_status()
    if data is None:
        out["errors"].append(NO_HELPER)
        return out
    checked = data.get("checked")
    out["checked"] = checked if isinstance(checked, int) else None
    if out["checked"] is None or now - out["checked"] > STALE_SECONDS:
        out["errors"].append("WARP switch status is stale (vpn-portal-status.timer not running?)")
    out["switch"] = _switch_view(data.get("switch"))
    if out["switch"] is None:
        out["errors"].append(NO_HELPER)
    return out


def request(action):
    if action not in ACTIONS + ("status",):
        raise VpnError(400, "bad action")
    REQUEST.parent.mkdir(parents=True, exist_ok=True)
    tmp = REQUEST.with_name(f"{REQUEST.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(action + "\n", encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, REQUEST)
    finally:
        tmp.unlink(missing_ok=True)


def write_journal(email, action, result):
    JOURNAL.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"ts": int(time.time()), "email": email, "action": action, "result": result})
    with open(JOURNAL, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def read_journal(limit=JOURNAL_SHOW):
    try:
        with open(JOURNAL, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - JOURNAL_TAIL))
            lines = f.read().decode("utf-8", "replace").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append({k: item.get(k) for k in ("ts", "email", "action", "result")})
    return out


async def switch(email, action, wait=None):
    if action not in ACTIONS:
        raise VpnError(400, "action must be on or off")
    wait = WAIT_SECONDS if wait is None else wait
    async with _switch:
        if REQUEST.exists():
            raise VpnError(409, "another VPN request is pending")
        start = int(time.time())
        request(action)
        result = "no answer from the server helper (request still pending)"
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL)
            last = (read_status() or {}).get("last")
            if isinstance(last, dict) and last.get("action") == action and isinstance(last.get("ts"), int) and last["ts"] >= start:
                result = str(last.get("result") or "unknown")[:200]
                break
        write_journal(email, action, result)
    return {"result": result, **await asyncio.to_thread(snapshot, True)}


def build_router():
    from fastapi import APIRouter, HTTPException, Request
    from pydantic import BaseModel, ConfigDict

    class SwitchIn(BaseModel):
        model_config = ConfigDict(extra="forbid")
        action: str
        confirm: str

    def owner_only(request: Request):
        if request.scope["portal"]["role"] != "admin":
            raise HTTPException(403, "forbidden")

    r = APIRouter()

    @r.get("/api/vpn")
    async def vpn_info(request: Request):
        return await asyncio.to_thread(snapshot, request.scope["portal"]["role"] == "admin")

    @r.post("/api/vpn/refresh")
    async def vpn_refresh(request: Request):
        owner_only(request)
        # Under the same lock as a switch: a status request written between its check and its write would replace "on" or "off".
        async with _switch:
            if not REQUEST.exists():
                await asyncio.to_thread(request_status)
        return {"ok": True}

    @r.post("/api/vpn/warp")
    async def vpn_switch(body: SwitchIn, request: Request):
        owner_only(request)
        if body.confirm != CONFIRM:
            raise HTTPException(400, "confirmation required")
        try:
            return await switch(request.scope["portal"]["email"], body.action)
        except VpnError as e:
            raise HTTPException(e.status, e.detail)

    return r


def request_status():
    request("status")
