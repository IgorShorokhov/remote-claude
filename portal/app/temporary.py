import logging
import shutil
import time
import uuid
from pathlib import Path

from fastapi import HTTPException

from . import chat_lifecycle, chat_queue, decision, limits, models, outbox, ownership, persistent, transcript, usage_stats, users

log = logging.getLogger(__name__)

TITLE = "Temporary chat"
FOLDER = "temporary"


def sid_for(uid: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "agent-portal:temporary-chat:" + uid))


def sid() -> str:
    return sid_for(users.uid())


def session_name(value: str | None = None) -> str:
    target = value or sid()
    return "c-" + target.replace("-", "")[:12]


def is_temporary(value) -> bool:
    return isinstance(value, str) and value == sid()


def default_launch() -> dict:
    """What a temporary chat starts on when the person has not picked a model: Sonnet at Medium effort."""
    try:
        model = models.validate(models.clamp_model_for_user(models.DEFAULT))
    except Exception:
        return {}
    effort = models.fit_effort_for_user(model, models.TEMPORARY_EFFORT) or None
    return {"model": model, "model_source": "default", "model_saved_at": time.time(),
            "effort": effort, "effort_model": model, "effort_source": "default", "auto_pinned": None}


def keeps_auto(record: dict | None) -> bool:
    """Auto stays on a cleared temporary chat only when the person picked it in the model menu."""
    return bool((record or {}).get("auto_pinned")) and decision.available() and models.allowed_for_user(decision.AUTO)


def ensure(root: Path) -> dict:
    value = sid()
    records = chat_lifecycle.load()
    if value in records:
        existing = records[value]
        unset = (existing.get("model") is None or models.retired(existing.get("model"))
                 or (existing.get("model") == decision.AUTO and not existing.get("auto_pinned")))
        if not existing.get("awake") and unset and existing.get("cwd"):
            fields = default_launch()
            if fields:
                chat_lifecycle.save(value, False, existing["cwd"], existing.get("modified", time.time()), **fields)
                return chat_lifecycle.load()[value]
        return existing
    folder = root / FOLDER
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        outbox.ensure(folder)
        ownership.claim(value)
    except (OSError, ValueError) as error:
        raise HTTPException(503, "Could not create the temporary chat") from error
    chat_lifecycle.save(value, False, str(folder), time.time(), temporary=True, **default_launch())
    return chat_lifecycle.load()[value]


def transcripts(history: Path, value: str) -> list[Path]:
    path = transcript.locate(history, value)
    if path is None:
        return []
    side = path.with_suffix("")
    found = [path]
    if side.is_dir() and not side.is_symlink():
        found += sorted(p for p in (side / "subagents").glob("agent-*.jsonl") if p.is_file() and not p.is_symlink())
    return found


def purge(history: Path, value: str) -> None:
    if not is_temporary(value):
        raise ValueError("only the temporary chat is purged")
    found = transcripts(history, value)
    if not found:
        return
    limits.sync_safely()
    usage_stats.record_general([str(p) for p in found])
    side = found[0].with_suffix("")
    if side.is_dir() and not side.is_symlink():
        shutil.rmtree(side)
    found[0].unlink(missing_ok=True)
    chat_queue.forget(value)
    persistent.forget(value)
    mark_cleared(value)


def mark_cleared(value: str) -> None:
    """Pages that show this chat compare the stamp and drop the messages that are gone."""
    record = chat_lifecycle.load().get(value)
    if record and record.get("cwd"):
        chat_lifecycle.save(value, record.get("awake", False), record["cwd"], record.get("modified", time.time()), cleared=time.time())


def purge_safely(history: Path, value: str) -> bool:
    try:
        purge(history, value)
        return True
    except (OSError, ValueError):
        log.warning("Temporary chat transcript could not be removed yet; it is purged on the next clear")
        return False
