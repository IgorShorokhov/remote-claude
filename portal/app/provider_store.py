import hmac
import json
import os
import re
import stat
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import provider_errors


def validate_base_url(value: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise ValueError('base_url')
    parts = urlsplit(value)
    if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError('base_url')
    try:
        parts.port
    except ValueError:
        raise ValueError('base_url') from None
    return value.rstrip('/')


def write_private(target: Path, text: str) -> None:
    temp = target.with_name(f'{target.name}.{uuid.uuid4().hex}.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as dest:
        os.fchmod(dest.fileno(), 0o600)
        dest.write(text)
        dest.flush()
        os.fsync(dest.fileno())
    os.replace(temp, target)


def check_key_text(key: str) -> str:
    key = key.strip()
    if not key or len(key) > 4096 or not key.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise ValueError('invalid key')
    return key


def read_key_file(path: Path, unavailable_msg: str) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as stream:
            mode = os.fstat(stream.fileno())
            if not stat.S_ISREG(mode.st_mode) or mode.st_mode & 0o777 != 0o600 or mode.st_uid != os.geteuid():
                raise ValueError('permissions')
            return check_key_text(stream.read(4097))
    except (OSError, ValueError):
        raise HTTPException(503, unavailable_msg) from None


def safe_state_dir(path: Path, unavailable_msg: str) -> Path:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise OSError('unsafe state directory')
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise OSError('state directory changed')
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    except OSError:
        raise HTTPException(503, unavailable_msg) from None
    return path


def read_provider_file(path: Path, default_url: str, default_name: str, unavailable_msg: str) -> dict:
    if not path.exists():
        return {'base_url': default_url, 'name': default_name}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as stream:
            mode = os.fstat(stream.fileno())
            if not stat.S_ISREG(mode.st_mode) or mode.st_mode & 0o777 != 0o600 or mode.st_uid != os.geteuid():
                raise ValueError('permissions')
            data = json.load(stream)
        name = data.get('name')
        if name not in (default_name, 'custom'):
            raise ValueError('name')
        return {'base_url': validate_base_url(data.get('base_url')), 'name': name}
    except (OSError, ValueError, TypeError):
        raise HTTPException(503, unavailable_msg) from None


def format_provider(base_url: str, default_url: str, default_name: str) -> str:
    name = default_name if base_url == default_url else 'custom'
    return json.dumps({'name': name, 'base_url': base_url})


def status_snapshot(key_file: Path, read_key_fn, config: dict) -> dict:
    ready = False
    key_status = 'no key set'
    if key_file.exists():
        try:
            read_key_fn()
            ready = True
            key_status = 'key set; checked through the model list'
        except HTTPException:
            key_status = 'key unavailable or unsafe permissions'
    return {
        'provider': config['name'],
        'ready': ready,
        'provider_status': 'provider configured' if ready else 'provider not connected',
        'key_status': key_status,
    }


def install_key(stream, target: Path, provider_file: Path, read_key_fn, read_config_fn,
                default_url: str, default_name: str, replace: bool = False, base_url: str | None = None) -> None:
    try:
        key = check_key_text(stream.read(4098))
    except ValueError:
        raise ValueError('Недопустимый формат ключа') from None
    existed = target.exists()
    if replace:
        write_private(target, key)
    else:
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            if not hmac.compare_digest(read_key_fn(), key):
                raise ValueError('Другой ключ уже установлен; замена требует подтверждения replace') from None
        else:
            with os.fdopen(fd, 'w') as dest:
                os.fchmod(dest.fileno(), 0o600)
                dest.write(key)
                dest.flush()
                os.fsync(dest.fileno())
    if not hmac.compare_digest(read_key_fn(), key):
        raise ValueError('Повторная проверка ключа не пройдена')
    if base_url is not None:
        if existed and not replace and base_url != read_config_fn()['base_url']:
            raise ValueError('Смена провайдера требует подтверждения replace')
        write_private(provider_file, format_provider(base_url, default_url, default_name))


def parse_config_payload(raw: bytes) -> tuple[str, bool, str | None]:
    if len(raw) > 8192:
        raise ValueError()
    body = json.loads(raw)
    if not isinstance(body, dict) or 'api_key' not in body or not set(body) <= {'api_key', 'base_url', 'replace'}:
        raise ValueError()
    key = body['api_key']
    if not isinstance(key, str) or not 1 <= len(key) <= 4096 or any(not 33 <= ord(c) <= 126 for c in key):
        raise ValueError()
    replace = body.get('replace', False)
    if not isinstance(replace, bool):
        raise ValueError()
    base_url = validate_base_url(body['base_url']) if 'base_url' in body else None
    return key, replace, base_url


def request_json(client_fn, base_url: str, key: str, method: str, endpoint: str, payload=None):
    try:
        with client_fn() as client:
            response = client.request(method, base_url + endpoint, headers={'Authorization': 'Bearer ' + key}, json=payload)
            if response.status_code != 200:
                raise HTTPException(502, provider_errors.describe(response.status_code).message)
            return response.json(), key
    except httpx.HTTPError:
        raise HTTPException(502, provider_errors.describe(None).message) from None
    except ValueError:
        raise HTTPException(502, 'The provider answered in a format the portal does not understand.') from None


def stream_chat(client_fn, base_url: str, key: str, payload: dict):
    return client_fn().stream(
        'POST',
        base_url + '/chat/completions',
        headers={'Authorization': 'Bearer ' + key, 'Accept': 'text/event-stream'},
        json=payload,
    )


def ask_chat(client_fn, base_url: str, key: str, payload: dict) -> dict:
    data, _ = request_json(client_fn, base_url, key, 'POST', '/chat/completions', payload)
    return data


VENDORS = (
    ('Anthropic', ('claude', 'anthropic/')), ('OpenAI', ('gpt', 'openai/')), ('Google', ('gemini', 'gemma', 'google/')),
    ('DeepSeek', ('deepseek',)), ('Qwen', ('qwen',)), ('xAI', ('grok', 'x-ai/')), ('Moonshot', ('kimi', 'moonshot')),
    ('Zhipu', ('glm', 'z-ai/')), ('MiniMax', ('minimax',)), ('Xiaomi', ('mimo', 'xiaomi/')), ('Perplexity', ('perplexity/', 'sonar')),
    ('Meta', ('llama',)), ('NVIDIA', ('nemotron',)), ('ByteDance', ('doubao',)), ('Tencent', ('hy3', 'hy4', 'tencent/')),
)
WORDS = {'gpt': 'GPT', 'glm': 'GLM', 'deepseek': 'DeepSeek', 'minimax': 'MiniMax', 'mimo': 'MiMo', 'hy3': 'HY3', 'hy4': 'HY4',
         'llama': 'Llama', 'qwen3.8': 'Qwen3.8', 'qwen3.7': 'Qwen3.7', 'qwen3.6': 'Qwen3.6', 'ai': 'AI'}


def vendor(model):
    low = model.lower()
    return next((name for name, marks in VENDORS if any(m in low for m in marks)), 'Other')


def model_label(model):
    name = model.split('/', 1)[-1].split(':', 1)[0]
    words = name.split('-')
    merged = []
    for word in words:
        if merged and word.isdigit() and len(word) <= 2 and merged[-1].replace('.', '').isdigit():
            merged[-1] += '.' + word
        else:
            merged.append(word)
    out = []
    for word in merged:
        low = word.lower()
        if low in WORDS:
            out.append(WORDS[low])
        elif re.fullmatch(r'v?\d[\d.]*[a-z]?', low):
            out.append(word.upper() if low.startswith('v') else word)
        else:
            out.append(word[:1].upper() + word[1:])
    text = ' '.join(out)
    text = re.sub(r'^GPT (\d)', r'GPT-\1', text)
    return text + (' (free)' if model.endswith(':free') else '')


def catalog(ids):
    rows = [{'id': m, 'label': model_label(m), 'group': vendor(m)} for m in ids if 'embedding' not in m.lower()]
    seen = {}
    for row in rows:
        seen.setdefault(row['label'], []).append(row)
    for same in seen.values():
        if len(same) > 1:
            for row in same:
                row['label'] += ' · ' + row['id']
    order = [name for name, _ in VENDORS] + ['Other']
    return sorted(rows, key=lambda r: (order.index(r['group']), r['label'].lower()))


CLASSIC_SHOWN_KINDS = ('user', 'assistant', 'thinking', 'tool', 'tool_result', 'interrupted', 'compact', 'turn_error', 'turn_unanswered')


def classic_page_items(rows: list[dict], busy: bool) -> list[dict]:
    items = []
    for r in rows:
        if r['kind'] not in CLASSIC_SHOWN_KINDS:
            continue
        extra = r['extra']
        item = {'id': str(r['n']), 'kind': r['kind'], 'text': r['text'], 'ts': r['ts']}
        if r['client_id']:
            item['client_id'] = r['client_id']
        if r['kind'] == 'compact':
            item.pop('text', None)
        elif r['kind'] == 'assistant':
            item['final'] = bool(extra.get('final', 'step' not in extra))
        elif r['kind'] == 'tool':
            item.update({'id': extra.get('id') or item['id'], 'name': extra.get('name') or 'tool',
                         'args': extra.get('args') if 'args' in extra else r['text']})
            item.pop('text')
        elif r['kind'] == 'tool_result':
            item.update({'tool_id': extra.get('tool_id', ''), 'error': bool(extra.get('error'))})
        elif r['kind'] in ('turn_error', 'turn_unanswered') and extra.get('reason'):
            item['reason'] = str(extra['reason'])[:600]
        items.append(item)
    if not busy:
        floor = max((i for i, it in enumerate(items) if it['kind'] == 'compact'), default=0)
        tail = items[floor:]
        last_user = max((i for i, it in enumerate(tail) if it['kind'] == 'user'), default=None)
        if last_user is not None and not any(it['kind'] == 'interrupted' or it.get('final') for it in tail[last_user:]):
            items.append({'id': 'cut', 'kind': 'interrupted', 'ts': items[-1]['ts']})
    return items


def classic_slice_transcript(items: list[dict], after: int | None, before: int | None, page_items: int = 200) -> tuple[list[dict], int, int]:
    total = len(items)
    floor = max((i for i, it in enumerate(items) if it['kind'] == 'compact'), default=0)
    if before is not None:
        end = max(floor, min(before, total))
        start = max(floor, end - page_items)
    elif after is not None:
        raw_start = min(max(0, after), total)
        start = floor if floor > 0 and raw_start <= floor else raw_start
        end = total
    else:
        start = max(floor, total - page_items)
        end = total
    page_start = 0 if start <= floor else start
    return items[start:end], page_start, total


class CompactInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    confirm: str = Field(max_length=32)
    confirm_idle: bool = False
    instructions: str = Field(default='', max_length=200)


def clean_instructions(text: str) -> str:
    return re.sub(r'[\x00-\x1f\x7f-\x9f]', ' ', text or '').strip()
