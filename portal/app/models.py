import json
import os
import re
import stat
from pathlib import Path

from . import config, users

MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,190}(?:\[1m\])?")
LATEST = {'opus': 'claude-opus-5-5', 'sonnet': 'claude-sonnet-5-5', 'haiku': 'claude-haiku-5-5', 'fable': 'claude-fable-5-2'}
DEFAULT = LATEST['sonnet']
DEFAULT_EFFORT = 'low'
ALIASES = tuple(LATEST.values()) + ('claude-fable-5-1',)
OBSERVED_SUFFIX = re.compile(r'(?:\[1m\]|-\d{8})+$')
OPUSPLAN = 'opusplan'
NOTES = {'claude-fable-5-2': 'Pro launch offer until Nov 16, then usage credits', 'claude-fable-5-1': 'Needs usage credits', OPUSPLAN: 'Opus in plan mode, Sonnet otherwise'}
FULL_RE = re.compile(r'claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d+))?')
LABEL_RE = re.compile(r'(Opus|Sonnet|Haiku|Fable) (\d+)(?:\.(\d+))?')
MANAGED_SETTINGS = Path('/etc/claude-code/managed-settings.json')
ENV_KEYS = ('ANTHROPIC_MODEL', 'ANTHROPIC_DEFAULT_MODEL', 'ANTHROPIC_CUSTOM_MODEL_OPTION',
            'ANTHROPIC_DEFAULT_OPUS_MODEL', 'ANTHROPIC_DEFAULT_SONNET_MODEL',
            'ANTHROPIC_DEFAULT_HAIKU_MODEL', 'ANTHROPIC_DEFAULT_FABLE_MODEL')


def valid(value):
    return isinstance(value, str) and MODEL_RE.fullmatch(value) is not None and not value.lower().startswith(('sk-', 'token', 'password'))


def canonical(value):
    return LATEST.get(value, value) if isinstance(value, str) else value


def observed(value):
    return OBSERVED_SUFFIX.sub('', value) if isinstance(value, str) else value


def label(value):
    if value in (None, 'default'):
        return 'Model not saved'
    if value == OPUSPLAN:
        return 'Opus Plan Mode'
    match = FULL_RE.fullmatch(canonical(value) or '')
    if not match:
        return value
    family, major, minor = match.groups()
    return family.capitalize() + ' ' + major + ('.' + minor if minor else '')


def from_label(text):
    if text == 'Opus Plan Mode':
        return OPUSPLAN
    match = LABEL_RE.fullmatch(text or '')
    if not match:
        return None
    family, major, minor = match.groups()
    return 'claude-' + family.lower() + '-' + major + ('-' + minor if minor else '')


def runs_under_opusplan(value):
    match = FULL_RE.fullmatch(canonical(value) or '')
    return match is not None and match[1] in ('opus', 'sonnet')


