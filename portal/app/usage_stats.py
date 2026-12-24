"""Recorded tokens and their standard API price equivalent, separate from the subscription limit reading."""
import json
import logging
import os
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import config, ownership, users
from .history import HistoryIndex, UUID_RE
from .usage_periods import WINDOWS
from .usage_pricing import Tokens, api_cost, model_id, model_label

KEEP = 30 * 86400 + 3600
GENERAL_ID = 'general'
log = logging.getLogger('portal.usage')
CACHE_SECONDS = 15
_lock = threading.Lock()
_snapshot_lock = threading.Lock()
CACHE_VERSION = 1
CACHE_EVERY = 600.0
_files: dict[str, dict] = {}
_disk: dict = {'loaded': False, 'saved': 0.0, 'dirty': False}
_result: dict = {'at': 0.0, 'data': None}


@dataclass(frozen=True, slots=True)
class Record:
    when: float
    model: str
    tokens: Tokens
    sid: str
    latest: float
    final: bool
    provider: str = 'claude'

    def merge(self, other):
        best = max((self, other), key=lambda r: (r.final, r.latest, r.tokens.total, r.tokens, r.model))
        first = min((self, other), key=lambda r: (r.when, r.sid))
        return Record(first.when, best.model, best.tokens, first.sid, best.latest, best.final, best.provider)


def _record(raw, sid, subagent):
    if b'"usage"' not in raw:
        return None
    try:
        row = json.loads(raw)
        if not isinstance(row, dict) or row.get('type') != 'assistant' or row.get('isApiErrorMessage'):
            return None
        msg = row['message']
        if not isinstance(msg, dict) or not isinstance(msg.get('usage'), dict):
            return None
        model = msg.get('model') or 'unknown'
        key = msg.get('id') or row.get('requestId') or row.get('uuid')
        if not isinstance(key, str) or not key or not isinstance(model, str) or model.startswith('<'):
            return None
        when = datetime.fromisoformat(row['timestamp']).timestamp()
        origin = row.get('sessionId')
        if subagent or not isinstance(origin, str) or not UUID_RE.fullmatch(origin):
            origin = sid
        tokens = Tokens.from_usage(msg['usage'])
        if tokens.total:
            # The portal writes Antigravity (agy) chats in Claude's layout, marked with version "agy": that spending is Google's.
            provider = 'gemini' if row.get('version') == 'agy' else 'claude'
            return key, Record(when, model_id(model), tokens, origin, when, bool(msg.get('stop_reason')), provider)
    except (ValueError, KeyError, TypeError, OSError, OverflowError):
        pass
    return None


def _read_tail(path, entry, sid):
    try:
        with open(path, 'rb') as stream:
            stream.seek(entry['offset'])
            subagent = Path(path).parent.name == 'subagents'
            for raw in stream:
                if not raw.endswith(b'\n'):
                    break
                pair = _record(raw, sid, subagent)
                if pair:
                    key, rec = pair
                    old = entry['recs'].get(key)
                    entry['recs'][key] = old.merge(rec) if old else rec
                entry['offset'] += len(raw)
    except OSError:
        pass


def cache_path():
    return Path(os.environ.get('PORTAL_USAGE_CACHE', str(config.HOME / '.local/state/agent-portal/usage-cache.json')))


def _load_cache():
    """The journals of a month take gigabytes and the numbers in them a few megabytes: keep the numbers, so a restart reads only new lines."""
    if _disk['loaded']:
        return
    _disk['loaded'] = True
    try:
        data = json.loads(cache_path().read_text())
        if data['version'] != CACHE_VERSION or data['history'] != str(config.HISTORY_DIR):
            return
        for path, item in data['files'].items():
            recs = {key: Record(row[0], row[1], Tokens(*row[2]), *row[3:]) for key, row in item['recs'].items()}
            _files.setdefault(path, {'identity': tuple(item['identity']), 'offset': item['offset'], 'size': item['size'], 'mtime': item['mtime'], 'recs': recs})
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        _files.clear()
        log.warning('usage cache ignored')


