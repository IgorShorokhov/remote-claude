"""Persistent mode (decision 345): the person gives a task and a time, and the agent works on it for that long without new prompts.

It follows the mode of the same name in GPT-6.3 Astra: a deadline, a clock, the question "what would you do if the person said keep going",
rest without spending tokens while something outside is running, and a finished answer when the time is up. Astra has this inside the model.
Claude and Antigravity end a turn when they like it, so here the portal holds the deadline: after every turn it reads the last line of the
answer (<portal-next state="…">) and sends the next round, waits, asks for a check from another side, or asks for the final answer.

One small file per run, kept outside the chat folders, so a run survives a restart of the portal, of the agent host and of the server.
`step` is the only place that moves a run. chat_queue calls it when the chat is free and nothing of the person waits in the queue.
"""
import asyncio
import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import config, history, identity, limits, notify, personal, users
from .errors import TmuxError

log = logging.getLogger(__name__)

MINUTE = 60
SHORTEST, LONGEST, USUAL = 5 * MINUTE, 24 * 3600, 2 * 3600
GOAL_CHARS = 2000
QUIET = 1.0  # a turn that Claude starts by itself right after another one begins within this time
SETTLED = 3.0
REST_USUAL, REST_MAX = 10, 120
CHECKS, CHECKS_MOST, CHECK_EVERY = 1, 2, 90 * MINUTE
STAGNANT_MAX, NOTE_HISTORY, SIMILAR_JACCARD = 3, 8, 0.65
RETRIES = (1, 2, 5, 10, 15)
LIMIT_RETRY = 15 * MINUTE
LIMIT_WAIT = 6 * 3600  # a limit that opens later than this (the weekly one) needs the person's word to go on
REPORT_TIME = 5 * MINUTE
REVIVE_EVERY, REVIVE_TRIES, GONE_FOR = 30.0, 3, 10.0
ACTIVE = ("work", "rest", "final")

_lock = threading.RLock()
_runs: dict[str, dict] = {}
_loaded: Path | None = None
_revived: dict[str, tuple[float, int]] = {}
_missing: dict[str, float] = {}
opener = None  # chats.py puts its own "wake this chat" here

RULES = """Persistent mode: the person gave you this task together with a time budget so you can deliver a thorough, well-verified result without constant prompting.

How to work:
- Begin with a plan the person can follow, with your tool for plans (TaskCreate and TaskUpdate, or update_steps): 3 to 9 steps, each named by its result. Keep the plan true in every round.
- Maintain an explicit checklist (`done_when`) derived from the request: the concrete requirements, outputs, and checks that must pass before the task is truly complete.
- Work deeply while real unmet requirements, real bugs, or unverified edge cases remain. Question weak assumptions and change approach when the current one stops working.
- Before ending a turn, ask whether any real requirement, bug, or verification step remains. If so, do it now in the same turn.
- Once every requirement is verified with fresh evidence and the weakest edge case is checked, end honestly with `state="done"`. Do NOT invent busywork, speculative refactors, or redo already verified parts just to fill time.
- Difficulty, partial progress or a long wait are no reason to stop. A long operation you started is yours to the end: watch it, find out why it failed, fix it.
- More time is not more rights. Stay inside the request, do not touch what was not asked for. What needs the person's approval still needs it.
- Settle small questions yourself with a sensible assumption and name it in the final answer. Do not open a question dialog or a form while there is useful work that does not depend on it.
- The clock is the command `date -u`. Look at it after long steps and plan so that the result is whole and checked before the deadline.
- For work longer than half an hour keep a short journal, persistent-notes.md in the chat folder: the goal, `done_when` checklist, what is done, what was tried and failed, what was found, what is next. Read it when your memory of the work was compacted.
- New messages of the person add to the work unless they change or cancel it. Answer them, then go on.
- Between rounds write one or two sentences about what you found or finished, no reports. The full answer comes once, at the end.

The portal keeps the clock and sends you the next round after each turn. So end the last message of every turn with one line, which the person does not see:
<portal-next state="continue">the next step, one short sentence in the person's language</portal-next>
The states: continue (there is real unmet work or a bug to fix), rest (nothing useful to do until something outside happens; add minutes="10" and say what you wait for; resting costs nothing), blocked (going on needs a decision or an access only the person has: ask it in the message itself, the clock stops until the answer), done (every requirement is verified with fresh evidence and no real gap remains)."""

