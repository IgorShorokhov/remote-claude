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

from . import models
from .backup_agent import state_dir, write_private

log = logging.getLogger(__name__)

AUTO = 'auto'
ENDPOINT = 'https://generativelanguage.googleapis.com/v1beta/decisions'
DECISION_MODEL = 'gemini-decision-1'
TEXT_LIMIT = 4000
MIN_CONFIDENCE = 0.35
TIMEOUT = httpx.Timeout(6.0, connect=3.0)
FALLBACK_MODEL = 'sonnet'
AUTO_MODELS = ('sonnet', 'opus')
FALLBACK_EFFORT = 'low'
KEY_RE = re.compile(r'[\x21-\x7e]{8,4096}')

EFFORT_OPTIONS = {
    'low': 'A direct answer is enough; little or no deliberation is needed.',
    'medium': 'Some deliberation is needed, as for an ordinary task.',
    'high': 'Thorough step-by-step reasoning and checking of the result are needed.',
    'xhigh': 'The hardest requests: extensive step-by-step reasoning, many interdependent parts, and careful verification of every result.',
    'max': 'The extreme end: a proof, a security audit, a plan where one missed detail ruins the whole answer.',
}
QUESTIONS = {
    'effort': {'type': 'choice', 'criteria': EFFORT_OPTIONS,
               'instructions': 'How much reasoning effort does the request in the message deserve?'},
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


def pick(text: str, allowed: bool = True) -> dict:
    """{'model': full model id, 'effort': low/medium/high/xhigh/max, 'source': 'decision' or 'default'}. Never raises."""
    alias, effort, source = auto_model(), FALLBACK_EFFORT, 'default'
    text = (text or '').strip()[:TEXT_LIMIT]
    key = read_key() if allowed and text else None
    if key:
        try:
            answers = call(key, INTRO + text, QUESTIONS)
        except DecisionError as error:
            log.warning('Auto model choice fell back to the default: %s', error.kind)
        else:
            chosen_effort = _answer(answers, 'effort', EFFORT_OPTIONS)
            if chosen_effort:
                effort, source = chosen_effort, 'decision'
    return {'model': _full(alias), 'effort': effort, 'source': source}
