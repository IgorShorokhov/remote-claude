"""Right-side Self-Discipline section: day timeline, .ics calendar feeds, focus & Pomodoro timers, Web Push alerts, and Claude day planner."""
import asyncio
from collections import deque
import contextlib
from datetime import date, datetime, time as dt_time, timedelta, timezone
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import socket
import threading
import time
from typing import Literal
import urllib.parse
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Request
import httpx
from pydantic import BaseModel, ConfigDict, Field

from . import config, connectors, notify, users
from .tasks import keep

log = logging.getLogger("portal.discipline")

CATEGORIES = frozenset({"deep", "study", "sport", "routine", "break", "other"})
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^(?:([01]\d|2[0-3]):([0-5]\d)|24:00)$")
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
ICS_MAX_BYTES = 2 * 1024 * 1024
ICS_TIMEOUT = 15.0
ICS_MAX_EVENTS = 400
CAL_REFRESH_EVERY = 1800.0
SCHEDULER_TICK = 15.0

WINDOWS_TZ = {
    "Russian Standard Time": "Europe/Moscow",
    "Russia Time Zone 3": "Europe/Samara",
    "Ekaterinburg Standard Time": "Asia/Yekaterinburg",
    "N. Central Asia Standard Time": "Asia/Novosibirsk",
    "UTC": "UTC",
    "GMT Standard Time": "Europe/London",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Romance Standard Time": "Europe/Paris",
    "E. Europe Standard Time": "Europe/Chisinau",
    "FLE Standard Time": "Europe/Kyiv",
    "Turkey Standard Time": "Europe/Istanbul",
    "Arabian Standard Time": "Asia/Dubai",
    "West Asia Standard Time": "Asia/Tashkent",
    "Central Asia Standard Time": "Asia/Almaty",
    "Eastern Standard Time": "America/New_York",
    "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver",
    "Pacific Standard Time": "America/Los_Angeles",
}

WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}

_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()
_sent_tags: set[str] = set()
_cal_sync_at: float = 0.0


class PomodoroIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    work: int = Field(default=25, ge=1, le=180)
    short_break: int = Field(default=5, ge=1, le=60)
    long_break: int = Field(default=15, ge=1, le=90)
    rounds: int = Field(default=4, ge=1, le=12)


class CalendarIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=8, max_length=2048)
    color: str = Field(default="#2b7de9", max_length=32)
    enabled: bool = True


class SettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    timezone: str | None = Field(default=None, max_length=64)
    notify_push: bool | None = None
    notify_lead_min: int | None = None
    pomodoro: PomodoroIn | None = None
    calendars: list[CalendarIn] | None = Field(default=None, max_length=10)
    planner_model: Literal["claude"] | None = None


class BlockIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(default=None, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    start_min: int = Field(ge=0, le=1439)
    end_min: int = Field(ge=1, le=1440)
    category: str = Field(default="other", max_length=24)
    color: str = Field(default="", max_length=32)
    task_id: str | None = Field(default=None, max_length=64)
    done: bool = False
    notes: str = Field(default="", max_length=1000)
    source: str = Field(default="manual", max_length=24)


class DayIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    blocks: list[BlockIn] = Field(max_length=100)


class TaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(default=None, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    difficulty: int = Field(default=3, ge=1, le=5)
    minutes: int = Field(default=45, ge=5, le=480)
    deadline: str = Field(default="", max_length=32)
    category: str = Field(default="study", max_length=24)
    done: bool = False
    notes: str = Field(default="", max_length=1000)


class TasksIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tasks: list[TaskIn] = Field(max_length=150)


class TimerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["block", "pomodoro"] = "pomodoro"
    running: bool = False
    block_id: str | None = Field(default=None, max_length=64)
    phase: Literal["work", "short_break", "long_break"] = "work"
    round: int = Field(default=1, ge=1, le=12)
    remaining_sec: int = Field(default=1500, ge=0, le=86400)
    duration_sec: int = Field(default=1500, ge=0, le=86400)
    label: str = Field(default="", max_length=160)


class SyncIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    calendar_id: str | None = Field(default=None, max_length=64)


def _ensure_dir(path: Path) -> Path:
    missing = []
    probe = path
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    for part in reversed(missing):
        part.mkdir(exist_ok=True)
        os.chmod(part, 0o700)
    if path.stat().st_uid == os.getuid() and (path.stat().st_mode & 0o700) != 0o700:
        os.chmod(path, 0o700)
    return path


def state_dir() -> Path:
    return _ensure_dir(config.HOME / ".local" / "state" / "agent-portal" / "discipline")


def _lock_for(uid: str) -> threading.RLock:
    with _locks_guard:
        return _locks.setdefault(uid, threading.RLock())


def _safe_uid(uid: str | None = None) -> str:
    value = uid or users.uid()
    if not users.ID_RE.fullmatch(value or ""):
        raise HTTPException(403, "Account not allowed")
    return value


def _state_path(uid: str) -> Path:
    return state_dir() / f"{_safe_uid(uid)}.json"


def _safe_tz(name: str | None) -> ZoneInfo:
    if name:
        mapped = WINDOWS_TZ.get(name, name)
        try:
            return ZoneInfo(mapped)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return ZoneInfo("Europe/Moscow")


def _today_str(tz_name: str, now: float | None = None) -> str:
    tz = _safe_tz(tz_name)
    dt = datetime.fromtimestamp(time.time() if now is None else now, tz)
    return dt.date().isoformat()


def _safe_color(color: str | None, fallback: str = "#2b7de9") -> str:
    if isinstance(color, str) and COLOR_RE.fullmatch(color.strip()):
        return color.strip()
    return fallback


def default_state() -> dict:
    return {
        "settings": {
            "enabled": True,
            "timezone": "Europe/Moscow",
            "notify_push": True,
            "notify_lead_min": 0,
            "pomodoro": {"work": 25, "short_break": 5, "long_break": 15, "rounds": 4},
            "calendars": [],
            "planner_model": "claude",
        },
        "days": {},
        "tasks": [],
        "timer": {
            "mode": "pomodoro",
            "running": False,
            "block_id": None,
            "phase": "work",
            "round": 1,
            "remaining_sec": 25 * 60,
            "duration_sec": 25 * 60,
            "started_at": None,
            "target_end_at": None,
            "label": "",
        },
        "calendar_cache": {},
    }


def _normalize_state(raw: dict) -> dict:
    base = default_state()
    if not isinstance(raw, dict):
        return base
    raw_settings = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
    pomo = raw_settings.get("pomodoro") if isinstance(raw_settings.get("pomodoro"), dict) else {}
    settings = {
        "enabled": raw_settings.get("enabled") is not False,
        "timezone": str(raw_settings.get("timezone") or "Europe/Moscow")[:64],
        "notify_push": raw_settings.get("notify_push") is not False,
        "notify_lead_min": raw_settings.get("notify_lead_min") if raw_settings.get("notify_lead_min") in (0, 5, 10, 15) else 0,
        "pomodoro": {
            "work": max(1, min(180, int(pomo.get("work", 25)))),
            "short_break": max(1, min(60, int(pomo.get("short_break", 5)))),
            "long_break": max(1, min(90, int(pomo.get("long_break", 15)))),
            "rounds": max(1, min(12, int(pomo.get("rounds", 4)))),
        },
        "calendars": [c for c in (raw_settings.get("calendars") or []) if isinstance(c, dict)][:10],
        "planner_model": "claude",
    }
    raw_days = raw.get("days") if isinstance(raw.get("days"), dict) else {}
    valid_dates = sorted(k for k in raw_days if DATE_RE.fullmatch(k) and isinstance(raw_days[k], list))[-30:]
    days = {k: raw_days[k][:100] for k in valid_dates}
    tasks = [t for t in (raw.get("tasks") or []) if isinstance(t, dict)][:150]
    raw_timer = raw.get("timer") if isinstance(raw.get("timer"), dict) else {}
    timer = {**base["timer"], **{k: v for k, v in raw_timer.items() if k in base["timer"]}}
    cal_ids = {c.get("id") for c in settings["calendars"] if c.get("id")}
    raw_cache = raw.get("calendar_cache") if isinstance(raw.get("calendar_cache"), dict) else {}
    cal_cache = {cid: evs for cid, evs in raw_cache.items() if cid in cal_ids and isinstance(evs, list)}
    return {
        "settings": settings,
        "days": days,
        "tasks": tasks,
        "timer": timer,
        "calendar_cache": cal_cache,
    }


def load_state(uid: str | None = None) -> dict:
    who = _safe_uid(uid)
    with _lock_for(who):
        path = _state_path(who)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default_state()
        return _normalize_state(data)


def save_state(state: dict, uid: str | None = None) -> dict:
    who = _safe_uid(uid)
    clean = _normalize_state(state)
    with _lock_for(who):
        path = _state_path(who)
        temp = path.with_name(f".tmp-{who}-{uuid.uuid4().hex}")
        temp.write_text(json.dumps(clean, ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    return clean


def _timer_done_text(timer: dict) -> tuple[str, str]:
    names = {"work": "Focus", "short_break": "Short break", "long_break": "Long break"}
    fallback = names.get(timer.get("phase"), "Timer") if timer.get("mode") == "pomodoro" else "Timer"
    return "Focus · Time is up", f"{str(timer.get('label') or fallback)} finished"


def _announce_finished_timer(uid: str, before: dict, settings: dict) -> None:
    """A page that polls can settle a timer before the scheduler tick sees it running; the notification must not be lost then."""
    end = before.get("target_end_at")
    if not before.get("running") or not isinstance(end, (int, float)) or not settings.get("enabled", True) or not settings.get("notify_push", True):
        return
    tag = f"disc-timer-{uid}-{int(end)}"
    if tag in _sent_tags:
        return
    _sent_tags.add(tag)
    title, body = _timer_done_text(before)
    notify.later(uid, title, body, "/#discipline-focus", tag, even_if_watching=True)


def _settle_timer(timer: dict, now: float | None = None) -> tuple[dict, bool]:
    out = dict(timer)
    ts = time.time() if now is None else now
    if out.get("running") and isinstance(out.get("target_end_at"), (int, float)):
        rem = int(round(out["target_end_at"] - ts))
        if rem <= 0:
            out.update({"running": False, "remaining_sec": 0, "target_end_at": None})
            return out, True
        out["remaining_sec"] = rem
    return out, False


def validate_ics_url(raw_url: str) -> str:
    text = (raw_url or "").strip()
    if text.lower().startswith("webcal://"):
        text = "https://" + text[len("webcal://"):]
    if not text or len(text) > 2048 or any(ch.isspace() for ch in text):
        raise ValueError("Use a valid HTTPS calendar link without spaces")
    parts = urllib.parse.urlsplit(text)
    if parts.scheme.lower() != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("Calendar links must use https:// without credentials")
    if parts.port not in (None, 443):
        raise ValueError("Calendar links must use the standard HTTPS port")
    host = parts.hostname.rstrip(".")
    if not host or host.lower() in ("localhost", "ip6-localhost"):
        raise ValueError("Local calendar hosts are not allowed")
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("Calendar host could not be resolved") from exc
    if not infos:
        raise ValueError("Calendar host could not be resolved")
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        ip = ipaddress.ip_address(addr)
        if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError("Private or non-public calendar addresses are not allowed")
    return urllib.parse.urlunsplit(("https", parts.netloc, parts.path or "/", parts.query, ""))


async def fetch_ics(url: str) -> str:
    current = validate_ics_url(url)
    async with httpx.AsyncClient(timeout=ICS_TIMEOUT, follow_redirects=False) as client:
        for _ in range(4):
            async with client.stream("GET", current, headers={"Accept": "text/calendar, */*"}) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        raise ValueError("Redirect without location")
                    current = validate_ics_url(urllib.parse.urljoin(current, loc))
                    continue
                if resp.status_code >= 400:
                    raise ValueError(f"Calendar server returned HTTP {resp.status_code}")
                chunks = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > ICS_MAX_BYTES:
                        raise ValueError("Calendar file exceeds 2 MB limit")
                    chunks.append(chunk)
                return b"".join(chunks).decode("utf-8", errors="replace")
    raise ValueError("Too many calendar redirects")


def _unescape_ics(text: str) -> str:
    return (
        text.replace("\\N", "\n")
        .replace("\\n", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
        .strip()
    )


def _split_ics_line(line: str) -> tuple[str, dict[str, str], str]:
    in_quotes = False
    colon_at = -1
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            colon_at = idx
            break
    if colon_at < 0:
        return "", {}, ""
    head, value = line[:colon_at], line[colon_at + 1:]
    parts = []
    cur = []
    in_q = False
    for ch in head:
        if ch == '"':
            in_q = not in_q
        elif ch == ";" and not in_q:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    parts.append("".join(cur))
    name = parts[0].strip().upper()
    params = {}
    for item in parts[1:]:
        if "=" in item:
            k, v = item.split("=", 1)
            params[k.strip().upper()] = v.strip().strip('"')
    return name, params, value


def _parse_ics_dt(value: str, params: dict[str, str], default_tz: str) -> tuple[datetime, bool]:
    raw = value.strip()
    is_date = params.get("VALUE", "").upper() == "DATE" or (len(raw) == 8 and raw.isdigit())
    tz = _safe_tz(params.get("TZID") or default_tz)
    if is_date:
        d = date.fromisoformat(f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}")
        return datetime.combine(d, dt_time(0, 0), tzinfo=tz), True
    utc = raw.endswith("Z")
    core = raw[:-1] if utc else raw
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})?", core)
    if not m:
        raise ValueError(f"Unsupported iCal date: {raw}")
    dt_obj = datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]), int(m[6] or 0))
    return dt_obj.replace(tzinfo=timezone.utc if utc else tz), False


