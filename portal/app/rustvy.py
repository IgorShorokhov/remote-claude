"""Rustvy: chat on the provider's Claude models, open to every account.

The agent loop and the transcript draw with the same code as API Agent, but every account gets its own chats, its own folder
and its own SQLite file, so one account never sees another's history. The provider key is not this section's property: it is
read from the API Agent settings, and only API Agent can change it. A new chat starts as Auto: the first message is where the
Decision model picks a family (Sonnet, Opus or Fable) and an effort once, and the chat keeps them for its whole life.
"""
import base64
import contextlib
import json
import os
import re
import shutil
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from . import api_agent_run, api_agent_tools, config, decision, identity, limits, outbox, personal, provider_store, uploads, users
from .transcript import status as transcript_status

DEFAULT_PROVIDER_URL = 'https://rustvy.com/v1'
DEFAULT_PROVIDER_NAME = 'rustvy'
vendor = provider_store.vendor
model_label = provider_store.model_label
validate_base_url = provider_store.validate_base_url
write_private = provider_store.write_private

AUTO = 'auto'
# The levels the request builder forwards to the provider (api_agent_run); a level outside this list would be dropped silently.
EFFORTS = api_agent_run.EFFORTS
PAGE_ITEMS = 200
UPLOAD_MAX = 250 * 1024 * 1024
ATTACHMENTS = 'attachments'
SHOWN_KINDS = provider_store.CLASSIC_SHOWN_KINDS
DEFAULT_TITLES = ('New chat', 'New Rustvy chat')

# The families this section offers, newest first, with the kind of request each one is for. A family the provider does not
# list right now is left out of the menu instead of failing when a message is sent.
FAMILIES = (
    ('claude-opus-5-5', 'Opus', 'A hard task: large or multi-file changes, architecture, difficult debugging, deep maths, long research.'),
    ('claude-sonnet-5.5', 'Sonnet', 'An everyday task of moderate size: a function or a script, an explanation, a typical edit, a report.'),
    ('claude-fable-5-1', 'Fable', 'A broad task that needs long context and steady style: rewriting, summaries, documentation, reviewing a large text.'),
)
EFFORT_NOTES = {
    'low': 'A direct answer is enough; little or no deliberation is needed.',
    'medium': 'Some deliberation is needed, as for an ordinary task.',
    'high': 'Thorough step-by-step reasoning and checking of the result are needed.',
    'xhigh': 'The hardest requests: extensive step-by-step reasoning, many interdependent parts, careful verification of every result.',
    'max': 'The extreme end: a proof, a security audit, a plan where one missed detail ruins the whole answer.',
}
# One line under the models people reach for most; every other model still appears, just without a note.
FAMILY_NOTES = {model: text for model, _, text in FAMILIES}

QUESTIONS = {
    'model': {'type': 'choice', 'criteria': {('opus' if 'opus' in model else 'fable' if 'fable' in model else 'sonnet'): text
                                             for model, _, text in FAMILIES},
              'instructions': 'Which model is the right size for the request in the message? Prefer the smallest model that does the job well.'},
    'effort': {'type': 'choice', 'criteria': EFFORT_NOTES,
               'instructions': 'How much reasoning effort does the request in the message deserve?'},
}

_catalog = {'at': 0.0, 'rows': []}
_catalog_lock = threading.Lock()


class ChatInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    title: str = Field(default='New chat', min_length=1, max_length=120)


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    model: str = Field(max_length=64)
    effort: str = Field(default='medium', max_length=16)


class MessageInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: str = Field(min_length=1, max_length=60000)
    model: str = Field(default=AUTO, max_length=64)
    effort: str = Field(default='medium', max_length=16)


def full(alias):
    return next((model for model, name, _ in FAMILIES if name.lower() == str(alias).lower()), None)


def base_dir():
    """This account's own Rustvy folder, inside the chat root the portal service may write to."""
    return users.chat_root().parent / 'rustvy' / users.uid()