ANGLES = (
    "You said the work is done. Check it against the request, point by point: for every requirement get fresh evidence (run it, open it, count it, read the "
    "source again) instead of relying on what you remember. Fix any real gap or defect you find.",
    "Run the strictest edge-case and real-user walkthrough: open the result the way the person will, test the weakest assumption or boundary case nobody "
    "tried yet, and fix what actually breaks or confuses. Do not invent busywork or redo already verified parts.",
)
AFTER_CHECK = " If this check found a real bug or gap and changed the result, end with continue. If nothing real needed changing, end with done — do not invent busywork."
FINISH = (
    "Start nothing new. Bring everything into a whole, working state, take back what is half done, then write the final answer to the person. It must be "
    "complete on its own, because the messages between rounds are easy to miss: the result first, then what was done, how it was checked, and what is "
    "still unsure or was left out. No <portal-next> line this time."
)

_NUM = r"\d{1,4}(?:[.,]\d{1,2})?"
_HOURS = rf"(?P<h>{_NUM})\s*(?:hours?|hrs?|h|час(?:а|ов)?|ч)"
_MINUTES = r"(?P<m>\d{1,4})\s*(?:minutes?|mins?|min|m|минут[аы]?|мин|м)"
_TIME = re.compile(rf"\s*(?:{_HOURS}(?:\s*{_MINUTES})?|{_MINUTES.replace('P<m>', 'P<only>')})(?=[\s.,:;]|\Z)[.,:;]?\s*", re.I)
_LIMIT = re.compile(r"hit your .{0,30}limit|usage limit|rate.?limit|quota|resource.?exhausted", re.I)
_RESETS = re.compile(r"resets (\d{1,2})(?::(\d{2}))?\s*(am|pm) \(UTC\)", re.I)
_WRAP_CHECK_RE = re.compile(
    r"\b(?:done|nothing\s+(?:left|more|to\s+change)|no\s+changes?|all\s+(?:done|good|checked|verified|passed)|ready|complete[d]?|"
    r"verify|verified|re-?check|final\s+check|wrap\s+up|finish|готово|ничего\s+не\s+меня|вс[её]\s+проверен|проверить|перепроверить|проверка|завершить|финал)\b",
    re.I,
)


def _norm_note(note: str) -> str:
    return re.sub(r"[^\w]+", " ", (note or "").lower()).strip()


def _similar_note(norm: str, recent: list[str]) -> bool:
    if not norm:
        return False
    words_a = set(norm.split())
    for prev in recent:
        if norm == prev:
            return True
        words_b = set(prev.split())
        if words_a and words_b and len(words_a & words_b) / len(words_a | words_b) >= SIMILAR_JACCARD:
            return True
    return False


def _is_stagnant_note(norm: str, recent: list[str], checks: int) -> bool:
    if _similar_note(norm, recent):
        return True
    return checks > 0 and (not norm or (len(norm.split()) <= 6 and bool(_WRAP_CHECK_RE.search(norm))))


def duration(text: str) -> tuple[int | None, str]:
    """The time a request begins with ("2h", "1h 30m", "90 min", "2 часа") in seconds, and the rest of the request."""
    match = _TIME.match(text or "")
    if not match:
        return None, (text or "").strip()
    hours = float(match["h"].replace(",", ".")) if match["h"] else 0.0
    minutes = int(match["m"] or match["only"] or 0)
    seconds = int(hours * 3600 + minutes * MINUTE)
    if seconds <= 0:
        return None, (text or "").strip()
    return min(LONGEST, max(SHORTEST, seconds)), text[match.end():].strip()


def words(seconds: float) -> str:
    minutes = max(0, round(seconds / MINUTE))
    hours, minutes = divmod(minutes, 60)
    return " ".join(part for part in (f"{hours} h" if hours else "", f"{minutes} min" if minutes or not hours else "") if part)


