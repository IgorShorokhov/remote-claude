import math
import threading

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import accounts, config, decision, features, limits, models, users

WINDOW_KEYS = ("5h", "Weekly", "Monthly")
HELPER_MODES = ("solo", "subagents", "workflow", "team")
EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
DEFAULT_FABLE = ("claude-fable-5-2", "claude-fable-5-1", "claude-fable-5")
RESET_KEYS = ("sections", "disabled_models", "max_effort", "auto_models", "helpers", "windows", "window_limits")
HELPER_META = (
    ("solo", "Solo", "No subagents, workflows, or teams"),
    ("subagents", "Subagents", "Can run parallel subagents"),
    ("workflow", "Workflow", "Can run multi-stage workflows"),
    ("team", "Swarm", "Can run agent teams"),
)

DEFAULT_SCHEME = {
    "sections": {s[0]: (s[0] not in accounts.DEFAULT_CLOSED) for s in accounts.SECTIONS},
    "disabled_models": list(DEFAULT_FABLE),
    "max_effort": "high",
    "auto_models": None,
    "helpers": {"solo": True, "subagents": True, "workflow": True, "team": False},
    "windows": {"5h": True, "Weekly": True, "Monthly": True},
    "window_limits": {"5h": None, "Weekly": None, "Monthly": None},
}

_lock = threading.RLock()
_cache = {"key": None, "doc": None}


def path():
    return accounts.folder() / "policy.json"


def _default_scheme() -> dict:
    return {
        "sections": {s[0]: (s[0] not in accounts.DEFAULT_CLOSED) for s in accounts.SECTIONS},
        "disabled_models": list(DEFAULT_FABLE),
        "max_effort": "high",
        "auto_models": None,
        "helpers": {"solo": True, "subagents": True, "workflow": True, "team": False},
        "windows": {"5h": True, "Weekly": True, "Monthly": True},
        "window_limits": {"5h": None, "Weekly": None, "Monthly": None},
    }


def _copy_scheme(d: dict) -> dict:
    return {
        "sections": dict(d["sections"]),
        "disabled_models": list(d["disabled_models"]),
        "max_effort": d["max_effort"],
        "auto_models": list(d["auto_models"]) if d["auto_models"] is not None else None,
        "helpers": dict(d["helpers"]),
        "windows": dict(d["windows"]),
        "window_limits": dict(d["window_limits"]),
    }


def _copy_override(ov: dict) -> dict:
    out = {}
    if "disabled_models" in ov:
        out["disabled_models"] = list(ov["disabled_models"])
    if "max_effort" in ov:
        out["max_effort"] = ov["max_effort"]
    if "auto_models" in ov:
        out["auto_models"] = list(ov["auto_models"]) if ov["auto_models"] is not None else None
    for key in ("helpers", "windows", "window_limits"):
        if key in ov:
            out[key] = dict(ov[key])
    return out


def _copy_doc(doc: dict) -> dict:
    return {
        "defaults": _copy_scheme(doc["defaults"]),
        "overrides": {e: _copy_override(v) for e, v in doc["overrides"].items()},
        "sections_saved": bool(doc.get("sections_saved", False)),
    }


def _dedup_canonical(items: list) -> list[str]:
    out = []
    seen = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            continue
        canon = "auto" if item.strip() == "auto" else models.canonical(item.strip())
        if isinstance(canon, str) and canon not in seen:
            seen.add(canon)
            out.append(canon)
    return out


def _clean_limit_val(val):
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0 or val > 10000:
        return "invalid"
    return round(float(val), 2)


