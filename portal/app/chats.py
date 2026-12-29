import asyncio
import json
import os
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .access import console_guard
from . import agentctl, assistant, chat_lifecycle, chat_queue, helpers, identity, chat_models, chat_runtime, cli_controls, config, decision, folders, fsroots, limits, marks, models, outbox, ownership, pcguard, persistent, plan, policy, prefs, providers, temporary, tmuxctl, transcript, uploads, users
from .history import UUID_RE, HistoryIndex, scrub

TITLE_LEN = 60
MAX_LIST = 200
SNIPPET = 120
SEARCH_PER_CHAT = 20
SEARCH_TOTAL = 400


class OpenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    force: bool = False
    model: str | None = None
    text: str | None = Field(default=None, max_length=200000)
    fresh: bool = False


class NewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    force: bool = False
    draft: bool = False


class ChatModelIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    model: str
    effort: str | None = None


class HelpersIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mode: str


class TitleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: str


class CopyRecentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dir: str = Field(..., max_length=4096)
    from_sid: str
    subdir: Literal["outbox", "attachments"]
    name: str = Field(..., max_length=255)


def listed(items: list[dict], groups: list[dict]) -> list[dict]:
    """The newest chats, and every chat the person put into a folder whatever its age."""
    kept = {sid for group in groups for sid in group["chats"]}
    return items[:MAX_LIST] + [it for it in items[MAX_LIST:] if it["id"] in kept]


def chat_root() -> Path:
    return users.chat_root()


def ensure_temporary() -> dict:
    root = chat_root()
    ensure_root(root)
    return temporary.ensure(root)


def build_command(sid: str, model: str | None, effort: str | None, resume_path: Path | None) -> list[str]:
    command = [config.CLAUDE_BIN] + (["--model", model] if model else []) + (["--resume", sid] if resume_path else ["--session-id", sid])
    if effort in chat_models.EFFORTS:
        command += ["--effort", effort]
    return command


def written_by(sid: str, path: Path | None, target: str | None) -> str | None:
    """The model that must compact a sleeping chat before `target` reads it, or None when the chat can start on `target` at once."""
    if path is None or config.CHAT_MODE != 'agent' or not target or target == models.OPUSPLAN or models.engine_of(target) != 'claude':
        return None
    info = path.stat()
    last = models.current(chat_models.read_tail(users.uid(), str(path), info.st_mtime_ns, info.st_size).get('model'))
    if not last or last == target or not models.FULL_RE.fullmatch(last) or not models.allowed_for_user(last):
        return None
    return last if agentctl.compact_before(sid, last, target) else None


def _temp_expired(sid: str) -> bool:
    timeout = prefs.temp_timeout_seconds()
    if timeout is None:
        return False
    stamp = chat_runtime.file_stamp(sid)
    return stamp is not None and (time.time() - stamp[2]) > timeout


def ensure_root(root: Path) -> None:
    users.ensure_home()
    root.mkdir(mode=0o700, exist_ok=True)
    st = root.stat()
    if st.st_uid == os.getuid() and (st.st_mode & 0o700) != 0o700:
        os.chmod(root, 0o700)


def titles_file() -> Path:
    return users.titles_file()


def load_titles() -> dict:
    try:
        data = json.loads(titles_file().read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if UUID_RE.fullmatch(k) and isinstance(v, str)} if isinstance(data, dict) else {}


_titles_lock = threading.Lock()


def save_title(sid: str, title: str | None) -> None:
    with _titles_lock:
        _save_title(sid, title)