def chat_dir(sid):
    return base_dir() / sid if re.fullmatch('[0-9a-f]{32}', sid or '') else base_dir()


def state_dir():
    path = Path(os.environ.get('PORTAL_RUSTVY_STATE', str(config.HOME / '.local/state/agent-portal/rustvy')))
    return provider_store.safe_state_dir(path, 'Rustvy local storage is unavailable')


def key_path():
    return Path(os.environ.get('PORTAL_RUSTVY_KEY_FILE', str(state_dir() / 'rustvy.key')))


def provider_path():
    return state_dir() / 'provider.json'


def transport_key():
    return provider_store.read_key_file(key_path(), 'The Rustvy key is unavailable')


def transport_client():
    return httpx.Client(timeout=300, trust_env=False, follow_redirects=False)


def provider_config():
    return provider_store.read_provider_file(
        provider_path(), DEFAULT_PROVIDER_URL, DEFAULT_PROVIDER_NAME, 'The Rustvy provider settings are unavailable'
    )


def write_provider(base_url):
    return provider_store.format_provider(base_url, DEFAULT_PROVIDER_URL, DEFAULT_PROVIDER_NAME)


def provider_status():
    return provider_store.status_snapshot(key_path(), transport_key, provider_config())


@contextlib.contextmanager
def provider_stream(payload):
    with provider_store.stream_chat(transport_client, provider_config()['base_url'], transport_key(), payload) as response:
        yield response


def provider_ask(payload):
    return provider_store.ask_chat(transport_client, provider_config()['base_url'], transport_key(), payload)


def db_path():
    return state_dir() / (users.uid() + '.sqlite3')


def outbox_dir(sid):
    return chat_dir(sid) / 'outbox'


def folder(path):
    """A folder of this account's own, 0700 at every level.

    The portal runs with umask 0117, which takes the execute bit away from every mkdir, and the levels that mkdir(parents=True)
    makes keep the default mode: a folder born that way is 0660 and nothing inside it can be opened at all. So every missing
    level is made and fixed here, and an older level left behind the same way is fixed too."""
    missing, probe = [], path
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    for part in reversed(missing):
        try:
            part.mkdir()
        except FileExistsError:
            pass
        os.chmod(part, 0o700)
    os.chmod(path, 0o700)
    return path


@contextlib.contextmanager
def database():
    path = db_path()
    folder(path.parent)
    fresh = not path.exists()
    db = sqlite3.connect(path, timeout=10)
    if fresh:
        os.chmod(path, 0o600)  # the service umask 0117 would leave the file group-readable; a chat database is the account's alone
    db.row_factory = sqlite3.Row
    try:
        db.execute('CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, title TEXT NOT NULL, model TEXT NOT NULL, '
                   'effort TEXT NOT NULL, chosen INTEGER NOT NULL DEFAULT 0)')
        db.execute('CREATE TABLE IF NOT EXISTS events (n INTEGER PRIMARY KEY, sid TEXT NOT NULL, kind TEXT NOT NULL, '
                   "text TEXT NOT NULL, ts TEXT NOT NULL, client_id TEXT, extra TEXT NOT NULL DEFAULT '')")
        yield db
        db.commit()
    finally:
        db.close()


def event(db, sid, kind, text, client_id=None, extra=None):
    db.execute('INSERT INTO events(sid,kind,text,ts,client_id,extra) VALUES (?,?,?,?,?,?)',
               (sid, kind, text, datetime.now(timezone.utc).isoformat(), client_id, json.dumps(extra) if extra else ''))


def get_chat(db, sid):
    if not re.fullmatch('[0-9a-f]{32}', sid or ''):
        raise HTTPException(404, 'Chat not found')
    row = db.execute('SELECT * FROM chats WHERE id=?', (sid,)).fetchone()
    if not row:
        raise HTTPException(404, 'Chat not found')
    return dict(row)