def _normalize_doc(raw) -> dict:
    base = _default_scheme()
    if not isinstance(raw, dict):
        return {"defaults": base, "overrides": {}, "sections_saved": False}
    raw_def = raw.get("defaults")
    sections_saved = isinstance(raw_def, dict) and isinstance(raw_def.get("sections"), dict)
    if isinstance(raw_def, dict):
        if isinstance(raw_def.get("sections"), dict):
            for sid, val in raw_def["sections"].items():
                if sid in accounts.GRANTABLE and isinstance(val, bool):
                    base["sections"][sid] = val
        if isinstance(raw_def.get("disabled_models"), list):
            base["disabled_models"] = _dedup_canonical(raw_def["disabled_models"])
        if raw_def.get("max_effort") in EFFORT_ORDER:
            base["max_effort"] = raw_def["max_effort"]
        if "auto_models" in raw_def:
            if raw_def["auto_models"] is None:
                base["auto_models"] = None
            elif isinstance(raw_def["auto_models"], list):
                cleaned = [m for m in _dedup_canonical(raw_def["auto_models"]) if m != "auto"]
                base["auto_models"] = cleaned or None
        if isinstance(raw_def.get("helpers"), dict):
            for k, v in raw_def["helpers"].items():
                if k in HELPER_MODES and isinstance(v, bool):
                    base["helpers"][k] = v
        if isinstance(raw_def.get("windows"), dict):
            for k, v in raw_def["windows"].items():
                if k in WINDOW_KEYS and isinstance(v, bool):
                    base["windows"][k] = v
        if isinstance(raw_def.get("window_limits"), dict):
            for k, v in raw_def["window_limits"].items():
                if k in WINDOW_KEYS:
                    cleaned = _clean_limit_val(v)
                    if cleaned != "invalid":
                        base["window_limits"][k] = cleaned
    raw_ov = raw.get("overrides")
    overrides = {}
    if isinstance(raw_ov, dict):
        for email, ov in raw_ov.items():
            if not isinstance(email, str) or not isinstance(ov, dict):
                continue
            norm_email = email.strip().lower()
            if not norm_email or norm_email == accounts.owner():
                continue
            entry = {}
            if isinstance(ov.get("disabled_models"), list):
                entry["disabled_models"] = _dedup_canonical(ov["disabled_models"])
            if ov.get("max_effort") in EFFORT_ORDER:
                entry["max_effort"] = ov["max_effort"]
            if "auto_models" in ov:
                if ov["auto_models"] is None:
                    entry["auto_models"] = None
                elif isinstance(ov["auto_models"], list):
                    cleaned = [m for m in _dedup_canonical(ov["auto_models"]) if m != "auto"]
                    if cleaned:
                        entry["auto_models"] = cleaned
            if isinstance(ov.get("helpers"), dict):
                sub = {k: v for k, v in ov["helpers"].items() if k in HELPER_MODES and isinstance(v, bool)}
                if sub:
                    entry["helpers"] = sub
            if isinstance(ov.get("windows"), dict):
                sub = {k: v for k, v in ov["windows"].items() if k in WINDOW_KEYS and isinstance(v, bool)}
                if sub:
                    entry["windows"] = sub
            if isinstance(ov.get("window_limits"), dict):
                sub = {}
                for k, v in ov["window_limits"].items():
                    if k in WINDOW_KEYS:
                        cleaned = _clean_limit_val(v)
                        if cleaned != "invalid":
                            sub[k] = cleaned
                if sub:
                    entry["window_limits"] = sub
            if entry:
                overrides[norm_email] = entry
    return {"defaults": base, "overrides": overrides, "sections_saved": sections_saved}


def _load_doc() -> dict:
    with _lock:
        p = path()
        try:
            st = p.stat()
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            _cache["key"] = None
            _cache["doc"] = None
            return {"defaults": _default_scheme(), "overrides": {}, "sections_saved": False}
        cache_key = (str(p), stamp)
        if _cache["key"] == cache_key and _cache["doc"] is not None:
            return _copy_doc(_cache["doc"])
        doc = _normalize_doc(accounts.read_json(p, {}))
        _cache["key"] = cache_key
        _cache["doc"] = doc
        return _copy_doc(doc)


def _save_doc(doc: dict) -> None:
    with _lock:
        p = path()
        payload = {"defaults": doc["defaults"], "overrides": doc["overrides"]}
        accounts.write_json(p, payload)
        _cache["key"] = None
        _cache["doc"] = None
        accounts._cache["stamp"] = None


