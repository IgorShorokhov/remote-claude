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

from . import accounts, config, ownership, usage, usage_periods, usage_stats, users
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
        return {"accounts": {}, "calibration": None, "window_charged": {}}
    found = data.get("accounts")
    cal = data.get("calibration")
    wc = data.get("window_charged")
    cleaned_wc = {}
    if isinstance(wc, dict):
        for uid, entries in wc.items():
            if isinstance(uid, str) and isinstance(entries, dict):
                sub = {}
                for k, pair in entries.items():
                    if (isinstance(k, str) and isinstance(pair, list) and len(pair) == 2
                            and isinstance(pair[0], (int, float)) and not isinstance(pair[0], bool)
                            and isinstance(pair[1], (int, float)) and not isinstance(pair[1], bool)):
                        sub[k] = [float(pair[0]), float(pair[1])]
                if sub:
                    cleaned_wc[uid] = sub
    return {
        "accounts": found if isinstance(found, dict) else {},
        "calibration": cal if isinstance(cal, dict) else None,
        "window_charged": cleaned_wc,
    }


def _load() -> dict:
    return _load_doc()["accounts"]


def _save_doc(entries: dict, calibration: dict | None, window_charged: dict | None = None) -> None:
    payload = {"unit": "percent", "calibration": calibration, "accounts": entries}
    if window_charged:
        payload["window_charged"] = window_charged
    accounts.write_json(path(), payload)


def _email_map() -> dict[str, str]:
    out: dict[str, str] = {}
    if users._store is not None:
        with users._store._lock:
            users._store._load()
            for mail, uid in users._store._table.items():
                out[uid] = mail
        try:
            if users._store.path.exists():
                for r in accounts.roster(users._store.path):
                    uid = r[2] if len(r) > 2 else users.account_id(r[0])
                    out.setdefault(uid, r[0])
        except Exception:
            pass
    try:
        if config.ROLES_FILE.exists():
            for r in accounts.roster(config.ROLES_FILE):
                uid = r[2] if len(r) > 2 else users.account_id(r[0])
                out.setdefault(uid, r[0])
    except Exception:
        pass
    cur_mail = users.email.get().strip().lower()
    cur_uid = users.uid()
    if cur_mail and cur_uid:
        out[cur_uid] = cur_mail
    return out


def _resolve_target(uid: str | None = None, email: str | None = None) -> tuple[str, str | None]:
    resolved_uid = uid or users.uid()
    if email is not None:
        norm = email.strip().lower()
        return resolved_uid, norm or None
    cur_mail = users.email.get().strip().lower() if resolved_uid == users.uid() else ""
    if cur_mail:
        return resolved_uid, cur_mail
    return resolved_uid, _email_map().get(resolved_uid)


def _is_owner_target(resolved_uid: str, resolved_email: str | None) -> bool:
    if resolved_email == accounts.owner():
        return True
    return resolved_uid == users.primary_id() and users.is_primary() and resolved_email is None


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
    for _, when, _, cost, *_ in usage_stats.general_replies(now):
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
    from . import policy
    with _lock:
        doc = _load_doc()
        entries = doc["accounts"]
        window_charged = doc["window_charged"]
        email_by_uid = _email_map()
        window_uids = {
            u for u, mail in email_by_uid.items()
            if u != users.primary_id() and mail != accounts.owner() and policy.active_window_limits(mail)
        }
        if not entries and not window_uids:
            return entries
        now = time.time() if now is None else now
        oldest = now - usage_stats.KEEP
        recs = usage_stats.records(now)
        cal = calibrate(now, recs, doc["calibration"])
        changed = cal != doc["calibration"]
        for key, record in recs.items():
            if not oldest <= record.when <= now:
                continue
            owner_uid = ownership.recorded(record.sid) or users.primary_id()
            entry = entries.get(owner_uid)
            track_window = owner_uid in window_uids
            if entry is None and not track_window:
                continue
            cost = api_cost(record.model, record.tokens)
            if cost is None:
                cost = api_cost(FALLBACK_MODEL, record.tokens) or 0
            pct = usd_to_pct(cost, cal)
            if entry is not None and record.when >= entry["since"]:
                known = entry["charged"].get(key)
                if known is None or pct > known[1]:
                    entry["charged"][key] = [record.when, pct]
                    changed = True
            if track_window:
                wc = window_charged.setdefault(owner_uid, {})
                known_w = wc.get(key)
                if known_w is None or pct > known_w[1]:
                    wc[key] = [record.when, pct]
                    changed = True
        for entry in entries.values():
            for key in [k for k, (when, _) in entry["charged"].items() if when < oldest]:
                entry["settled"] += entry["charged"].pop(key)[1]
                changed = True
        for uid in list(window_charged):
            wc = window_charged[uid]
            for key in [k for k, (when, _) in wc.items() if when < oldest]:
                wc.pop(key)
                changed = True
            if not wc:
                window_charged.pop(uid, None)
        if changed:
            _save_doc(entries, cal, window_charged)
        return entries


