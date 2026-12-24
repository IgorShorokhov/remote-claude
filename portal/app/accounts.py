"""Access management for the owner (decision 229): which emails may sign in, and which sections each account may use.

Two levels, kept apart on purpose:
- Sign-in (the emails oauth2-proxy lets through, their role and account id) lives in /etc/agent-system and only the root helper
  agent-apply-roles changes it. The portal cannot write there (its service is sandboxed), so it leaves one request in its own state
  folder; the root path unit from infra/59-access-bridge.sh hands it to the helper and allows only "add one member" or "remove one member".
- Sections are the portal's own: a list of sections closed for an account, checked for every request by the auth middleware.
The owner always has everything; sections that run commands as the server's user stay owner-only and cannot be granted.
"""
import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import config, features, users

EMAIL = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}")
BRIDGE = Path(os.environ.get("PORTAL_ACCESS_BRIDGE", "/usr/local/sbin/agent-access-apply"))
REQUEST_MAX = 64 * 1024
LOG_KEEP = 300
EDUCATION_GATE = "/api/access/gate/education"
EDUCATION_ROLES = ("student", "teacher")

# id, title, what it gives, menu tabs, API prefixes it guards
SECTIONS = (
    ("code", "Claude Code", "Chats with Claude Code, files, voice input", ("code",),
     ("/api/chats", "/api/sessions", "/api/models", "/api/uploads", "/api/dirs", "/api/history", "/api/usage", "/api/term", "/api/speech")),
    ("skills", "Skills", "Reads the shared skills", ("skills",), ("/api/skills",)),
    ("instructions", "Instructions", "Own system instructions for Claude", ("instructions",), ("/api/personal/instructions",)),
    ("memory", "Memory", "What Claude remembers about the account", ("memory",), ("/api/personal/memory",)),
    ("devices", "Computers", "Connects own computer and Chrome to Claude", ("devices",), ("/api/devices",)),
    ("rustvy", "Rustvy · OpenCode", "Both chat engines through the paid API, on the owner's Rustvy key", ("rustvy", "rustvy-opencode"), ("/api/rustvy", "/api/rustvy-opencode")),
    ("vpn", "VPN", "The server's VPN for Happ: subscription and setup steps", ("vpn",), ("/api/vpn",)),
    ("education", "Education", "Student and teacher portal at /education", (), (EDUCATION_GATE,)),
    ("backup", "API Agent", "Backup API agent chats and commands", ("backup",), ("/api/backup", "/api/backup-opencode")),
    ("console", "Console", "Terminal shell sessions on the server", (), ("/api/consoles",)),
)
DEFAULT_CLOSED = frozenset({"backup", "console"})
OWNER_ONLY = (
    ("ubuntu", "VPS screen", "the server's desktop with its Chrome, and a shell"),
    ("access", "Access", "this page"),
)
GRANTABLE = tuple(s[0] for s in SECTIONS)
TAB_SECTION = {tab: s[0] for s in SECTIONS for tab in s[3]}
_lock = threading.RLock()
_cache = {"stamp": None, "off": {}}
_edu_cache = {"stamp": None, "accounts": {}}


def folder() -> Path:
    path = config.HOME / ".local" / "state" / "agent-portal" / "access"
    missing = []
    probe = path
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    for part in reversed(missing):
        part.mkdir(exist_ok=True)
        os.chmod(part, 0o700)  # the service's umask 0117 would leave a new folder without the x bit
    return path


def owner() -> str:
    return users.OWNER_EMAIL


def member_id(email: str) -> str:
    """The account id a new member gets; infra/access_bridge.py checks the same formula."""
    return "u-" + hashlib.sha256(email.encode()).hexdigest()[:20]


def write_json(path: Path, data) -> None:
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default



def _default_edu_name(email: str, is_owner: bool) -> str:
    if is_owner:
        return "Преподаватель"
    local = (email.split("@", 1)[0] or "Ученик").replace(".", " ").replace("_", " ").replace("-", " ").strip()
    return " ".join(w.capitalize() for w in local.split())[:80] or "Ученик"