def saved_default_sections() -> dict[str, bool] | None:
    doc = _load_doc()
    if not doc.get("sections_saved"):
        return None
    return dict(doc["defaults"]["sections"])


def defaults() -> dict:
    return _load_doc()["defaults"]


def _resolve_actor(email: str | None = None, is_guest: bool | None = None) -> tuple[bool, str | None]:
    owner_email = accounts.owner()
    if email is not None:
        norm = email.strip().lower()
        if not norm:
            if is_guest is False:
                return True, owner_email
            return False, None
        if norm == owner_email and is_guest is not True:
            return True, norm
        if is_guest is True and norm == owner_email:
            return False, None
        return False, norm
    if is_guest is False:
        return True, owner_email
    if is_guest is None and users.is_primary():
        return True, owner_email
    mail = users.email.get().strip().lower()
    if not mail:
        uid = users.uid()
        if uid != users.primary_id():
            mail = (users.email_for(uid) or "").strip().lower()
            if not mail and users._store is not None:
                try:
                    if users._store.path.exists():
                        for row in accounts.roster(users._store.path):
                            rid = row[2] if len(row) > 2 else users.account_id(row[0])
                            if rid == uid:
                                mail = row[0]
                                break
                except Exception:
                    pass
            if not mail:
                try:
                    if config.ROLES_FILE.exists():
                        for row in accounts.roster(config.ROLES_FILE):
                            rid = row[2] if len(row) > 2 else users.account_id(row[0])
                            if rid == uid:
                                mail = row[0]
                                break
                except Exception:
                    pass
    if mail == owner_email:
        if is_guest is True:
            return False, None
        return True, owner_email
    return False, mail or None


def effective_for(email: str | None = None, is_guest: bool | None = None) -> dict:
    is_owner, mail = _resolve_actor(email, is_guest)
    if is_owner:
        return {
            "sections": {s[0]: True for s in accounts.SECTIONS},
            "disabled_models": [],
            "max_effort": "max",
            "auto_models": None,
            "helpers": {m: True for m in HELPER_MODES},
            "windows": {w: True for w in WINDOW_KEYS},
            "window_limits": {w: None for w in WINDOW_KEYS},
        }
    doc = _load_doc()
    d = doc["defaults"]
    ov = doc["overrides"].get(mail, {}) if mail else {}
    sections = {s[0]: (s[0] not in accounts.closed_for(mail)) for s in accounts.SECTIONS} if mail else dict(d["sections"])
    return {
        "sections": sections,
        "disabled_models": list(ov["disabled_models"]) if "disabled_models" in ov else list(d["disabled_models"]),
        "max_effort": ov["max_effort"] if "max_effort" in ov else d["max_effort"],
        "auto_models": (list(ov["auto_models"]) if ov["auto_models"] is not None else None) if "auto_models" in ov else (list(d["auto_models"]) if d["auto_models"] is not None else None),
        "helpers": {**d["helpers"], **ov.get("helpers", {})},
        "windows": {**d["windows"], **ov.get("windows", {})},
        "window_limits": {**d["window_limits"], **ov.get("window_limits", {})},
    }


def all_catalog_models() -> list[dict]:
    cat = models.catalog()["models"]
    auto_row = {"id": "auto", "label": "Auto", "engine": "auto", "group": "Auto", "efforts": []}
    anthropic = []
    google = []
    seen = set()
    for item in cat:
        mid = item.get("id")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        row = {
            "id": mid,
            "label": item.get("label") or models.label(mid),
            "engine": item.get("engine") or models.engine_of(mid),
            "group": item.get("group") or ("Google" if models.engine_of(mid) == "agy" else "Anthropic"),
            "efforts": list(item.get("efforts") if isinstance(item.get("efforts"), list) else models.efforts_for(mid)),
        }
        if "note" in item:
            row["note"] = item["note"]
        if row["group"] == "Google":
            google.append(row)
        else:
            anthropic.append(row)
    for ident, text in models.EXTRA:
        if ident in seen:
            continue
        seen.add(ident)
        row = {
            "id": ident,
            "label": text,
            "engine": "claude",
            "group": "Anthropic",
            "efforts": list(models.efforts_for(ident)),
        }
        if ident in models.NOTES:
            row["note"] = models.NOTES[ident]
        anthropic.append(row)
    return [auto_row, *anthropic, *google]