def rows_of(db, sid):
    out = []
    for r in db.execute('SELECT * FROM events WHERE sid=? ORDER BY n', (sid,)):
        try:
            extra = json.loads(r['extra']) if r['extra'] else {}
        except ValueError:
            extra = {}
        out.append({'n': r['n'], 'kind': r['kind'], 'text': r['text'], 'ts': r['ts'], 'client_id': r['client_id'],
                    'extra': extra if isinstance(extra, dict) else {}})
    return out


page_items = provider_store.classic_page_items


def run_key(sid):
    """API Agent keys its runs by chat id alone; Rustvy adds the account so two accounts never share a turn."""
    return users.uid() + ':' + sid


def running(sid):
    return api_agent_run.running(run_key(sid))


UNANSWERED = ('The provider did not return its model list, so the choice cannot be checked. '
              'Its key may be refused or it may be down; try again shortly.')


def require_listed(model: str) -> None:
    """The model must be one the provider lists. An empty list means the provider did not answer (refused key, outage), which is
    not the same as the model being missing, so it gets its own answer rather than "does not list this model"."""
    rows = available()
    if not rows:
        raise HTTPException(503, UNANSWERED)
    if model not in [row['id'] for row in rows]:
        raise HTTPException(422, 'The provider does not list this model')


def available():
    """Every model the provider lists, with the reasoning levels that model actually accepts. One web request a minute at most.

    The provider's own `reasoning_levels` field is the source of truth when it is there: a model without `medium` must not be
    offered `medium`, because the request builder would forward a level the model refuses. Since 20 November 2026 rustvy.com
    sends no such field at all — every model came back with an empty list and the effort menu disappeared for all of them,
    although the provider accepted every level for every model when asked. So a model that names no levels is read as
    "this list does not say", and offers every level; only a model that states a list gets exactly that list.
    """
    with _catalog_lock:
        age = datetime.now(timezone.utc).timestamp() - _catalog['at']
        if _catalog['rows'] and age < 60:
            return _catalog['rows']
    listed = []
    try:
        with httpx.Client(timeout=20, trust_env=False, follow_redirects=False) as client:
            response = client.get(provider_config()['base_url'] + '/models',
                                  headers={'Authorization': 'Bearer ' + transport_key()})
        if response.status_code == 200:
            listed = response.json()['data']
    except (httpx.HTTPError, ValueError, KeyError, TypeError, HTTPException):
        listed = []
    rows = []
    for item in listed:
        try:
            model = item['id']
        except (KeyError, TypeError):
            continue
        if not isinstance(model, str) or not model or 'embedding' in model.lower():
            continue
        levels = item.get('reasoning_levels')
        levels = [level for level in levels if level in EFFORTS] if isinstance(levels, list) else []
        if not isinstance(item.get('reasoning_levels'), list):
            # No list at all is "not said", not "no levels": the provider answers 200 to every level for every model it lists
            # (checked 20 November 2026 for all 18), so hiding the menu would take a working choice away from the person.
            levels = list(EFFORTS)
        elif not levels:
            levels = list(EFFORTS)
        # The provider's own provider_label says "OpenAI" for every model, so it is no guide; the maker comes from the id, and a
        # name nobody listed reads as its own prefix rather than a pile called "Other".
        group = vendor(model)
        if group == 'Other':
            prefix = model.split('/', 1)[0].split('-', 1)[0]
            group = prefix[:1].upper() + prefix[1:] if prefix else 'Other'
        rows.append({'id': model, 'label': model_label(model), 'group': group, 'note': FAMILY_NOTES.get(model, ''),
                     'efforts': levels, 'vision': 'image' in (item.get('modalities') or []),
                     'context_k': item.get('context_k') or 0, 'free': bool(item.get('free'))})
    with _catalog_lock:
        if rows:
            _catalog.update({'at': datetime.now(timezone.utc).timestamp(), 'rows': rows})
        return rows or _catalog['rows']