def education_profiles() -> dict[str, dict[str, str]]:
    """{email: {role, name}}; re-read only when education.json changes."""
    path = folder() / "education.json"
    try:
        info = path.stat()
        stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
    except OSError:
        _edu_cache["stamp"], _edu_cache["accounts"] = None, {}
        return {}
    if stamp != _edu_cache["stamp"]:
        data = read_json(path, {})
        raw = data.get("accounts") if isinstance(data, dict) else None
        out: dict[str, dict[str, str]] = {}
        for e, v in (raw if isinstance(raw, dict) else {}).items():
            if not isinstance(e, str) or not isinstance(v, dict):
                continue
            role = v.get("role") if v.get("role") in EDUCATION_ROLES else "student"
            name = str(v.get("name") or "").strip()[:80]
            out[e.strip().lower()] = {"role": role, "name": name}
        _edu_cache["accounts"] = out
        _edu_cache["stamp"] = stamp
    return _edu_cache["accounts"]


def education_profile(email: str) -> dict[str, str]:
    normalized = email.strip().lower()
    is_owner = normalized == owner()
    stored = education_profiles().get(normalized, {})
    role = "teacher" if is_owner else (stored.get("role") if stored.get("role") in EDUCATION_ROLES else "student")
    name = stored.get("name") or _default_edu_name(normalized, is_owner)
    return {"role": role, "name": name}


def education_only(email: str) -> bool:
    """True when the non-owner account can access Education and no other active portal section."""
    normalized = email.strip().lower()
    if normalized == owner() or not features.on("education"):
        return False
    off = closed_for(normalized)
    if "education" in off:
        return False
    other = [s for s in GRANTABLE if s != "education" and (s == "code" or features.on(s))]
    return bool(other) and all(s in off for s in other)


def _overrides() -> dict[str, tuple[set[str], set[str]]]:
    """{email: (off_set, on_set)}; re-read only when sections.json changes."""
    path = folder() / "sections.json"
    try:
        info = path.stat()
        stamp = (str(path), info.st_mtime_ns, info.st_size, info.st_ino)
    except OSError:
        _cache["stamp"], _cache["off"] = None, {}
        return {}
    if stamp != _cache["stamp"]:
        data = read_json(path, {})
        accounts = data.get("accounts") if isinstance(data, dict) else None
        parsed: dict[str, tuple[set[str], set[str]]] = {}
        for e, v in (accounts if isinstance(accounts, dict) else {}).items():
            if not isinstance(v, dict):
                continue
            off_set = {s for s in v.get("off", []) if s in GRANTABLE}
            on_set = {s for s in v.get("on", []) if s in GRANTABLE}
            parsed[e] = (off_set, on_set)
        _cache["off"] = parsed
        _cache["stamp"] = stamp
    return _cache["off"]


def default_closed() -> set[str]:
    from . import policy
    sections = policy.saved_default_sections()
    if sections is None:
        return set(DEFAULT_CLOSED)
    return {sid for sid in GRANTABLE if not sections.get(sid, sid not in DEFAULT_CLOSED)}


def section_overrides(email: str) -> dict[str, bool]:
    normalized = email.strip().lower()
    if normalized == owner():
        return {}
    base = default_closed()
    off_set, on_set = _overrides().get(normalized, (set(), set()))
    out = {sid: False for sid in sorted(off_set) if sid not in base}
    for sid in sorted(on_set):
        if sid in base:
            out[sid] = True
    return out


def store_sections(email: str, wanted: dict[str, bool]) -> set[str]:
    unknown = [s for s in wanted if s not in GRANTABLE]
    if unknown:
        raise HTTPException(400, f"Section {unknown[0]} cannot be granted")
    normalized = email.strip().lower()
    base = default_closed()
    with _lock:
        path = folder() / "sections.json"
        data = read_json(path, {})
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
            data = {"accounts": {}}
        cur = data["accounts"].get(normalized, {})
        off = set(cur.get("off", [])) if isinstance(cur, dict) else set()
        on = set(cur.get("on", [])) if isinstance(cur, dict) else set()
        for sid, enabled in wanted.items():
            if sid in base:
                (on.add if enabled else on.discard)(sid)
                off.discard(sid)
            else:
                (off.discard if enabled else off.add)(sid)
                on.discard(sid)
        if off or on:
            data["accounts"][normalized] = {"off": sorted(off), "on": sorted(on)}
        else:
            data["accounts"].pop(normalized, None)
        write_json(path, data)
        _cache["stamp"] = None
        return (base - on) | off


