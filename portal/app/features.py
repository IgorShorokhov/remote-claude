"""Sections a server offers (PORTAL_FEATURES). The owner's server runs all of them; the install kit for other servers turns some off.

A section that is off disappears from every account's menu and its API answers 403. Code Web and its chat history are always on.
"""
from . import config

ALL = ("antigravity", "chat", "browser", "console", "backup", "prompts", "skills", "instructions", "memory", "devices", "pc", "sync", "vpn", "ubuntu", "access", "voice", "rustvy", "education")
PREFIXES = {
    "antigravity": ("/api/access/gate/antigravity",),
    "browser": ("/api/access/gate/browser",),
    "console": ("/api/consoles",),
    "backup": ("/api/backup", "/api/backup-opencode"),
    "rustvy": ("/api/rustvy", "/api/rustvy-opencode"),
    "prompts": ("/api/prompts",),
    "skills": ("/api/skills",),
    "instructions": ("/api/personal/instructions",),
    "memory": ("/api/personal/memory",),
    "devices": ("/api/devices",),
    "pc": ("/api/pc",),
    "sync": ("/api/sync",),
    "vpn": ("/api/vpn",),
    "ubuntu": ("/api/ubuntu",),
    "access": ("/api/access",),
    "voice": ("/api/speech",),
    "education": ("/api/access/gate/education",),
}


def enabled() -> frozenset[str]:
    raw = (config.FEATURES or "all").strip().lower()
    if raw == "all":
        return frozenset(ALL)
    return frozenset(x.strip() for x in raw.split(",") if x.strip() in ALL)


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
