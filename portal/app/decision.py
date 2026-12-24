"""Automatic model and effort for a new Code Web chat ("Auto").

Google's Decision model (gemini-decision-1) writes no text: for typed questions about an input it returns probabilities.
It is asked only when the person picks Auto explicitly: the first message of such a chat is the input, one multiple-choice
question asks which effort fits it, and the answer is stored once in the chat. The model is not asked: the owner sets it
(Sonnet or Opus) in Settings. Any failure falls back to low effort, so sending a message waits for Google a few seconds at most. Without a choice a chat is not routed
to Google at all; the help text of the model menu says that the first message goes to Google under Auto.
"""
import logging
import os
import re
import stat
from pathlib import Path

import httpx
from fastapi import HTTPException

from . import models, providers
from .backup_agent import state_dir, write_private

log = logging.getLogger(__name__)

AUTO = 'auto'
ENDPOINT = 'https://generativelanguage.googleapis.com/v1beta/decisions'
DECISION_MODEL = 'gemini-decision-1'
TEXT_LIMIT = 4000
MIN_CONFIDENCE = 0.35
TIMEOUT = httpx.Timeout(6.0, connect=3.0)
FALLBACK_MODEL = 'sonnet'
AUTO_MODELS = ('auto', 'sonnet', 'opus')
FALLBACK_EFFORT = 'low'
FALLBACK_STRATEGY = 'direct'
LONG_WORK = re.compile(r'\s*/persistent(?=\s|$)')
LONG_EFFORT = 'high'
KEY_RE = re.compile(r'[\x21-\x7e]{8,4096}')

EFFORT_OPTIONS = {
    'low': 'A direct answer is enough; little or no deliberation is needed.',
    'medium': 'Some deliberation is needed, as for an ordinary task.',
    'high': 'Thorough step-by-step reasoning and checking of the result are needed.',
    'xhigh': 'The hardest requests: extensive step-by-step reasoning, many interdependent parts, and careful verification of every result.',
    'max': 'The extreme end: a proof, a security audit, a plan where one missed detail ruins the whole answer.',
}
MODEL_OPTIONS = {
    'sonnet': 'Ordinary coding, small/medium edits, scripts, UI tweaks, explanations, Q&A, and routine tasks.',
    'opus': 'Complex architecture, hard debugging, multi-part refactoring, formal math proofs, or security audits.',
}
MODEL_CRITERIA = {
    'claude-opus-5-6': 'Complex architecture, hard debugging, multi-part refactoring, formal math proofs, or security audits.',
    'claude-sonnet-5-6': 'Ordinary coding, small/medium edits, scripts, UI tweaks, explanations, Q&A, and routine tasks.',
    'claude-opus-5-5': 'The previous Opus: complex architecture, hard debugging, and multi-part refactoring.',
    'claude-opus-5': 'Complex reasoning, architecture design, deep debugging, or formal verification.',
    'claude-opus-4-8': 'Hard debugging, architectural reasoning, and multi-file refactoring.',
    'claude-opus-4-7': 'Deep analysis, architecture planning, and multi-step debugging.',
    'claude-opus-4-6': 'Complex engineering tasks and careful multi-part reasoning.',
    'claude-sonnet-5-5': 'The previous Sonnet: everyday coding, edits, scripts, and explanations.',
    'claude-sonnet-5': 'Everyday coding, feature edits, explanations, and general development.',
    'claude-sonnet-4-6': 'Standard coding tasks, edits, scripts, and Q&A.',
    'claude-haiku-5-5': 'Fast, lightweight, simple questions, quick lookups, and trivial edits.',
    'claude-fable-5-2': 'Long-context deep research, complex synthesis, or demanding frontier reasoning.',
    'claude-fable-5-1': 'Heavy reasoning and deep synthesis tasks.',
    'claude-fable-5': 'Frontier reasoning and broad multi-step analysis.',
    'opusplan': 'Uses Opus for complex planning and Sonnet for implementation.',
    'gemini-4-neon': 'Top Google Gemini model: hard coding, deep reasoning, architecture, and long multi-step work.',
    'gemini-4-carbon': 'Google Gemini model for long software engineering tasks that need maximum reasoning depth.',
    'gemini-helium': 'Fast, economical Google Gemini model for everyday coding, quick answers, edits, scripts, and parallel subtasks.',
    'gemini-4-hydrogen': 'Fast Google Gemini model for everyday coding and routine execution; the version before Helium.',
    'gemini-pro-orchestrator-neon': 'Google orchestrator agent suited for fast multi-step tool coordination.',
    'gemini-pro-orchestrator': 'Google orchestrator agent for balanced multi-step tool workflows.',
    'agy:claude-opus-5-5': 'Opus 5.5 via Google for complex architecture, hard debugging, and deep reasoning.',
    'agy:claude-sonnet-5-5': 'Sonnet 5.5 via Google for everyday coding, edits, and routine development.',
}
STRATEGY_OPTIONS = {
    'direct': 'Focused or sequential request (1-3 files, quick answer, single edit/command) best done directly without subagents.',
    'subagents': 'Requires broad search across 10+ files/logs, parallel independent subtasks, or a second critical review.',
    'workflow': 'Repetitive batch processing across 5+ items/modules or a multi-stage pipeline with cross-checking.',
}
QUESTIONS = {
    'effort': {'type': 'choice', 'criteria': EFFORT_OPTIONS,
               'instructions': 'How much reasoning effort does the request in the message deserve?'},
    'strategy': {'type': 'choice', 'criteria': STRATEGY_OPTIONS,
                 'instructions': 'What execution strategy best minimizes wasted tokens for this request?'},
}
GUEST_EFFORT_OPTIONS = {k: EFFORT_OPTIONS[k] for k in models.GUEST_EFFORTS}
GUEST_QUESTIONS = {
    'effort': {'type': 'choice', 'criteria': GUEST_EFFORT_OPTIONS, 'instructions': QUESTIONS['effort']['instructions']},
    'strategy': QUESTIONS['strategy'],
}
QUESTIONS_WITH_MODEL = {
    **QUESTIONS,
    'model': {'type': 'choice', 'criteria': MODEL_OPTIONS,
              'instructions': 'Should this request use Sonnet (everyday/fast) or Opus (hard architecture/reasoning)?'},
}
INTRO = 'A person is starting a new chat with a coding assistant that works on their computer and server. This is their first message:\n\n'