def reset_sections(email: str) -> bool:
    normalized = email.strip().lower()
    with _lock:
        path = folder() / "sections.json"
        data = read_json(path, {})
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
            return False
        if data["accounts"].pop(normalized, None) is None:
            return False
        write_json(path, data)
        _cache["stamp"] = None
        return True


def closed_for(email: str) -> set[str]:
    normalized = email.strip().lower()
    if normalized == owner():
        return set()
    off_set, on_set = _overrides().get(normalized, (set(), set()))
    return (default_closed() - on_set) | off_set


def closed() -> dict[str, list[str]]:
    return {e: sorted(closed_for(e)) for e in _overrides()}


def section_of(path: str) -> str | None:
    if path in ("/api/usage/stats", "/api/usage/series"):  # the spending statistics are everyone's, whatever else is closed (decision 249)
        return None
    for sid, _, _, _, prefixes in SECTIONS:
        if any(path == p or path.startswith(p + "/") for p in prefixes):
            return sid
    return None


def section_denied(email: str, sid: str) -> bool:
    if email.strip().lower() == owner():
        return False
    return sid in closed_for(email)


def denied(email: str, path: str) -> bool:
    """True when the request belongs to a section closed for this account; the owner is never closed out."""
    if email.strip().lower() == owner():
        return False
    sid = section_of(path)
    return sid is not None and sid in closed_for(email)


def allowed_tabs(email: str, tabs: list[str]) -> list[str]:
    if email.strip().lower() == owner():
        return tabs
    off = closed_for(email)
    return [t for t in tabs if TAB_SECTION.get(t) not in off]


def note(by: str, email: str, what: str) -> None:
    with open(folder() / "log.jsonl", "a") as stream:
        stream.write(json.dumps({"at": int(time.time()), "by": by, "email": email, "what": what}, ensure_ascii=False) + "\n")


