"""What a model provider's failure means for the person, and whether the same request may be sent again.

API Agent, Rustvy, OpenCode and the model list all talk to the provider. They use this one table, so a refused key, a rate limit and an
outage read the same everywhere. The provider's own 401/403 is never passed on as it is: the page reads those as a lost sign-in and
sends the person to log in again. Provider text can echo the key back (some providers quote its first and last characters), so it
is scrubbed before anything is shown.
"""
import re
from dataclasses import dataclass

KEY_STATUSES = frozenset({401, 403})
RETRY_STATUSES = frozenset({408, 409, 425, 429})
KEY_SHAPE = re.compile(r"\b(?:sk|rv|ak)[-_][A-Za-z0-9_\-]{8,}")


@dataclass(frozen=True)
class Verdict:
    http: int
    message: str
    retry: bool


def describe(code: int | None) -> Verdict:
    """The verdict for an HTTP status from the provider; None means it did not answer at all (refused, reset, timeout)."""
    if code is None:
        return Verdict(502, "The provider did not answer in time or the connection failed. Try again shortly.", True)
    if code in KEY_STATUSES:
        return Verdict(502, f"The provider refused the API key (HTTP {code}). The key may be wrong, expired or out of quota; "
                            "the owner should check it in the API Agent settings.", False)
    if code == 402:
        return Verdict(502, "The provider account has no balance or quota left (HTTP 402).", False)
    if code == 404:
        return Verdict(502, "The provider does not know this model or address (HTTP 404).", False)
    if code == 400:
        return Verdict(502, "The provider refused the request as malformed (HTTP 400).", False)
    if code in RETRY_STATUSES:
        return Verdict(503, f"The provider is busy or limiting requests (HTTP {code}). Try again shortly.", True)
    if code >= 500:
        return Verdict(503, f"The provider is failing (HTTP {code}). Try again shortly.", True)
    return Verdict(502, f"The provider answered HTTP {code}.", False)


def scrub(text, secrets=()) -> str:
    """The text with the given secrets and anything shaped like an API key removed."""
    out = str(text or "")
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[key]")
    return KEY_SHAPE.sub("[key]", out)