def _save_cache():
    if not _disk['dirty'] or time.monotonic() - _disk['saved'] < CACHE_EVERY and _disk['saved']:
        return
    _disk.update(saved=time.monotonic(), dirty=False)
    files = {path: {'identity': e['identity'], 'offset': e['offset'], 'size': e['size'], 'mtime': e['mtime'],
                    'recs': {key: (r.when, r.model, r.tokens, r.sid, r.latest, r.final, r.provider) for key, r in e['recs'].items()}}
             for path, e in _files.items()}
    target = cache_path()
    temp = target.with_name('.tmp-' + target.name)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(json.dumps({'version': CACHE_VERSION, 'history': str(config.HISTORY_DIR), 'files': files}, separators=(',', ':')))
        os.replace(temp, target)
    except OSError:
        log.warning('usage cache could not be saved')


def general_path():
    return Path(os.environ.get('PORTAL_USAGE_GENERAL', str(config.HOME / '.local/state/agent-portal/usage-general.jsonl')))


def record_general(paths):
    """Keep the tokens of a service session (memory, chat titles) before its transcript is deleted."""
    lines = []
    for path in paths:
        entry = {'offset': 0, 'recs': {}}
        _read_tail(path, entry, Path(path).stem)
        lines += [json.dumps({'when': r.when, 'model': r.model, 'tokens': r.tokens._asdict()}) + '\n' for r in entry['recs'].values()]
    if not lines:
        return
    try:
        target = general_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'a') as stream:
            stream.write(''.join(lines))
    except OSError:
        log.warning('general usage could not be saved')


def general_replies(now):
    out = []
    try:
        with open(general_path(), encoding='utf-8') as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    when, model, tokens = float(row['when']), str(row['model']), Tokens(**row['tokens'])
                except (ValueError, KeyError, TypeError):
                    continue
                if now - KEEP <= when <= now:
                    out.append((GENERAL_ID, when, model, api_cost(model, tokens), tokens, 'claude'))
    except OSError:
        pass
    return out


def records(now):
    """Every reply of the kept period, once per message id."""
    records = {}
    with _lock:
        _load_cache()
        seen = set()
        for sid, path, st in HistoryIndex(config.HISTORY_DIR).transcripts(subagents=True):
            if now - st.st_mtime > KEEP:
                continue
            seen.add(path)
            identity = (st.st_dev, st.st_ino)
            entry = _files.get(path)
            if (entry is None or entry['identity'] != identity or st.st_size < entry['size'] or
                    st.st_size == entry['size'] and st.st_mtime_ns != entry['mtime']):
                entry = _files[path] = {'identity': identity, 'offset': 0, 'recs': {}}
            if st.st_size > entry['offset']:
                _read_tail(path, entry, sid)
                _disk['dirty'] = True
            entry.update(size=st.st_size, mtime=st.st_mtime_ns)
            for key, rec in entry['recs'].items():
                if rec.latest >= now - KEEP:
                    old = records.get(key)
                    records[key] = old.merge(rec) if old else rec
        for path in _files.keys() - seen:
            del _files[path]
            _disk['dirty'] = True
        _save_cache()
    return records


def collect(now=None):
    now = time.time() if now is None else now
    found = records(now)
    owners = {r.sid for r in found.values()}
    owners = {sid: ownership.recorded(sid) or users.primary_id() for sid in owners}
    replies = [(owners[r.sid], r.when, r.model, api_cost(r.model, r.tokens), r.tokens, r.provider) for r in found.values() if now-KEEP <= r.when <= now]
    return replies + general_replies(now)


@dataclass
class Totals:
    tokens: Tokens = Tokens()
    cost: float = 0
    unpriced: int = 0

    def add(self, tokens, cost):
        self.tokens = self.tokens.plus(tokens)
        if cost is None:
            self.unpriced += tokens.total
        else:
            self.cost += cost

    def fields(self, denominator):
        priced = self.tokens.total > self.unpriced
        return {'tokens': self.tokens.total, 'breakdown': self.tokens._asdict(), 'unpriced_tokens': self.unpriced,
                'estimated_usd': self.cost if priced else None, 'share': self.cost / denominator if priced and denominator else None}


@dataclass
class Account(Totals):
    models: dict = field(default_factory=lambda: defaultdict(Totals))


def _by_cost(slots):
    return sorted(slots.items(), key=lambda kv: (-kv[1].cost, kv[0]))


