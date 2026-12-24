"""Requests to the owner (decision 349): a guest's agent asks for what only the owner may do, the owner allows or declines with one tap, and the
server does it by itself.

The agent sends a request with the tools of approvals_mcp.py. The files of a site are copied at that moment, so what the owner looked at is
what gets published. An allowed request becomes a job for the root helper (infra/approvals.py, a path unit watches the folder); its answer goes
back into the chat as a message of the portal, the agent reads it and tells the person.
"""
import asyncio
import contextlib
import html
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import accounts, agentctl, config, features, notify, personal, users
from .tasks import keep

log = logging.getLogger(__name__)
HELPER = Path(os.environ.get("PORTAL_APPROVALS_HELPER", "/usr/local/sbin/agent-approvals-apply"))
OUT = Path(os.environ.get("PORTAL_APPROVALS_OUT", "/var/lib/agent-sites"))
INSTALL = "sudo bash infra/64-approvals.sh"

NAME = re.compile(r"[a-z0-9][a-z0-9-]{1,38}[a-z0-9]")
PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]{1,60}")
SKIPPED = frozenset({"node_modules", "__pycache__", "venv", "env"})
KEYS = re.compile(r".*\.(?:pem|key|p12|pfx)|id_(?:rsa|ed25519|ecdsa).*", re.I)
MAX_FILES, MAX_BYTES = 4000, 200 * 1024 * 1024
MAX_WAITING, MAX_SITES = 5, 10
KEPT = 200
POLL = 0.5
AT_ONCE = 60.0  # an answer that needs no person is waited for inside the tool call
LONGEST = 2400.0
KINDS = {"site": "a site", "app": "an app", "packages": "programs on the server", "section": "a section of the portal", "other": "help"}
AUTO = ("site", "app", "packages")

_lock = threading.RLock()
_data: dict | None = None


class No(Exception):
    """Said to the agent (or shown on the page) as it is."""


def folder() -> Path:
    return config.HOME / ".local" / "state" / "agent-portal" / "approvals"


def _file() -> Path:
    return folder() / "requests.json"


def _load() -> dict:
    global _data
    if _data is None:
        found = accounts.read_json(_file(), {})
        found = found if isinstance(found, dict) else {}
        rows = found.get("requests")
        rules = found.get("rules")
        _data = {"requests": [r for r in rows if isinstance(r, dict) and r.get("id")] if isinstance(rows, list) else [],
                 "rules": rules if isinstance(rules, dict) else {}}
    return _data


def _save() -> None:
    data = _load()
    over = len(data["requests"]) - KEPT
    if over > 0:
        old = [r for r in data["requests"] if r["status"] not in ("waiting", "working")][:over]
        data["requests"] = [r for r in data["requests"] if r not in old]
    personal.private_dir(folder())
    accounts.write_json(_file(), data)


def _change(row: dict, **fields) -> None:
    with _lock:
        row.update(fields)
        _save()


def find(ident: str) -> dict | None:
    with _lock:
        return next((r for r in _load()["requests"] if r["id"] == ident), None)


def waiting() -> list[dict]:
    with _lock:
        return [r for r in _load()["requests"] if r["status"] == "waiting"]


def sites() -> dict[str, dict]:
    found = accounts.read_json(OUT / "sites.json", {})
    return {k: v for k, v in found.items() if isinstance(v, dict)} if isinstance(found, dict) else {}


def rule(uid: str, kind: str) -> bool:
    return bool(_load()["rules"].get(uid, {}).get(kind))


def person(uid: str) -> str:
    return users.directory().get(uid) or (users.email_for(uid) or uid).split("@")[0]


# --- the root helper -----------------------------------------------------------------------------------------------------------------
def submit(op: str, **fields) -> str:
    ident = uuid.uuid4().hex
    jobs = folder() / "jobs"
    personal.private_dir(jobs)
    temp = folder() / f".job-{ident}"
    temp.write_text(json.dumps({"id": ident, "op": op, **fields}, ensure_ascii=False))
    os.chmod(temp, 0o600)
    os.replace(temp, jobs / ident)
    return ident