def _known_model_ids() -> set[str]:
    return (
        {m["id"] for m in all_catalog_models()}
        | set(models.ALIASES)
        | {models.OPUSPLAN}
        | set(models.EFFORTS)
        | set(models.GOOGLE_IDS)
        | set(models.GOOGLE_RETIRED)
        | {models.canonical(k) for k in models.LATEST}
    )


def model_allowed(value: str | None, email: str | None = None, is_guest: bool | None = None) -> bool:
    if not models.provider_on(value):
        return False
    is_owner, mail = _resolve_actor(email, is_guest)
    if is_owner:
        return True
    if value in (None, "default"):
        return True
    eff = effective_for(mail, is_guest=is_guest)
    disabled = {models.canonical(m) for m in eff["disabled_models"] if isinstance(m, str)}
    if value == "auto":
        return "auto" not in disabled
    canon = models.canonical(value)
    if not isinstance(canon, str):
        return False
    if canon in disabled:
        return False
    if set(DEFAULT_FABLE) <= disabled and "fable" in canon.lower():
        return False
    return True


def allowed_efforts(email: str | None = None, is_guest: bool | None = None) -> tuple[str, ...]:
    is_owner, mail = _resolve_actor(email, is_guest)
    if is_owner:
        return EFFORT_ORDER
    mx = effective_for(mail, is_guest=is_guest)["max_effort"]
    idx = EFFORT_ORDER.index(mx) if mx in EFFORT_ORDER else EFFORT_ORDER.index("high")
    return EFFORT_ORDER[: idx + 1]


def allowed_helper_modes(email: str | None = None, is_guest: bool | None = None) -> tuple[str, ...]:
    is_owner, mail = _resolve_actor(email, is_guest)
    if is_owner:
        return ("auto", *HELPER_MODES)
    h = effective_for(mail, is_guest=is_guest)["helpers"]
    return ("auto", *(m for m in HELPER_MODES if h.get(m, False)))


def helper_mode_allowed(mode: str, email: str | None = None, is_guest: bool | None = None) -> bool:
    return mode in allowed_helper_modes(email, is_guest=is_guest)


def auto_models_for(email: str | None = None, is_guest: bool | None = None) -> list[str] | None:
    is_owner, mail = _resolve_actor(email, is_guest)
    if is_owner:
        return None
    am = effective_for(mail, is_guest=is_guest)["auto_models"]
    return list(am) if am is not None else None


def enabled_windows(email: str | None = None, is_guest: bool | None = None) -> tuple[str, ...]:
    is_owner, mail = _resolve_actor(email, is_guest)
    if is_owner:
        return WINDOW_KEYS
    w = effective_for(mail, is_guest=is_guest)["windows"]
    return tuple(k for k in WINDOW_KEYS if w.get(k, True))


def active_window_limits(email: str | None = None, is_guest: bool | None = None) -> dict[str, float]:
    is_owner, mail = _resolve_actor(email, is_guest)
    if is_owner:
        return {}
    eff = effective_for(mail, is_guest=is_guest)
    out = {}
    for k in WINDOW_KEYS:
        if not eff["windows"].get(k, True):
            continue
        cap = eff["window_limits"].get(k)
        if isinstance(cap, (int, float)) and not isinstance(cap, bool) and math.isfinite(cap) and cap > 0:
            out[k] = float(cap)
    return out


def remove_user_override(email: str) -> bool:
    normalized = email.strip().lower()
    with _lock:
        p = path()
        if not p.exists():
            return False
        doc = _load_doc()
        if doc["overrides"].pop(normalized, None) is None:
            return False
        _save_doc(doc)
        return True