def sync_safely() -> None:
    try:
        sync()
    except Exception:
        log.warning("the usage limits could not be updated", exc_info=True)


def state(uid: str) -> dict | None:
    entry = sync().get(uid)
    return _view(entry) if entry else None


def window_states(email: str | None = None, uid: str | None = None, now: float | None = None, do_sync: bool = True) -> list[dict]:
    from . import policy
    resolved_uid, resolved_email = _resolve_target(uid, email)
    if _is_owner_target(resolved_uid, resolved_email) or not resolved_email:
        return []
    caps = policy.active_window_limits(resolved_email)
    if not caps:
        return []
    now = time.time() if now is None else now
    if do_sync:
        sync(now)
    wc = _load_doc()["window_charged"].get(resolved_uid, {})
    out = []
    for w in policy.enabled_windows(resolved_email):
        cap = caps.get(w)
        if cap is None or cap <= 0:
            continue
        cutoff = now - usage_periods.LENGTH[w]
        spent = sum(pct for when, pct in wc.values() if cutoff <= when <= now)
        out.append({
            "window": w,
            "cap": round(cap, 2),
            "spent": round(spent, 2),
            "left": round(cap - spent, 2),
        })
    return out


def block_reason(uid: str | None = None, email: str | None = None, now: float | None = None) -> str | None:
    from . import policy
    resolved_uid, resolved_email = _resolve_target(uid, email)
    if _is_owner_target(resolved_uid, resolved_email):
        return None
    doc = _load_doc()
    entry = doc["accounts"].get(resolved_uid)
    if entry is not None and _view(entry)["left"] <= 0:
        return SPENT
    caps = policy.active_window_limits(resolved_email) if resolved_email else {}
    if not caps:
        return None
    now = time.time() if now is None else now
    wc = doc["window_charged"].get(resolved_uid, {})
    for w in policy.WINDOW_KEYS:
        cap = caps.get(w)
        if cap is None:
            continue
        cutoff = now - usage_periods.LENGTH[w]
        spent = sum(pct for when, pct in wc.values() if cutoff <= when <= now)
        if round(cap - spent, 2) <= 0:
            return f"Your {w} limit ({cap:g}%) is used up."
    return None


def limited(uid: str | None = None, email: str | None = None) -> bool:
    from . import policy
    resolved_uid, resolved_email = _resolve_target(uid, email)
    if _is_owner_target(resolved_uid, resolved_email):
        return False
    if resolved_uid in _load():
        return True
    return bool(resolved_email and policy.active_window_limits(resolved_email))


def exhausted(uid: str | None = None, email: str | None = None) -> bool:
    return block_reason(uid, email) is not None


def blocked() -> bool:
    if not limited():
        return False
    sync_safely()
    return block_reason() is not None


def check() -> None:
    if not limited():
        return
    sync_safely()
    reason = block_reason()
    if reason is not None:
        raise HTTPException(402, reason)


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
        _save_doc(entries, cal, _load_doc()["window_charged"])
        return _view(entry)


def remove(uid: str) -> bool:
    with _lock:
        doc = _load_doc()
        entries = doc["accounts"]
        if entries.pop(uid, None) is None:
            return False
        _save_doc(entries, doc["calibration"], doc["window_charged"])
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
        from . import policy
        email = users.email.get() or (accounts.owner() if users.is_primary() else None)
        uid = users.uid()
        return {
            "limit": state(uid),
            "windows": window_states(email, uid),
            "enabled_windows": list(policy.enabled_windows(email)),
        }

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