async def answer_of(job: str, limit: float = LONGEST) -> dict | None:
    path, deadline = OUT / "results" / f"{job}.json", time.monotonic() + limit
    while time.monotonic() < deadline:
        found = accounts.read_json(path, None)
        if isinstance(found, dict):
            return found
        await asyncio.sleep(POLL)
    return None


async def helper(op: str, limit: float = 90.0, **fields) -> dict:
    if not HELPER.exists():
        raise No("Publishing is not set up on this server yet")
    found = await answer_of(await asyncio.to_thread(submit, op, **fields), limit)
    if found is None:
        raise No("The server did not answer in time")
    if not found.get("ok"):
        raise No(str(found.get("error") or "The server could not do it"))
    return found


# --- the files of a site ---------------------------------------------------------------------------------------------------------------
def snapshot(source: Path, target: Path, app: bool) -> dict:
    """Copy what will be published. Links, hidden files and keys stay behind; an app keeps its .env."""
    left, files, size, names = set(), 0, 0, []
    personal.private_dir(target)
    if source.is_file():
        if app or source.suffix.lower() not in (".html", ".htm"):
            raise No("Give the folder of the site")
        shutil.copyfile(source, target / "index.html")
        return {"files": 1, "size": source.stat().st_size, "tree": ["index.html"], "left": []}
    for base, folders, found in os.walk(source, followlinks=False):
        here = Path(base)
        inner = here.relative_to(source)
        for name in list(folders):
            if name.startswith(".") or name in SKIPPED or (here / name).is_symlink():
                folders.remove(name)
                left.add(str(inner / name) + "/")
        if inner.parts:
            personal.private_dir(target / inner)
        for name in sorted(found):
            path = here / name
            hidden = name.startswith(".") and not (app and name == ".env")
            if hidden or KEYS.fullmatch(name) or path.is_symlink() or not path.is_file():
                left.add(str(inner / name))
                continue
            files, size = files + 1, size + path.stat().st_size
            if files > MAX_FILES or size > MAX_BYTES:
                raise No(f"The folder is too big: at most {MAX_FILES} files and {MAX_BYTES >> 20} MB")
            shutil.copyfile(path, target / inner / name)
            names.append(str(inner / name))
    if not files:
        raise No("There are no files in this folder")
    if not app and "index.html" not in names:
        raise No("A site needs index.html in the folder itself")
    names.sort(key=lambda n: (n.count("/"), n))
    return {"files": files, "size": size, "tree": names[:60], "left": sorted(left)[:20]}


def _drop_files(row: dict) -> None:
    shutil.rmtree(folder() / "files" / row["id"], ignore_errors=True)
    if row.get("token") and HELPER.exists():
        with contextlib.suppress(OSError):
            submit("unpreview", token=row["token"])
        row.pop("token", None)
        row.pop("preview", None)


# --- sending ----------------------------------------------------------------------------------------------------------------------------
def chat_for(uid: str, cwd: str):
    """The chat a tool call came from: the one that works in this folder now."""
    mine = [c for c in agentctl.hub.visible(all_users=True) if c.alive and users.session_owner(c.meta.get("owner")) == uid]
    here = [c for c in mine if c.cwd and cwd and os.path.realpath(c.cwd) == os.path.realpath(cwd)]
    return max(here or [c for c in mine if c.working], key=lambda c: (bool(c.working), c.last_activity), default=None)


def _text(args: dict, key: str, limit: int, needed: bool = True) -> str:
    value = " ".join(str(args.get(key) or "").split())
    if needed and not value:
        raise No(f"`{key}` is missing")
    return value[:limit]