def _validate_models_arg(values: list[str], allow_auto: bool) -> list[str]:
    known = _known_model_ids()
    out = []
    seen = set()
    for val in values:
        if not isinstance(val, str) or not val.strip():
            raise HTTPException(400, "Invalid model id")
        raw = val.strip()
        if raw == "auto":
            if not allow_auto:
                raise HTTPException(400, "Auto cannot be placed in auto_models")
            canon = "auto"
        else:
            canon = models.canonical(raw)
            if canon not in known or canon == "auto":
                raise HTTPException(400, f"Unknown model: {val}")
        if canon not in seen:
            seen.add(canon)
            out.append(canon)
    return out


def _validate_window_limits_arg(values: dict) -> dict[str, float | None]:
    out = {}
    for k, v in values.items():
        if k not in WINDOW_KEYS:
            raise HTTPException(400, f"Unknown window: {k}")
        cleaned = _clean_limit_val(v)
        if cleaned == "invalid":
            raise HTTPException(400, f"Window limit for {k} must be a positive percentage or null")
        out[k] = cleaned
    return out


class PolicyDefaultsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sections: dict[str, bool] | None = None
    disabled_models: list[str] | None = None
    max_effort: str | None = None
    auto_models: list[str] | None = None
    helpers: dict[str, bool] | None = None
    windows: dict[str, bool] | None = None
    window_limits: dict[str, float | None] | None = None


class UserPolicyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sections: dict[str, bool] | None = None
    disabled_models: list[str] | None = None
    max_effort: str | None = None
    auto_models: list[str] | None = None
    helpers: dict[str, bool | None] | None = None
    windows: dict[str, bool | None] | None = None
    window_limits: dict[str, float | None] | None = None
    reset: list[str] = Field(default_factory=list)


