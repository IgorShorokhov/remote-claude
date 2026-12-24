"""Standard global API token rates (USD/MTok): Claude from https://platform.claude.com/docs/en/about-claude/pricing,
Gemini 4 and Helium from https://aistudio.google.com/docs/pricing and the Vertex AI page (global, standard tier, December 2026).
The Orchestrator models have no price of their own; they are priced as the Gemini 4 model they run on."""
import re
from typing import NamedTuple

from . import models


class Tokens(NamedTuple):
    input: int = 0
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    output: int = 0

    @property
    def prompt(self):
        return self.input + self.cache_read + self.cache_write_5m + self.cache_write_1h

    @property
    def total(self):
        return self.prompt + self.output

    def plus(self, other):
        return Tokens(*(a + b for a, b in zip(self, other)))

    @classmethod
    def from_usage(cls, usage):
        def count(value):
            return value if type(value) is int and 0 <= value <= 2**63 - 1 else 0

        detail = usage.get('cache_creation') or {}
        if not isinstance(detail, dict):
            detail = {}
        hour = count(detail.get('ephemeral_1h_input_tokens'))
        total = usage.get('cache_creation_input_tokens')
        if total is None:
            total = hour + count(detail.get('ephemeral_5m_input_tokens'))
        else:
            total = count(total)
            hour = min(hour, total)
        return cls(count(usage.get('input_tokens')), count(usage.get('cache_read_input_tokens')),
                   total - hour, hour, count(usage.get('output_tokens')))


class Rate(NamedTuple):
    base: float
    read: float
    output: float


RATES = {
    'claude-haiku-5-5': Rate(.10, .01, .50),
    'claude-haiku-4-5': Rate(1, .10, 5),
    'claude-sonnet-5-6': Rate(2, .10, 10),
    'claude-sonnet-5-5': Rate(2, .10, 10),
    'claude-sonnet-5': Rate(2, .20, 10),
    **dict.fromkeys(('claude-sonnet-4-6', 'claude-sonnet-4-5', 'claude-sonnet-4'), Rate(3, .30, 15)),
    'claude-opus-5-6': Rate(4, .20, 20),
    'claude-opus-5-5': Rate(4, .20, 20),
    **dict.fromkeys(('claude-opus-5', 'claude-opus-4-8', 'claude-opus-4-7', 'claude-opus-4-6', 'claude-opus-4-5'), Rate(5, .50, 25)),
    **dict.fromkeys(('claude-opus-4-1', 'claude-opus-4'), Rate(15, 1.50, 75)),
    **dict.fromkeys(('claude-fable-5-2', 'claude-mythos-5-2'), Rate(8, .20, 40)),
    **dict.fromkeys(('claude-fable-5-1', 'claude-mythos-5-1'), Rate(10, .25, 50)),
    **dict.fromkeys(('claude-fable-5', 'claude-mythos-5'), Rate(10, 1, 50)),
    **dict.fromkeys(('gemini-4-neon', 'gemini-pro-orchestrator-neon'), Rate(3, .15, 15)),
    **dict.fromkeys(('gemini-4-carbon', 'gemini-pro-orchestrator', 'gemini-4-argon', 'gemini-pro-orchestrator-argon'), Rate(4, .20, 20)),
    **dict.fromkeys(('gemini-helium', 'gemini-4-hydrogen'), Rate(1.50, .075, 7.50)),
}
HAIKU_LONG = Rate(.50, .05, 2.50)
SUFFIX = re.compile(r'(?:-\d{8}(?:\[1m\])?|\[1m\])$')


def model_id(raw):
    if raw.startswith('agy:'):
        raw = raw[4:]
    base = SUFFIX.sub('', raw)
    return base if base in RATES else raw or 'unknown'


def model_label(mid):
    if mid in models.GOOGLE_IDS or mid in models.GOOGLE_RETIRED:
        return models.label(mid)
    if mid not in RATES:
        return mid
    _, family, *version = mid.split('-')
    return family.capitalize() + ' ' + '.'.join(version)


def api_cost(mid: str, t: Tokens) -> float | None:
    rate = RATES.get(mid)
    if rate is None:
        return None
    if mid == 'claude-haiku-5-5' and t.prompt > 100_000:
        rate = HAIKU_LONG
    return ((t.input + t.cache_write_5m * 1.25 + t.cache_write_1h * 2) * rate.base
            + t.cache_read * rate.read + t.output * rate.output) / 1_000_000