def _place(uid: str, value: str, base: str) -> Path:
    path = Path(os.path.realpath(Path(base or ".") / os.path.expanduser(value)))
    home = Path(os.path.realpath(users.users_dir() / uid))
    if path == home or not path.is_relative_to(home):
        raise No("Only files of this person's own chats can be published. Copy them into this chat's folder first")
    if not path.exists():
        raise No(f"There is no {value}")
    return path


def _prepare_site(uid: str, args: dict, base: str, ident: str) -> dict:
    kind = args.get("kind") or "site"
    if kind not in ("site", "app"):
        raise No("`kind` is site or app")
    name = str(args.get("name") or "").strip().lower()
    if not NAME.fullmatch(name):
        raise No("`name` has 3 to 40 characters: small latin letters, digits and hyphens")
    start = str(args.get("start") or "").strip()
    if kind == "app" and (not start or "\n" in start or len(start) > 400):
        raise No("`start` is the one-line command that starts the app, for example: uvicorn main:app --host $HOST --port $PORT")
    known = sites()
    now = known.get(name)
    if now and now["uid"] != uid or any(r["name"] == name and r["uid"] != uid for r in waiting() if r.get("name")):
        raise No(f"The name {name} is taken, choose another one")
    if not now and sum(s["uid"] == uid for s in known.values()) >= MAX_SITES:
        raise No(f"This person already has {MAX_SITES} sites; remove one first")
    source = _place(uid, str(args.get("folder") or "."), base)
    target = folder() / "files" / ident
    try:
        copied = snapshot(source, target, kind == "app")
    except (No, OSError) as error:
        shutil.rmtree(target, ignore_errors=True)
        raise error if isinstance(error, No) else No(f"The files could not be read: {error.strerror}") from None
    return {"kind": kind, "name": name, "update": bool(now), "start": start if kind == "app" else "", "was": now["kind"] if now else None, **copied}


def _prepare_other(args: dict) -> dict:
    kind = args.get("kind")
    if kind == "packages":
        items = args.get("items")
        if not isinstance(items, list) or not 0 < len(items) <= 20 or not all(isinstance(i, str) and PACKAGE.fullmatch(i) for i in items):
            raise No("`items` is a list of apt package names")
        return {"kind": kind, "items": list(dict.fromkeys(items))}
    if kind == "section":
        known = {s[0]: s[1] for s in accounts.SECTIONS if s[0] == "code" or features.on(s[0])}
        if args.get("section") not in known:
            raise No("`section` is one of: " + ", ".join(known))
        return {"kind": kind, "section": args["section"], "section_title": known[args["section"]]}
    if kind == "other":
        return {"kind": kind}
    raise No("`kind` is packages, section or other")


async def send(uid: str, args: dict, cwd: str, site: bool) -> str:
    if users.is_primary(uid):
        raise No("This is the owner's own chat: do it directly, no request is needed")
    chat = chat_for(uid, cwd)
    ident = secrets.token_hex(8)
    title, why = _text(args, "title", 100), _text(args, "why", 600)
    if sum(r["uid"] == uid for r in waiting()) >= MAX_WAITING and not site:
        raise No(f"{MAX_WAITING} requests of this person already wait for the owner")
    fields = await asyncio.to_thread(_prepare_site, uid, args, chat.cwd if chat else cwd, ident) if site else _prepare_other(args)
    row = {"id": ident, "uid": uid, "title": title, "why": why, "status": "waiting", "at": time.time(), "sid": (chat.meta.get("sid") or chat.session_id) if chat else None,
           "login": (chat.meta.get("login") or "") if chat else "", **fields}
    with _lock:
        older = [r for r in waiting() if site and r["uid"] == uid and r.get("name") == row["name"]]
        for old in older:
            old["status"] = "replaced"
            _drop_files(old)
        _load()["requests"].append(row)
        _save()
    if HELPER.exists() and (rule(uid, row["kind"]) or row["kind"] == "site" and row["update"] and row["was"] == "site"):
        _change(row, auto=True)
        begin(row)
        deadline = time.monotonic() + AT_ONCE
        while row["status"] == "working" and time.monotonic() < deadline:
            await asyncio.sleep(POLL)
        if row["status"] == "working":
            _change(row, tell=True)
            return "Allowed in advance by the owner; the server is still working on it. The result will come into this chat by itself, do not wait for it."
        _change(row, told=True)
        if row["status"] == "failed":
            raise No(row["error"])
        return outcome(row)
    if row["kind"] == "site" and HELPER.exists():
        keep(asyncio.create_task(show(row)))
    notify.later(users.primary_id(), f"{person(uid)} asks for {KINDS[row['kind']]}", f"{title}. {why}", "/#requests", "ask-" + ident, even_if_watching=True)
    left = f" Not included: {', '.join(row['left'])}." if row.get("left") else ""
    return (f"Sent to the owner, request {ident}.{left} The owner has a notification with Allow and Decline. The answer comes into this chat by itself as a "
            "<portal-answer> message, even hours later: do not wait or check again. Tell the person in one or two sentences what you asked for and that nothing is needed from them.")


