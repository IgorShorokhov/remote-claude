"""Prepaid usage limit per account (decisions 274, 296): the owner grants a percentage of the Weekly subscription limit, and replies spend it.

An account without an entry is not limited and sees nothing about limits. Every charged reply is kept in the ledger itself, so deleting a
chat does not give the allowance back. The limit stops new messages; a turn already running finishes and may take the balance below zero.
"""
import asyncio
import contextlib
import logging
import math
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import accounts, ownership, usage, usage_stats, users
from .usage_pricing import api_cost

SPENT = "Your limit is used up. Ask the portal owner to add more."
NO_RUSTVY = "Rustvy is not available on a limited account"
FALLBACK_MODEL = "claude-opus-5-5"
SYNC_EVERY = 30.0
KEPT_GRANTS = 50
DEFAULT_USD_PER_100PCT = 170.0
MIN_CALIBRATION_USED = 5
WEEK_SECONDS = 7 * 86400
_lock = threading.RLock()
log = logging.getLogger("portal.limits")


def path():
    return accounts.folder() / "limits.json"


def _load_doc() -> dict:
    data = accounts.read_json(path(), {})
    if not isinstance(data, dict):
        return {"accounts": {}, "calibration": None}
    found = data.get("accounts")
    cal = data.get("calibration")
    return {
        "accounts": found if isinstance(found, dict) else {},
        "calibration": cal if isinstance(cal, dict) else None,
    }


def _load() -> dict:
    return _load_doc()["accounts"]


def _save_doc(entries: dict, calibration: dict | None) -> None:
    accounts.write_json(path(), {"unit": "percent", "calibration": calibration, "accounts": entries})


def _valid_calibration(cal: dict | None) -> bool:
    if not isinstance(cal, dict):
        return False
    rate = cal.get("usd_per_100pct")
    return isinstance(rate, (int, float)) and not isinstance(rate, bool) and math.isfinite(rate) and rate > 0


def _weekly_usd(now: float, start: float, recs: dict) -> float:
    total = 0.0
    for record in recs.values():
        if start <= record.when <= now:
            cost = api_cost(record.model, record.tokens)
            if cost is not None:
                total += cost
    for _, when, _, cost, _ in usage_stats.general_replies(now):
        if start <= when <= now and cost is not None:
            total += cost
    return total


def calibrate(now: float | None = None, recs: dict | None = None, previous: dict | None = None) -> dict:
    now = time.time() if now is None else now
    best = usage.freshest()
    if best is not None:
        rows = usage.settle(best[0], now)
        weekly = next((r for r in rows if r.get("label") == "Weekly"), None)
        if weekly and not weekly.get("expired"):
            resets_at = weekly.get("resets_at")
            used = weekly.get("used")
            if (isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool)
                    and now < resets_at <= now + WEEK_SECONDS
                    and isinstance(used, (int, float)) and not isinstance(used, bool) and used >= MIN_CALIBRATION_USED):
                start = resets_at - WEEK_SECONDS
                all_recs = usage_stats.records(now) if recs is None else recs
                total_usd = _weekly_usd(now, start, all_recs)
                if total_usd > 0:
                    rate = round(max(10.0, min(10000.0, total_usd / (used / 100.0))), 2)
                    return {"usd_per_100pct": rate, "updated_at": int(now), "source": "weekly",
                            "weekly_used": used, "weekly_usd": round(total_usd, 2)}
    if _valid_calibration(previous):
        return dict(previous)
    return {"usd_per_100pct": DEFAULT_USD_PER_100PCT, "updated_at": None, "source": "default"}


def current_calibration(now: float | None = None) -> dict:
    return calibrate(now, previous=_load_doc().get("calibration"))


def usd_to_pct(cost_usd: float, cal: dict | None = None) -> float:
    rate = cal.get("usd_per_100pct") if _valid_calibration(cal) else DEFAULT_USD_PER_100PCT
    return (cost_usd / rate) * 100.0


def _view(entry: dict) -> dict:
    spent = entry["settled"] + sum(pct for _, pct in entry["charged"].values())
    return {"unit": "percent", "granted": round(entry["granted"], 2), "spent": round(spent, 2),
            "left": round(entry["granted"] - spent, 2), "since": entry["since"], "grants": entry["grants"]}


def sync(now=None) -> dict:
    """Charge the new replies of limited accounts in % of the Weekly limit and return the ledger."""
    with _lock:
        doc = _load_doc()
        entries = doc["accounts"]
        if not entries:
            return entries
        now = time.time() if now is None else now
        oldest = now - usage_stats.KEEP
        recs = usage_stats.records(now)
        cal = calibrate(now, recs, doc["calibration"])
        changed = cal != doc["calibration"]
        for key, record in recs.items():
            if not oldest <= record.when <= now:
                continue
            entry = entries.get(ownership.recorded(record.sid) or users.primary_id())
            if entry is None or record.when < entry["since"]:
                continue
            cost = api_cost(record.model, record.tokens)
            if cost is None:
                cost = api_cost(FALLBACK_MODEL, record.tokens) or 0
            pct = usd_to_pct(cost, cal)
            known = entry["charged"].get(key)
            if known is None or pct > known[1]:
                entry["charged"][key] = [record.when, pct]
                changed = True
        for entry in entries.values():
            for key in [k for k, (when, _) in entry["charged"].items() if when < oldest]:
                entry["settled"] += entry["charged"].pop(key)[1]
                changed = True
        if changed:
            _save_doc(entries, cal)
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


def add(uid: str, pct: float, now=None) -> dict:
    now = time.time() if now is None else now
    with _lock:
        doc = _load_doc()
        entries = sync(now)
        cal = doc["calibration"] if _valid_calibration(doc["calibration"]) else calibrate(now, previous=doc["calibration"])
        entry = entries.get(uid)
        if entry is None:
            if pct <= 0:
                raise HTTPException(400, "A new limit needs an amount above zero")
            entry = entries[uid] = {"granted": 0.0, "since": now, "settled": 0.0, "charged": {}, "grants": []}
        entry["granted"] = max(0.0, entry["granted"] + pct)
        entry["grants"] = [*entry["grants"], {"at": int(now), "pct": pct}][-KEPT_GRANTS:]
        _save_doc(entries, cal)
        return _view(entry)


def remove(uid: str) -> bool:
    with _lock:
        doc = _load_doc()
        entries = doc["accounts"]
        if entries.pop(uid, None) is None:
            return False
        _save_doc(entries, doc["calibration"])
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
    pct: float = Field(ge=-10000, le=10000, allow_inf_nan=False)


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
                             for email, uid in sorted(members().items())],
                "calibration": current_calibration()}

    @router.post("/api/access/limits/{email}")
    def grant(email: str, body: Amount, request: Request):
        pct = round(body.pct, 2)
        if not pct or not math.isfinite(pct):
            raise HTTPException(400, "Enter an amount")
        result = add(account_of(email), pct)
        accounts.note(request.scope["portal"]["email"], email.strip().lower(), f"limit {pct:+.2f}%")
        return {"limit": result}

    @router.delete("/api/access/limits/{email}")
    def drop(email: str, request: Request):
        if not remove(account_of(email)):
            raise HTTPException(404, "This account has no limit")
        accounts.note(request.scope["portal"]["email"], email.strip().lower(), "limit removed")
        return {"limit": None}

    return router