def settings(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > 262144:
                return {}
            data = json.loads(f.read(262145))
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def catalog():
    user = settings(config.HOME / '.claude/settings.json')
    managed = settings(MANAGED_SETTINGS)
    environment = {k: os.environ[k] for k in ENV_KEYS if k in os.environ}
    rows = {}

    def add(value, source):
        value = canonical(value)
        if valid(value) and value != 'default':
            rows.setdefault(value, {'id': value, 'label': label(value), 'source': source, **({'note': NOTES[value]} if value in NOTES else {})})

    for alias in ALIASES + (OPUSPLAN,):
        add(alias, 'alias')
    for data, source in ((user, 'user_settings'), (managed, 'managed_settings')):
        if isinstance(data.get('env'), dict):
            environment.update({k: data['env'][k] for k in ENV_KEYS if k in data['env']})
        add(data.get('model'), source)
        for value in (data.get('availableModels') or []) if isinstance(data.get('availableModels'), list) else []:
            add(value, source)
    for key in ENV_KEYS:
        add(environment.get(key), 'environment')
    restriction = managed.get('availableModels', user.get('availableModels'))
    if isinstance(restriction, list):
        allowed = {canonical(v) for v in restriction if valid(v)}
        rows = {k: v for k, v in rows.items() if k in allowed}
    default = environment.get('ANTHROPIC_MODEL') or managed.get('model') or user.get('model') or environment.get('ANTHROPIC_DEFAULT_MODEL')
    return {'models': list(rows.values()), 'preferred': DEFAULT,
            'default': default if valid(default) else None, 'verified': False,
            'note': 'Configured options only. Check the active model with /status.'}


def validate(value):
    if value is None:
        return None
    value = canonical(value)
    if not valid(value) or value not in {m['id'] for m in catalog()['models']}:
        from .tmuxctl import TmuxError
        raise TmuxError(400, 'Model not in configured list')
    return value


# Effort levels per model, as the Claude CLI's own model table states them (CLI 2.1.326, read-only from the binary, 25 November 2026).
# A model not in the table keeps all five levels: the CLI refuses what it does not take, and the answer shows in the chat.
ALL_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
NO_XHIGH = ('low', 'medium', 'high', 'max')
EFFORTS = {
    'claude-opus-5-5': ALL_EFFORTS, 'claude-opus-5': ALL_EFFORTS, 'claude-opus-4-8': ALL_EFFORTS, 'claude-opus-4-7': ALL_EFFORTS,
    'claude-opus-4-6': NO_XHIGH, 'claude-sonnet-5-5': ALL_EFFORTS, 'claude-sonnet-5': ALL_EFFORTS, 'claude-sonnet-4-6': NO_XHIGH,
    'claude-haiku-5-5': ALL_EFFORTS, 'claude-fable-5-2': ALL_EFFORTS, 'claude-fable-5-1': ALL_EFFORTS, 'claude-fable-5': ALL_EFFORTS,
}
# Models the CLI's own "More models" list holds and the portal did not offer before. Mythos is a preview and is left out.
EXTRA = (('claude-opus-5', 'Opus 5'), ('claude-opus-4-8', 'Opus 4.8'), ('claude-opus-4-7', 'Opus 4.7'), ('claude-opus-4-6', 'Opus 4.6'),
         ('claude-sonnet-5', 'Sonnet 5'), ('claude-sonnet-4-6', 'Sonnet 4.6'), ('claude-fable-5', 'Fable 5'))


def efforts_for(model) -> tuple:
    """The effort levels a model takes. An alias or unknown id gets the levels of the model it resolves to, else all five."""
    value = canonical(model) if isinstance(model, str) else None
    if value == OPUSPLAN:
        return ALL_EFFORTS
    return EFFORTS.get(value or '', ALL_EFFORTS)


def fit_effort(model, effort) -> str:
    """The level to launch with: the asked one when the model takes it, else the nearest one it takes; a tie rounds up, never down."""
    levels = efforts_for(model)
    if effort in levels:
        return effort
    asked = ALL_EFFORTS.index(effort) if effort in ALL_EFFORTS else ALL_EFFORTS.index(DEFAULT_EFFORT)
    return min(levels, key=lambda level: (abs(ALL_EFFORTS.index(level) - asked), -ALL_EFFORTS.index(level)))


GUEST_EFFORTS = ('low', 'medium', 'high')
GUEST_FAMILIES = ('sonnet', 'haiku')


def is_guest() -> bool:
    return not users.is_primary()


def allowed_for_user(value: str | None) -> bool:
    """Guests use only Sonnet and Haiku (plus default/auto placeholders); Opus and Fable stay owner-only."""
    if not is_guest() or value in (None, 'default', 'auto'):
        return True
    canon = canonical(value)
    if not isinstance(canon, str):
        return False
    if canon == OPUSPLAN:
        return False
    match = FULL_RE.fullmatch(canon)
    if match:
        return match.group(1) in GUEST_FAMILIES
    low = canon.lower()
    return any(f in low for f in GUEST_FAMILIES) and not any(f in low for f in ('opus', 'fable'))


def clamp_model_for_user(value: str | None) -> str:
    if value in (None, 'default'):
        return DEFAULT
    if allowed_for_user(value):
        return canonical(value)
    return DEFAULT


def efforts_for_user(model) -> tuple:
    levels = efforts_for(model)
    if not is_guest():
        return levels
    filtered = tuple(level for level in levels if level in GUEST_EFFORTS)
    return filtered or GUEST_EFFORTS


def fit_effort_for_user(model, effort) -> str:
    levels = efforts_for_user(model)
    if effort in levels:
        return effort
    asked = ALL_EFFORTS.index(effort) if effort in ALL_EFFORTS else ALL_EFFORTS.index(DEFAULT_EFFORT)
    return min(levels, key=lambda level: (abs(ALL_EFFORTS.index(level) - asked), -ALL_EFFORTS.index(level)))


def filter_menu_for_user(data: dict) -> dict:
    if not is_guest() or not isinstance(data, dict):
        return data
    rows = data.get('models')
    if not isinstance(rows, list):
        return data
    filtered = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rid = row.get('id')
        if not allowed_for_user(rid):
            continue
        item = dict(row)
        if rid not in (None, 'default', 'auto'):
            item['efforts'] = list(efforts_for_user(rid))
        filtered.append(item)
    out = {**data, 'models': filtered}
    if 'total' in out:
        out['total'] = len(filtered)
    return out


def merge_rows(cli_rows: list[dict]) -> list[dict]:
    """The CLI's own model rows first, then the extra models the portal knows, each with the levels it takes."""
    rows, seen = [], set()
    for entry in cli_rows:
        value = entry.get('value')
        ident = value if value in ('default', OPUSPLAN) else (entry.get('resolvedModel') or value)
        if not isinstance(ident, str) or ident in seen:
            continue
        seen.add(ident)
        row = {'id': ident, 'label': entry.get('displayName') or ident, 'position': len(rows) + 1, 'enabled': True}
        if ident != 'default':
            row['efforts'] = list(efforts_for(ident))
        rows.append(row)
    for ident, label in EXTRA:
        if ident not in seen:
            seen.add(ident)
            rows.append({'id': ident, 'label': label, 'position': len(rows) + 1, 'enabled': True, 'efforts': list(efforts_for(ident))})
    return rows