def unseen() -> list[dict]:
    """Sites that wait without a preview, for example since before the root helper was installed."""
    return [r for r in waiting() if r["kind"] == "site" and not r.get("token")] if HELPER.exists() else []


async def show(row: dict) -> None:
    """A private address with the copied files, so the owner sees the site before allowing it."""
    token = secrets.token_hex(12)
    _change(row, token=token)
    try:
        found = await helper("preview", request=row["id"], token=token)
    except No as error:
        log.warning("no preview for request %s: %s", row["id"], error)
        return
    if row["status"] == "waiting":
        _change(row, preview=found["url"])


# --- the answer -------------------------------------------------------------------------------------------------------------------------
def begin(row: dict) -> None:
    """Allowed: hand the work over. Called with the event loop running."""
    kind = row["kind"]
    if kind == "section":
        email = users.email_for(row["uid"])
        if not email:
            _change(row, status="failed", error="The account no longer exists")
            return
        accounts.store_sections(email, {row["section"]: True})
        accounts.note(users.OWNER_EMAIL, email, f"opened {row['section_title']} (request)")
        _change(row, status="done")
    elif kind == "other":
        _change(row, status="done")
    else:
        job = submit("packages", items=row["items"]) if kind == "packages" else submit(
            "publish", request=row["id"], uid=row["uid"], kind=kind, name=row["name"], title=row["title"], update=row["update"], start=row["start"])
        _change(row, status="working", job=job, begun=time.time())
        keep(asyncio.create_task(follow(row)))


async def follow(row: dict) -> None:
    found = await answer_of(row["job"], max(5.0, LONGEST - (time.time() - row.get("begun", time.time()))))
    if found and found.get("ok"):
        _change(row, status="done", url=found.get("url"), text=found.get("text"), ended=time.time())
    else:
        _change(row, status="failed", error=str((found or {}).get("error") or "The server did not answer in time"), ended=time.time())
    await asyncio.to_thread(_drop_files, row)
    with _lock:
        _save()
    if not row.get("auto"):
        await tell(row)
        if row["status"] == "failed":
            notify.later(users.primary_id(), "A request could not be done", f"{row['title']}: {row['error']}", "/#requests", "ask-" + row["id"], even_if_watching=True)
    elif row.get("tell"):
        await tell(row)


