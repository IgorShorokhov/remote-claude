"""Sections a server offers (PORTAL_FEATURES). The owner's server runs all of them; the install kit for other servers turns some off.

A section that is off disappears from every account's menu and its API answers 403. Code Web is always on.
The owner can also switch a section off for everyone at once on the Access page; that list is kept in switches.json.
"""
import json
from pathlib import Path

from . import config

ALL = ("console", "backup", "skills", "instructions", "memory", "devices", "vpn", "ubuntu", "access", "voice", "rustvy", "education")
PREFIXES = {
    "console": ("/api/consoles",),
    "backup": ("/api/backup", "/api/backup-opencode"),
    "rustvy": ("/api/rustvy", "/api/rustvy-opencode"),
    "skills": ("/api/skills",),
    "instructions": ("/api/personal/instructions",),
    "memory": ("/api/personal/memory",),
    "devices": ("/api/devices",),
    "vpn": ("/api/vpn",),
    "ubuntu": ("/api/ubuntu",),
    "access": ("/api/access",),
    "voice": ("/api/speech",),
    "education": ("/api/access/gate/education",),
}


SWITCHABLE = ("rustvy", "backup", "skills", "instructions", "memory", "devices", "vpn", "education", "console")
_cache = {"stamp": None, "off": frozenset()}


def switches_file() -> Path:
    return config.HOME / ".local" / "state" / "agent-portal" / "access" / "switches.json"


def switched_off() -> frozenset[str]:
    path = switches_file()
    try:
        info = path.stat()
    except OSError:
        return frozenset()
    stamp = (str(path), info.st_mtime_ns, info.st_size, info.st_ino)
    if stamp != _cache["stamp"]:
        try:
            names = json.loads(path.read_text()).get("off", [])
        except (OSError, ValueError, AttributeError):
            names = []
        _cache["off"] = frozenset(n for n in names if n in SWITCHABLE) if isinstance(names, list) else frozenset()
        _cache["stamp"] = stamp
    return _cache["off"]


def installed() -> frozenset[str]:
    raw = (config.FEATURES or "all").strip().lower()
    if raw == "all":
        return frozenset(ALL)
    return frozenset(x.strip() for x in raw.split(",") if x.strip() in ALL)


def enabled() -> frozenset[str]:
    return installed() - switched_off()


def on(name: str) -> bool:
    return name in enabled()


def blocked(path: str) -> bool:
    live = enabled()
    gate = path.startswith("/api/access/gate/")  # asked by the web server for a section, not part of the Access page
    return any(name not in live and not (gate and name == "access") and any(path == p or path.startswith(p + "/") for p in paths)
               for name, paths in PREFIXES.items())


def tabs(ids: list[str]) -> list[str]:
    live = enabled()
    return [t for t in ids if t not in ALL or t in live]