def build_router(roles) -> APIRouter:
    router = APIRouter(prefix="/api/access/policy")

    def actor(request: Request) -> str:
        return request.scope["portal"]["email"]

    def known_member(email: str) -> None:
        if email == accounts.owner():
            raise HTTPException(409, "The owner cannot be restricted by access policy")
        rows = accounts.roster(roles.path)
        waiting = accounts.pending()
        change = waiting.get("change") if waiting else None
        if email not in [r[0] for r in rows] and not (change and change.get("kind") == "add" and change.get("email") == email):
            raise HTTPException(404, "No such account")

    def overview() -> dict:
        doc = _load_doc()
        d = doc["defaults"]
        limits.sync_safely()
        entries = limits._load()
        rows = accounts.roster(roles.path)
        waiting = accounts.pending()
        change = waiting.get("change") if waiting else None
        members_list = []
        seen = set()
        for r in rows:
            email = r[0]
            if email == accounts.owner():
                continue
            seen.add(email)
            uid = r[2] if len(r) > 2 else users.account_id(email)
            pend = change if change and change.get("email") == email else None
            ov = doc["overrides"].get(email, {})
            sec_ov = accounts.section_overrides(email)
            eff = effective_for(email, is_guest=True)
            prepaid = limits._view(entries[uid]) if uid in entries else None
            wstates = limits.window_states(email=email, uid=uid, do_sync=False)
            members_list.append({
                "email": email,
                "uid": uid,
                "pending": pend,
                "override": _copy_override(ov),
                "section_overrides": sec_ov,
                "effective": eff,
                "prepaid_limit": prepaid,
                "window_states": wstates,
            })
        if change and change.get("kind") == "add" and change.get("email") not in seen and change.get("email") != accounts.owner():
            email = change["email"]
            uid = accounts.member_id(email)
            ov = doc["overrides"].get(email, {})
            sec_ov = accounts.section_overrides(email)
            eff = effective_for(email, is_guest=True)
            prepaid = limits._view(entries[uid]) if uid in entries else None
            wstates = limits.window_states(email=email, uid=uid, do_sync=False)
            members_list.append({
                "email": email,
                "uid": uid,
                "pending": change,
                "override": _copy_override(ov),
                "section_overrides": sec_ov,
                "effective": eff,
                "prepaid_limit": prepaid,
                "window_states": wstates,
            })
        members_list.sort(key=lambda m: m["email"])
        return {
            "defaults": _copy_scheme(d),
            "overrides": {e: _copy_override(v) for e, v in sorted(doc["overrides"].items())},
            "members": members_list,
            "sections": [
                {"id": s[0], "title": s[1], "about": s[2], "default_open": d["sections"][s[0]]}
                for s in accounts.SECTIONS
                if s[0] == "code" or features.on(s[0])
            ],
            "catalog": all_catalog_models(),
            "helper_modes": [{"id": hid, "label": title, "about": about} for hid, title, about in HELPER_META],
            "efforts": list(EFFORT_ORDER),
            "windows": list(WINDOW_KEYS),
            "calibration": limits.current_calibration(),
            "global_auto_model": decision.auto_model(),
            "decision_available": decision.available(),
        }

    @router.get("")
    def get_policy():
        return overview()

    @router.put("/defaults")
    def put_defaults(body: PolicyDefaultsIn, request: Request):
        fields = body.model_fields_set
        if not fields:
            raise HTTPException(400, "Nothing to change")
        with _lock:
            doc = _load_doc()
            d = doc["defaults"]
            changed = []
            if "sections" in fields:
                if body.sections is None:
                    raise HTTPException(400, "sections cannot be null")
                unknown = [s for s in body.sections if s not in accounts.GRANTABLE]
                if unknown:
                    raise HTTPException(400, f"Unknown section: {unknown[0]}")
                d["sections"].update(body.sections)
                changed.append("sections")
            if "disabled_models" in fields:
                if body.disabled_models is None:
                    raise HTTPException(400, "disabled_models cannot be null")
                d["disabled_models"] = _validate_models_arg(body.disabled_models, allow_auto=True)
                changed.append("disabled_models")
            if "max_effort" in fields:
                if body.max_effort not in EFFORT_ORDER:
                    raise HTTPException(400, "Invalid max_effort")
                d["max_effort"] = body.max_effort
                changed.append("max_effort")
            if "auto_models" in fields:
                if body.auto_models is None:
                    d["auto_models"] = None
                else:
                    if not body.auto_models:
                        raise HTTPException(400, "auto_models must be null or a non-empty list of models")
                    d["auto_models"] = _validate_models_arg(body.auto_models, allow_auto=False)
                changed.append("auto_models")
            if "helpers" in fields:
                if body.helpers is None:
                    raise HTTPException(400, "helpers cannot be null")
                bad = [k for k in body.helpers if k not in HELPER_MODES]
                if bad:
                    raise HTTPException(400, f"Unknown helper mode: {bad[0]}")
                d["helpers"].update(body.helpers)
                changed.append("helpers")
            if "windows" in fields:
                if body.windows is None:
                    raise HTTPException(400, "windows cannot be null")
                bad = [k for k in body.windows if k not in WINDOW_KEYS]
                if bad:
                    raise HTTPException(400, f"Unknown window: {bad[0]}")
                d["windows"].update(body.windows)
                changed.append("windows")
            if "window_limits" in fields:
                if body.window_limits is None:
                    raise HTTPException(400, "window_limits cannot be null")
                d["window_limits"].update(_validate_window_limits_arg(body.window_limits))
                changed.append("window_limits")
            _save_doc(doc)
            accounts.note(actor(request), "*", "default policy updated: " + ", ".join(changed))
        return overview()

    @router.put("/users/{email}")
    def put_user(email: str, body: UserPolicyIn, request: Request):
        email = email.strip().lower()
        fields = body.model_fields_set
        bad_reset = [r for r in body.reset if r not in RESET_KEYS]
        if bad_reset:
            raise HTTPException(400, f"Unknown reset field: {bad_reset[0]}")
        with _lock:
            known_member(email)
            doc = _load_doc()
            d = doc["defaults"]
            ov = dict(doc["overrides"].get(email, {}))
            changed = []
            reset_set = set(body.reset)
            if "sections" in reset_set or ("sections" in fields and body.sections is None):
                accounts.reset_sections(email)
                changed.append("sections(reset)")
            elif "sections" in fields and body.sections is not None:
                accounts.store_sections(email, body.sections)
                changed.append("sections")
            if "disabled_models" in reset_set or ("disabled_models" in fields and body.disabled_models is None):
                ov.pop("disabled_models", None)
                changed.append("disabled_models(reset)")
            elif "disabled_models" in fields:
                val = _validate_models_arg(body.disabled_models, allow_auto=True)
                if set(val) == set(d["disabled_models"]):
                    ov.pop("disabled_models", None)
                else:
                    ov["disabled_models"] = val
                changed.append("disabled_models")
            if "max_effort" in reset_set or ("max_effort" in fields and body.max_effort is None):
                ov.pop("max_effort", None)
                changed.append("max_effort(reset)")
            elif "max_effort" in fields:
                if body.max_effort not in EFFORT_ORDER:
                    raise HTTPException(400, "Invalid max_effort")
                if body.max_effort == d["max_effort"]:
                    ov.pop("max_effort", None)
                else:
                    ov["max_effort"] = body.max_effort
                changed.append("max_effort")
            if "auto_models" in reset_set:
                ov.pop("auto_models", None)
                changed.append("auto_models(reset)")
            elif "auto_models" in fields:
                if body.auto_models is None:
                    if d["auto_models"] is None:
                        ov.pop("auto_models", None)
                    else:
                        ov["auto_models"] = None
                else:
                    if not body.auto_models:
                        raise HTTPException(400, "auto_models must be null or a non-empty list of models")
                    val = _validate_models_arg(body.auto_models, allow_auto=False)
                    if val == d["auto_models"]:
                        ov.pop("auto_models", None)
                    else:
                        ov["auto_models"] = val
                changed.append("auto_models")
            if "helpers" in reset_set or ("helpers" in fields and body.helpers is None):
                ov.pop("helpers", None)
                changed.append("helpers(reset)")
            elif "helpers" in fields:
                bad = [k for k in body.helpers if k not in HELPER_MODES]
                if bad:
                    raise HTTPException(400, f"Unknown helper mode: {bad[0]}")
                cur = dict(ov.get("helpers", {}))
                for k, v in body.helpers.items():
                    if v is None or v == d["helpers"][k]:
                        cur.pop(k, None)
                    else:
                        cur[k] = v
                if cur:
                    ov["helpers"] = cur
                else:
                    ov.pop("helpers", None)
                changed.append("helpers")
            if "windows" in reset_set or ("windows" in fields and body.windows is None):
                ov.pop("windows", None)
                changed.append("windows(reset)")
            elif "windows" in fields:
                bad = [k for k in body.windows if k not in WINDOW_KEYS]
                if bad:
                    raise HTTPException(400, f"Unknown window: {bad[0]}")
                cur = dict(ov.get("windows", {}))
                for k, v in body.windows.items():
                    if v is None or v == d["windows"][k]:
                        cur.pop(k, None)
                    else:
                        cur[k] = v
                if cur:
                    ov["windows"] = cur
                else:
                    ov.pop("windows", None)
                changed.append("windows")
            if "window_limits" in reset_set or ("window_limits" in fields and body.window_limits is None):
                ov.pop("window_limits", None)
                changed.append("window_limits(reset)")
            elif "window_limits" in fields:
                parsed = _validate_window_limits_arg(body.window_limits)
                cur = dict(ov.get("window_limits", {}))
                for k, v in parsed.items():
                    if v == d["window_limits"][k]:
                        cur.pop(k, None)
                    else:
                        cur[k] = v
                if cur:
                    ov["window_limits"] = cur
                else:
                    ov.pop("window_limits", None)
                changed.append("window_limits")
            if not changed:
                raise HTTPException(400, "Nothing to change")
            if ov:
                doc["overrides"][email] = ov
            else:
                doc["overrides"].pop(email, None)
            _save_doc(doc)
            accounts.note(actor(request), email, "policy updated: " + ", ".join(changed))
        return overview()

    @router.delete("/users/{email}")
    def reset_user(email: str, request: Request):
        email = email.strip().lower()
        with _lock:
            known_member(email)
            remove_user_override(email)
            accounts.reset_sections(email)
            accounts.note(actor(request), email, "policy reset to default")
        return overview()

    return router
