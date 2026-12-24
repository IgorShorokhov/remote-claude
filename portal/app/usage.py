import asyncio
import contextlib
import json
import logging
from datetime import datetime
import os
import re
import shutil
import time

from . import agentctl, config, statusline, tmuxctl
from .usage_periods import WINDOWS, with_resets

SESSION = 'portal@usage'
TTL = 60.0
KEEP_DELAY = 5.0
KEEP_EVERY = 60.0
KEEP_FRESH = 300.0    # running chats report the limits with their replies; a reading this young needs no question of its own
SAME_WINDOW = 120     # two reset times this close name the same window
ROUNDING = 1          # the server rounds a share up and the reply headers to the nearest point: one point apart is the same figure

log = logging.getLogger('portal.usage')
_lock = asyncio.Lock()
_state: dict = {'data': None, 'checked': None, 'ok_at': None, 'error': None}

BLOCK = re.compile(
    r'^[ \t]*(Current session|Current week \(all models\))(?:[ \t]+·[^\n]*)?[ \t]*\n'
    r'[ \t\u2500-\u259f]*(\d{1,3})%[ \t]+used[ \t]*(?=\n|$)'
    r'(?:\n[ \t]*Resets[ \t]+([^\n]+?)(?:[ \t]+·[^\n]*)?[ \t]*(?=\n|$))?', re.M)


def parse(screen):
    screen = tmuxctl_plain(screen)
    found = {m[1]: (int(m[2]), m[3]) for m in BLOCK.finditer(screen)}
    if 'Current session' not in found or 'Current week (all models)' not in found:
        raise ValueError('usage screen not recognized')
    rows = []
    for key, label in (('Current session', '5h'), ('Current week (all models)', 'Weekly')):
        used, resets = found[key]
        if used > 100 or used != 0 and not resets:
            raise ValueError('invalid or incomplete usage block')
        rows.append({'label': label, 'used': used, 'left': 100 - used, 'resets': resets})
    return rows


def tmuxctl_plain(screen):
    return re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', screen).replace('\xa0', ' ').replace('\r', '')


def claude_bin():
    found = shutil.which(config.CLAUDE_BIN)
    if found:
        return found
    local = config.HOME / '.local' / 'bin' / 'claude'
    if os.access(local, os.X_OK):
        return str(local)
    raise ValueError(f'claude CLI not found: {config.CLAUDE_BIN} (set PORTAL_CLAUDE_BIN)')


async def _tmux(*args, timeout=5.0):
    try:
        base = tmuxctl.base_cmd()
    except tmuxctl.TmuxError as e:
        raise ValueError(e.detail)
    proc = await asyncio.create_subprocess_exec(
        *base, *args,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=tmuxctl.child_env())
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 1, ''
    return proc.returncode, out.decode('utf-8', 'replace')


async def _screen():
    _, out = await _tmux('capture-pane', '-p', '-t', f'={SESSION}:')
    return out


async def _start_session():
    binary = claude_bin()
    await _tmux('kill-session', '-t', f'={SESSION}')
    cwd = str(config.PORTAL_ROOTS[0]) if config.PORTAL_ROOTS else str(config.HOME)
    rc, _ = await _tmux('new-session', '-d', '-s', SESSION, '-x', '120', '-y', '50', '-c', cwd, '--', binary)
    if rc:
        raise ValueError('could not start service session')
    for _ in range(60):
        await asyncio.sleep(.5)
        screen = await _screen()
        if 'trust this folder' in screen:
            raise ValueError('Claude asks to trust the folder')
        if re.search(r'^❯', screen, re.M):
            return
    raise ValueError('Claude did not start')


async def _ask_usage():
    await _tmux('send-keys', '-t', f'={SESSION}:', '-l', '/usage')
    await asyncio.sleep(.6)
    await _tmux('send-keys', '-t', f'={SESSION}:', 'Enter')
    last = ''
    for _ in range(40):
        await asyncio.sleep(.5)
        last = await _screen()
        try:
            return parse(last)
        except ValueError:
            continue
    return parse(last)


