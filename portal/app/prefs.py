"""Per-account settings kept next to the account's prompts: regular chat sleep idle limit and temporary chat clear timeout."""
import json
import logging
import os
import stat
import uuid

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import config, prompts, users

log = logging.getLogger(__name__)

FOLDER = "prefs"
FILE = "chats.json"
TEMP_FILE = "temporary.json"
WELCOME_FILE = "welcome.json"
MAX_BYTES = 4096
MIN_IDLE_MINUTES = 5
MAX_IDLE_MINUTES = 7 * 24 * 60
GUEST_DEFAULT_IDLE_MINUTES = 30
GUEST_MAX_IDLE_MINUTES = 60
DEFAULT_TEMP_TIMEOUT_MINUTES = 5
MIN_TEMP_TIMEOUT_MINUTES = 1
MAX_TEMP_TIMEOUT_MINUTES = 24 * 60
NEVER = 0


class IdleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idle_minutes: int = Field(ge=0, le=MAX_IDLE_MINUTES)


class TempTimeoutIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeout_minutes: int = Field(ge=0, le=MAX_TEMP_TIMEOUT_MINUTES)


def max_idle_minutes() -> int:
    return MAX_IDLE_MINUTES if users.is_primary() else GUEST_MAX_IDLE_MINUTES


def allow_never() -> bool:
    return users.is_primary()


def default_minutes() -> int:
    if not users.is_primary():
        return GUEST_DEFAULT_IDLE_MINUTES
    return min(MAX_IDLE_MINUTES, max(MIN_IDLE_MINUTES, config.CHAT_IDLE_SECONDS // 60))


def valid(minutes) -> bool:
    if not isinstance(minutes, int) or isinstance(minutes, bool):
        return False
    if minutes == NEVER:
        return allow_never()
    return MIN_IDLE_MINUTES <= minutes <= max_idle_minutes()


def valid_temp_timeout(minutes) -> bool:
    return isinstance(minutes, int) and not isinstance(minutes, bool) and (minutes == NEVER or MIN_TEMP_TIMEOUT_MINUTES <= minutes <= MAX_TEMP_TIMEOUT_MINUTES)


def _read(fd, filename: str = FILE) -> dict:
    try:
        handle = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return {}
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_size > MAX_BYTES:
            return {}
        with os.fdopen(handle, encoding="utf-8") as stream:
            handle = None
            data = json.load(stream)
    except (ValueError, UnicodeError):
        return {}
    finally:
        if handle is not None:
            os.close(handle)
    return data if isinstance(data, dict) else {}


def _write(fd, data: dict, filename: str = FILE) -> None:
    temp = ".tmp-" + uuid.uuid4().hex
    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(json.dumps(data, sort_keys=True).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, filename, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temp, dir_fd=fd)
        except FileNotFoundError:
            pass


def idle_minutes() -> int:
    """The current account's limit; a missing, damaged or out-of-range value means the default, so a bad file never keeps chats awake forever or puts them to sleep at once."""
    try:
        with prompts.store(FOLDER) as fd:
            value = _read(fd).get("idle_minutes")
    except (HTTPException, OSError):
        log.warning("Chat settings unavailable; using the default")
        return default_minutes()
    return value if valid(value) else default_minutes()


def idle_seconds() -> float | None:
    """None means never put this account's chats to sleep. Guests default to 30 min; owner falls back to server default."""
    fallback = config.CHAT_IDLE_SECONDS if users.is_primary() else float(GUEST_DEFAULT_IDLE_MINUTES * 60)
    try:
        with prompts.store(FOLDER) as fd:
            value = _read(fd).get("idle_minutes")
    except (HTTPException, OSError):
        return fallback
    if not valid(value):
        return fallback
    return None if value == NEVER else value * 60


def set_idle_minutes(minutes: int) -> int:
    if not valid(minutes):
        if allow_never():
            raise HTTPException(422, f"Use 0 (never) or {MIN_IDLE_MINUTES} to {max_idle_minutes()} minutes")
        raise HTTPException(422, f"Use {MIN_IDLE_MINUTES} to {max_idle_minutes()} minutes")
    with prompts.store(FOLDER) as fd:
        data = _read(fd)
        data["idle_minutes"] = minutes
        _write(fd, data)
    return minutes


def temp_timeout_minutes() -> int:
    """Auto-clear timeout for the current account's temporary chat; defaults to 5 minutes."""
    try:
        with prompts.store(FOLDER) as fd:
            value = _read(fd, TEMP_FILE).get("timeout_minutes")
    except (HTTPException, OSError):
        log.warning("Temporary chat settings unavailable; using the default")
        return DEFAULT_TEMP_TIMEOUT_MINUTES
    return value if valid_temp_timeout(value) else DEFAULT_TEMP_TIMEOUT_MINUTES


def temp_timeout_seconds() -> float | None:
    """None means never auto-clear the temporary chat messages."""
    minutes = temp_timeout_minutes()
    return None if minutes == NEVER else float(minutes * 60)


def set_temp_timeout_minutes(minutes: int) -> int:
    if not valid_temp_timeout(minutes):
        raise HTTPException(422, f"Use 0 (never) or {MIN_TEMP_TIMEOUT_MINUTES} to {MAX_TEMP_TIMEOUT_MINUTES} minutes")
    with prompts.store(FOLDER) as fd:
        data = _read(fd, TEMP_FILE)
        data["timeout_minutes"] = minutes
        _write(fd, data, TEMP_FILE)
    return minutes


def describe() -> dict:
    return {"idle_minutes": idle_minutes(), "default": default_minutes(), "min": MIN_IDLE_MINUTES, "max": max_idle_minutes(), "allow_never": allow_never()}


def describe_temporary() -> dict:
    return {
        "timeout_minutes": temp_timeout_minutes(),
        "default": DEFAULT_TEMP_TIMEOUT_MINUTES,
        "min": MIN_TEMP_TIMEOUT_MINUTES,
        "max": MAX_TEMP_TIMEOUT_MINUTES,
    }


class WelcomeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seen: bool


def welcome_seen() -> bool:
    """An unreadable setting counts as seen, so a broken store never shows the introduction on every visit."""
    try:
        with prompts.store(FOLDER) as fd:
            return _read(fd, WELCOME_FILE).get("seen") is True
    except (HTTPException, OSError):
        return True


def set_welcome_seen(value: bool) -> None:
    with prompts.store(FOLDER) as fd:
        _write(fd, {"seen": value}, WELCOME_FILE)


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/prefs/welcome")
    async def get_welcome():
        return {"seen": welcome_seen()}

    @router.put("/api/prefs/welcome")
    async def put_welcome(body: WelcomeIn):
        set_welcome_seen(body.seen)
        return {"seen": body.seen}

    @router.get("/api/prefs/chats")
    async def get_chats():
        return describe()

    @router.put("/api/prefs/chats")
    async def put_chats(body: IdleIn):
        set_idle_minutes(body.idle_minutes)
        return describe()

    @router.get("/api/prefs/temporary")
    async def get_temporary():
        return describe_temporary()

    @router.put("/api/prefs/temporary")
    async def put_temporary(body: TempTimeoutIn):
        set_temp_timeout_minutes(body.timeout_minutes)
        return describe_temporary()

    return router
