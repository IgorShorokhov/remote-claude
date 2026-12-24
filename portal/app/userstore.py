"""A per-account folder under users/<id>/, opened without following links and locked while in use."""
import fcntl
import os
import threading
from contextlib import contextmanager

from fastapi import HTTPException

from . import config, users

_locks = {}
_guard = threading.Lock()


@contextmanager
def store(leaf):
    uid = users.uid()
    if not users.ID_RE.fullmatch(uid):
        raise HTTPException(403, "Account not allowed")
    with _guard:
        lock = _locks.setdefault(uid, threading.RLock())
    with lock:
        fd = os.open(config.PORTAL_ROOTS[0].resolve(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in ("users", uid, leaf):
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
                if os.fstat(fd).st_uid != os.getuid():
                    raise HTTPException(403, "Storage unavailable")
                os.fchmod(fd, 0o700)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd
        except OSError:
            raise HTTPException(503, "Storage unavailable") from None
        finally:
            os.close(fd)
