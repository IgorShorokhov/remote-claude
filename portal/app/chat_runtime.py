import asyncio
import json
import logging
import math
import os
import time
from datetime import datetime

from fastapi import HTTPException

from . import agentctl, chat_lifecycle, chat_models, cli_controls, config, decision, models, pcguard, prefs, temporary, tmuxctl, transcript, uploads, users
from .history import UUID_RE

log = logging.getLogger(__name__)


def timestamp(value, fallback):
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else fallback
    except (TypeError, ValueError):
        return fallback


async def touch(name):
    if agentctl.has(name):
        await agentctl.chat_for(name).touch()
        return
    rc, _ = await tmuxctl.run('set-option', '-t', f'={name}:', '@portal_last_used', str(time.time()))
    if rc:
        raise tmuxctl.TmuxError(503, 'Could not record chat activity')


TAIL = 256 * 1024
COMPACT_TOKENS = 80_000
COMPACT_IDLE = 55 * 60
CACHE_HOT_WINDOW = 58 * 60
_compact_tried: dict[str, str] = {}


def last_event(path, fallback):
    """Time of the newest timestamped record: Claude rewrites untimed metadata (titles, modes) while idle, so mtime is not activity."""
    try:
        with open(path, 'rb') as stream:
            size = os.fstat(stream.fileno()).st_size
            stream.seek(max(0, size - TAIL))
            lines = stream.read().splitlines()
    except OSError:
        return fallback
    for raw in reversed(lines):
        if b'"timestamp"' not in raw:
            continue
        try:
            value = json.loads(raw).get('timestamp')
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except (ValueError, AttributeError, TypeError, RecursionError):
            continue
    return fallback


def file_stamp(sid):
    path = transcript.locate(config.HISTORY_DIR, sid)
    if path is None:
        return None
    st = path.stat()
    return st.st_mtime_ns, st.st_size, last_event(path, st.st_mtime)


def compaction_due(sid):
    """The id of the latest answer when the chat is big enough to compact and that state was not tried yet, else None."""
    path = transcript.locate(config.HISTORY_DIR, sid) if decision.auto_compact() else None
    if path is None:
        return None
    tokens, marker = transcript.context_tokens(path)
    if tokens <= COMPACT_TOKENS or _compact_tried.get(sid) == marker:
        return None
    return marker


async def start_compaction(name):
    try:
        if agentctl.has(name):
            await agentctl.chat_for(name).compact()
        else:
            if not cli_controls.idle(await cli_controls.capture(name)):
                return False
            await cli_controls.key(name, '/compact', literal=True)
            await cli_controls.key(name, 'Enter')
    except tmuxctl.TmuxError:
        log.warning('Automatic compaction was not delivered')
        return False
    log.info('Chat runtime started an automatic compaction')
    return True


async def sweep():
    async with tmuxctl._lock:
        items = await tmuxctl.list_sessions(all_users=True) or []
        occupied = await tmuxctl.occupied_names(items)
        for item in items:
            name = item['name']
            try:
                sid = await tmuxctl.option(name, '@resume_sid')
                owner = await tmuxctl.option(name, '@portal_user')
                if not sid or not UUID_RE.fullmatch(sid) or not owner or not users.ID_RE.fullmatch(owner):
                    continue
                token = users.current.set(owner)
                try:
                    if config.CHAT_MODE == 'agent' and config.MIGRATE_LEGACY and not agentctl.has(name):
                        if await migrate(item, sid):
                            continue
                    await expire(item, sid, name in occupied)
                finally:
                    users.current.reset(token)
            except (OSError, HTTPException, tmuxctl.TmuxError):
                log.warning('Chat runtime cleanup deferred; state or runtime unavailable')


async def migrate(item, sid):
    """Agent mode: a chat still running as a tmux terminal goes to sleep once it is idle with an empty prompt (history and model are kept)."""
    if temporary.is_temporary(sid):
        return False
    name = item['name']
    if cli_controls.busy(name) or tmuxctl.claude_starting(name):
        return False
    try:
        if not cli_controls.idle(await cli_controls.capture(name)):
            return False
    except tmuxctl.TmuxError:
        return False
    before = await asyncio.to_thread(file_stamp, sid)
    await asyncio.to_thread(chat_lifecycle.check_writable)
    await chat_models.remember_session(name)
    await asyncio.to_thread(chat_lifecycle.save, sid, False, item['path'], before[2] if before else item['created'])
    await tmuxctl.kill(name)
    tmuxctl._recent_claude.pop(name, None)
    log.info('Chat moved from the terminal to agent mode (put to sleep)')
    return True