def _utc(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def brief(seconds: int) -> str:
    now = time.time()
    return f"{RULES}\n\nThe time for this task: {words(seconds)}. Now {_utc(now)}, the deadline is {_utc(now + seconds)}."


def checks_needed(run: dict) -> int:
    return min(CHECKS_MOST, CHECKS + int(run["seconds"] // CHECK_EVERY))


def wrap_time(run: dict) -> float:
    """How long before the deadline the agent is asked to bring the work together."""
    return min(15 * MINUTE, max(90.0, run["seconds"] * 0.1))


# --- the files --------------------------------------------------------------------------------------------------------------------
def folder() -> Path:
    return config.HOME / ".local/state/agent-portal/persistent"


def _load() -> dict[str, dict]:
    global _loaded
    with _lock:
        root = folder()
        if _loaded != root:
            _runs.clear()
            _revived.clear()
            for path in root.glob("*.json") if root.is_dir() else ():
                try:
                    run = json.loads(path.read_text()) if not path.is_symlink() else None
                    if (isinstance(run, dict) and run.get("sid") == path.stem and history.UUID_RE.fullmatch(path.stem)
                            and run.get("state") in (*ACTIVE, "hold", "over") and all(isinstance(run.get(k), (int, float)) for k in ("seconds", "started", "deadline"))):
                        _runs[path.stem] = run
                except (OSError, ValueError):
                    log.warning("a persistent run could not be read: %s", path.name)
            _loaded = root
        return _runs


def get(sid: str | None) -> dict | None:
    return _load().get(sid) if sid else None


def _save(run: dict) -> None:
    if run.get("gone"):
        return  # cancelled while a round was on its way: it must not come back
    run["rev"] = max(run.get("rev", 0) + 1, int(time.time() * 1000))
    with _lock:
        _load()[run["sid"]] = run
        fd, temp = tempfile.mkstemp(dir=personal.private_dir(folder()), suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(run, stream, ensure_ascii=False)
            os.replace(temp, folder() / (run["sid"] + ".json"))
        finally:
            if os.path.exists(temp):
                os.unlink(temp)


def forget(sid: str) -> None:
    with _lock:
        run = _load().pop(sid, None)
        if run is not None:
            run["gone"] = True
        _revived.pop(sid, None)
        with contextlib.suppress(OSError):
            (folder() / (sid + ".json")).unlink(missing_ok=True)


def view(sid: str | None) -> dict | None:
    run = get(sid)
    if run is None:
        return None
    now = time.time()
    left = run["left"] if run["state"] == "hold" else run["deadline"] - now
    return {"id": run["id"], "state": run["state"], "why": run.get("why"), "note": run.get("note") or "", "round": run["round"],
            "seconds": run["seconds"], "left": max(0, round(left)), "wait": max(0, round(run["until"] - now)) if run.get("until") else None,
            "worked": max(0, round(run["seconds"] - left)) if run["state"] != "over" else run.get("worked", 0), "rev": run.get("rev", 0)}


def moving(sid: str | None) -> bool:
    """The agent works or the portal is about to send the next round: between two rounds the page must not say that the chat is free."""
    run = get(sid)
    return bool(run) and run["state"] in ("work", "final")


def holds_awake(sid: str | None) -> bool:
    run = get(sid)
    return bool(run) and (run["state"] in ACTIVE or run.get("why") == "limit")


def quiet(chat) -> bool:
    """The end of a round is not an answer: the person is called once, when the whole work is over."""
    run = get(_sid(chat))
    return bool(run) and run["state"] in ACTIVE


# --- the life of a run ------------------------------------------------------------------------------------------------------------
def _sid(chat) -> str | None:
    return chat.meta.get("sid") or chat.session_id


def _change(run: dict, chat=None, **fields) -> None:
    run.update(fields)
    _save(run)
    if chat is not None:
        chat.emit({"type": "agent_state", "sid": chat.session_id})


def heard(chat, text: str) -> None:
    """A message is on its way to the agent. The command /persistent starts a run; an answer to the agent's question lets it go on."""
    from . import commands
    if text.lstrip().startswith("<portal-round"):
        return
    sid = _sid(chat)
    if not sid or not history.UUID_RE.fullmatch(sid):
        return
    run = get(sid)
    found = commands.find(text)
    if found and found[1] == "persistent":
        body = history.submission(text[found[0].end():])[0]
        seconds, goal = duration(body)
        now = time.time()
        seconds = seconds or USUAL
        if run and not goal:
            goal = run["goal"]
        _change({"id": uuid.uuid4().hex, "sid": sid, "owner": chat.meta.get("owner") or "", "login": chat.meta.get("login") or "",
                 "title": str(chat.meta.get("title") or ""), "goal": goal[:GOAL_CHARS], "seconds": seconds, "started": now, "deadline": now + seconds,
                 "state": "work", "why": None, "note": "", "until": None, "left": 0, "round": 1, "checks": 0, "total_checks": 0, "stagnant": 0,
                 "seen_notes": [], "fails": 0, "asked": 0, "cut": False, "early": False, "lost": False, "rev": (run or {}).get("rev", 0)}, chat)
    elif run and run["state"] == "over":
        forget(sid)
        chat.emit({"type": "agent_state", "sid": chat.session_id})
    elif run and run["state"] == "hold" and run.get("why") == "question":
        _go_on(run, chat)


def _hold(run: dict, chat, why: str, note: str = "", until: float | None = None) -> None:
    left = run["left"] if run["state"] == "hold" else max(0.0, run["deadline"] - time.time())
    _change(run, chat, state="hold", why=why, note=note, until=until, left=left)


def _go_on(run: dict, chat, **fields) -> None:
    left = max(run["left"], 2 * wrap_time(run)) if run["state"] == "hold" else run["deadline"] - time.time()
    _change(run, chat, **{"state": "work", "why": None, "note": "", "until": None, "deadline": time.time() + left, "asked": 0, "cut": False, "fails": 0, "stagnant": 0, **fields})


def _over(run: dict, chat) -> None:
    worked = run["seconds"] - (run["deadline"] - time.time())
    _change(run, chat, state="over", why="early" if run["early"] else None, note="", until=None, worked=round(max(0, worked)))
    _call(run, chat, f"Persistent work is finished: {words(worked)}, rounds: {run['round']}")


def _call(run: dict, chat, text: str) -> None:
    from . import marks
    title = (chat.meta.get("title") if chat is not None else None) or run.get("title") or "Persistent mode"
    marks.ready(users.session_owner(run.get("owner")), run["sid"])
    notify.later(users.session_owner(run.get("owner")), str(title), text, "/#code", chat.name if chat is not None else run["sid"])


def _reset_time(chat, text: str) -> float | None:
    """When the usage limit opens again, from the agent's own report or the text of its error."""
    now = time.time()
    known = getattr(chat, "blocked_until", None)
    if isinstance(known, (int, float)) and known > now:
        return float(known)
    if chat.engine == "agy":
        from . import agy_chat, models
        group = "google_claude" if "claude" in str(models.canonical(chat.current_model) or chat.current_model or "").lower() else "gemini"
        ends = [r["resets_at"] for r in agy_chat._usage["rows"] if r.get("group") == group and r.get("left") == 0 and (r.get("resets_at") or 0) > now]
        return max(ends) if ends else None
    match = _RESETS.search(text)
    if not match:
        return None
    at = datetime.now(timezone.utc).replace(hour=int(match[1]) % 12 + (12 if match[3].lower() == "pm" else 0), minute=int(match[2] or 0), second=0, microsecond=0)
    return (at if at.timestamp() > now else at + timedelta(days=1)).timestamp()


def _limited(run: dict, chat, text: str) -> None:
    now, until = time.time(), _reset_time(chat, text)
    if until and until - now > LIMIT_WAIT:
        _hold(run, chat, "limit", f"The usage limit opens again {_utc(until)}")
        _call(run, chat, "Persistent work is paused: the usage limit is reached")
    else:
        _hold(run, chat, "limit", "The usage limit is reached", (until + MINUTE) if until else now + LIMIT_RETRY)


def _judge(run: dict, chat) -> str | None:
    """Read how the last turn ended and move the run. Returns the kind of the next round, or None when nothing is to be sent."""
    ending, chat.ending = chat.ending, None
    now = time.time()
    if ending is None:
        return "continue"
    if ending["aborted"]:
        _hold(run, chat, "person")
        return None
    if ending["failed"]:
        text = ending["text"]
        if _LIMIT.search(text) or getattr(chat, "blocked_until", 0) and chat.blocked_until > now:
            _limited(run, chat, text)
            return None
        fails = run["fails"] + 1
        if fails > len(RETRIES):
            _hold(run, chat, "errors", text[:200] or "The agent ends every round with an error")
            _call(run, chat, "Persistent work is paused: the agent keeps ending with an error")
            return None
        _change(run, chat, state="rest", why="error", note=text[:200], until=now + RETRIES[fails - 1] * MINUTE, fails=fails)
        return None
    run["fails"] = 0
    _revived.pop(run["sid"], None)
    state, note, minutes = history.next_step(ending["text"])
    if state == "blocked":
        _hold(run, chat, "question", note)
        _call(run, chat, "Question: " + note if note else "The agent needs your answer to go on")
        return None
    helpers = getattr(chat, "helpers", None)
    live_helpers = bool(helpers) if helpers is not None else bool(getattr(chat, "background", None))
    if state == "rest" or (state is None and live_helpers):
        _change(run, chat, state="rest", why="wait", note=note, until=now + min(REST_MAX, max(1, minutes or REST_USUAL)) * MINUTE)
        return None
    checks = run.get("checks", 0)
    total_checks = run.get("total_checks", 0)
    stagnant = run.get("stagnant", 0)
    seen_notes = list(run.get("seen_notes") or [])
    norm = _norm_note(note)
    if state == "done":
        max_checks = checks_needed(run) + 2
        if checks >= checks_needed(run) or total_checks >= max_checks:
            run["early"] = True
            return "final"
        if norm:
            seen_notes = (seen_notes + [norm])[-NOTE_HISTORY:]
        run["checks"] = checks + 1
        run["total_checks"] = total_checks + 1
        run["seen_notes"] = seen_notes
        run["note"] = note
        return "check"
    if _is_stagnant_note(norm, seen_notes, checks):
        stagnant += 1
        run["stagnant"] = stagnant
        run["note"] = note
        if stagnant >= STAGNANT_MAX:
            run["early"] = True
            return "final"
        return "continue"
    if norm:
        seen_notes = (seen_notes + [norm])[-NOTE_HISTORY:]
    run["checks"] = max(0, checks - 1)
    run["stagnant"] = 0
    run["seen_notes"] = seen_notes
    run["note"] = note
    return "continue"


def _round(run: dict, kind: str, note: str) -> str:
    left = run["deadline"] - time.time()
    if kind == "final":
        head = "Your checks found nothing more to improve, so the work ends before the deadline. " if run["early"] else "You were stopped: the time is over. " if run["cut"] \
            else "The person asked to finish now. " if run.get("why") == "asked" else "The time is nearly over. "
        body = head + FINISH
    else:
        body = {"check": ANGLES[max(0, run["checks"] - 1) % len(ANGLES)] + AFTER_CHECK,
                "rest": f"You rested. You were waiting for: {note or 'something outside'}. See how it stands now and go on.",
                "continue": (f"Go on. You planned: {note}. " if note else "Go on. ") + "If you now see a step that improves the result more, take that one instead."}[kind]
        if run["lost"]:
            body = "The chat was restarted in the middle of the work: commands and processes that were running are gone. Check what is saved before you go on. " + body
        body += (f"\n\nThe rules of persistent mode still hold: stay inside the request, the plan shows where the work stands, the clock is `date -u`, no reports between rounds, and the last line is "
                 f"<portal-next state=\"continue|rest|blocked|done\">one short sentence</portal-next>.")
        if run["goal"]:
            body += f"\n\nThe request, for reference:\n{run['goal']}"
    minutes = max(0, round(left / MINUTE))
    return (f'<portal-round n="{run["round"]}" kind="{kind}" left="{minutes}">Persistent mode, round {run["round"]}. Now {_utc(time.time())}, the deadline is '
            f'{_utc(run["deadline"])}, {words(left)} left.\n\n{body}</portal-round>\n\n<portal-message-id>{uuid.uuid4()}</portal-message-id>')


async def _send(run: dict, chat, kind: str) -> None:
    note = run.get("note") or ""
    seen = run.get("rev")
    reason = await asyncio.to_thread(limits.block_reason) if await asyncio.to_thread(limits.limited) else None
    if run.get("gone") or run.get("rev") != seen:
        return  # the person pressed a button meanwhile: the next look decides by the new state
    if reason:
        _hold(run, chat, "limit", reason)
        return
    before = dict(run)
    run["round"] += 1
    text = _round(run, kind, note)
    _change(run, chat, state="final" if kind == "final" else "work", asked=time.time() if kind == "final" else 0, until=None, lost=False,
            why="asked" if run.get("why") == "asked" and kind == "final" else None, note="" if kind == "final" else note if kind == "continue" else "")
    try:
        await chat.say(identity.neutralize(text))
        if run.get("gone") or run["state"] == "hold":
            with contextlib.suppress(TmuxError):
                await chat.interrupt()
    except TmuxError as error:
        if run.get("gone") or run["state"] == "hold":
            return
        log.warning("round %s of %s was not sent: %s", run["round"], chat.name, error.detail)
        run.clear()
        run.update(before)
        _change(run, chat, state="rest", why="error", note=error.detail[:200], until=time.time() + MINUTE)


async def step(chat) -> None:
    """Move the run of a free chat. The caller holds the chat's queue lock and acts for its owner."""
    run = get(_sid(chat))
    now = time.time()
    if run is None or run["state"] == "over" or now - chat.last_activity < QUIET:
        return
    if run["state"] == "hold":
        if not (run.get("why") == "limit" and run.get("until") and now >= run["until"]):
            return
        chat.blocked_until = None
        _go_on(run, chat)
        await _send(run, chat, "continue")
        return
    ending_time = now >= run["deadline"] - wrap_time(run)
    if run["state"] == "final":
        if not run["asked"]:
            await _send(run, chat, "final")
        elif now - max(chat.last_activity, run["asked"]) >= SETTLED:
            ending, chat.ending = chat.ending, None
            if ending and ending["failed"] and _LIMIT.search(ending["text"]) and not run["cut"]:
                _limited(run, chat, ending["text"])
                return
            _over(run, chat)
        return
    if run["state"] == "rest":
        chat.ending = None
        if now < (run.get("until") or 0) and not ending_time:
            return
        await _send(run, chat, "final" if ending_time else "continue" if run.get("why") == "error" else "rest")
        return
    kind = _judge(run, chat)
    if kind:
        await _send(run, chat, "final" if ending_time else kind)


async def watch(chat) -> None:
    """Look at the clock while the agent works: ask it to finish in time, and stop it when it does not."""
    run = get(_sid(chat))
    if run is None or run["state"] not in ACTIVE:
        return
    now = time.time()
    if run["state"] == "rest":
        _change(run, chat, state="work", why=None, until=None)
    if run["state"] == "work" and now >= run["deadline"] - wrap_time(run) and not chat.requests and not chat.compacting:
        await _send(run, chat, "final")
        return
    late = now >= run["deadline"] if not run["cut"] else run["asked"] and now >= run["asked"] + REPORT_TIME
    if not late:
        return
    second = run["cut"]
    _change(run, chat, state="final", cut=True, early=False, asked=run["asked"] if second else 0)
    with contextlib.suppress(TmuxError):
        await chat.interrupt()
    if second:
        _over(run, chat)


async def tend(chats: set) -> None:
    """Runs whose chat is gone (the server or the agent host was restarted, the process fell): wake the chat and go on."""
    from .chat_queue import acting_for
    now = time.time()
    for sid, run in list(_load().items()):
        if run["state"] == "hold" and run.get("why") == "limit" and run.get("until") and now < run["until"]:
            continue
        if not (run["state"] in ACTIVE or run.get("why") == "limit" and run.get("until")) or sid in chats or opener is None:
            _missing.pop(sid, None)
            continue
        # Right after a reconnect to the agent host the running chats come back one by one: a chat is gone only when it stays away.
        if now - _missing.setdefault(sid, now) < GONE_FOR:
            continue
        last, tries = _revived.get(sid, (0.0, 0))
        if now - last < REVIVE_EVERY:
            continue
        if tries >= REVIVE_TRIES:
            _hold(run, None, "stopped", "The chat could not be started again")
            _call(run, None, "Persistent work is paused: the chat could not be started again")
            _revived.pop(sid, None)
            continue
        _revived[sid] = (now, tries + 1)
        if run["state"] in ACTIVE:
            _change(run, lost=True)
        with acting_for(run.get("owner"), run.get("login")):
            try:
                await opener(sid)
            except Exception as error:
                log.warning("the chat of a persistent run did not start: %s", getattr(error, "detail", error))


def put_down(sid: str | None) -> None:
    """The person puts the chat to sleep or closes its process: the work waits for them."""
    run = get(sid)
    if run and run["state"] in ACTIVE or run and run.get("why") == "limit":
        _hold(run, None, "person")


# --- the person's buttons ---------------------------------------------------------------------------------------------------------
class ActIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(pattern="^(pause|resume|finish|more|drop)$")
    minutes: int = Field(default=30, ge=5, le=LONGEST // MINUTE)


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/chats/{sid}/persistent")
    async def look(sid: str):
        from .chat_queue import chat_of
        chat_of(sid)
        run = get(sid)
        return {"run": view(sid) if run and users.owns_session(run.get("owner", "")) else None}

    @router.post("/api/chats/{sid}/persistent")
    async def act(sid: str, body: ActIn):
        from . import chat_queue
        chat = chat_queue.chat_of(sid)
        run = get(sid)
        if run is None and body.action == "drop":
            return {"run": None}
        if run is None or not users.owns_session(run.get("owner", "")):
            raise HTTPException(409, "Persistent mode is not running in this chat")
        if body.action == "drop":
            working = run["state"] in ACTIVE and chat is not None and chat.working
            forget(sid)
            if working:
                await _stop(chat)
        elif body.action == "pause":
            if run["state"] in ACTIVE:
                _hold(run, chat, "person")
                if chat is not None and chat.working:
                    await _stop(chat)
        elif body.action == "more":
            if run["state"] == "over":
                raise HTTPException(409, "This work is already finished")
            more = body.minutes * MINUTE
            if run["seconds"] + more > LONGEST:
                raise HTTPException(409, "Persistent mode works for 24 hours at most")
            fields = {"left": run["left"] + more} if run["state"] == "hold" else {"deadline": run["deadline"] + more}
            if run["state"] == "final" and not run["cut"]:
                fields.update(state="work", asked=0, early=False, checks=0, total_checks=0, stagnant=0, why=None)
            _change(run, chat, seconds=run["seconds"] + more, **fields)
        else:
            await asyncio.to_thread(limits.check)
            if body.action == "resume" and run["state"] == "hold":
                if chat is not None:
                    chat.ending = None
                _go_on(run, chat)
            elif body.action == "finish" and run["state"] != "over" and not (run["state"] == "final" and run["asked"]):
                _go_on(run, chat, state="final", why="asked")
            if chat is None:
                _revived.pop(sid, None)
            elif chat.working:
                if run["state"] == "final" and not run["asked"] and not chat.requests:
                    await _send(run, chat, "final")
            else:
                chat_queue.schedule(chat)
        if chat is not None:
            chat_queue.emit(chat)
        return {"run": view(sid)}

    return router


async def _stop(chat) -> None:
    try:
        await chat.interrupt()
    except TmuxError as error:
        raise HTTPException(error.status, error.detail) from error