def outcome(row: dict) -> str:
    said = f" The owner wrote: {row['note']}" if row.get("note") else ""
    if row["status"] == "declined":
        return f"The owner declined the request.{said or ' No reason was given.'} Tell the person, and offer another way if there is one."
    if row["status"] == "failed":
        return (f"The owner allowed the request, but the server could not do it:\n{row['error']}\n{said}\nIf the cause is in the files, fix it and send the request again; "
                "otherwise tell the person in plain words.")
    if row["kind"] in ("site", "app"):
        return (f"{'The new version is' if row['update'] else 'It is'} published at {row['url']} and open to everyone with the link; search engines do not list it.{said} "
                "Open the address once to check it, then give the person the link. "
                + ("New versions of this site are published at once: call publish_site again with the same name." if row["kind"] == "site" else
                   "For a new version call publish_site again with the same name; site_log shows what the app prints."))
    if row["kind"] == "packages":
        return f"Installed on the server: {', '.join(row['items'])}.{said} Go on with the work."
    if row["kind"] == "section":
        return f"The section {row['section_title']} is open for this person now; it appears after the page is reloaded.{said}"
    return f"The owner answered that it is done.{said}"


async def tell(row: dict) -> None:
    """The answer goes into the chat it was asked from; a sleeping chat is woken for it."""
    from . import chat_queue, persistent
    if row.get("told"):
        return
    _change(row, told=True)
    uid, sid = row["uid"], row.get("sid")
    state = {"done": "allowed", "declined": "declined"}.get(row["status"], "failed")
    words = {"allowed": "The owner allowed it", "declined": "The owner declined it", "failed": "It could not be done"}[state]
    if sid:
        text = f'<portal-answer state="{state}" title="{html.escape(row["title"], quote=True)}">{outcome(row)}</portal-answer>'
        try:
            with chat_queue.acting_for(uid, row.get("login")):
                chat_queue.add(sid, {"id": str(uuid.uuid4()), "text": text, "label": f"{words}: {row['title']}", "attach": [], "at": time.time()})
                chat = chat_queue.chat_of(sid)
                if chat is not None:
                    chat_queue.emit(chat)
                    chat_queue.schedule(chat)
                    return
                if persistent.opener is not None:
                    await persistent.opener(sid)
                    return
        except Exception as error:
            log.warning("the answer to request %s did not reach its chat: %s", row["id"], getattr(error, "detail", error))
    notify.later(uid, words, f"{row['title']}. {row.get('url') or row.get('note') or ''}", row.get("url") and "/#requests" or "/#code", "ask-" + row["id"])


async def decide(row: dict, allow: bool, note: str, always: bool) -> None:
    with _lock:
        if row["status"] != "waiting":
            raise No("This request is already answered")
        if allow and row["kind"] in AUTO and not HELPER.exists():
            raise No("Run once on the server: " + INSTALL)
        row.update(note=note, answered=time.time())
        if allow and always and row["kind"] in AUTO:
            _load()["rules"].setdefault(row["uid"], {})[row["kind"]] = True
        if not allow:
            row["status"] = "declined"
        _save()
    if allow:
        begin(row)
    else:
        await asyncio.to_thread(_drop_files, row)
        with _lock:
            _save()
    if row["status"] != "working":
        await tell(row)


async def take_down(uid: str | None, name: str) -> None:
    site = sites().get(name)
    if site is None or uid is not None and site["uid"] != uid:
        raise No(f"There is no site {name}")
    await helper("remove", name=name, uid=site["uid"])


# --- the tools of a chat ------------------------------------------------------------------------------------------------------------------
async def from_chat(uid: str, tool: str, args: dict, cwd: str) -> str:
    if tool == "publish_site":
        return await send(uid, args, cwd, True)
    if tool == "request_owner":
        return await send(uid, args, cwd, False)
    if tool == "my_requests":
        with _lock:
            rows = [r for r in _load()["requests"] if r["uid"] == uid and r["status"] != "replaced"][-15:]
        return json.dumps({"requests": [{k: r.get(k) for k in ("id", "kind", "title", "status", "name", "url", "note", "error") if r.get(k)} for r in rows],
                           "sites": [{"name": n, **{k: s.get(k) for k in ("kind", "title", "url")}} for n, s in sites().items() if s["uid"] == uid]}, ensure_ascii=False, indent=1)
    if tool == "cancel_request":
        await withdraw(uid, str(args.get("id") or ""))
        return "Cancelled."
    if tool == "remove_site":
        await take_down(uid, str(args.get("name") or ""))
        return "The site is taken down."
    if tool == "site_log":
        return (await helper("logs", name=str(args.get("name") or ""), uid=uid))["text"]
    raise No("Unknown tool")