def _save_title(sid: str, title: str | None) -> None:
    data = load_titles()
    if title is None:
        data.pop(sid, None)
    else:
        data[sid] = title
    path = titles_file()
    for d in reversed([path.parent, *path.parent.parents][:3]):
        if not d.exists():
            d.mkdir(mode=0o700)
            os.chmod(d, 0o700)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def short(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= TITLE_LEN else text[: TITLE_LEN - 1].rstrip() + "…"


async def live_sessions() -> tuple[dict[str, dict], list[dict]]:
    items = await tmuxctl.list_sessions()
    if items is None:
        return {}, []
    _, names = await tmuxctl.claude_count()
    occupied = await tmuxctl.occupied_names(await tmuxctl.list_sessions(all_users=True) or [], names)
    chats: dict[str, dict] = {}
    consoles = []
    for i in items:
        sid = await tmuxctl.option(i["name"], "@resume_sid")
        i["claude"] = i["name"] in names
        i["starting"] = i["name"] in occupied and not i["claude"]
        i["title"] = await tmuxctl.option(i["name"], "@portal_title") or i["name"]
        if sid and UUID_RE.fullmatch(sid):
            chats[sid] = i
        else:
            consoles.append(i)
    return chats, consoles


def fragment(text: str, pos: int, length: int) -> str:
    start = max(0, pos - (SNIPPET - length) // 2)
    end = min(len(text), start + SNIPPET)
    start = max(0, end - SNIPPET)
    return ("…" if start else "") + scrub(text[start:end]) + ("…" if end < len(text) else "")


def session_name(sid: str) -> str:
    return "c-" + sid.replace("-", "")[:12]


def _tm(e: tmuxctl.TmuxError):
    return HTTPException(e.status, e.detail)


def build_router(history: HistoryIndex) -> APIRouter:
    r = APIRouter(dependencies=[Depends(console_guard)])
    lock = asyncio.Lock()

    @r.get("/api/chats")
    async def chat_list():
        async with lock:
            return await list_chats()

    async def list_chats():
        try:
            live, consoles = await live_sessions()
        except tmuxctl.TmuxError as e:
            raise _tm(e)
        titles = await asyncio.to_thread(load_titles)
        await asyncio.to_thread(ensure_temporary)
        temp_id = temporary.sid()
        temp_live = live.get(temp_id)
        if temp_live is None and await asyncio.to_thread(_temp_expired, temp_id):
            await asyncio.to_thread(temporary.purge_safely, config.HISTORY_DIR, temp_id)
        records = await asyncio.to_thread(chat_lifecycle.load)
        temp_record = records.get(temp_id, {})
        out = [{
            "id": temp_id,
            "title": temporary.TITLE,
            "cwd": temp_record.get("cwd", ""),
            "modified": temp_record.get("modified", time.time()),
            "active": temp_live is not None,
            "awake": chat_lifecycle.awake(temp_id, temp_live is not None, records),
            "name": temp_live["name"] if temp_live else None,
            "claude": bool(temp_live and temp_live["claude"]),
            "starting": bool(temp_live and temp_live["starting"]),
            "empty": False,
            "temporary": True,
            "cleared": temp_record.get("cleared", 0),
            "model": temp_record.get("model"),
        }]
        seen = {temp_id}
        groups = await asyncio.to_thread(folders.load)
        for it in listed(await asyncio.to_thread(history.items), groups):
            s = live.get(it["id"])
            seen.add(it["id"])
            out.append({
                "id": it["id"],
                "title": titles.get(it["id"]) or short(it["preview"]) or "New chat",
                "cwd": it["cwd"],
                "modified": it["modified"],
                "active": s is not None,
                "awake": chat_lifecycle.awake(it["id"], s is not None, records),
                "name": s["name"] if s else None,
                "claude": bool(s and s["claude"]),
                "starting": bool(s and s["starting"]),
                "empty": False,
            })
        for sid, s in live.items():
            if sid in seen:
                continue
            title = titles.get(sid) or (s["title"] if s["title"] != s["name"] else "New chat")
            seen.add(sid)
            out.append({"id": sid, "title": title, "cwd": s["path"], "modified": s["created"], "active": True, "awake": chat_lifecycle.awake(sid, True, records), "name": s["name"], "claude": s["claude"], "starting": s["starting"], "empty": True})
        for sid, record in records.items():
            if sid not in seen and "/education-ai" not in (record.get("cwd") or ""):
                out.append({"id": sid, "title": titles.get(sid) or "New chat", "cwd": record["cwd"], "modified": record["modified"], "active": False, "awake": False, "name": None, "claude": False, "empty": True})
        had_live = False
        for item in out:
            if item.get('name'):
                had_live = True
                await chat_models.remember_session(item['name'])
        def apply_models(current_records):
            if had_live:
                current_records = chat_lifecycle.load()
            known_paths = history.paths()
            for item in out:
                remembered = chat_models.snapshot(item['id'], current_records, path=known_paths.get(item['id']), live=bool(item.get('name')))
                item.update(remembered)
                if remembered.get('model') and remembered != {key: current_records.get(item['id'], {}).get(key) for key in remembered}:
                    chat_lifecycle.save(item['id'], item['awake'], item['cwd'], item['modified'], **remembered)
                mode = helpers.mode_of(current_records.get(item['id']))
                item['helpers'] = mode if policy.helper_mode_allowed(mode) else helpers.DEFAULT
        await asyncio.to_thread(apply_models, records)
        out.sort(key=lambda c: (0 if c.get("temporary") else 1, -c["modified"]))
        return {
            "chats": out,
            "folders": groups,
            "consoles": [{"name": c["name"], "title": c["title"], "path": c["path"], "claude": c["claude"]} for c in consoles],
        }

    @r.get("/api/chats/search")
    async def chat_search(q: str = Query("", max_length=120), inside: int = Query(0, ge=0, le=1)):
        needle = q.strip().casefold()

        def search():
            titles = load_titles()
            items = listed(history.items(), folders.load())
            seen = {it["id"] for it in items}
            for sid, record in chat_lifecycle.load().items():
                if sid not in seen and not temporary.is_temporary(sid):
                    items.append({"id": sid, "cwd": record["cwd"], "preview": "", "modified": record["modified"]})
            items.sort(key=lambda it: it["modified"], reverse=True)
            out = []
            total = 0
            for it in items:
                title = titles.get(it["id"]) or short(it["preview"]) or "New chat"
                if needle in title.casefold() or needle in it["preview"].casefold():
                    out.append({"id": it["id"], "title": title, "matches": []})
                    continue
                if not inside or total >= SEARCH_TOTAL:
                    continue
                path = transcript.locate(config.HISTORY_DIR, it["id"])
                if path is None:
                    continue
                matches = []
                for text in history.texts(str(path)):
                    pos = text.casefold().find(needle)
                    if pos >= 0:
                        matches.append(fragment(text, pos, len(needle)))
                        if len(matches) >= SEARCH_PER_CHAT or total + len(matches) >= SEARCH_TOTAL:
                            break
                if matches:
                    total += len(matches)
                    out.append({"id": it["id"], "title": title, "matches": matches})
            return {"chats": out, "truncated": total >= SEARCH_TOTAL}

        if not needle:
            return {"chats": [], "truncated": False}
        return await asyncio.to_thread(search)

    @r.get("/api/chats/recent-files")
    async def chat_recent_files(limit: int = Query(24)):
        clamped = max(1, min(60, limit))
        try:
            live, _ = await live_sessions()
        except tmuxctl.TmuxError as e:
            raise _tm(e)
        titles = await asyncio.to_thread(load_titles)
        temp_id = temporary.sid()
        hist_items = await asyncio.to_thread(history.items)
        records = await asyncio.to_thread(chat_lifecycle.load)

        def collect():
            candidates: list[tuple[str, str, str]] = []
            seen_sids: set[str] = set()
            temp_record = records.get(temp_id, {})
            temp_live = live.get(temp_id)
            temp_cwd = (temp_live or {}).get("path") or temp_record.get("cwd") or ""
            if temp_cwd:
                candidates.append((temp_id, temp_cwd, temporary.TITLE))
                seen_sids.add(temp_id)
            for it in hist_items[:MAX_LIST]:
                sid = it["id"]
                if sid in seen_sids:
                    continue
                seen_sids.add(sid)
                s = live.get(sid)
                cwd = (s or {}).get("path") or it.get("cwd") or ""
                if cwd:
                    title = titles.get(sid) or short(it.get("preview", "")) or "New chat"
                    candidates.append((sid, cwd, title))
            for sid, s in live.items():
                if sid in seen_sids:
                    continue
                seen_sids.add(sid)
                cwd = s.get("path") or ""
                if cwd:
                    title = titles.get(sid) or (s["title"] if s["title"] != s["name"] else "New chat")
                    candidates.append((sid, cwd, title))
            for sid, record in records.items():
                if sid in seen_sids:
                    continue
                cwd = record.get("cwd") or ""
                if cwd and "/education-ai" not in cwd:
                    seen_sids.add(sid)
                    candidates.append((sid, cwd, titles.get(sid) or "New chat"))

            seen_files: set[tuple[str, str, str]] = set()
            seen_dirs: set[str] = set()
            out: list[dict] = []
            for sid, cwd, title in candidates:
                folder = outbox.chat_folder(cwd)
                if folder is None or not folder.is_dir():
                    continue
                real_dir = os.path.realpath(folder)
                if real_dir in seen_dirs:
                    continue
                seen_dirs.add(real_dir)
                for subdir in (outbox.ATTACHMENTS, outbox.NAME):
                    for f in outbox.listing(folder, subdir):
                        key = (real_dir, subdir, f["name"])
                        if key in seen_files:
                            continue
                        seen_files.add(key)
                        out.append({
                            "sid": sid,
                            "subdir": subdir,
                            "name": f["name"],
                            "size": f["size"],
                            "mtime": f["mtime"],
                            "preview": f["preview"],
                            "chat_title": title,
                        })
            out.sort(key=lambda item: (-item["mtime"], item["name"]))
            return {"files": out[:clamped]}

        return await asyncio.to_thread(collect)

    @r.post("/api/chats/recent-files/copy", status_code=201)
    async def copy_recent_file(body: CopyRecentIn):
        src_folder = await chat_outbox_folder(body.from_sid)

        def do_copy():
            src_fd, size, _ = outbox.open_file_stat(src_folder, body.name, body.subdir)
            with os.fdopen(src_fd, "rb") as src:
                part, safe, dst_fd = uploads.begin(body.dir, body.name, config.PORTAL_ROOTS)
                done = False
                try:
                    with os.fdopen(dst_fd, "wb") as dst:
                        while True:
                            chunk = src.read(65536)
                            if not chunk:
                                break
                            dst.write(chunk)
                    result = uploads.finish(part, safe, size)
                    done = True
                    return result
                finally:
                    if not done:
                        try:
                            os.unlink(part)
                        except OSError:
                            pass

        try:
            return await asyncio.to_thread(do_copy)
        except (outbox.OutboxError, uploads.UploadError) as e:
            raise HTTPException(e.status, e.detail)
        except OSError:
            raise HTTPException(503, "Could not copy the file")

    @r.post("/api/chats", status_code=201)
    async def chat_new(body: NewIn):
        async with lock:
            await asyncio.to_thread(chat_lifecycle.check_writable)
            try:
                root = chat_root()
                await asyncio.to_thread(ensure_root, root)
                stamp = time.strftime("%Y%m%d-%H%M%S")
                folder = root / stamp
                n = 2
                while folder.exists():
                    folder = root / f"{stamp}-{n}"
                    n += 1
                real_root = Path(os.path.realpath(root.parent))
                if not any(fsroots.inside(real_root, x) for x in fsroots.real_roots(config.PORTAL_ROOTS)):
                    raise HTTPException(403, "chat folder not allowed")
                await asyncio.to_thread(folder.mkdir, 0o700, False, False)
                await asyncio.to_thread(os.chmod, folder, 0o700)
                await asyncio.to_thread(outbox.ensure, folder)
                sid = str(uuid.uuid4())
                name = session_name(sid)
                auto = bool(body.draft and decision.available() and models.allowed_for_user(decision.AUTO))
                if auto:
                    model, effort = decision.AUTO, None
                else:
                    model = await asyncio.to_thread(models.validate, models.clamp_model_for_user(models.DEFAULT))
                    effort = models.fit_effort_for_user(model, models.DEFAULT_EFFORT) or None
                if body.draft:
                    await asyncio.to_thread(ownership.claim, sid)
                else:
                    await tmuxctl.create(name, str(folder), True, [config.CLAUDE_BIN, '--model', model, '--effort', effort, "--session-id", sid],
                                         tag=sid, model=model, effort=effort)
                await asyncio.to_thread(chat_lifecycle.save, sid, not body.draft, str(folder), time.time(),
                                        model=model, model_source='auto' if auto else 'default', model_saved_at=time.time(),
                                        **({} if auto else {'effort': effort, 'effort_model': model, 'effort_source': 'default'}))
            except tmuxctl.TmuxError as e:
                raise _tm(e)
        return {"id": sid, "name": None if body.draft else name, "cwd": str(folder), 'model': model, 'effort': effort}

    @r.patch('/api/chats/{sid}/model')
    async def remember_chat_model(sid: str, body: ChatModelIn):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, 'bad id')
        async with lock:
            records = await asyncio.to_thread(chat_lifecycle.load)
            item = records.get(sid) or await asyncio.to_thread(history.find, sid)
            if item is None:
                raise HTTPException(404, 'no such chat')
            live, _ = await live_sessions()
            if sid in live and (live[sid]['claude'] or live[sid]['starting']):
                raise HTTPException(409, 'Change the running model through Claude controls')
            try:
                previous = await asyncio.to_thread(chat_models.snapshot, sid, records)
                has_history = await asyncio.to_thread(agentctl.chat_has_history, sid)
                if body.model == decision.AUTO:
                    if not decision.available():
                        raise HTTPException(400, 'Auto is not available: no decision key is set')
                    if not models.allowed_for_user(decision.AUTO):
                        raise HTTPException(403, 'Auto mode is not available for your account')
                    model = decision.AUTO
                else:
                    if not models.allowed_for_user(body.model):
                        raise HTTPException(403, models.refusal(body.model))
                    model = await asyncio.to_thread(models.validate, body.model)
                if has_history and model != decision.AUTO:
                    existing_engine = (records.get(sid) or {}).get('engine') or models.engine_of(previous.get('model'))
                    if models.engine_of(model) != existing_engine:
                        raise HTTPException(409, 'Start a new chat to switch between Claude and Google models')
                # Effort belongs to the chat, not to a model family: it stays when the model changes, and Auto chooses its own.
                if model == decision.AUTO:
                    effort = None
                else:
                    if body.effort is not None and body.effort not in chat_models.EFFORTS:
                        raise HTTPException(400, 'bad effort')
                    if models.is_guest() and body.effort is not None and body.effort not in policy.allowed_efforts():
                        raise HTTPException(403, 'Effort level not allowed for your account')
                    allowed_efforts = models.efforts_for_user(model)
                    if not allowed_efforts:
                        effort = None
                    else:
                        if body.effort is not None and body.effort not in allowed_efforts:
                            raise HTTPException(400, f'{models.label(model)} does not take the {body.effort} effort level')
                        asked = body.effort or previous.get('effort') or models.DEFAULT_EFFORT
                        effort = models.fit_effort_for_user(model, asked) or None
                extra = {}
                if not has_history:
                    extra['acp'] = None
                    extra['engine'] = models.engine_of(model) if model != decision.AUTO else None
                await asyncio.to_thread(chat_lifecycle.save, sid, False, item['cwd'], item['modified'],
                                        model=model, model_source='selected', model_saved_at=time.time(),
                                        effort=effort, effort_model=model, effort_source='selected',
                                        auto_pinned=True if model == decision.AUTO else None, **extra)
            except tmuxctl.TmuxError as e:
                raise _tm(e)
        return {'id': sid, 'model': model, 'effort': effort}

    @r.get('/api/chats/{sid}/helpers')
    async def chat_helpers(sid: str):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, 'bad id')
        records = await asyncio.to_thread(chat_lifecycle.load)
        mode = helpers.mode_of(records.get(sid))
        if not policy.helper_mode_allowed(mode):
            mode = helpers.DEFAULT
        return {'mode': mode, 'modes': list(policy.allowed_helper_modes())}

    @r.patch('/api/chats/{sid}/helpers')
    async def set_chat_helpers(sid: str, body: HelpersIn):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, 'bad id')
        if not helpers.valid(body.mode):
            raise HTTPException(400, 'bad mode')
        if not policy.helper_mode_allowed(body.mode):
            raise HTTPException(403, 'Helper mode not allowed for your account')
        async with lock:
            records = await asyncio.to_thread(chat_lifecycle.load)
            hist = await asyncio.to_thread(history.find, sid)
            try:
                live, _ = await live_sessions()
            except tmuxctl.TmuxError as e:
                raise _tm(e)
            record = records.get(sid)
            sess = live.get(sid)
            if record is None and hist is None and sess is None:
                raise HTTPException(404, 'no such chat')
            cwd = (record or {}).get('cwd') or (sess or {}).get('path') or (hist or {}).get('cwd')
            if not isinstance(cwd, str) or not cwd:
                raise HTTPException(409, 'chat folder unknown')
            awake = bool(record['awake']) if record and 'awake' in record else (sess is not None)
            modified = (record or hist or {}).get('modified') or (sess or {}).get('created') or time.time()
            await asyncio.to_thread(helpers.set_mode, sid, {'awake': awake, 'cwd': cwd, 'modified': modified}, body.mode)
            applies = 'now'
            try:
                await agentctl.refresh()
                chat = next((c for c in agentctl.hub.visible() if c.session_id == sid or c.meta.get('sid') == sid), None)
                if chat is None and agentctl.has(session_name(sid)):
                    chat = agentctl.chat_for(session_name(sid))
                if chat is not None:
                    if getattr(chat, 'engine', 'claude') == 'agy':
                        chat.meta['helpers'] = body.mode
                        await agentctl.hub.call({'op': 'meta', 'name': chat.name, 'meta': {'helpers': body.mode}})
                    else:
                        started = chat.meta.get('helpers') or helpers.DEFAULT
                        if helpers.flags(started) != helpers.flags(body.mode) or helpers.env(started) != helpers.env(body.mode):
                            applies = 'after_restart'
            except tmuxctl.TmuxError as e:
                raise _tm(e)
        return {'id': sid, 'mode': body.mode, 'applies': applies}

    @r.post("/api/consoles", status_code=201)
    async def console_new():
        async with lock:
            try:
                items = await tmuxctl.list_sessions(all_users=True) or []
                taken = {i["name"] for i in items}
                mine = {i["name"] for i in await tmuxctl.list_sessions() or []}
                titles = {await tmuxctl.option(x, "@portal_title") for x in mine}
                k = 1
                while f"Console {k}" in titles:
                    k += 1
                n = 1
                while f"console-{n}" in taken:
                    n += 1
                name = f"console-{n}"
                home = config.HOME.resolve()
                await tmuxctl.create(name, str(home), False)
                await tmuxctl.set_title(name, f"Console {k}")
            except tmuxctl.TmuxError as e:
                raise _tm(e)
        return {"name": name, "title": f"Console {k}"}

    @r.get("/api/chats/{sid}/transcript")
    async def chat_transcript(sid: str, after: int | None = Query(None, ge=0), tail: bool = False,
                              before: int | None = Query(None, ge=0), check: str | None = Query(None, max_length=800),
                              stop: int = Query(0, ge=0), seen: str | None = Query(None, max_length=40)):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, "bad id")
        try:
            live, _ = await live_sessions()
        except tmuxctl.TmuxError as e:
            raise _tm(e)
        records = await asyncio.to_thread(chat_lifecycle.load)
        if sid not in live and sid not in records and await asyncio.to_thread(history.find, sid) is None:
            raise HTTPException(404, "no such chat")
        path = await asyncio.to_thread(transcript.locate, config.HISTORY_DIR, sid)
        if path is None:
            return {"id": sid, "file": False, "items": [], "next": 0, "start": 0, "persistent": persistent.view(sid)}
        res = await asyncio.to_thread(transcript.page, path, after, tail, before, stop, seen)
        if check:
            res["delivered"] = await asyncio.to_thread(transcript.delivered, path, check.split(",")[:20])
        if before is None:
            res["plan"] = await asyncio.to_thread(plan.view, path)
            res["persistent"] = persistent.view(sid)
        return {"id": sid, "file": True, **res}

    async def chat_outbox_folder(sid: str):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, "bad id")
        try:
            live, _ = await live_sessions()
        except tmuxctl.TmuxError as e:
            raise _tm(e)
        item = await asyncio.to_thread(history.find, sid)
        records = await asyncio.to_thread(chat_lifecycle.load)
        item = item or records.get(sid)
        if sid not in live and item is None:
            raise HTTPException(404, "no such chat")
        return outbox.chat_folder((live.get(sid) or {}).get("path") or (item or {}).get("cwd"))

    async def serve_chat_file(
        request: Request,
        sid: str,
        name: str,
        subdir: str,
        view: str | None,
        scripts: str | None,
        extract: str | None,
        page: int | None,
    ):
        # Caddy keeps this route's own sandbox policy only when it sees exactly view=1. Repeated parameters read differently there
        # and here, and would let a file from the chat open under the portal's policy: refuse them.
        for key in ("view", "scripts", "extract", "page"):
            if len(request.query_params.getlist(key)) > 1:
                raise HTTPException(400, "Repeated query parameter")
        folder = await chat_outbox_folder(sid)
        previewing = view == "1"
        pkind = outbox.preview_kind(name)
        if previewing and not pkind:
            raise HTTPException(415, "No preview for this file type")
        try:
            fd, size, mtime_ns = await asyncio.to_thread(outbox.open_file_stat, folder, name, subdir)
        except outbox.OutboxError as e:
            raise HTTPException(e.status, e.detail)
        if not previewing:
            return StreamingResponse(outbox.stream(fd, size), media_type=outbox.media_type(name), headers=outbox.headers(name, size))
        if extract == "1":
            if pkind == "pdf":
                meta = await asyncio.to_thread(outbox.pdf_meta, fd, size)
                return meta
            if pkind == "extract":
                try:
                    return await asyncio.to_thread(outbox.extract_preview, fd, name, size)
                except outbox.OutboxError as e:
                    raise HTTPException(e.status, e.detail)
            os.close(fd)
            raise HTTPException(415, "No structured preview for this file type")
        if page is not None:
            if pkind != "pdf":
                os.close(fd)
                raise HTTPException(415, "Page preview is only available for PDF files")
            etag = outbox.make_etag(size, mtime_ns, f"p{page}")
            if outbox.etag_matches(request.headers.get("if-none-match"), etag):
                os.close(fd)
                return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, max-age=0, must-revalidate"})
            try:
                png = await asyncio.to_thread(outbox.pdf_page_png, fd, size, page)
            except outbox.OutboxError as e:
                raise HTTPException(e.status, e.detail)
            hdrs = outbox.preview_headers(f"{name}.png", len(png), etag=etag)
            return Response(content=png, media_type="image/png", headers=hdrs)
        if pkind == "extract":
            os.close(fd)
            raise HTTPException(415, "Use extract=1 to preview this file type")
        if pkind in ("text", "table") and size > outbox.PREVIEW_TEXT_MAX:
            os.close(fd)
            raise HTTPException(413, "File is too large to preview; download it instead")
        variant = "s" if (pkind == "html" and scripts == "1") else ""
        etag = outbox.make_etag(size, mtime_ns, variant)
        range_hdr = request.headers.get("range")
        if range_hdr and pkind in ("audio", "video", "pdf", "image"):
            span = outbox.parse_range(range_hdr, size)
            if span is None:
                os.close(fd)
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            start, end = span
            length = end - start + 1
            hdrs = outbox.preview_headers(name, length, scripts == "1", etag=etag, accept_ranges=True)
            hdrs["Content-Range"] = f"bytes {start}-{end}/{size}"
            return StreamingResponse(outbox.stream_range(fd, start, length), status_code=206,
                                     media_type=outbox.preview_media_type(name), headers=hdrs)
        if outbox.etag_matches(request.headers.get("if-none-match"), etag):
            os.close(fd)
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, max-age=0, must-revalidate"})
        hdrs = outbox.preview_headers(name, size, scripts == "1", etag=etag, accept_ranges=(pkind in ("audio", "video", "pdf", "image")))
        return StreamingResponse(outbox.stream(fd, size), media_type=outbox.preview_media_type(name), headers=hdrs)

    @r.get("/api/chats/{sid}/outbox")
    async def chat_outbox(sid: str):
        folder = await chat_outbox_folder(sid)
        return {"id": sid, "limit": outbox.MAX_BYTES, "files": await asyncio.to_thread(outbox.listing, folder, outbox.NAME)}

    @r.get("/api/chats/{sid}/outbox/{name}")
    async def chat_outbox_file(
        request: Request, sid: str, name: str,
        view: str | None = None, scripts: str | None = None, extract: str | None = None, page: int | None = None,
    ):
        return await serve_chat_file(request, sid, name, outbox.NAME, view, scripts, extract, page)

    @r.get("/api/chats/{sid}/attachments")
    async def chat_attachments(sid: str):
        folder = await chat_outbox_folder(sid)
        return {"id": sid, "limit": outbox.MAX_BYTES, "files": await asyncio.to_thread(outbox.listing, folder, outbox.ATTACHMENTS)}

    @r.get("/api/chats/{sid}/attachments/{name}")
    async def chat_attachment_file(
        request: Request, sid: str, name: str,
        view: str | None = None, scripts: str | None = None, extract: str | None = None, page: int | None = None,
    ):
        return await serve_chat_file(request, sid, name, outbox.ATTACHMENTS, view, scripts, extract, page)

    @r.post("/api/chats/{sid}/open")
    async def chat_open(sid: str, body: OpenIn):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, "bad id")
        if body.fresh and not temporary.is_temporary(sid):
            raise HTTPException(400, "Only the temporary chat starts fresh")
        is_temp = temporary.is_temporary(sid)
        if is_temp:
            await asyncio.to_thread(ensure_temporary)
        if (body.text or "").strip():
            await asyncio.to_thread(limits.check)
        # The question to Google takes a second or more and must not hold the lock: every client's chat list waits on it.
        early = None
        if decision.available() and models.allowed_for_user(decision.AUTO) and body.model in (None, 'default', decision.AUTO):
            known = await asyncio.to_thread(chat_lifecycle.load)
            kept = await asyncio.to_thread(chat_models.snapshot, sid, known)
            if (body.model if body.model not in (None, 'default') else kept.get('model')) == decision.AUTO:
                early = await asyncio.to_thread(decision.pick, body.text or '', True)
        async with lock:
            await asyncio.to_thread(chat_lifecycle.check_writable)
            try:
                live, _ = await live_sessions()
                temp_expired = is_temp and await asyncio.to_thread(_temp_expired, sid)
                if sid in live and (live[sid]["claude"] or live[sid]["starting"]) and not body.fresh:
                    live_name = live[sid]["name"]
                    busy_live = cli_controls.busy(live_name) or tmuxctl.claude_starting(live_name) or (agentctl.has(live_name) and agentctl.chat_for(live_name).working)
                    if not temp_expired or busy_live:
                        await asyncio.to_thread(chat_lifecycle.save, sid, True, live[sid]["path"], live[sid]["created"], **({"temporary": True} if is_temp else {}))
                        return {"id": sid, "name": live_name, "started": False}
                item = await asyncio.to_thread(history.find, sid)
                records = await asyncio.to_thread(chat_lifecycle.load)
                item = item or records.get(sid) or live.get(sid)
                if item is None:
                    raise HTTPException(404, "no such chat")
                folder = item.get("cwd") or item.get("path")
                if not folder:
                    raise HTTPException(409, "chat folder unknown")
                cwd = await fsroots.aresolve_dir(folder, config.PORTAL_ROOTS)
                await pcguard.ensure_usable(cwd)
                own = outbox.chat_folder(str(cwd))
                if own is not None:
                    await asyncio.to_thread(outbox.ensure, own)
                remembered = await asyncio.to_thread(chat_models.snapshot, sid, records)
                choice = body.model if body.model not in (None, 'default') else remembered.get('model') or models.clamp_model_for_user(models.DEFAULT)
                if choice == decision.AUTO and not models.allowed_for_user(decision.AUTO):
                    if body.model == decision.AUTO:
                        raise HTTPException(403, 'Auto mode is not available for your account')
                    choice = models.clamp_model_for_user(None)
                # A chat with a history can only go on with the vendor that wrote it: another one would start it from nothing.
                engine = (records.get(sid) or {}).get('engine') or models.engine_of(remembered.get('model'))
                if not (body.fresh or temp_expired) and not providers.enabled(engine) and await asyncio.to_thread(agentctl.chat_has_history, sid):
                    raise HTTPException(503, providers.reason(engine))
                picked = None
                if choice == decision.AUTO:
                    # Decided once, from the first message; the answer is saved in the chat and the chat keeps it.
                    picked = early or await asyncio.to_thread(decision.pick, body.text or '', decision.available())
                    model = picked['model']
                else:
                    if not models.allowed_for_user(choice):
                        if body.model not in (None, 'default'):
                            raise HTTPException(403, models.refusal(choice))
                        choice = models.clamp_model_for_user(choice)
                    model = await asyncio.to_thread(models.validate, choice)
                if sid in live:
                    await tmuxctl.kill(live[sid]["name"])
                if body.fresh or temp_expired:
                    try:
                        await asyncio.to_thread(temporary.purge, config.HISTORY_DIR, sid)
                    except OSError:
                        raise HTTPException(503, "Could not clear the previous message; try again")
                    await asyncio.to_thread(chat_lifecycle.save, sid, False, str(cwd), item.get("modified", time.time()),
                                            acp=None, engine=None, **({"temporary": True} if is_temp else {}))
                name = session_name(sid)
                path = await asyncio.to_thread(transcript.locate, config.HISTORY_DIR, sid)
                effort = (models.fit_effort_for_user(model, picked['effort'] if picked else remembered.get('effort') or models.DEFAULT_EFFORT)
                          or None)
                strategy = picked.get('strategy') if picked else remembered.get('strategy')
                if strategy in ('subagents', 'workflow') and not policy.helper_mode_allowed(strategy):
                    strategy = None
                # The saved model was changed while the chat slept. A big history is first compacted by the model that wrote it, so the
                # chat starts on that one and moves to the chosen model by itself; the message waits for the change on the server.
                earlier = await asyncio.to_thread(written_by, sid, path, model)
                begin = earlier or model
                begin_effort = (models.fit_effort_for_user(begin, effort) or None) if earlier else effort
                command = build_command(sid, begin, begin_effort, path)
                await tmuxctl.create(name, str(cwd), True, command, tag=sid, model=begin, effort=begin_effort,
                                     **({'task_scale': strategy} if strategy in identity.VALID_SCALES else {}))
                if earlier and agentctl.has(name):
                    await agentctl.chat_for(name).plan_switch(model, effort)
                await asyncio.to_thread(chat_lifecycle.save, sid, True, str(cwd), item.get("modified", time.time()),
                                        model=model, model_source='auto' if picked else ('default' if body.model in (None, 'default') and (records.get(sid) or {}).get('model_source') == 'default' and remembered.get('model') == model else 'launch_requested'), model_saved_at=time.time(),
                                        effort=effort, effort_model=model, engine=models.engine_of(model),
                                        **({"temporary": True} if is_temp else {}),
                                        **({'auto': picked['source']} if picked else {}),
                                        **({'strategy': strategy} if strategy in identity.VALID_SCALES else {}))
            except pcguard.PcError as e:
                raise HTTPException(e.status, e.detail)
            except tmuxctl.TmuxError as e:
                raise _tm(e)
        return {"id": sid, "name": name, "started": True, "model": model, "effort": effort, **({'auto': picked['source']} if picked else {})}

    persistent.opener = lambda sid: chat_open(sid, OpenIn())
    assistant.opener = persistent.opener
    assistant.creator = lambda: chat_new(NewIn(draft=True))

    @r.post("/api/chats/{sid}/sleep")
    async def chat_sleep(sid: str, body: NewIn):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, "bad id")
        if temporary.is_temporary(sid):
            raise HTTPException(403, "The temporary chat stays active; use Clear to reset it")
        async with lock:
            await asyncio.to_thread(chat_lifecycle.check_writable)
            try:
                live, _ = await live_sessions()
                records = await asyncio.to_thread(chat_lifecycle.load)
                item = await asyncio.to_thread(history.find, sid)
                session = live.get(sid)
                record = records.get(sid)
                if session is None and item is None and record is None:
                    raise HTTPException(404, "no such chat")
                source = item or record or session
                cwd = source.get("cwd") or source.get("path")
                modified = source.get("modified", source.get("created", time.time()))
                if session:
                    await chat_models.remember_session(session['name'])
                    persistent.put_down(sid)
                    await tmuxctl.kill(session["name"])
                if temporary.is_temporary(sid):
                    await asyncio.to_thread(temporary.purge_safely, config.HISTORY_DIR, sid)
                await asyncio.to_thread(chat_lifecycle.save, sid, False, cwd, modified)
            except tmuxctl.TmuxError as e:
                raise _tm(e)
        return {"id": sid, "awake": False}

    @r.get("/api/sessions/{name}/ready")
    async def session_ready(name: str):
        try:
            if agentctl.has(name):
                chat = agentctl.chat_for(name)
                return {"ready": chat.alive and chat.ready and (not chat.working or chat.switching), "reason": None}
            await tmuxctl.require_session(name)
            screen = await cli_controls.capture(name)
        except tmuxctl.TmuxError as e:
            raise _tm(e)
        return {"ready": cli_controls.idle(screen), "reason": cli_controls.stuck(screen)}

    @r.post("/api/chats/{sid}/clear")
    async def chat_clear(sid: str):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, "bad id")
        if not temporary.is_temporary(sid):
            raise HTTPException(403, "Only the temporary chat can be cleared")
        async with lock:
            await asyncio.to_thread(ensure_temporary)
            await asyncio.to_thread(chat_lifecycle.check_writable)
            try:
                live, _ = await live_sessions()
                records = await asyncio.to_thread(chat_lifecycle.load)
                record = records.get(sid, {})
                folder = record.get("cwd") or (live.get(sid) or {}).get("path")
                if not folder:
                    raise HTTPException(409, "chat folder unknown")
                cwd = await fsroots.aresolve_dir(folder, config.PORTAL_ROOTS)
                await pcguard.ensure_usable(cwd)
                own = outbox.chat_folder(str(cwd))
                if own is not None:
                    await asyncio.to_thread(outbox.ensure, own)
                remembered = await asyncio.to_thread(chat_models.snapshot, sid, records)
                choice = remembered.get("model")
                reset_to_auto = temporary.keeps_auto(records.get(sid))
                if sid in live:
                    await chat_models.remember_session(live[sid]["name"])
                    await tmuxctl.kill(live[sid]["name"])
                    tmuxctl._recent_claude.pop(live[sid]["name"], None)
                try:
                    await asyncio.to_thread(temporary.purge, config.HISTORY_DIR, sid)
                except OSError:
                    raise HTTPException(503, "Could not clear the temporary chat; try again")
                if reset_to_auto:
                    await asyncio.to_thread(
                        chat_lifecycle.save, sid, False, str(cwd), time.time(),
                        temporary=True, model=decision.AUTO, model_source="auto", model_saved_at=time.time(),
                        effort=None, auto=None, acp=None, engine=None,
                    )
                    return {"id": sid, "cleared": True, "name": None, "started": False, "model": decision.AUTO, "effort": None}
                if choice in (None, "default", decision.AUTO) or (records.get(sid) or {}).get("model_source") in ("auto", "default") or models.retired((records.get(sid) or {}).get("model")):
                    model = await asyncio.to_thread(models.validate, models.clamp_model_for_user(models.DEFAULT))
                    saved_effort, launch_source = models.TEMPORARY_EFFORT, "default"
                else:
                    launch_source = "launch_requested"
                    safe_choice = models.clamp_model_for_user(choice)
                    model = await asyncio.to_thread(models.validate, safe_choice)
                    saved_effort = remembered.get("effort") if remembered.get("model") == model and remembered.get("effort") in chat_models.EFFORTS else None
                effort = (models.fit_effort_for_user(model, saved_effort) or None) if saved_effort else None
                if not models.efforts_for_user(model):
                    effort = None
                await asyncio.to_thread(chat_lifecycle.save, sid, False, str(cwd), time.time(),
                                        temporary=True, acp=None, engine=models.engine_of(model))
                name = session_name(sid)
                command = build_command(sid, model, effort, None)
                await tmuxctl.create(name, str(cwd), True, command, tag=sid, model=model, effort=effort)
                await asyncio.to_thread(
                    chat_lifecycle.save, sid, True, str(cwd), time.time(),
                    temporary=True, model=model, model_source=launch_source, model_saved_at=time.time(),
                    effort=effort, effort_model=model, engine=models.engine_of(model), auto=None,
                )
            except pcguard.PcError as e:
                raise HTTPException(e.status, e.detail)
            except tmuxctl.TmuxError as e:
                raise _tm(e)
        return {"id": sid, "cleared": True, "name": name, "started": True, "model": model, "effort": effort}

    @r.patch("/api/chats/{sid}")
    async def chat_rename(sid: str, body: TitleIn):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, "bad id")
        if temporary.is_temporary(sid):
            raise HTTPException(403, "The temporary chat cannot be renamed")
        title = body.title.strip()
        if not title or len(title) > 80 or any(unicodedata.category(c).startswith("C") for c in body.title):
            raise HTTPException(400, "Name: 1-80 chars, no control characters")
        try:
            live, _ = await live_sessions()
        except tmuxctl.TmuxError as e:
            raise _tm(e)
        records = await asyncio.to_thread(chat_lifecycle.load)
        if sid not in live and sid not in records and await asyncio.to_thread(history.find, sid) is None:
            raise HTTPException(404, "no such chat")
        await asyncio.to_thread(save_title, sid, title)
        if sid in live:
            try:
                await tmuxctl.set_title(live[sid]["name"], title)
            except tmuxctl.TmuxError:
                pass
        return {"id": sid, "title": title}

    @r.delete("/api/chats/{sid}")
    async def chat_delete(sid: str, body: ConfirmIn):
        if not UUID_RE.fullmatch(sid):
            raise HTTPException(400, "bad id")
        if temporary.is_temporary(sid):
            raise HTTPException(403, "The temporary chat cannot be deleted; use Clear")
        if body.confirm != sid:
            raise HTTPException(400, "confirmation does not match")
        async with lock:
            await asyncio.to_thread(chat_lifecycle.check_writable)
            try:
                live, _ = await live_sessions()
                session = live.get(sid)
                item = await asyncio.to_thread(history.find, sid)
                records = await asyncio.to_thread(chat_lifecycle.load)
                record = records.get(sid)
                if session is None and item is None and record is None:
                    raise HTTPException(404, "no such chat")
                if session is not None:
                    await tmuxctl.kill(session["name"])
            except tmuxctl.TmuxError as e:
                raise _tm(e)
            folder = (item or record or {}).get("cwd") or (session or {}).get("path")
            try:
                await asyncio.to_thread(limits.sync_safely)
                await asyncio.to_thread(history.delete, sid)
            except OSError:
                raise HTTPException(500, "Could not delete the chat file on the server")
            try:
                await asyncio.to_thread(save_title, sid, None)
            except OSError:
                pass
            await asyncio.to_thread(chat_lifecycle.remove, sid)
            chat_queue.forget(sid)
            persistent.forget(sid)
            await asyncio.to_thread(folders.forget, sid)
            await asyncio.to_thread(marks.looked, users.uid(), sid)
            await asyncio.to_thread(remove_empty, folder)
        return {"ok": True}

    return r


def remove_empty(folder: str | None) -> None:
    if not folder:
        return
    try:
        path = Path(os.path.realpath(folder))
        root = Path(os.path.realpath(chat_root()))
        if path.parent != root or not path.is_dir():
            return
        box = path / outbox.NAME
        if [p.name for p in path.iterdir()] == [outbox.NAME] and box.is_dir() and not box.is_symlink() and not any(box.iterdir()):
            box.rmdir()
        if not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass
