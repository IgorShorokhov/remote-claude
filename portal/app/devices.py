"""The computers and browsers a person has connected to the portal: the list, disconnecting one, and the files that install them.

Everything here is about the signed-in account only. A device is a token of kind "browser" (Chrome extension) or "pc" (computer agent) made by
the device-code sign-in in ext.py; the hub in browser_bridge.py knows which of them are connected right now.
"""
import base64
import hashlib
import io
import json
import re
import tarfile
import time
import zipfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response

from . import browser_bridge, config, ext

AGENT_DIR = Path(__file__).with_name("pc_agent")
DIST_DIR = Path(__file__).with_name("downloads")
APP_SOURCES = Path(__file__).with_name("mac_app")
WIN_APP_SOURCES = Path(__file__).with_name("win_app")
EXTENSION_ZIP = DIST_DIR / "claude-browser-bridge.zip"
EXTENSION_ZIP_FIREFOX = DIST_DIR / "claude-browser-bridge-firefox.zip"
TID_RE = re.compile(r"[0-9a-f]{8}")
LISTED = (*browser_bridge.KINDS, "app")
NAMED = re.compile(r"(Mac app|Darwin|Mac|Windows app|Windows)\s+(.+)", re.S)


def computer(row: dict) -> tuple[str, str] | None:
    """The computer a label speaks of: the app and the agent inside it write its name differently (spaces, dashes, ".local")."""
    match = NAMED.fullmatch(row["label"])
    if match is None:
        return None
    name = re.sub(r"[\W_]+", "", match.group(2).lower().removesuffix(".local"))
    return ("windows" if match.group(1).startswith("Windows") else "mac", name) if name else None


def one_per_computer(rows: list[dict]) -> list[dict]:
    """The app holds two keys, one for its window and one for the agent inside it: for the person that is one device.

    Two computers of one name stay apart: nothing says which app belongs to which agent.
    """
    found: dict[tuple, dict[str, list]] = {}
    for row in rows:
        if row["kind"] in ("app", "pc") and (key := computer(row)):
            found.setdefault(key, {"app": [], "pc": []})[row["kind"]].append(row)
    joined = set()
    for pair in found.values():
        if len(pair["app"]) == len(pair["pc"]) == 1:
            app, pc = pair["app"][0], pair["pc"][0]
            pc.update(app=app["id"], label=NAMED.fullmatch(app["label"]).group(2), used=max(app["used"] or 0, pc["used"] or 0))
            joined.add(app["id"])
    return [row for row in rows if row["id"] not in joined]


def apps_dir() -> Path:
    """Apps built for this installation (android/build.sh); they carry its address and signature, so they are not in git."""
    return config.HOME / ".local" / "state" / "agent-portal" / "apps"


def apk() -> Path:
    return apps_dir() / "RemoteClaude.apk"


def notice_file() -> Path:
    return ext.directory() / "devices-notice.json"


def removed_notice(email: str) -> list:
    """Connections the owner's server move removed (written once by the admin); shown on the Computers tab until dismissed."""
    try:
        data = json.loads(notice_file().read_text())
    except (OSError, ValueError):
        return []
    rows = data.get(email) if isinstance(data, dict) else None
    return [str(x)[:80] for x in rows][:20] if isinstance(rows, list) else []


def agent_source() -> bytes:
    return (AGENT_DIR / "portal_agent.py").read_bytes()


def agent_version() -> str:
    match = re.search(rb'^VERSION = "([0-9.]+)"', agent_source(), re.M)
    return match.group(1).decode() if match else ""


def portal_origin(request: Request | None = None) -> str:
    if config.PORTAL_HOST:
        return ext.public_origin(request.headers.get("host") if request is not None else None)
    return str(request.base_url).rstrip("/") if request is not None else ""


EXTENSION_DEFAULT = re.compile(r'(\n\s*portal: )"https://[^"]*"')