async def expire_temporary(item, sid):
    """Clear temporary chat messages after its inactivity timeout while keeping the chat session active."""
    name = item['name']
    if cli_controls.busy(name) or tmuxctl.claude_starting(name) or (agentctl.has(name) and agentctl.chat_for(name).working):
        return
    timeout = await asyncio.to_thread(prefs.temp_timeout_seconds)
    if timeout is None:
        return
    before = await asyncio.to_thread(file_stamp, sid)
    if before is None:
        return
    last = max(timestamp(await tmuxctl.option(name, '@portal_last_used'), 0.0), before[2])
    now = time.time()
    if now - last <= timeout:
        return
    if before != await asyncio.to_thread(file_stamp, sid):
        return
    await asyncio.to_thread(chat_lifecycle.check_writable)
    await chat_models.remember_session(name)
    records = await asyncio.to_thread(chat_lifecycle.load)
    remembered = await asyncio.to_thread(chat_models.snapshot, sid, records)
    choice = remembered.get('model')
    reset_to_auto = decision.available() and (choice in (None, 'default', decision.AUTO) or bool(remembered.get('auto')))
    if reset_to_auto:
        await tmuxctl.kill(name)
        tmuxctl._recent_claude.pop(name, None)
        await asyncio.to_thread(temporary.purge_safely, config.HISTORY_DIR, sid)
        await asyncio.to_thread(chat_lifecycle.save, sid, False, item['path'], now, temporary=True,
                                model=decision.AUTO, model_source='auto', model_saved_at=now, effort=None, auto=None, acp=None, engine=None)
        log.info('Temporary chat cleared after idle timeout and reset to Auto')
        return
    if choice in (None, 'default', decision.AUTO):
        model = await asyncio.to_thread(models.validate, models.LATEST['sonnet'])
    else:
        model = await asyncio.to_thread(models.validate, models.clamp_model_for_user(choice) if models.is_guest() else choice)
    saved_effort = remembered.get('effort') if remembered.get('model') == model and remembered.get('effort') in chat_models.EFFORTS else None
    effort = (models.fit_effort_for_user(model, saved_effort) or None) if saved_effort else None
    if not models.efforts_for_user(model):
        effort = None
    login_tag = await tmuxctl.option(name, '@portal_login')
    mail = users.email_for(users.uid())
    await tmuxctl.kill(name)
    tmuxctl._recent_claude.pop(name, None)
    await asyncio.to_thread(temporary.purge_safely, config.HISTORY_DIR, sid)
    await asyncio.to_thread(chat_lifecycle.save, sid, False, item['path'], now, temporary=True, acp=None, engine=models.engine_of(model))
    command = [config.CLAUDE_BIN] + (['--model', model] if model else []) + ['--session-id', sid]
    if effort:
        command += ['--effort', effort]
    email_tok = users.email.set(mail) if mail else None
    login_tok = users.login.set(login_tag) if login_tag else None
    try:
        await tmuxctl._create_unlocked(name, item['path'], True, command, tag=sid, model=model, effort=effort)
    except (OSError, HTTPException, tmuxctl.TmuxError):
        await asyncio.to_thread(chat_lifecycle.save, sid, False, item['path'], now, temporary=True,
                                model=model, model_source='launch_requested', model_saved_at=now, effort=effort, effort_model=model,
                                engine=models.engine_of(model))
        raise
    finally:
        if login_tok is not None:
            users.login.reset(login_tok)
        if email_tok is not None:
            users.email.reset(email_tok)
    await asyncio.to_thread(chat_lifecycle.save, sid, True, item['path'], now, temporary=True,
                            model=model, model_source='launch_requested', model_saved_at=now, effort=effort, effort_model=model,
                            engine=models.engine_of(model))
    log.info('Temporary chat cleared after idle timeout and restarted fresh')


async def expire(item, sid, occupied):
    """Put a chat to sleep after CHAT_IDLE_SECONDS without input, output or transcript events, whatever its screen shows."""
    if temporary.is_temporary(sid):
        await expire_temporary(item, sid)
        return
    name = item['name']
    now = time.time()
    before = await asyncio.to_thread(file_stamp, sid)
    last = timestamp(await tmuxctl.option(name, '@portal_last_used'), item['created'])
    # An agent chat's own activity clock is reset whenever the portal restarts and replays the host's log, so it cannot show
    # how long the chat has been quiet; its input time and transcript say that. A terminal chat's activity is the tmux clock.
    seen = 0 if agentctl.has(name) else item['activity']
    last = max(last, seen, item['created'], before[2] if before else 0)
    if cli_controls.busy(name) or tmuxctl.claude_starting(name) or (agentctl.has(name) and agentctl.chat_for(name).working):
        return
    idle = now - last
    limit = await asyncio.to_thread(prefs.idle_seconds)
    hot = idle <= CACHE_HOT_WINDOW
    quiet = hot and idle > (COMPACT_IDLE if limit is None else min(limit, COMPACT_IDLE))
    marker = await asyncio.to_thread(compaction_due, sid) if quiet else None
    if marker is not None:
        if idle > COMPACT_IDLE:
            _compact_tried[sid] = marker
            if await start_compaction(name):
                return
        elif limit is not None and idle > limit:
            return  # keep a big hot chat awake until 55m compaction instead of sleeping uncompacted
    if limit is None or idle <= limit:
        return
    if before != await asyncio.to_thread(file_stamp, sid):
        return
    await asyncio.to_thread(chat_lifecycle.check_writable)
    await chat_models.remember_session(name)
    await asyncio.to_thread(chat_lifecycle.save, sid, False, item['path'], before[2] if before else item['created'])
    await tmuxctl.kill(name)
    tmuxctl._recent_claude.pop(name, None)
    log.info('Chat runtime put an idle chat to sleep')


async def refresh():
    pruned = 0.0
    while True:
        try:
            await sweep()
        except (OSError, HTTPException, tmuxctl.TmuxError):
            log.warning('Chat runtime sweep unavailable; will retry')
        if time.monotonic() - pruned >= config.PRUNE_INTERVAL or not pruned:
            pruned = time.monotonic()
            # The laptop folder is a network mount: walking it can hang, and a hung cleanup must not stop chats from going to sleep.
            roots = [root for root in config.PORTAL_ROOTS if not pcguard.is_pc_path(root)]
            try:
                await asyncio.wait_for(asyncio.to_thread(uploads.prune, roots), 900)
            except (OSError, asyncio.TimeoutError):
                log.warning('Attachment cleanup unavailable; will retry')
        await asyncio.sleep(30)