async def read_cli():
    try:
        await _start_session()
        return await _ask_usage()
    finally:
        await _tmux('kill-session', '-t', f'={SESSION}')


def keeper_enabled():
    chosen = os.environ.get('PORTAL_USAGE_KEEPER')
    if chosen is not None:
        return chosen == '1'
    return config.CHAT_MODE == 'agent' and __file__.startswith(('/opt/agent-portal/', '/app/app/'))


def remember_kept(rows):
    _load_saved()
    labels = {r['label'] for r in rows}
    older = [dict(observed_at=_mem['at']) | r for r in _mem['rows'] or [] if r['label'] not in labels]
    remember(rows + older, 'claude_cli_usage')


def _fresh():
    best = freshest()
    return best is not None and time.time() - best[1] < KEEP_FRESH


async def _keep_once():
    """Ask a running chat first. A separate Claude process costs about 240 MB, so it starts only when no chat can answer, and ends at once."""
    if _fresh():
        return
    await _refresh()
    if _fresh() or time.time() - _flight['cli_at'] < CLI_EVERY:
        return
    _flight['cli_at'] = time.time()
    await _read_cli_once()


async def _keep_forever():
    await asyncio.sleep(KEEP_DELAY)
    while True:
        try:
            await _keep_once()
        except Exception:
            log.exception('usage keeper failed')
        await asyncio.sleep(KEEP_EVERY)


@contextlib.asynccontextmanager
async def lifespan():
    task = asyncio.create_task(_keep_forever()) if keeper_enabled() else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _agent_row(label, window):
    if not isinstance(window, dict):
        return None
    try:
        said = window.get('utilization_precise')
        said = window.get('utilization', window.get('used_percentage')) if said is None else said
        used = max(0, min(100, round(float(said))))
        at = window.get('resets_at')
        if isinstance(at, str):
            at = datetime.fromisoformat(at).timestamp()
        resets = int(at) if at is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return {'label': label, 'used': used, 'left': 100 - used, 'resets': None, 'resets_at': resets}


def agent_rows(limits):
    rows = [_agent_row(label, limits.get(key)) for label, key, _ in WINDOWS]
    return [r for r in rows if r is not None] or None


FRESH = 20.0          # a reading younger than this is served as it is
WAIT_FIRST = 8.0      # with nothing remembered at all, wait this long for the first reading
ASK_TIMEOUT = 6.0     # one running chat gets this long to answer get_usage
CLI_EVERY = 600.0     # the slow Claude CLI reading is the last resort and runs at most this often
_mem: dict = {'rows': None, 'at': 0.0, 'source': None, 'loaded': False}
_flight: dict = {'task': None, 'cli_at': 0.0}


def _saved_path():
    return config.HOME / '.local/state/agent-portal/usage-last.json'


def _load_saved():
    if _mem['loaded']:
        return
    _mem['loaded'] = True
    try:
        data = json.loads(_saved_path().read_text())
        if isinstance(data.get('rows'), list) and isinstance(data.get('at'), (int, float)):
            rows = with_resets(data['rows'], data['at'])
            _mem.update(rows=rows, at=float(data['at']), source=data.get('source'))
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        pass


def remember(rows, source='claude_agent'):
    """Keep the newest reading in memory and on disk, so a restart of the portal does not erase the limits."""
    now = time.time()
    previous = freshest()
    rows = with_resets(rows, now, previous[0] if previous else ())
    _mem.update(rows=rows, at=now, source=source, loaded=True)
    try:
        path = _saved_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name('.tmp-usage')
        temp.write_text(json.dumps({'rows': rows, 'at': now, 'source': source}))
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except OSError:
        log.warning('usage reading could not be saved')