def levels_of(model):
    """The reasoning levels the provider lists for one model; empty when the model takes no effort at all."""
    row = next((item for item in available() if item['id'] == model), None)
    return list(row['efforts']) if row else []


def fit_effort(model, effort):
    """The level to send for this model: the asked one when the model accepts it, otherwise the nearest level it does accept.

    A model that lists no levels gets None, and the request builder then sends no `reasoning_effort` field at all.
    """
    levels = levels_of(model)
    if not levels:
        return None
    if effort in levels:
        return effort
    rank = [level for level in EFFORTS if level in levels]
    if not rank:
        return None
    asked = EFFORTS.index(effort) if effort in EFFORTS else 1
    # On a tie (asked "medium", model offers "low" and "high") the stronger level wins: a request loses far more from too little
    # deliberation than from too much.
    return min(rank, key=lambda level: (abs(EFFORTS.index(level) - asked), -EFFORTS.index(level)))


def choose(text):
    """Auto for one chat: the Decision model answers which family and which effort fit the first message. Any failure falls
    back to Sonnet, so sending a message waits for Google a few seconds at most, never for the provider."""
    alias, effort, source = 'sonnet', 'medium', 'default'
    key = decision.read_key()
    if key and (text or '').strip():
        try:
            answers = decision.call(key, decision.INTRO + text.strip()[:decision.TEXT_LIMIT], QUESTIONS)
        except decision.DecisionError:
            answers = {}
        for name, allowed in (('model', {name.lower() for _, name, _ in FAMILIES}), ('effort', set(EFFORTS))):
            item = answers.get(name) if isinstance(answers, dict) else None
            if not isinstance(item, dict) or item.get('choice') not in allowed:
                continue
            confidence = item.get('confidence')
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or confidence < decision.MIN_CONFIDENCE:
                continue
            if name == 'model':
                alias = item['choice']
            else:
                effort = item['choice']
            source = 'decision'
    listed = {row['id'] for row in available()}
    model = full(alias)
    if listed and model not in listed:
        model = next((m for m in (full('sonnet'), *[f[0] for f in FAMILIES]) if m in listed), None)
    if not model:
        # The three Claude families are all the key offers: take the best model the provider does list, so Auto still works.
        ranked = sorted((row for row in available() if row['efforts']), key=lambda r: (-len(r['efforts']), r['id']))
        model = ranked[0]['id'] if ranked else None
    if not model:
        raise HTTPException(503, 'The provider lists no model at all; check the Rustvy key')
    return {'model': model, 'effort': fit_effort(model, effort), 'source': source}


def command_runner(sid):
    """The chat's workspace factory, decided in the request (the run thread has no account of its own). The owner gets the
    runner API Agent uses. Any other account would run commands as the server's own user, with the owner's files, keys and
    sessions in reach, so it gets a confined workspace: no shell, file tools only inside its chat folder, public web only."""
    root = folder(chat_dir(sid))
    confined = not users.is_primary()
    return lambda cancel: api_agent_tools.Workspace(root, cancel, confined=confined)


def note(sid):
    from . import skills
    listed = '\n'.join(f"- {item['name']}: {item['description']}" for item in skills.catalog())
    if users.is_primary():
        tools = (f'Your tools run on this server (Ubuntu VPS), starting in this chat\'s folder {chat_dir(sid)}: bash, read_file, '
                 'write_file, edit_file, glob, grep, web_fetch, web_search and skill.')
    else:
        tools = (f'Your tools: read_file, write_file, edit_file, glob and grep inside this chat\'s folder {chat_dir(sid)} only, '
                 'web_fetch and web_search for the public internet, and skill. There is no shell: you cannot run commands or '
                 'programs, so do the work in your answer and in files.')
    return (
        '\n\nYou are Rustvy in the web portal: a chat with its own history, on a model chosen for this chat when its first message '
        f'arrived. {tools} Read a file before you edit it; prefer edit_file to '
        'rewriting whole files. Files the account attaches are in ./attachments; their paths are listed in the first line of the '
        'message ("Attached files (read them first): ..."); pictures among them are shown to you. A file for the account to download '
        f'must be written to {outbox_dir(sid)} — a file left anywhere else in this folder shows no download card.'
        + ('\nSkills (load the matching one with the skill tool before you start):\n' + listed if listed else '')
    )


