"""Prepaid usage limit per account (decision 274): the owner adds dollars of API-price equivalent, replies of that account use them up.

An account without an entry is not limited and sees nothing about limits. Every charged reply is kept in the ledger itself, so deleting a
chat does not give the money back. The limit stops new messages; a turn already running finishes and may take the balance below zero.
"""
import asyncio
import contextlib
import logging
import math
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import accounts, ownership, usage_stats, users
from .usage_pricing import api_cost

SPENT = "Your limit is used up. Ask the portal owner to add more."
NO_RUSTVY = "Rustvy is not available on a limited account"
FALLBACK_MODEL = "claude-opus-5-5"
SYNC_EVERY = 30.0
KEPT_GRANTS = 50
_lock = threading.RLock()
log = logging.getLogger("portal.limits")


def path():
    return accounts.folder() / "limits.json"


def _load() -> dict:
    data = accounts.read_json(path(), {})
    found = data.get("accounts") if isinstance(data, dict) else None
    return found if isinstance(found, dict) else {}


def _save(entries: dict) -> None:
    accounts.write_json(path(), {"accounts": entries})


def _view(entry: dict) -> dict:
    spent = entry["settled"] + sum(cost for _, cost in entry["charged"].values())
    return {"granted": round(entry["granted"], 2), "spent": round(spent, 4), "left": round(entry["granted"] - spent, 4),
            "since": entry["since"], "grants": entry["grants"]}


def sync(now=None) -> dict:
    """Charge the new replies of limited accounts and return the ledger."""
    with _lock:
        entries = _load()
        if not entries:
            return entries
        now = time.time() if now is None else now
        oldest = now - usage_stats.KEEP
        changed = False
        for key, record in usage_stats.records(now).items():
            if not oldest <= record.when <= now:
                continue
            entry = entries.get(ownership.recorded(record.sid) or users.primary_id())
            if entry is None or record.when < entry["since"]:
                continue
            cost = api_cost(record.model, record.tokens)
            if cost is None:
                cost = api_cost(FALLBACK_MODEL, record.tokens) or 0
            known = entry["charged"].get(key)
            if known is None or cost > known[1]:
                entry["charged"][key] = [record.when, cost]
                changed = True
        for entry in entries.values():
            for key in [k for k, (when, _) in entry["charged"].items() if when < oldest]:
                entry["settled"] += entry["charged"].pop(key)[1]
                changed = True
        if changed:
            _save(entries)
        return entries


def sync_safely() -> None:
    try:
        sync()
    except Exception:
        log.warning("the usage limits could not be updated", exc_info=True)


def state(uid: str) -> dict | None:
    entry = sync().get(uid)
    return _view(entry) if entry else None


def limited(uid: str | None = None) -> bool:
    return (uid or users.uid()) in _load()


def exhausted(uid: str | None = None) -> bool:
    """From the ledger as last charged: cheap enough for every keystroke."""
    entry = _load().get(uid or users.uid())
    return bool(entry) and _view(entry)["left"] <= 0


def blocked() -> bool:
    if not limited():
        return False
    sync_safely()
    return exhausted()


def check() -> None:
    if blocked():
        raise HTTPException(402, SPENT)


def refuse_unmetered() -> None:
    if limited():
        raise HTTPException(403, NO_RUSTVY)


def add(uid: str, usd: float, now=None) -> dict:
    now = time.time() if now is None else now
    with _lock:
        entries = sync(now)
        entry = entries.get(uid)
        if entry is None:
            if usd <= 0:
                raise HTTPException(400, "A new limit needs an amount above zero")
            entry = entries[uid] = {"granted": 0.0, "since": now, "settled": 0.0, "charged": {}, "grants": []}
        entry["granted"] = max(0.0, entry["granted"] + usd)
        entry["grants"] = [*entry["grants"], {"at": int(now), "usd": usd}][-KEPT_GRANTS:]
        _save(entries)
        return _view(entry)


def remove(uid: str) -> bool:
    with _lock:
        entries = _load()
        if entries.pop(uid, None) is None:
            return False
        _save(entries)
        return True


async def _keep() -> None:
    while True:
        await asyncio.to_thread(sync_safely)
        await asyncio.sleep(SYNC_EVERY)


@contextlib.asynccontextmanager
async def lifespan():
    task = asyncio.create_task(_keep())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class Amount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    usd: float = Field(ge=-10000, le=10000, allow_inf_nan=False)


def build_router(roles) -> APIRouter:
    router = APIRouter()

    def members() -> dict[str, str]:
        return {r[0]: r[2] for r in accounts.roster(roles.path) if len(r) > 2 and r[0] != accounts.owner()}

    def account_of(email: str) -> str:
        found = members().get(email.strip().lower())
        if not found:
            raise HTTPException(404, "No such account")
        return found

    @router.get("/api/prefs/limit")
    def mine():
        return {"limit": state(users.uid())}

    @router.get("/api/access/limits")
    def listing():
        entries = sync()
        return {"accounts": [{"email": email, "limit": _view(entries[uid]) if uid in entries else None}
                             for email, uid in sorted(members().items())]}

    @router.post("/api/access/limits/{email}")
    def grant(email: str, body: Amount, request: Request):
        usd = round(body.usd, 2)
        if not usd or not math.isfinite(usd):
            raise HTTPException(400, "Enter an amount")
        result = add(account_of(email), usd)
        accounts.note(request.scope["portal"]["email"], email.strip().lower(), f"limit {usd:+.2f} $")
        return {"limit": result}

    @router.delete("/api/access/limits/{email}")
    def drop(email: str, request: Request):
        if not remove(account_of(email)):
            raise HTTPException(404, "This account has no limit")
        accounts.note(request.scope["portal"]["email"], email.strip().lower(), "limit removed")
        return {"limit": None}

    return router