def extension_zip(portal: str, firefox: bool = False) -> bytes:
    """The browser extension (Chrome, or Firefox with firefox=True) with this portal as its default address (the zip in git carries the owner's)."""
    source = zipfile.ZipFile(io.BytesIO((EXTENSION_ZIP_FIREFOX if firefox else EXTENSION_ZIP).read_bytes()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dest:
        for item in source.infolist():
            data = source.read(item)
            if portal and item.filename.endswith("lib/store.js"):
                text = data.decode("utf-8")
                text = EXTENSION_DEFAULT.sub(lambda m: m.group(1) + json.dumps(portal), text, count=1)
                data = text.encode("utf-8")
            dest.writestr(item, data)
    return out.getvalue()


def render(template: str, portal: str) -> str:
    """The installer text for one portal: the agent, its address and the pinned Python build are written into it."""
    python = json.loads((AGENT_DIR / "python-embed.json").read_text())
    text = (AGENT_DIR / template).read_text()
    values = {"@PORTAL@": portal, "@AGENT_B64@": base64.b64encode(agent_source()).decode(),
              "@PYTHON_AMD64_URL@": python["amd64"]["url"], "@PYTHON_AMD64_SHA@": python["amd64"]["sha256"],
              "@PYTHON_ARM64_URL@": python["arm64"]["url"], "@PYTHON_ARM64_SHA@": python["arm64"]["sha256"]}
    for key, value in values.items():
        text = text.replace(key, value)
    return text


MAC_FILES = ("main.swift", "Browser.swift", "Elements.swift", "build.sh")
WIN_FILES = ("Program.cs", "Browser.cs", "Elements.cs", "app.manifest", "app.config")


def app_build(what: str) -> str:
    """The build of the app this portal hands out: a fingerprint of everything that goes into it, so a changed source is always a new build."""
    parts = [APP_SOURCES / name for name in MAC_FILES] + [AGENT_DIR / "setup_mac.sh"] if what == "mac" else [WIN_APP_SOURCES / name for name in WIN_FILES] + [WIN_APP_SOURCES / "setup_windows.cmd"]
    total = hashlib.sha256(agent_source())
    for path in parts:
        total.update(path.name.encode() + b"\0" + path.read_bytes())
    return total.hexdigest()[:10]


def android_app() -> dict | None:
    """What android/build.sh wrote beside the package: the version number and name of the app it built."""
    if not apk().is_file():
        return None
    try:
        data = json.loads((apps_dir() / "android.json").read_text())
        return {"build": str(int(data["code"])), "name": str(data["name"])[:20]}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def windows_setup(portal: str) -> bytes:
    """A single-file installer that unpacks Remote Claude for Windows, fetches pinned Python and WebView2, compiles, and runs."""
    python = json.loads((AGENT_DIR / "python-embed.json").read_text())
    wv2 = json.loads((WIN_APP_SOURCES / "webview2.json").read_text())
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in WIN_FILES:
            archive.writestr(name, (WIN_APP_SOURCES / name).read_bytes())
        archive.writestr("portal_agent.py", agent_source())
        icon = config.STATIC_DIR / "app" / "icon-512.png"
        if icon.is_file():
            archive.writestr("icon.png", icon.read_bytes())
    text = (WIN_APP_SOURCES / "setup_windows.cmd").read_text()
    others = " ".join(f"https://{host}" for host in ext.public_hosts() if f"https://{host}" != portal)
    values = {
        "@PORTAL@": portal,
        "@BUILD@": app_build("windows"),
        "@ALTERNATES@": others,
        "@FILES_B64@": base64.b64encode(packed.getvalue()).decode("ascii"),
        "@PYTHON_AMD64_URL@": python["amd64"]["url"],
        "@PYTHON_AMD64_SHA@": python["amd64"]["sha256"],
        "@PYTHON_ARM64_URL@": python["arm64"]["url"],
        "@PYTHON_ARM64_SHA@": python["arm64"]["sha256"],
        "@WEBVIEW2_URL@": wv2["url"],
        "@WEBVIEW2_SHA@": wv2["sha256"],
        "@WEBVIEW2_BOOT_URL@": wv2["bootstrapper_url"],
    }
    for key, value in values.items():
        text = text.replace(key, value)
    return text.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii")


def unix_setup(portal: str) -> bytes:
    return render("setup_unix.sh", portal).encode("ascii")


def mac_setup(portal: str) -> bytes:
    """A script that builds the Mac app on the Mac itself from the sources inside it: nothing to sign, any processor."""
    sources = {name: (APP_SOURCES / name).read_bytes() for name in MAC_FILES}
    sources["portal_agent.py"] = agent_source()
    icon = config.STATIC_DIR / "app" / "icon-512.png"
    if icon.is_file():
        sources["icon.png"] = icon.read_bytes()
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as archive:
        for name, data in sources.items():
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(data), 0o644
            archive.addfile(entry, io.BytesIO(data))
    text = (AGENT_DIR / "setup_mac.sh").read_text()
    others = " ".join(f"https://{host}" for host in ext.public_hosts() if f"https://{host}" != portal)
    return text.replace("@PORTAL@", portal).replace("@BUILD@", app_build("mac")).replace("@ALTERNATES@", others).replace("@FILES_B64@", base64.encodebytes(packed.getvalue()).decode().strip()).encode("ascii")


def attachment(body: bytes, name: str, kind: str = "application/octet-stream") -> Response:
    return Response(body, media_type=kind, headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store",
                                                    "X-Content-Type-Options": "nosniff"})


def build_router() -> APIRouter:
    r = APIRouter()

    @r.get("/.well-known/assetlinks.json")
    async def assetlinks():
        # Android reads this without signing in: it names the signature of the app that may show this site without an address bar.
        path = apps_dir() / "assetlinks.json"
        if not path.is_file():
            raise HTTPException(404, "no app is built")
        return Response(path.read_bytes(), media_type="application/json")

    @r.get("/api/devices")
    async def listing(request: Request):
        who = request.scope["portal"]
        live = {d.tid: d.public() for d in request.app.state.browser.mine(who["user"])}
        now = time.time()
        rows = []
        for tid, row in ext.tokens.load().items():
            if row.get("email") != who["email"] or row.get("kind") not in LISTED or row.get("expires", 0) <= now:
                continue
            item = {"id": tid, "kind": row["kind"], "label": row.get("label") or "", "created": row.get("created"), "used": row.get("used"),
                    "online": tid in live}
            if tid in live:
                item.update({k: live[tid].get(k) for k in ("os", "host", "version", "state", "connected_at")})
            rows.append(item)
        rows = one_per_computer(rows)
        rows.sort(key=lambda d: (not d["online"], d["kind"], d["label"].lower()))
        return {"devices": rows, "portal": portal_origin(request), "addresses": ext.public_hosts(), "agent_version": agent_version(), "extension": EXTENSION_ZIP.exists(), "android": apk().is_file(),
                "removed": removed_notice(who["email"])}

    @r.get("/api/devices/apps")
    async def apps():
        return {"mac": {"build": app_build("mac")}, "windows": {"build": app_build("windows")}, "android": android_app()}

    @r.post("/api/devices/apps/{what}/ticket")
    async def app_ticket(what: str, request: Request):
        """The app downloads its own new version by this ticket: /ext/enter?ticket=... answers with the file."""
        origin = portal_origin(request)
        if what == "mac":
            make = lambda: attachment(mac_setup(origin), "remote-claude-mac.sh", "text/x-shellscript")
        elif what == "windows":
            make = lambda: attachment(windows_setup(origin), "RemoteClaude-Setup.cmd")
        elif what == "android" and apk().is_file():
            make = lambda: attachment(apk().read_bytes(), "RemoteClaude.apk", "application/vnd.android.package-archive")
        else:
            raise HTTPException(404, "no such app")
        return {"ticket": ext.grants.file_ticket(make)}

    @r.delete("/api/devices/notice")
    async def dismiss_notice(request: Request):
        email = request.scope["portal"]["email"]
        try:
            data = json.loads(notice_file().read_text())
        except (OSError, ValueError):
            return {"ok": True}
        if isinstance(data, dict) and email in data:
            data.pop(email)
            ext.write_private(notice_file(), json.dumps(data).encode())
        return {"ok": True}

    @r.delete("/api/devices/{tid}")
    async def disconnect(tid: str, request: Request):
        who = request.scope["portal"]
        row = ext.tokens.row(tid) if TID_RE.fullmatch(tid) else None
        if row is None or row.get("email") != who["email"] or row.get("kind") not in LISTED:
            raise HTTPException(404, "no such device")
        ext.tokens.revoke(tid)
        request.app.state.browser.drop_token(tid)
        return {"revoked": True}

    @r.get("/api/devices/download/{what}")
    async def download(what: str, request: Request, via: str = ""):
        if via and via not in ext.public_hosts():
            raise HTTPException(400, "unknown portal address")
        origin = f"https://{via}" if via else portal_origin(request)
        if what == "windows":
            return attachment(windows_setup(origin), "RemoteClaude-Setup.cmd")
        if what == "unix":
            return attachment(unix_setup(origin), "claude-portal-setup.sh", "text/x-shellscript")
        if what == "mac":
            return attachment(mac_setup(origin), "remote-claude-mac.sh", "text/x-shellscript")
        if what == "agent":
            return attachment(agent_source(), "portal_agent.py", "text/x-python")
        if what == "android" and apk().is_file():
            return attachment(apk().read_bytes(), "RemoteClaude.apk", "application/vnd.android.package-archive")
        if what == "extension" and EXTENSION_ZIP.exists():
            return attachment(extension_zip(origin), "claude-browser-bridge.zip", "application/zip")
        if what == "extension-firefox" and EXTENSION_ZIP_FIREFOX.exists():
            return attachment(extension_zip(origin, firefox=True), "claude-browser-bridge-firefox.zip", "application/zip")
        raise HTTPException(404, "no such file")

    return r