class DecisionError(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


def key_path() -> Path:
    override = os.environ.get('PORTAL_DECISION_KEY_FILE')
    return Path(override) if override else state_dir() / 'decision.key'


def read_key() -> str | None:
    if not providers.enabled('agy'):
        return None
    try:
        fd = os.open(key_path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o777 != 0o600 or info.st_uid != os.geteuid():
                return None
            key = stream.read(4097).strip()
    except (OSError, ValueError, HTTPException):
        return None
    return key if KEY_RE.fullmatch(key) else None


def configured() -> bool:
    return read_key() is not None


def available() -> bool:
    """Auto is offered to every account while a key is set."""
    return configured()


def store_key(key: str) -> None:
    if not KEY_RE.fullmatch(key):
        raise ValueError('key format')
    write_private(key_path(), key)


def remove_key() -> None:
    key_path().unlink(missing_ok=True)


def model_path() -> Path:
    return key_path().with_name('auto-model')


def auto_model() -> str:
    try:
        value = model_path().read_text().strip()
    except (OSError, ValueError, HTTPException):
        return FALLBACK_MODEL
    return value if value in AUTO_MODELS else FALLBACK_MODEL


def store_auto_model(value: str) -> None:
    if value not in AUTO_MODELS:
        raise ValueError('model')
    write_private(model_path(), value)


def compact_path() -> Path:
    return key_path().with_name('auto-compact')


def auto_compact() -> bool:
    """Off unless the owner switched it on: compacting costs one more request that reads the whole chat."""
    try:
        return compact_path().read_text().strip() == 'on'
    except (OSError, ValueError, HTTPException):
        return False


def store_auto_compact(enabled: bool) -> None:
    write_private(compact_path(), 'on' if enabled else 'off')


def call(key: str, text: str, questions: dict) -> dict:
    try:
        with httpx.Client(timeout=TIMEOUT, trust_env=False, follow_redirects=False) as client:
            response = client.post(ENDPOINT, headers={'x-goog-api-key': key},
                                   json={'model': DECISION_MODEL, 'input': text, 'questions': questions})
    except httpx.HTTPError:
        raise DecisionError('unreachable') from None
    if response.status_code == 200:
        try:
            answers = response.json()['answers']
        except (ValueError, KeyError, TypeError):
            raise DecisionError('format') from None
        if not isinstance(answers, dict):
            raise DecisionError('format')
        return answers
    message = ''
    try:
        error = response.json().get('error')
        message = str(error.get('message', '')) if isinstance(error, dict) else ''
    except (ValueError, AttributeError):
        pass
    if response.status_code in (401, 403) or (response.status_code == 400 and 'api key' in message.lower()):
        raise DecisionError('rejected')
    raise DecisionError('limit' if response.status_code == 429 else 'refused')


SAMPLE = 'Fix a typo in the README.'


def check_key(key: str) -> dict:
    """The real questions on a sample message: proves the key and shows what Auto would answer. Raises DecisionError."""
    answers = call(key, INTRO + SAMPLE, QUESTIONS)
    summary = {}
    for name in QUESTIONS:
        item = answers.get(name)
        if isinstance(item, dict) and isinstance(item.get('choice'), str):
            confidence = item.get('confidence')
            summary[name] = {'choice': item['choice'][:20], 'confidence': round(confidence, 2) if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) else None}
    return summary


def _answer(answers: dict, name: str, options: dict) -> str | None:
    item = answers.get(name)
    if not isinstance(item, dict) or item.get('choice') not in options:
        return None
    confidence = item.get('confidence')
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or confidence < MIN_CONFIDENCE:
        return None
    return item['choice']


def _full(alias: str) -> str:
    """The family's current model if the configured list offers it, otherwise the fallback family's, otherwise Sonnet's."""
    for name in dict.fromkeys((alias, FALLBACK_MODEL, 'sonnet')):
        try:
            return models.validate(models.LATEST[name])
        except Exception:
            continue
    return models.LATEST[FALLBACK_MODEL]


def _model_criterion(mid: str) -> str:
    return MODEL_CRITERIA.get(mid, f'{models.label(mid)} coding assistant model.')


def _pick_guest(text: str, key: str | None) -> dict:
    from . import policy
    allowed_effs = policy.allowed_efforts(is_guest=True)
    effort_opts = {k: EFFORT_OPTIONS[k] for k in allowed_effs if k in EFFORT_OPTIONS} or {FALLBACK_EFFORT: EFFORT_OPTIONS[FALLBACK_EFFORT]}
    effort = FALLBACK_EFFORT if FALLBACK_EFFORT in effort_opts else next(iter(effort_opts))
    allowed_helpers = policy.allowed_helper_modes(is_guest=True)
    strat_keys = ['direct'] + [m for m in ('subagents', 'workflow') if m in allowed_helpers]
    strategy_opts = {k: STRATEGY_OPTIONS[k] for k in strat_keys}
    strategy = FALLBACK_STRATEGY
    catalog_ids = [m['id'] for m in models.catalog()['models'] if m.get('id') not in (None, 'default', 'auto')]
    catalog_set = set(catalog_ids)
    custom = policy.auto_models_for(is_guest=True)
    legacy_model_mode = False
    model_criteria = None
    model_instructions = 'Which model best fits this request?'
    if custom is None:
        configured = auto_model()
        legacy_aliases = ('sonnet', 'opus') if configured == AUTO else (configured,)
        kept_aliases = [a for a in legacy_aliases if models.LATEST.get(a) in catalog_set and policy.model_allowed(models.LATEST[a], is_guest=True)]
        if kept_aliases == ['sonnet', 'opus']:
            legacy_model_mode = True
            model_criteria = MODEL_OPTIONS
            model_instructions = QUESTIONS_WITH_MODEL['model']['instructions']
            chosen_model_id = _full(FALLBACK_MODEL)
        elif len(kept_aliases) == 1:
            chosen_model_id = _full(kept_aliases[0])
        else:
            avail = [m for m in catalog_ids if policy.model_allowed(m, is_guest=True)]
            chosen_model_id = models.DEFAULT if models.DEFAULT in avail else (avail[0] if avail else models.DEFAULT)
    else:
        pool = [m for m in custom if m != AUTO and m in catalog_set and policy.model_allowed(m, is_guest=True)]
        if not pool:
            avail = [m for m in catalog_ids if policy.model_allowed(m, is_guest=True)]
            pool = [models.DEFAULT if models.DEFAULT in avail else (avail[0] if avail else models.DEFAULT)]
        chosen_model_id = models.DEFAULT if models.DEFAULT in pool else pool[0]
        if len(pool) >= 2:
            model_criteria = {mid: _model_criterion(mid) for mid in pool}
    source = 'default'
    questions = {}
    if len(effort_opts) > 1:
        questions['effort'] = {'type': 'choice', 'criteria': effort_opts, 'instructions': QUESTIONS['effort']['instructions']}
    if len(strategy_opts) > 1:
        questions['strategy'] = {'type': 'choice', 'criteria': strategy_opts, 'instructions': QUESTIONS['strategy']['instructions']}
    if model_criteria is not None:
        questions['model'] = {'type': 'choice', 'criteria': model_criteria, 'instructions': model_instructions}
    if key and questions:
        try:
            answers = call(key, INTRO + text, questions)
        except DecisionError as error:
            log.warning('Auto model choice fell back to the default: %s', error.kind)
        else:
            if 'effort' in questions:
                chosen_effort = _answer(answers, 'effort', effort_opts)
                if chosen_effort:
                    effort, source = chosen_effort, 'decision'
            if 'strategy' in questions:
                chosen_strategy = _answer(answers, 'strategy', strategy_opts)
                if chosen_strategy:
                    strategy = chosen_strategy
            if 'model' in questions:
                chosen_model = _answer(answers, 'model', model_criteria)
                if chosen_model:
                    chosen_model_id = _full(chosen_model) if legacy_model_mode else chosen_model
                    source = 'decision'
    chosen_model_id = models.clamp_model_for_user(chosen_model_id) if not models.provider_on(chosen_model_id) else chosen_model_id
    return {'model': chosen_model_id, 'effort': effort, 'source': source, 'strategy': strategy}


def pick(text: str, allowed: bool = True, is_guest: bool | None = None) -> dict:
    guest = models.is_guest() if is_guest is None else bool(is_guest)
    chosen = _pick(text, allowed, guest)
    return _for_long_work(chosen, guest) if LONG_WORK.match(text or '') else chosen


def _for_long_work(chosen: dict, guest: bool) -> dict:
    """Persistent mode is asked for when the result matters: it never runs on a low effort, and Auto takes the stronger model for it."""
    from . import policy
    order = policy.EFFORT_ORDER
    wanted = max(chosen['effort'], LONG_EFFORT, key=order.index)
    effort = wanted if not guest else min(wanted, policy.allowed_efforts(is_guest=True)[-1], key=order.index)
    model = chosen['model']
    if not guest and (auto_model() == AUTO or not model_path().is_file()):  # the owner has not fixed one model for Auto
        strong = _full('opus')
        model = strong if models.provider_on(strong) else model
    return {**chosen, 'model': model, 'effort': effort}


def _pick(text: str, allowed: bool, guest: bool) -> dict:
    text = (text or '').strip()[:TEXT_LIMIT]
    key = read_key() if allowed and text else None
    if guest:
        return _pick_guest(text, key)
    configured = auto_model()
    alias = FALLBACK_MODEL if configured == AUTO else configured
    effort, strategy, source = FALLBACK_EFFORT, FALLBACK_STRATEGY, 'default'
    if key:
        questions = QUESTIONS_WITH_MODEL if configured == AUTO else QUESTIONS
        try:
            answers = call(key, INTRO + text, questions)
        except DecisionError as error:
            log.warning('Auto model choice fell back to the default: %s', error.kind)
        else:
            chosen_effort = _answer(answers, 'effort', EFFORT_OPTIONS)
            if chosen_effort:
                effort, source = chosen_effort, 'decision'
            chosen_strategy = _answer(answers, 'strategy', STRATEGY_OPTIONS)
            if chosen_strategy:
                strategy = chosen_strategy
            if configured == AUTO:
                chosen_model = _answer(answers, 'model', MODEL_OPTIONS)
                if chosen_model:
                    alias = chosen_model
                    source = 'decision'
    model = _full(alias)
    if not models.provider_on(model):
        model = models.clamp_model_for_user(model)
    return {'model': model, 'effort': effort, 'source': source, 'strategy': strategy}