def _parse_duration(spec: str) -> timedelta:
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", spec.strip())
    if not m:
        return timedelta(hours=1)
    sign = -1 if m[1] == "-" else 1
    delta = timedelta(
        weeks=int(m[2] or 0),
        days=int(m[3] or 0),
        hours=int(m[4] or 0),
        minutes=int(m[5] or 0),
        seconds=int(m[6] or 0),
    )
    return delta * sign if delta.total_seconds() > 0 else timedelta(hours=1)


def parse_ics(text: str, default_tz: str = "Europe/Moscow") -> list[dict]:
    unfolded = re.sub(r"\r?\n[ \t]", "", text)
    cal_tz = default_tz
    events = []
    cur: dict | None = None
    for raw_line in unfolded.splitlines():
        line = raw_line.strip("\r\n")
        if not line:
            continue
        upper = line.upper()
        if upper == "BEGIN:VEVENT":
            cur = {"exdates": []}
            continue
        if upper == "END:VEVENT":
            if cur and cur.get("status") != "CANCELLED" and cur.get("start") and cur.get("summary"):
                events.append(_finalize_event(cur, cal_tz))
            cur = None
            continue
        name, params, val = _split_ics_line(line)
        if not name:
            continue
        if cur is None:
            if name == "X-WR-TIMEZONE" and val.strip():
                cal_tz = val.strip()
            continue
        if name == "UID":
            cur["uid"] = val.strip()[:128]
        elif name == "SUMMARY":
            cur["summary"] = _unescape_ics(val)[:160]
        elif name == "LOCATION":
            cur["location"] = _unescape_ics(val)[:160]
        elif name == "STATUS":
            cur["status"] = val.strip().upper()
        elif name == "RRULE":
            cur["rrule"] = val.strip()[:240]
        elif name == "DTSTART":
            cur["dtstart"] = (val, params)
            cur["start"] = True
        elif name == "DTEND":
            cur["dtend"] = (val, params)
        elif name == "DURATION":
            cur["duration"] = val.strip()
        elif name == "EXDATE":
            for part in val.split(","):
                try:
                    dt_ex, _ = _parse_ics_dt(part, params, cal_tz)
                    cur["exdates"].append(dt_ex.date().isoformat())
                    cur["exdates"].append(dt_ex.astimezone(timezone.utc).isoformat())
                except ValueError:
                    pass
    return events[:ICS_MAX_EVENTS]