def build(limits, now=None, replies=None, provider='claude'):
    now = time.time() if now is None else now
    replies = collect(now) if replies is None else replies
    replies = [r[:5] for r in replies if (r[5] if len(r) > 5 else 'claude') == provider]
    names, me = users.directory(), users.uid()
    colour = {uid: i for i, uid in enumerate(sorted({r[0] for r in replies} | {me}))}
    limits = limits or {}
    rows = {r['label']: r for r in limits.get('rows', [])}
    windows = []
    for label, _, length in WINDOWS:
        row = rows.get(label, {})
        end = row.get('resets_at')
        if label == 'Monthly':
            confirmed = end is None or end > now
            start = (end or now) - length + 1 if end and end > now else now - length + 1
            used = row.get('used') if not row.get('expired') else None
        else:
            confirmed = end is not None and now < end <= now + length and not row.get('expired')
            start = end - length if confirmed else None
            used = row.get('used') if not row.get('expired') and (end is None or end > now) else None
        per = defaultdict(Account)
        if confirmed:
            for uid, when, model, cost, tokens in replies:
                if start <= when <= now:
                    per[uid].add(tokens, cost)
                    per[uid].models[model].add(tokens, cost)
        total = sum(p.cost for p in per.values())
        people = []
        for uid, p in _by_cost(per):
            models = [dict(model=mid, label=model_label(mid), **v.fields(p.cost)) for mid, v in _by_cost(p.models)]
            people.append(dict(id=uid, name='General' if uid == GENERAL_ID else names.get(uid) or ('owner' if uid == users.DEFAULT_ID else 'user ' + uid[-4:]),
                               me=uid == me, colour=colour[uid], models=models, **p.fields(total)))
        windows.append({'label': label, 'used': used, 'limit_checked_at': row.get('observed_at', limits.get('checked_at')),
                        'resets_at': end if confirmed else None, 'from': start, 'people': people,
                        'unpriced_tokens': sum(p.unpriced for p in per.values())})
    return {'ok': True, 'windows': windows, 'updated': now, 'estimate': True}


def _snapshot():
    with _snapshot_lock:
        at = time.monotonic()
        now = time.time()
        if _result['data'] is None or at - _result['at'] >= CACHE_SECONDS:
            _result.update(data=collect(now), at=at, observed=now)
        return now, _result['data'], _result['observed']


def gemini_limits(rows):
    """agy's Gemini quota rows ("Gemini · 5h", "Gemini · Weekly") as limit rows of the same shape as Claude's."""
    out = []
    for row in rows or ():
        if isinstance(row, dict) and row.get('group') == 'gemini' and row.get('window') in ('5h', 'Weekly'):
            out.append({'label': row['window'], 'used': row.get('used'), 'resets_at': row.get('resets_at'), 'expired': row.get('expired', False)})
    return {'rows': out}


def stats(limits, google_rows=None):
    now, replies, observed = _snapshot()
    result = build(limits, now, replies)
    result['updated'] = observed
    gemini = build(gemini_limits(google_rows), now, replies, 'gemini')
    result['gemini'] = {'windows': gemini['windows']}
    return result


HOUR = 3600


def series(now=None, replies=None):
    """Spending per hour, account and model for the kept period, so the page can draw any range itself (hours, days, hour of the day)."""
    now = time.time() if now is None else now
    replies = collect(now) if replies is None else replies
    names, me = users.directory(), users.uid()
    ids = sorted({r[0] for r in replies} | {me})
    colour = {uid: i for i, uid in enumerate(ids)}
    cells = defaultdict(Totals)
    for uid, when, model, price, tokens, *rest in replies:
        if now - KEEP <= when <= now:
            cells[(int(when // HOUR) * HOUR, uid, model_id(model), rest[0] if rest else 'claude')].add(tokens, price)
    people = [dict(id=uid, me=uid == me, colour=colour[uid],
                   name='General' if uid == GENERAL_ID else names.get(uid) or ('owner' if uid == users.DEFAULT_ID else 'user ' + uid[-4:]))
              for uid in ids if any(key[1] == uid for key in cells) or uid == me]
    buckets = [dict(t=t, id=uid, model=mid, label=model_label(mid), provider=provider, tokens=c.tokens.total,
                    usd=c.cost if c.tokens.total > c.unpriced else None)
               for (t, uid, mid, provider), c in sorted(cells.items())]
    return {'ok': True, 'hour': HOUR, 'from': now - KEEP, 'now': now, 'people': people, 'buckets': buckets, 'estimate': True}


def series_snapshot():
    now, replies, observed = _snapshot()
    result = series(now, replies)
    result['updated'] = observed
    return result