def journal(limit: int = 60) -> list[dict]:
    try:
        lines = (folder() / "log.jsonl").read_text().splitlines()[-LOG_KEEP:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out[:limit]


def roster(path: Path) -> list[list[str]]:
    """Rows of roles.txt as the root helper writes them: email, role, optional account id."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise HTTPException(503, "The list of accounts cannot be read") from None
    rows = []
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) in (2, 3) and not parts[0].startswith("#"):
            rows.append([parts[0].lower(), parts[1].lower()] + [p.lower() for p in parts[2:]])
    return rows


def pending() -> dict | None:
    """The sign-in change waiting for the root bridge (it deletes the request once it has answered)."""
    request = read_json(folder() / "request.json", None)
    result = read_json(folder() / "result.json", None)
    if not isinstance(request, dict) or (isinstance(result, dict) and result.get("id") == request.get("id")):
        return None
    return request


class Sections(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sections: dict[str, bool]


class Switches(BaseModel):
    model_config = ConfigDict(extra="forbid")
    switches: dict[str, bool]


class EducationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["student", "teacher"] | None = None
    name: str | None = Field(default=None, max_length=80)


class NewAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)
    sections: dict[str, bool] = Field(default_factory=dict)
    education: EducationUpdate | None = None


class Confirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: str = Field(max_length=254)


def build_router(roles) -> APIRouter:
    router = APIRouter(prefix="/api/access")

    def actor(request: Request) -> str:
        return request.scope["portal"]["email"]

    def entry(email, role, account, off, change):
        is_owner = email == owner()
        return {"email": email, "role": role, "account": account, "owner": is_owner, "pending": change,
                "sections": {s: is_owner or s not in off for s in GRANTABLE},
                "education": education_profile(email),
                "education_only": education_only(email)}

    def view():
        rows = roster(roles.path)
        waiting = pending()
        change = waiting.get("change") if waiting else None
        accounts = [entry(r[0], r[1], r[2] if len(r) > 2 else None, closed_for(r[0]),
                          change if change and change.get("email") == r[0] else None) for r in rows]
        if change and change.get("kind") == "add" and all(a["email"] != change.get("email") for a in accounts):
            accounts.append(entry(change["email"], "user", None, closed_for(change["email"]), change))
        accounts.sort(key=lambda a: (not a["owner"], a["email"]))
        base_closed = default_closed()
        return {"accounts": accounts,
                "sections": [{"id": s[0], "title": s[1], "about": s[2], "default_open": s[0] not in base_closed} for s in SECTIONS if s[0] == "code" or features.on(s[0])],
                "switches": [{"id": s[0], "title": s[1], "about": s[2], "on": s[0] not in features.switched_off()}
                             for name in features.SWITCHABLE for s in SECTIONS if s[0] == name and name in features.installed()],
                "owner_only": [{"id": s[0], "title": s[1], "about": s[2]} for s in OWNER_ONLY if features.on(s[0])],
                "bridge": {"installed": BRIDGE.exists(), "pending": waiting, "result": read_json(folder() / "result.json", None)},
                "log": journal()}

    def submit(by: str, kind: str, email: str, rows: list[list[str]]) -> dict:
        if pending():
            raise HTTPException(409, "Another sign-in change is still being applied. Wait for it or cancel it")
        text = "".join(" ".join(r) + "\n" for r in rows)
        if len(text) > REQUEST_MAX:
            raise HTTPException(413, "The list of accounts is too long")
        request = {"id": uuid.uuid4().hex, "roles": text, "by": by, "at": int(time.time()), "change": {"kind": kind, "email": email}}
        write_json(folder() / "request.json", request)
        return request

    def describe(wanted: dict[str, bool]) -> str:
        titles = {s[0]: s[1] for s in SECTIONS}
        opened = [titles[s] for s, v in wanted.items() if v]
        shut = [titles[s] for s, v in wanted.items() if not v]
        return "; ".join(x for x in (("opened " + ", ".join(opened)) if opened else "", ("closed " + ", ".join(shut)) if shut else "") if x)

    @router.get("")
    def overview():
        return view()

    def store_education(email: str, role: str | None, name: str | None) -> dict[str, str]:
        data = read_json(folder() / "education.json", {})
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
            data = {"accounts": {}}
        cur = data["accounts"].get(email, {})
        cur_role = "teacher" if email == owner() else (cur.get("role") if cur.get("role") in EDUCATION_ROLES else "student")
        next_role = cur_role if role is None else ("teacher" if email == owner() else role)
        next_name = (cur.get("name") or "") if name is None else name.strip()[:80]
        data["accounts"][email] = {"role": next_role, "name": next_name}
        write_json(folder() / "education.json", data)
        _edu_cache["stamp"] = None
        return education_profile(email)

    @router.get("/gate/education", status_code=204)
    def education_gate(request: Request):
        email = actor(request)
        prof = education_profile(email)
        return Response(
            status_code=204,
            headers={
                "X-Education-Email": email,
                "X-Education-Role": prof["role"],
                "X-Education-Name": quote(prof["name"], safe=""),
            },
        )

    @router.put("/switches")
    def change_switches(body: Switches, request: Request):
        unknown = [s for s in body.switches if s not in features.SWITCHABLE or s not in features.installed()]
        if unknown:
            raise HTTPException(400, f"Section {unknown[0]} has no switch")
        with _lock:
            off = set(features.switched_off())
            for name, wanted in body.switches.items():
                (off.discard if wanted else off.add)(name)
            folder()
            write_json(features.switches_file(), {"off": sorted(off)})
        titles = {s[0]: s[1] for s in SECTIONS}
        for name, wanted in body.switches.items():
            note(actor(request), "everyone", f"{'switched on' if wanted else 'switched off'} {titles[name]}")
        return view()

    @router.put("/{email}/education")
    def change_education(email: str, body: EducationUpdate, request: Request):
        email = email.strip().lower()
        if email == owner() and body.role == "student":
            raise HTTPException(409, "The owner always has teacher access in Education")
        if body.role is None and body.name is None:
            raise HTTPException(400, "Nothing to change")
        with _lock:
            waiting = pending()
            known = [r[0] for r in roster(roles.path)]
            if email not in known and not (waiting and waiting["change"]["email"] == email):
                raise HTTPException(404, "No such account")
            prof = store_education(email, body.role, body.name)
            parts = []
            if body.role is not None:
                parts.append(f"education role {prof['role']}")
            if body.name is not None:
                parts.append(f"education name {prof['name']}")
            note(actor(request), email, "; ".join(parts))
        return {"email": email, "education": prof}

    @router.put("/{email}/sections")
    def change_sections(email: str, body: Sections, request: Request):
        email = email.strip().lower()
        if email == owner():
            raise HTTPException(409, "The owner always has every section")
        if not body.sections:
            raise HTTPException(400, "Nothing to change")
        with _lock:
            waiting = pending()
            known = [r[0] for r in roster(roles.path)]
            if email not in known and not (waiting and waiting["change"]["email"] == email):
                raise HTTPException(404, "No such account")
            off = store_sections(email, body.sections)
            note(actor(request), email, describe(body.sections))
        return {"email": email, "sections": {s: s not in off for s in GRANTABLE}}

    @router.post("/accounts", status_code=202)
    def add_account(body: NewAccount, request: Request):
        email = body.email.strip().lower()
        if not EMAIL.fullmatch(email):
            raise HTTPException(400, "This does not look like an email address")
        with _lock:
            rows = roster(roles.path)
            if email in [r[0] for r in rows]:
                raise HTTPException(409, "This email can already sign in")
            ids = {r[2] for r in rows if len(r) > 2}
            if member_id(email) in ids:
                raise HTTPException(409, "This account id is already taken")
            request_ = submit(actor(request), "add", email, rows + [[email, "user", member_id(email)]])
            base_closed = default_closed()
            store_sections(email, {s: body.sections.get(s, s not in base_closed) for s in GRANTABLE})
            if body.education is not None and (body.education.role is not None or body.education.name is not None):
                store_education(email, body.education.role, body.education.name)
            shut = [s for s in GRANTABLE if not body.sections.get(s, s not in base_closed)]
            note(actor(request), email, "sign-in requested" + (" without " + ", ".join(shut) if shut else " with every section"))
        return {"request": request_["id"]}

    @router.delete("/accounts/{email}", status_code=202)
    def remove_account(email: str, body: Confirm, request: Request):
        email = email.strip().lower()
        if email == owner():
            raise HTTPException(409, "The owner cannot be removed")
        if body.confirm.strip().lower() != email:
            raise HTTPException(409, "Type the email to confirm")
        with _lock:
            rows = roster(roles.path)
            if email not in [r[0] for r in rows]:
                raise HTTPException(404, "No such account")
            request_ = submit(actor(request), "remove", email, [r for r in rows if r[0] != email])
            note(actor(request), email, "removal of sign-in requested")
        return {"request": request_["id"]}

    @router.delete("/request")
    def cancel(request: Request):
        """Drop a request the root bridge has not picked up, for example while it is not installed yet."""
        with _lock:
            waiting = pending()
            if not waiting:
                return {"cancelled": False}
            (folder() / "request.json").unlink(missing_ok=True)
            email = waiting["change"]["email"]
            if waiting["change"]["kind"] == "add" and email not in [r[0] for r in roster(roles.path)]:
                reset_sections(email)
                from . import policy
                policy.remove_user_override(email)
                edu = read_json(folder() / "education.json", {})
                if isinstance(edu, dict) and isinstance(edu.get("accounts"), dict) and edu["accounts"].pop(email, None) is not None:
                    write_json(folder() / "education.json", edu)
                    _edu_cache["stamp"] = None
            note(actor(request), email, "pending sign-in change cancelled")
        return {"cancelled": True}

    return router