def freshest():
    """(rows, time, source) of the newest reading from the memory, the disk or the rate-limit events of running chats, else None."""
    _load_saved()
    saved = _mem['rows'] or []
    by_label = {r['label']: r for r in saved}
    rates = agentctl.usage_now()
    changed = False
    for label, key, _ in WINDOWS:
        event = rates.get(key)
        row = _agent_row(label, event)
        if row is None:
            continue
        seen = event.get('seen') or 0
        old = by_label.get(label)
        if old is None or seen > old.get('observed_at', _mem['at']):
            row['observed_at'] = seen
            if old and 0 < old['used'] - row['used'] <= ROUNDING and abs((row['resets_at'] or 0) - (old.get('resets_at') or 0)) <= SAME_WINDOW:
                row.update(used=old['used'], left=old['left'])
            by_label[label] = with_resets([row], seen, [old] if old else [])[0]
            changed = True
    if not saved and len(by_label) != len(WINDOWS):
        return None
    if changed:
        rows = [dict(observed_at=_mem['at']) | by_label[label] for label, _, _ in WINDOWS if label in by_label]
        return rows, _oldest(rows), 'claude_agent'
    return (saved, _oldest(saved), _mem['source']) if saved else None


def _oldest(rows):
    """The age a reading is shown with is that of its oldest window; one that has already reset is known to be empty and does not count."""
    now = time.time()
    running = [r for r in rows if not (r.get('resets_at') and r['resets_at'] <= now)]
    return min(r.get('observed_at', _mem['at']) for r in running or rows)


def settle(rows, now):
    """A window whose reset time has passed starts again from zero: show that instead of the old figure."""
    out = []
    for row in rows:
        row = dict(row)
        if row.get('resets_at') and row['resets_at'] <= now:
            row.update(used=0, left=100, resets=None, resets_at=None, expired=True)
        out.append(row)
    return out


def _measured(limits):
    """When a newer CLI asked the server for these figures, or None for one that only repeats what its replies said."""
    try:
        return min(time.time(), datetime.fromisoformat(limits['seven_day_breakdown']['as_of']).timestamp())
    except (KeyError, TypeError, ValueError):
        return None


async def _ask_chat(chat):
    working = bool(chat.busy)
    reply = await chat.request('get_usage', timeout=ASK_TIMEOUT)
    limits = reply.get('rate_limits') or {}
    rows = agent_rows(limits) or []
    measured = _measured(limits)
    return [row | {'observed_at': measured} for row in rows] if measured else rows, working


def _merge(old, said, now):
    """The row to keep for one window: `old` is the remembered one or None, `said` is [(row, the chat was working)].

    A row that carries `observed_at` was measured by the server at that moment. One without it repeats what the chat heard with its last
    reply, so answers differ from chat to chat: within one window the share only grows, therefore the highest wins and only a working chat
    proves that it holds now."""
    expired = bool(old and old.get('resets_at') and old['resets_at'] <= now)
    said = [(row, working) for row, working in said if not row.get('resets_at') or row['resets_at'] > now]
    if not said:
        return old
    top, _ = max(said, key=lambda pair: (pair[0].get('resets_at') or 0, pair[0]['used']))
    end = top.get('resets_at') or 0
    said = [(row, working) for row, working in said if end - (row.get('resets_at') or 0) <= SAME_WINDOW]
    proof = max((row.get('observed_at') or (now if working else 0) for row, working in said if row['used'] >= top['used'] - ROUNDING), default=0)
    if old is None or expired:
        return top | {'observed_at': proof or now - KEEP_FRESH}
    known = old.get('resets_at') or 0
    if end > known + SAME_WINDOW:
        return top | {'observed_at': proof or old['observed_at']}
    if known and end < known - SAME_WINDOW:
        return old
    if top['used'] < old['used'] - ROUNDING:
        newer = [row for row, _ in said if row.get('observed_at', 0) > old['observed_at']]
        return max(newer, key=lambda row: row['observed_at']) if newer else old
    used, at = max(old['used'], top['used']), max(old['observed_at'], proof)
    if used == old['used'] and at == old['observed_at']:
        return old
    return top | {'used': used, 'left': 100 - used, 'observed_at': at}