async def withdraw(uid: str, ident: str) -> None:
    row = find(ident)
    if row is None or row["uid"] != uid:
        raise No("There is no such request")
    with _lock:
        if row["status"] != "waiting":
            raise No("This request is already answered")
        row["status"] = "cancelled"
        _save()
    await asyncio.to_thread(_drop_files, row)


@contextlib.asynccontextmanager
async def lifespan():
    """Work that was under way when the portal stopped goes on: the helper answers in a file."""
    tasks = [asyncio.create_task(follow(r)) for r in list(_load()["requests"]) if r["status"] == "working" and r.get("job")]
    tasks += [asyncio.create_task(show(r)) for r in unseen()]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# --- the page --------------------------------------------------------------------------------------------------------------------------------
SHOWN = ("id", "kind", "title", "why", "status", "at", "answered", "name", "update", "start", "files", "size", "tree", "left", "items", "section_title", "preview", "url",
         "text", "note", "error", "auto")


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow: bool
    note: str = Field(default="", max_length=600)
    always: bool = False


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    kind: Literal["site", "app", "packages"]
    on: bool


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/prefs/requests")

    def owner_only():
        if not users.is_primary():
            raise HTTPException(403, "Only the owner answers requests")

    def view() -> dict:
        boss, uid = users.is_primary(), users.uid()
        with _lock:
            rows = [r for r in reversed(_load()["requests"]) if (boss or r["uid"] == uid) and r["status"] != "replaced"]
            mine = [{**{k: r[k] for k in SHOWN if r.get(k) is not None}, "who": person(r["uid"]), "account": r["uid"]} for r in rows[:60]]
            rules = {k: dict(v) for k, v in _load()["rules"].items()} if boss else {}
        people = {i: n for i, n in users.directory().items() if not users.is_primary(i)} if boss else {}
        return {"owner": boss, "ready": HELPER.exists(), "install": INSTALL if boss else "", "requests": mine,
                "sites": [{"name": n, **{k: s.get(k) for k in ("kind", "title", "url", "updated")}, "who": person(s["uid"]), "account": s["uid"]}
                          for n, s in sorted(sites().items(), key=lambda x: -(x[1].get("updated") or 0)) if boss or s["uid"] == uid],
                "people": people, "rules": rules}

    @router.get("")
    async def overview():
        if users.is_primary():
            for row in unseen():
                keep(asyncio.create_task(show(row)))
        return await asyncio.to_thread(view)

    @router.get("/count")
    def count():
        rows = waiting() if users.is_primary() else []
        return {"waiting": len(rows), "first": f"{person(rows[0]['uid'])}: {rows[0]['title']}" if rows else ""}

    async def act(work) -> dict:
        try:
            await work
        except No as error:
            raise HTTPException(409, str(error)) from None
        return await asyncio.to_thread(view)

    @router.put("/rules")
    def set_rule(body: Rule):
        owner_only()
        if users.is_primary(body.account) or users.email_for(body.account) is None:
            raise HTTPException(404, "no such account")
        with _lock:
            _load()["rules"].setdefault(body.account, {})[body.kind] = body.on
            _save()
        return view()

    @router.post("/{ident}/answer")
    async def answer(ident: str, body: Answer):
        owner_only()
        row = find(ident)
        if row is None:
            raise HTTPException(404, "no such request")
        return await act(decide(row, body.allow, " ".join(body.note.split()), body.always))

    @router.post("/{ident}/cancel")
    async def cancel(ident: str):
        return await act(withdraw(users.uid(), ident))

    @router.post("/sites/{name}/remove")
    async def remove(name: str):
        return await act(take_down(None if users.is_primary() else users.uid(), name))

    return router