def _finalize_event(cur: dict, default_tz: str) -> dict:
    start_dt, all_day = _parse_ics_dt(*cur["dtstart"], default_tz)
    if "dtend" in cur:
        end_dt, _ = _parse_ics_dt(*cur["dtend"], default_tz)
    elif "duration" in cur:
        end_dt = start_dt + _parse_duration(cur["duration"])
    else:
        end_dt = start_dt + (timedelta(days=1) if all_day else timedelta(hours=1))
    if end_dt <= start_dt:
        end_dt = start_dt + (timedelta(days=1) if all_day else timedelta(minutes=30))
    return {
        "uid": cur.get("uid") or uuid.uuid4().hex[:16],
        "title": cur.get("summary") or "Event",
        "location": cur.get("location") or "",
        "start": start_dt.isoformat(),
        "end": end_dt.isoformat(),
        "all_day": all_day,
        "rrule": cur.get("rrule") or "",
        "exdates": cur.get("exdates") or [],
    }


def _parse_rrule_until(spec: str) -> date | None:
    raw = spec.strip()
    if len(raw) >= 8 and raw[:8].isdigit():
        return date.fromisoformat(f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}")
    return None


def _rrule_starts(orig_date: date, rrule: str, window_start: date, window_end: date) -> list[date]:
    if not rrule:
        return [orig_date] if window_start <= orig_date <= window_end else []
    parts = {}
    for item in rrule.split(";"):
        if "=" in item:
            k, v = item.split("=", 1)
            parts[k.strip().upper()] = v.strip().upper()
    freq = parts.get("FREQ")
    if freq not in ("DAILY", "WEEKLY", "MONTHLY"):
        return [orig_date] if window_start <= orig_date <= window_end else []
    try:
        interval = max(1, int(parts.get("INTERVAL", "1")))
    except ValueError:
        interval = 1
    try:
        count = int(parts["COUNT"]) if "COUNT" in parts else None
    except ValueError:
        count = None
    until = _parse_rrule_until(parts["UNTIL"]) if "UNTIL" in parts else None
    limit_end = min(window_end, until) if until else window_end
    if limit_end < orig_date:
        return []
    byday = [WEEKDAYS[d[-2:]] for d in parts.get("BYDAY", "").split(",") if len(d) >= 2 and d[-2:] in WEEKDAYS]

    if count is None:
        if freq == "DAILY":
            out = []
            delta_days = max(0, (window_start - orig_date).days)
            step = (delta_days // interval) * interval
            cur = orig_date + timedelta(days=step)
            while cur <= limit_end:
                if cur >= window_start:
                    out.append(cur)
                cur += timedelta(days=interval)
            return out
        if freq == "WEEKLY":
            days_wanted = set(byday or [orig_date.weekday()])
            anchor_monday = orig_date - timedelta(days=orig_date.weekday())
            out = []
            cur = max(orig_date, window_start)
            while cur <= limit_end:
                cur_monday = cur - timedelta(days=cur.weekday())
                weeks = (cur_monday - anchor_monday).days // 7
                if weeks % interval == 0 and cur.weekday() in days_wanted:
                    out.append(cur)
                cur += timedelta(days=1)
            return out

    out = []
    seen = 0
    if freq == "DAILY":
        cur = orig_date
        while cur <= limit_end and (count is None or seen < count):
            seen += 1
            if cur >= window_start:
                out.append(cur)
            cur += timedelta(days=interval)
    elif freq == "WEEKLY":
        days_wanted = sorted(set(byday or [orig_date.weekday()]))
        anchor_monday = orig_date - timedelta(days=orig_date.weekday())
        week_idx = 0
        while True:
            week_monday = anchor_monday + timedelta(weeks=week_idx * interval)
            if week_monday > limit_end or (count is not None and seen >= count):
                break
            for wd in days_wanted:
                cand = week_monday + timedelta(days=wd)
                if cand < orig_date:
                    continue
                if cand > limit_end or (count is not None and seen >= count):
                    break
                seen += 1
                if cand >= window_start:
                    out.append(cand)
            week_idx += 1
    else:
        month_idx = 0
        while True:
            total_months = (orig_date.month - 1) + month_idx * interval
            year = orig_date.year + total_months // 12
            month = total_months % 12 + 1
            try:
                cand = date(year, month, orig_date.day)
            except ValueError:
                cand = None
            first_of_month = date(year, month, 1)
            if first_of_month > limit_end or (count is not None and seen >= count):
                break
            if cand is not None:
                if cand > limit_end:
                    break
                seen += 1
                if cand >= window_start:
                    out.append(cand)
            month_idx += 1
    return out


def events_for_date(raw_events: list[dict], target_date_str: str, tz_name: str, cal_meta: dict | None = None) -> list[dict]:
    if not DATE_RE.fullmatch(target_date_str):
        return []
    tz = _safe_tz(tz_name)
    target = date.fromisoformat(target_date_str)
    day_start = datetime.combine(target, dt_time(0, 0), tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    cal_id = (cal_meta or {}).get("id") or "cal"
    cal_name = (cal_meta or {}).get("name") or "Calendar"
    cal_color = _safe_color((cal_meta or {}).get("color"), "#2b7de9")
    out = []
    for ev in raw_events:
        try:
            orig_start = datetime.fromisoformat(ev["start"])
            orig_end = datetime.fromisoformat(ev["end"])
        except (KeyError, ValueError, TypeError):
            continue
        all_day = bool(ev.get("all_day"))
        exdates = set(ev.get("exdates") or [])
        rrule = ev.get("rrule") or ""
        if all_day:
            start_d = orig_start.date()
            span_days = max(1, (orig_end.date() - start_d).days)
            for occ_date in _rrule_starts(start_d, rrule, target - timedelta(days=span_days - 1), target):
                if occ_date.isoformat() in exdates:
                    continue
                if occ_date <= target < occ_date + timedelta(days=span_days):
                    out.append({
                        "id": f"cal-{cal_id}-{ev.get('uid', '')}-{occ_date.isoformat()}",
                        "calendar_id": cal_id,
                        "calendar_name": cal_name,
                        "title": ev.get("title") or "Event",
                        "start_min": 0,
                        "end_min": 1440,
                        "all_day": True,
                        "location": ev.get("location") or "",
                        "color": cal_color,
                    })
            continue

        orig_tz = orig_start.tzinfo or tz
        duration = orig_end - orig_start
        span_days = max(1, int(duration.total_seconds() // 86400) + 2)
        for occ_date in _rrule_starts(orig_start.date(), rrule, target - timedelta(days=span_days), target + timedelta(days=1)):
            occ_start = datetime.combine(occ_date, orig_start.timetz().replace(tzinfo=None), tzinfo=orig_tz)
            if occ_date.isoformat() in exdates or occ_start.astimezone(timezone.utc).isoformat() in exdates:
                continue
            occ_local_start = occ_start.astimezone(tz)
            occ_local_end = (occ_start + duration).astimezone(tz)
            if occ_local_end <= day_start or occ_local_start >= day_end:
                continue
            clip_start = max(day_start, occ_local_start)
            clip_end = min(day_end, occ_local_end)
            start_min = int((clip_start - day_start).total_seconds() // 60)
            end_min = int((clip_end - day_start).total_seconds() // 60)
            if end_min <= start_min:
                continue
            out.append({
                "id": f"cal-{cal_id}-{ev.get('uid', '')}-{occ_date.isoformat()}",
                "calendar_id": cal_id,
                "calendar_name": cal_name,
                "title": ev.get("title") or "Event",
                "start_min": max(0, min(1439, start_min)),
                "end_min": max(1, min(1440, end_min)),
                "all_day": False,
                "location": ev.get("location") or "",
                "color": cal_color,
            })
    out.sort(key=lambda e: (not e["all_day"], e["start_min"], e["end_min"], e["title"].lower()))
    return out


async def sync_calendars(uid: str, calendar_id: str | None = None) -> list[dict]:
    state = load_state(uid)
    tz_name = state["settings"]["timezone"]
    results = []
    updated = False
    for cal in state["settings"]["calendars"]:
        if calendar_id and cal.get("id") != calendar_id:
            continue
        if not calendar_id and not cal.get("enabled", True):
            continue
        try:
            raw_ics = await fetch_ics(cal["url"])
            parsed = parse_ics(raw_ics, tz_name)
            state["calendar_cache"][cal["id"]] = parsed
            cal["last_sync"] = time.time()
            cal["last_error"] = ""
            cal["event_count"] = len(parsed)
            updated = True
            results.append({"id": cal["id"], "name": cal.get("name", ""), "ok": True, "event_count": len(parsed)})
        except (ValueError, httpx.HTTPError, OSError) as exc:
            cal["last_error"] = str(exc)[:200]
            updated = True
            results.append({"id": cal["id"], "name": cal.get("name", ""), "ok": False, "error": cal["last_error"]})
    if updated:
        latest = load_state(uid)
        by_id = {c.get("id"): c for c in state["settings"]["calendars"] if c.get("id")}
        for target_cal in latest["settings"]["calendars"]:
            cid = target_cal.get("id")
            if cid in by_id and cid in {r["id"] for r in results}:
                target_cal["last_sync"] = by_id[cid].get("last_sync")
                target_cal["last_error"] = by_id[cid].get("last_error", "")
                target_cal["event_count"] = by_id[cid].get("event_count", 0)
                if cid in state["calendar_cache"]:
                    latest["calendar_cache"][cid] = state["calendar_cache"][cid]
        save_state(latest, uid)
    return results


def _calendar_events(state: dict, day: str) -> list[dict]:
    tz_name = state["settings"]["timezone"]
    found = []
    for cal in state["settings"]["calendars"]:
        if not cal.get("enabled", True):
            continue
        found.extend(events_for_date(state["calendar_cache"].get(cal.get("id"), []), day, tz_name, cal))
    found.sort(key=lambda e: (not e["all_day"], e["start_min"], e["end_min"], e["title"].lower()))
    return found


def _view_state(uid: str, target_date: str | None = None) -> dict:
    state = load_state(uid)
    tz_name = state["settings"]["timezone"]
    chosen_date = target_date if target_date and DATE_RE.fullmatch(target_date) else _today_str(tz_name)
    cal_events = _calendar_events(state, chosen_date)
    before = state["timer"]
    timer, changed = _settle_timer(before)
    if changed:
        state["timer"] = timer
        save_state(state, uid)
        _announce_finished_timer(uid, before, state["settings"])
    return {
        "date": chosen_date,
        "settings": state["settings"],
        "blocks": sorted(state["days"].get(chosen_date, []), key=lambda b: (b["start_min"], b["end_min"])),
        "calendar_events": cal_events,
        "tasks": state["tasks"],
        "timer": timer,
        "google_oauth": {
            "configured": bool(connectors.google_client()),
            "connected": "gcalendar" in connectors.connected(uid),
        },
    }


def _hhmm_to_min(spec: str) -> int | None:
    m = TIME_RE.fullmatch((spec or "").strip())
    if not m:
        return None
    if m.group(0) == "24:00":
        return 1440
    return int(m[1]) * 60 + int(m[2])


def _fmt_min(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def _clean_blocks(items) -> list[dict]:
    blocks = []
    for item in (items if isinstance(items, list) else [])[:50]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:160]
        start_min = _hhmm_to_min(str(item.get("start") or "")) if "start" in item else item.get("start_min")
        end_min = _hhmm_to_min(str(item.get("end") or "")) if "end" in item else item.get("end_min")
        if not title or not isinstance(start_min, int) or not isinstance(end_min, int):
            continue
        if not (0 <= start_min < end_min <= 1440):
            continue
        cat = str(item.get("category") or "other").strip().lower()
        if cat not in CATEGORIES:
            cat = "other"
        blocks.append({
            "id": "blk-" + uuid.uuid4().hex[:10],
            "title": title,
            "start_min": start_min,
            "end_min": end_min,
            "category": cat,
            "color": "",
            "task_id": str(item.get("task_id") or "")[:64] or None,
            "done": False,
            "notes": str(item.get("notes") or "").strip()[:1000],
            "source": "planner",
        })
    blocks.sort(key=lambda b: (b["start_min"], b["end_min"]))
    return blocks


def _clean_task(item: dict, base: dict | None = None) -> dict | None:
    base = base or {}
    title = str(item.get("title") if "title" in item else base.get("title") or "").strip()[:160]
    if not title:
        return None
    try:
        difficulty = int(item.get("difficulty", base.get("difficulty", 3)))
        minutes = int(item.get("minutes", base.get("minutes", 45)))
    except (TypeError, ValueError):
        difficulty, minutes = int(base.get("difficulty", 3)), int(base.get("minutes", 45))
    deadline = str(item.get("deadline", base.get("deadline", "")) or "").strip()
    cat = str(item.get("category", base.get("category", "study")) or "study").strip().lower()
    return {
        "id": base.get("id") or "tsk-" + uuid.uuid4().hex[:10],
        "title": title,
        "difficulty": max(1, min(5, difficulty)),
        "minutes": max(5, min(480, minutes)),
        "deadline": deadline if DATE_RE.fullmatch(deadline) else "",
        "category": cat if cat in CATEGORIES else "other",
        "done": bool(item.get("done", base.get("done", False))),
        "notes": str(item.get("notes", base.get("notes", "")) or "").strip()[:1000],
    }


def _apply_task_ops(tasks: list[dict], ops: dict) -> tuple[list[dict], int]:
    out = [dict(t) for t in tasks]
    changed = 0
    by_id = {t["id"]: i for i, t in enumerate(out) if t.get("id")}
    for item in (ops.get("add") or [])[:30]:
        if isinstance(item, dict):
            task = _clean_task({k: v for k, v in item.items() if k != "id"})
            if task and len(out) < 150:
                out.append(task)
                changed += 1
    for item in (ops.get("update") or [])[:30]:
        if isinstance(item, dict) and item.get("id") in by_id:
            idx = by_id[item["id"]]
            task = _clean_task(item, out[idx])
            if task:
                out[idx] = task
                changed += 1
    done_ids = {i for i in (ops.get("done") or []) if isinstance(i, str)}
    for task in out:
        if task.get("id") in done_ids and not task.get("done"):
            task["done"] = True
            changed += 1
    gone = {i for i in (ops.get("remove") or []) if isinstance(i, str)}
    kept = [t for t in out if t.get("id") not in gone]
    changed += len(out) - len(kept)
    return kept, changed


def agent_op(uid: str, tool_name: str, args: dict) -> dict:
    """What the Focus agent's tools do (focus_mcp.py asks for them over the bridge); `uid` is the account whose data it is."""
    args = args if isinstance(args, dict) else {}
    state = load_state(uid)
    settings = state["settings"]
    tz = _safe_tz(settings["timezone"])
    now = datetime.now(tz)
    if tool_name == "context":
        day = args.get("date") if isinstance(args.get("date"), str) and DATE_RE.fullmatch(args["date"]) else now.date().isoformat()
        try:
            span = max(1, min(14, int(args.get("days") or 3)))
        except (TypeError, ValueError):
            span = 3
        first = date.fromisoformat(day)
        events = []
        for step in range(span):
            iso = (first + timedelta(days=step)).isoformat()
            for e in _calendar_events(state, iso):
                events.append({"date": iso, "title": e["title"], "all_day": e["all_day"],
                               **({} if e["all_day"] else {"start": _fmt_min(e["start_min"]), "end": _fmt_min(e["end_min"])})})
        return {
            "now": now.strftime("%Y-%m-%d %H:%M"), "weekday": now.strftime("%A"), "timezone": settings["timezone"], "date": day,
            "calendars_connected": len([c for c in settings["calendars"] if c.get("enabled", True)]),
            "events": events,
            "blocks": [{"start": _fmt_min(b["start_min"]), "end": _fmt_min(b["end_min"]), "title": b["title"], "category": b.get("category", "other"),
                        "done": bool(b.get("done")), "task_id": b.get("task_id")} for b in sorted(state["days"].get(day, []), key=lambda b: b["start_min"])],
            "tasks": [{k: t.get(k) for k in ("id", "title", "difficulty", "minutes", "deadline", "category", "done", "notes")} for t in state["tasks"]],
        }
    if tool_name == "tasks":
        state["tasks"], changed = _apply_task_ops(state["tasks"], args)
        save_state(state, uid)
        return {"changed": changed, "tasks": [{k: t.get(k) for k in ("id", "title", "difficulty", "minutes", "deadline", "done")} for t in state["tasks"]]}
    if tool_name == "day":
        day = args.get("date")
        if not isinstance(day, str) or not DATE_RE.fullmatch(day):
            raise ValueError("date must be YYYY-MM-DD")
        blocks = _clean_blocks(args.get("blocks"))
        state["days"][day] = blocks
        save_state(state, uid)
        return {"date": day, "blocks": len(blocks)}
    raise ValueError("unknown focus tool")


def check_notifications_once(now: float | None = None) -> int:
    """Inspect all users' discipline schedules and timers and dispatch due Web Push notifications."""
    ts = time.time() if now is None else now
    sent = 0
    folder = state_dir()
    for path in sorted(folder.glob("*.json")):
        uid = path.stem
        if not users.ID_RE.fullmatch(uid):
            continue
        state = load_state(uid)
        settings = state["settings"]
        if not settings.get("enabled", True) or not settings.get("notify_push", True):
            continue
        changed = False
        timer = state["timer"]
        if timer.get("running") and isinstance(timer.get("target_end_at"), (int, float)) and ts >= timer["target_end_at"]:
            tag = f"disc-timer-{uid}-{int(timer['target_end_at'])}"
            if tag not in _sent_tags:
                _sent_tags.add(tag)
                title, body = _timer_done_text(timer)
                notify.push(uid, title, body, "/#discipline-focus", tag, even_if_watching=True)
                sent += 1
            timer.update({"running": False, "remaining_sec": 0, "target_end_at": None})
            changed = True

        tz = _safe_tz(settings.get("timezone"))
        local_now = datetime.fromtimestamp(ts, tz)
        today_str = local_now.date().isoformat()
        sec_of_day = local_now.hour * 3600 + local_now.minute * 60 + local_now.second
        lead_min = int(settings.get("notify_lead_min") or 0)

        blocks = state["days"].get(today_str, [])
        cal_events = []
        for cal in settings.get("calendars", []):
            if cal.get("enabled", True):
                cal_events.extend(events_for_date(state["calendar_cache"].get(cal.get("id"), []), today_str, settings.get("timezone", "Europe/Moscow"), cal))

        for item, is_block in [*[(b, True) for b in blocks], *[(e, False) for e in cal_events]]:
            if item.get("all_day") or (is_block and item.get("done")):
                continue
            start_min = int(item.get("start_min", -1))
            end_min = int(item.get("end_min", -1))
            if start_min < 0 or end_min <= start_min:
                continue
            item_id = str(item.get("id") or start_min)
            title = str(item.get("title") or "Block")
            trigger_start = max(0, start_min - lead_min) * 60
            if 0 <= sec_of_day - trigger_start <= 90:
                tag = f"disc-start:{uid}:{today_str}:{item_id}:{lead_min}"
                if tag not in _sent_tags:
                    _sent_tags.add(tag)
                    notify.push(uid, "Focus", f"Starting: {title} ({_fmt_min(start_min)}-{_fmt_min(end_min)})", "/#discipline-focus", tag, even_if_watching=True)
                    sent += 1
            if is_block:
                trigger_end = end_min * 60
                if 0 <= sec_of_day - trigger_end <= 90:
                    tag = f"disc-end:{uid}:{today_str}:{item_id}"
                    if tag not in _sent_tags:
                        _sent_tags.add(tag)
                        notify.push(uid, "Focus", f"Finished: {title}", "/#discipline-focus", tag, even_if_watching=True)
                        sent += 1

        if changed:
            save_state(state, uid)

    if len(_sent_tags) > 2000:
        today_token = f":{_today_str('Europe/Moscow', ts)}:"
        _sent_tags.difference_update({t for t in _sent_tags if t.startswith("disc-") and today_token not in t})
    return sent


def scheduler_enabled() -> bool:
    chosen = os.environ.get("PORTAL_DISCIPLINE_SCHEDULER")
    if chosen is not None:
        return chosen == "1"
    return config.CHAT_MODE == "agent" and __file__.startswith(("/opt/agent-portal/", "/app/app/"))


async def _refresh_stale_calendars(now: float) -> None:
    global _cal_sync_at
    if now - _cal_sync_at < CAL_REFRESH_EVERY:
        return
    _cal_sync_at = now
    for path in sorted(state_dir().glob("*.json")):
        uid = path.stem
        if not users.ID_RE.fullmatch(uid):
            continue
        state = load_state(uid)
        cals = state["settings"].get("calendars", [])
        if any(c.get("enabled", True) and now - float(c.get("last_sync") or 0) >= CAL_REFRESH_EVERY for c in cals):
            try:
                await sync_calendars(uid)
            except Exception:
                log.debug("calendar background refresh failed for %s", uid, exc_info=True)


async def _scheduler_loop() -> None:
    await asyncio.sleep(5.0)
    while True:
        try:
            now = time.time()
            await asyncio.to_thread(check_notifications_once, now)
            await _refresh_stale_calendars(now)
        except Exception:
            log.exception("discipline scheduler failed")
        await asyncio.sleep(SCHEDULER_TICK)


@contextlib.asynccontextmanager
async def lifespan():
    from . import focus_chat
    tasks = [asyncio.create_task(_scheduler_loop()), asyncio.create_task(focus_chat.reaper())] if scheduler_enabled() else []
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/prefs/discipline")

    @router.get("")
    def get_discipline(date: str | None = None):
        return _view_state(users.uid(), date)

    @router.put("/settings")
    def put_settings(body: SettingsIn):
        uid = users.uid()
        state = load_state(uid)
        s = state["settings"]
        if body.enabled is not None:
            s["enabled"] = body.enabled
        if body.timezone is not None:
            try:
                ZoneInfo(body.timezone)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise HTTPException(422, "Unknown timezone") from exc
            s["timezone"] = body.timezone
        if body.notify_push is not None:
            s["notify_push"] = body.notify_push
        if body.notify_lead_min is not None:
            if body.notify_lead_min not in (0, 5, 10, 15):
                raise HTTPException(422, "Use 0, 5, 10 or 15 minutes")
            s["notify_lead_min"] = body.notify_lead_min
        if body.pomodoro is not None:
            s["pomodoro"] = body.pomodoro.model_dump()
        if body.planner_model is not None:
            s["planner_model"] = body.planner_model
        if body.calendars is not None:
            existing = {c.get("id"): c for c in s.get("calendars", []) if c.get("id")}
            out = []
            for item in body.calendars:
                try:
                    clean_url = validate_ics_url(item.url)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
                cid = (item.id or "").strip()
                if not cid or not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", cid):
                    cid = "cal-" + uuid.uuid4().hex[:10]
                prev = existing.get(cid, {})
                same_url = prev.get("url") == clean_url
                out.append({
                    "id": cid,
                    "name": item.name.strip()[:80],
                    "url": clean_url,
                    "color": _safe_color(item.color),
                    "enabled": item.enabled,
                    "last_sync": prev.get("last_sync") if same_url else None,
                    "last_error": prev.get("last_error", "") if same_url else "",
                    "event_count": prev.get("event_count", 0) if same_url else 0,
                })
            s["calendars"] = out
        save_state(state, uid)
        return _view_state(uid)

    @router.put("/day")
    def put_day(body: DayIn):
        uid = users.uid()
        state = load_state(uid)
        out = []
        for blk in body.blocks:
            if blk.start_min >= blk.end_min:
                raise HTTPException(422, "Block start must be earlier than end")
            cat = blk.category.strip().lower()
            if cat not in CATEGORIES:
                raise HTTPException(422, "Unsupported block category")
            bid = (blk.id or "").strip()
            if not bid or not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", bid):
                bid = "blk-" + uuid.uuid4().hex[:10]
            out.append({
                "id": bid,
                "title": blk.title.strip(),
                "start_min": blk.start_min,
                "end_min": blk.end_min,
                "category": cat,
                "color": _safe_color(blk.color, "") if blk.color else "",
                "task_id": blk.task_id,
                "done": blk.done,
                "notes": blk.notes.strip(),
                "source": blk.source.strip() or "manual",
            })
        out.sort(key=lambda b: (b["start_min"], b["end_min"]))
        state["days"][body.date] = out
        save_state(state, uid)
        return _view_state(uid, body.date)

    @router.put("/tasks")
    def put_tasks(body: TasksIn):
        uid = users.uid()
        state = load_state(uid)
        out = []
        for t in body.tasks:
            cat = t.category.strip().lower()
            if cat not in CATEGORIES:
                cat = "other"
            deadline = t.deadline.strip()
            if deadline and not DATE_RE.fullmatch(deadline):
                raise HTTPException(422, "Use YYYY-MM-DD deadline or empty string")
            tid = (t.id or "").strip()
            if not tid or not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", tid):
                tid = "tsk-" + uuid.uuid4().hex[:10]
            out.append({
                "id": tid,
                "title": t.title.strip(),
                "difficulty": t.difficulty,
                "minutes": t.minutes,
                "deadline": deadline,
                "category": cat,
                "done": t.done,
                "notes": t.notes.strip(),
            })
        state["tasks"] = out
        save_state(state, uid)
        return _view_state(uid)

    @router.put("/timer")
    def put_timer(body: TimerIn):
        uid = users.uid()
        state = load_state(uid)
        now = time.time()
        rem = body.remaining_sec
        timer = {
            "mode": body.mode,
            "running": body.running and rem > 0,
            "block_id": body.block_id,
            "phase": body.phase,
            "round": body.round,
            "remaining_sec": rem,
            "duration_sec": max(rem, body.duration_sec),
            "started_at": now if body.running and rem > 0 else None,
            "target_end_at": (now + rem) if body.running and rem > 0 else None,
            "label": body.label.strip(),
        }
        state["timer"] = timer
        save_state(state, uid)
        return {"timer": timer}

    @router.post("/calendars/sync")
    async def post_sync(body: SyncIn | None = None):
        uid = users.uid()
        cid = body.calendar_id if body else None
        results = await sync_calendars(uid, cid)
        return {"results": results, "state": _view_state(uid)}

    @router.post("/agent/open")
    async def agent_open(request: Request):
        from . import focus_chat, tmuxctl
        from .errors import TmuxError
        try:
            info = await focus_chat.open_chat(users.chat_root())
        except (tmuxctl.TmuxError, TmuxError) as error:
            raise HTTPException(error.status, error.detail)
        state = load_state(users.uid())
        hub = getattr(request.app.state, "browser", None)
        computers = hub.status(users.device_uid() or users.primary_id(), "pc") if hub else []
        return {**info, "calendars": len([c for c in state["settings"]["calendars"] if c.get("enabled", True)]),
                "computers": [{"name": d.get("name") or d.get("label") or "Computer", "system": d.get("system", "")} for d in computers if isinstance(d, dict)]}

    @router.post("/agent/interrupt")
    async def agent_interrupt():
        from . import focus_chat
        from .errors import TmuxError
        try:
            await focus_chat.interrupt()
        except TmuxError as error:
            raise HTTPException(error.status, error.detail)
        return {"ok": True}

    @router.delete("/agent")
    async def agent_reset():
        from . import focus_chat
        from .errors import TmuxError
        try:
            await focus_chat.reset(users.chat_root())
        except TmuxError as error:
            raise HTTPException(error.status, error.detail)
        return {"ok": True}

    return router