def system_prompt(sid):
    """The account's own instructions and memory, then what this section is: never another account's context."""
    sections = [identity.common(outbox=True, skills=False)]
    sections += [title + '\n\n' + identity.neutralize(body) for title, body in personal.parts()]
    return '\n\n'.join(sections) + '\n' + note(sid)


def attached(sid, text):
    """Pictures the account attached to this message, and only from this chat's own attachments folder."""
    first = text.split('\n', 1)[0]
    if not first.startswith('Attached files'):
        return []
    inside = chat_dir(sid) / ATTACHMENTS
    out = []
    for name in re.findall(r'(/[^\s,]+)', first)[:8]:
        target = Path(name)
        kind = api_agent_tools.IMAGE_TYPES.get(target.suffix.lower())
        try:
            allowed = target.resolve().parent == inside.resolve()
            if kind and allowed and target.is_file() and target.stat().st_size <= api_agent_tools.IMAGE_MAX:
                out.append(f'data:{kind};base64,' + base64.b64encode(target.read_bytes()).decode())
        except OSError:
            continue
    return out


def short_title(text):
    lines = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith('Attached files')]
    title = re.sub(r'\s+', ' ', lines[0] if lines else 'Files')
    return title if len(title) <= 60 else title[:57].rsplit(' ', 1)[0] + '…'


def listing(sid):
    # listing() looks inside a chat folder and appends the outbox name itself; handing it the outbox folder gives an empty list.
    return outbox.listing(chat_dir(sid))