def _take(answers):
    now = time.time()
    best = freshest()
    kept = {r['label']: dict(observed_at=_mem['at']) | r for r in best[0]} if best else {}
    rows, changed = [], False
    for label, _, _ in WINDOWS:
        old = kept.get(label)
        row = _merge(old, [(r, working) for found, working in answers for r in found if r['label'] == label], now)
        changed = changed or row is not old
        if row is not None:
            rows.append(row)
    if changed and rows:
        remember(rows)


async def _refresh():
    live = [c for c in agentctl.hub.chats.values() if c.alive and c.ready and getattr(c, 'engine', 'claude') != 'agy']
    answers = await asyncio.gather(*(_ask_chat(c) for c in live), return_exceptions=True)
    _take([a for a in answers if not isinstance(a, BaseException)])
    if _fresh() or keeper_enabled():
        return
    cli = _flight.get('cli')
    if (cli is None or cli.done()) and time.time() - _flight['cli_at'] >= CLI_EVERY:
        _flight['cli_at'] = time.time()
        _flight['cli'] = asyncio.ensure_future(_read_cli_once())


async def _read_cli_once():
    try:
        remember_kept(await asyncio.wait_for(read_cli(), 50))
    except (ValueError, asyncio.TimeoutError, OSError) as error:
        log.warning('usage reading failed: %s', str(error) or 'timeout')


def start_refresh():
    task = _flight['task']
    if task is None or task.done():
        _flight['task'] = task = asyncio.ensure_future(_refresh())
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    return task


async def agent_get(refresh=False):
    """Answer at once from the newest reading and refresh behind it; wait only when there has never been a reading."""
    now = time.time()
    best = freshest()
    task = None
    if refresh or best is None or now - best[1] > FRESH and now - _flight.get('asked', 0.0) > FRESH:
        _flight['asked'] = now
        task = start_refresh()
    if best is None and task is not None:
        try:
            await asyncio.wait_for(asyncio.shield(task), WAIT_FIRST)
        except (asyncio.TimeoutError, Exception):
            pass
        best = freshest()
    running = any(t is not None and not t.done() for t in (_flight['task'], _flight.get('cli')))
    if best is None:
        live = any(c.alive and c.ready and getattr(c, 'engine', 'claude') != 'agy' for c in agentctl.hub.chats.values())
        return {'ok': False, 'rows': [], 'checked_at': now, 'last_ok_at': None, 'source': 'claude_agent', 'refreshing': running,
                'error': 'Reading the limits…' if running else 'Open a chat to see the limits' if not live else 'No reading yet'}
    rows, at, source = best
    return {'ok': True, 'rows': settle(rows, now), 'checked_at': at, 'last_ok_at': at, 'error': None, 'source': source or 'claude_agent',
            'refreshing': running, 'age': max(0, int(now - at))}


async def get(refresh=False):
    if config.CHAT_MODE == 'agent':
        return await agent_get(refresh)
    if not refresh:
        fast = await asyncio.to_thread(statusline.read)
        if fast:
            _state['anchors'] = fast[1]
            return {'ok': True, 'rows': fast[1], 'checked_at': fast[0], 'last_ok_at': fast[0], 'error': None, 'source': 'claude_statusline'}
    async with _lock:
        now = time.time()
        if refresh or _state['checked'] is None or now - _state['checked'] > TTL:
            _state['checked'] = now
            try:
                rows = await asyncio.wait_for(read_cli(), 60)
                now = time.time()
                _state['data'] = _state['anchors'] = with_resets(rows, now, _state.get('anchors') or ())
                _state['checked'] = _state['ok_at'] = now
                _state['error'] = None
            except (ValueError, asyncio.TimeoutError, OSError) as e:
                _state['data'] = None
                _state['error'] = str(e) or 'timeout'
                log.warning('usage check failed: %s', _state['error'])
        return {
            'ok': _state['data'] is not None,
            'rows': settle(_state['data'] or [], time.time()),
            'checked_at': _state['checked'],
            'last_ok_at': _state['ok_at'],
            'error': _state['error'],
            'source': 'claude_cli_usage',
        }