def build_router():
    router = APIRouter(prefix='/api/rustvy')

    @router.get('/status')
    def status(request: Request):
        state = provider_status()
        rows = available() if state['ready'] else []
        can_configure = request.scope.get('portal', {}).get('role') == 'admin'
        return {'ready': state['ready'] and bool(rows), 'provider': state['provider'],
                'provider_status': state.get('provider_status', ''), 'key_status': state['key_status'],
                'can_configure': can_configure, 'models': rows, 'efforts': list(EFFORTS), 'auto': decision.available(),
                'key_note': 'Only the owner can set or change the Rustvy key'}

    @router.post('/config')
    async def configure(request: Request):
        if request.scope.get('portal', {}).get('role') != 'admin':
            raise HTTPException(403, 'Only the owner can configure Rustvy')
        from . import rustvy_config
        try:
            key, replace, base_url = provider_store.parse_config_payload(await request.body())
        except (ValueError, UnicodeError):
            raise HTTPException(422, 'Invalid configuration format') from None
        try:
            rustvy_config.install(__import__('io').StringIO(key), replace=replace, base_url=base_url)
        except ValueError as error:
            if 'подтверждения replace' in str(error):
                raise HTTPException(409, 'A key or provider is already set; tick Replace to change it') from None
            raise HTTPException(409, 'Another key is already set; overwriting is not allowed') from None
        except OSError:
            raise HTTPException(503, 'Configuration storage unavailable') from None
        with _catalog_lock:
            _catalog.update({'at': 0.0, 'rows': []})
        return {'ok': True}

    @router.get('/models')
    def model_list():
        return {'models': available(), 'efforts': list(EFFORTS), 'auto': decision.available()}

    @router.get('/chats')
    def chats():
        with database() as db:
            rows = [dict(row) for row in db.execute('SELECT * FROM chats ORDER BY rowid DESC')]
        return {'chats': [{**row, 'running': running(row['id'])} for row in rows]}

    @router.post('/chats', status_code=201)
    def create(body: ChatInput):
        sid = uuid.uuid4().hex
        with database() as db:
            db.execute('INSERT INTO chats(id,title,model,effort,chosen) VALUES (?,?,?,?,0)', (sid, body.title, '', 'medium'))
        folder(chat_dir(sid))
        return {'id': sid, 'title': body.title, 'model': '', 'effort': 'medium', 'chosen': 0}

    @router.patch('/chats/{sid}')
    def rename(sid: str, body: ChatInput):
        with database() as db:
            get_chat(db, sid)
            db.execute('UPDATE chats SET title=? WHERE id=?', (body.title, sid))
            return get_chat(db, sid)

    @router.delete('/chats/{sid}')
    def delete(sid: str):
        api_agent_run.remove(run_key(sid))
        with database() as db:
            get_chat(db, sid)
            db.execute('DELETE FROM events WHERE sid=?', (sid,))
            db.execute('DELETE FROM chats WHERE id=?', (sid,))
        shutil.rmtree(chat_dir(sid), ignore_errors=True)
        return {'ok': True}

    @router.put('/chats/{sid}/settings')
    def settings(sid: str, body: SettingsInput):
        if body.effort == 'default':
            body.effort = 'medium'  # the menu calls it "Effort: auto"; it is a state, not a level the provider knows
        if body.effort not in EFFORTS:
            raise HTTPException(422, 'Unknown effort')
        with database() as db:
            get_chat(db, sid)
        if body.model == AUTO:
            with database() as db:
                db.execute('UPDATE chats SET model=?,effort=?,chosen=0 WHERE id=?', ('', body.effort, sid))
            return {'id': sid, 'model': '', 'effort': body.effort, 'chosen': 0}
        require_listed(body.model)
        # The chat keeps the level the model accepts, so the button never shows a level that would be dropped on the way out.
        effort = fit_effort(body.model, body.effort) or 'medium'
        with database() as db:
            db.execute('UPDATE chats SET model=?,effort=?,chosen=1 WHERE id=?', (body.model, effort, sid))
        return {'id': sid, 'model': body.model, 'effort': effort, 'chosen': 1}

    def transcript(sid, after=None, before=None):
        with database() as db:
            get_chat(db, sid)
            rows = rows_of(db, sid)
        busy = running(sid)
        items = page_items(rows, busy)
        visible, start, total = provider_store.classic_slice_transcript(items, after, before, PAGE_ITEMS)
        return {'session_id': sid, 'bound': True, 'file': True, 'size': total, 'next': total, 'start': start,
                'items': visible, 'status': transcript_status(items) if busy else 'idle'}

    @router.get('/chats/{sid}/transcript')
    def chat_transcript(sid: str, after: int | None = None, before: int | None = None, tail: int = 0, state: str = ''):
        return transcript(sid, after, before)

    @router.get('/sessions/{sid}/transcript')
    def session_transcript(sid: str, after: int | None = None, before: int | None = None, tail: int = 0, state: str = ''):
        # The dialogue asks a chat for its history the same way it asks Code Web, so both shapes answer here.
        return transcript(sid, after, before)

    @router.get('/sessions/{sid}/prompt')
    def session_prompt(sid: str):
        with database() as db:
            get_chat(db, sid)
        return {'prompt': None}

    @router.get('/chats/{sid}/live')
    def live(sid: str):
        with database() as db:
            get_chat(db, sid)
            count = db.execute('SELECT COUNT(*) FROM events WHERE sid=?', (sid,)).fetchone()[0]
            spent = [json.loads(r['extra']).get('usage') or {} for r in
                     db.execute("SELECT extra FROM events WHERE sid=? AND kind='usage' ORDER BY n", (sid,))]
        run = api_agent_run.RUNS.get(run_key(sid))
        state = run.live() if run else {'running': False}
        state['usage'] = {'context': spent[-1].get('prompt_tokens', 0) if spent else 0,
                          'input': sum(u.get('prompt_tokens') or 0 for u in spent),
                          'output': sum(u.get('completion_tokens') or 0 for u in spent)}
        try:
            secret = transport_key()
        except HTTPException:
            secret = ''
        if state.get('text') and secret:
            state['text'] = state['text'].replace(secret, '[provider key hidden]')
        return {**state, 'events': count}

    @router.post('/chats/{sid}/messages', status_code=202)
    def send(sid: str, body: MessageInput):
        limits.refuse_unmetered()
        if not provider_status()['ready'] or not available():
            raise HTTPException(503, 'provider not connected · no key set')
        if body.effort == 'default':
            body.effort = 'medium'
        if body.effort not in EFFORTS:
            raise HTTPException(422, 'Unknown effort')
        with database() as db:
            saved = get_chat(db, sid)
        mode = body.model or AUTO
        if mode != AUTO:
            require_listed(mode)
        match = re.search(r'\n\n<portal-message-id>([0-9a-f-]{36})</portal-message-id>$', body.text)
        text = body.text[:match.start()] if match else body.text
        client_id = match[1] if match else None
        with database() as db:
            if client_id and db.execute('SELECT 1 FROM events WHERE sid=? AND client_id=?', (sid, client_id)).fetchone():
                raise HTTPException(409, 'The message was already sent; check the history, no automatic retry')
            joined = running(sid)
            if joined:
                event(db, sid, 'user', text, client_id)
        # A message sent while the chat works joins the running turn; the model reads it before its next step.
        if joined and api_agent_run.add_message(run_key(sid), text):
            return {'ok': True, 'started': False, 'joined': True}
        with database() as db:
            # A chat that has already been given a model keeps it: Auto chooses once, at the first message.
            # `send` is what the provider is told; `effort` is what the chat keeps for its button. A model that lists no reasoning
            # levels gets no effort field at all, and the chat still shows a sensible level.
            if mode != AUTO:
                model, send, source = mode, fit_effort(mode, body.effort), 'fixed'
            elif saved['chosen'] and saved['model']:
                model, send, source = saved['model'], fit_effort(saved['model'], saved['effort']), 'chat'
            else:
                picked = choose(text)
                model, send, source = picked['model'], picked['effort'], picked['source']
            effort = send or 'medium'
            if not joined:  # saved above when the turn it meant to join ended a moment before
                event(db, sid, 'user', text, client_id)
            db.execute('UPDATE chats SET model=?,effort=?,chosen=1 WHERE id=?', (model, effort, sid))
            if saved['title'] in DEFAULT_TITLES:
                db.execute('UPDATE chats SET title=? WHERE id=?', (short_title(text), sid))
            rows = rows_of(db, sid)
        folder(chat_dir(sid))
        request = {'model': model, 'effort': send, 'messages': api_agent_run.history(rows),
                   'images': attached(sid, text), 'post': provider_stream}
        prompt = system_prompt(sid)
        secret = transport_key()
        # The run thread is outside the request's context; the account is captured here, so the turn writes to this
        # account's database and folder even though the caller's account variable is gone by then.
        account_token = users.current.get()

        def save(kind, text_, extra):
            token = users.current.set(account_token)
            try:
                with database() as db:
                    event(db, sid, kind, text_.replace(secret, '[provider key hidden]'),
                          extra=json.loads(json.dumps(extra or {}).replace(secret, '[provider key hidden]')) or None)
            finally:
                users.current.reset(token)

        if api_agent_run.start(run_key(sid), client_id, request, save, prompt, command_runner(sid), provider_ask) is None:
            raise HTTPException(409, 'This chat is already working')
        return {'ok': True, 'started': True, 'model': model, 'effort': effort, 'source': source}

    @router.post('/chats/{sid}/stop')
    def stop(sid: str):
        with database() as db:
            get_chat(db, sid)
        return {'stopped': api_agent_run.stop(run_key(sid))}

    @router.post('/chats/{sid}/compact')
    def compact(sid: str, parsed: provider_store.CompactInput):
        limits.refuse_unmetered()
        if parsed.confirm != sid or not parsed.confirm_idle:
            raise HTTPException(400, 'Confirm the chat is idle')
        if running(sid):
            raise HTTPException(409, 'Stop the task before compacting')
        if not provider_status()['ready']:
            raise HTTPException(503, 'provider not connected · no key set')
        with database() as db:
            chat = get_chat(db, sid)
            rows = rows_of(db, sid)
        if not api_agent_run.history(rows):
            raise HTTPException(409, 'Nothing to compact yet')
        model = chat['model'] if chat['chosen'] and chat['model'] else (available()[0]['id'] if available() else '')
        if not model:
            raise HTTPException(503, UNANSWERED)
        effort = fit_effort(model, chat['effort'] or 'medium')
        secret = transport_key()
        account_token = users.current.get()

        def save(kind, text_, extra):
            token = users.current.set(account_token)
            try:
                with database() as db:
                    event(db, sid, kind, text_.replace(secret, '[provider key hidden]'),
                          extra=json.loads(json.dumps(extra or {}).replace(secret, '[provider key hidden]')) or None)
            finally:
                users.current.reset(token)

        if api_agent_run.compact(
            run_key(sid), model, effort, rows, provider_store.clean_instructions(parsed.instructions),
            save, provider_ask, scrub=lambda s: s.replace(secret, '[provider key hidden]')
        ) is None:
            raise HTTPException(409, 'This chat is already working')
        return {'started': True}

    @router.get('/chats/{sid}/outbox')
    def outbox_list(sid: str):
        with database() as db:
            get_chat(db, sid)
        return {'files': listing(sid)}

    @router.get('/chats/{sid}/outbox/{name}')
    def outbox_file(sid: str, name: str):
        with database() as db:
            get_chat(db, sid)
        try:
            # open_file() takes the chat folder and appends the outbox name itself, like listing(); passing the outbox folder
            # makes _open_dir look for outbox/outbox and fail.
            fd, size = outbox.open_file(chat_dir(sid), name)
        except outbox.OutboxError as error:
            raise HTTPException(error.status, error.detail) from None
        # stream() is a generator of chunks; a plain Response would try to .encode() it whole.
        return StreamingResponse(outbox.stream(fd, size), media_type=outbox.media_type(name), headers=outbox.headers(name, size))

    @router.get('/chats/{sid}/uploads/raw')
    async def upload_progress(sid: str, upload: str = Query(..., max_length=36)):
        return uploads.received(upload)

    @router.post('/chats/{sid}/uploads/raw', status_code=201)
    async def upload(sid: str, request: Request, name: str = Query(..., max_length=200)):
        with database() as db:
            get_chat(db, sid)
        try:
            safe = uploads.clean_name(name)
        except uploads.UploadError as error:
            raise HTTPException(error.status, error.detail) from None
        declared = request.headers.get('content-length')
        if declared is not None and (not declared.isdigit() or int(declared) > UPLOAD_MAX):
            raise HTTPException(413, 'File is too large (max 250 MB)')
        place = folder(chat_dir(sid) / ATTACHMENTS)
        stem, dot, ext = uploads.split_name(safe)
        target, attempt = place / safe, 1
        while target.exists():
            attempt += 1
            if attempt > 1000:
                raise HTTPException(409, 'Too many files with this name')
            target = place / (f'{stem}-{attempt}{dot}{ext}')
        temp, size = place / ('.upload-' + uuid.uuid4().hex), 0
        try:
            with open(temp, 'wb') as stream:
                async for chunk in uploads.arriving(request):
                    size += len(chunk)
                    if size > UPLOAD_MAX:
                        raise HTTPException(413, 'File is too large (max 250 MB)')
                    stream.write(chunk)
            os.chmod(temp, 0o600)
            os.replace(temp, target)
        except OSError:
            raise HTTPException(503, 'The file was not saved') from None
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
        return {'path': str(target), 'name': target.name, 'size': size}

    @router.get('/usage')
    def usage():
        return {'available': False}

    return router