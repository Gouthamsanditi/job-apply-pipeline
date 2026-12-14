"""One lock for the pipeline's shared record files .

Several apply workers now run at once (one per group of job sites, each with its own Chrome). They share
applied_jobs.json, applied_companies.json, not_applied_jobs.json, questions_for_you.json and apply_audit.csv, and
every update is load -> change -> save. Without a lock two workers can each load, change and save, and the second
save drops the first one's change (a lost "applied" record means a second application to the same job).

    with statelock.held: ...        or        @statelock.locked

The lock is re-entrant inside one process (a locked function may call another). `atomic_json` writes a file under a
temporary name and renames it into place, so a reader never sees a half-written file (load_not_applied reads a
truncated file as EMPTY, and the next save would then wipe the record).
"""
import contextlib
import fcntl
import functools
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
_PATH = os.path.join(HERE, "logs", ".apply_state.lock")
_depth = 0
_fd = None


@contextlib.contextmanager
def held():
    global _depth, _fd
    if _depth == 0:
        os.makedirs(os.path.dirname(_PATH), exist_ok=True)
        _fd = os.open(_PATH, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(_fd, fcntl.LOCK_EX)
    _depth += 1
    try:
        yield
    finally:
        _depth -= 1
        if _depth == 0:
            try:
                fcntl.flock(_fd, fcntl.LOCK_UN)
            finally:
                os.close(_fd)
                _fd = None


def locked(fn):
    @functools.wraps(fn)
    def wrap(*a, **k):
        with held():
            return fn(*a, **k)
    return wrap


def atomic_json(path, data, **kw):
    """json.dump to `path` without ever leaving a half-written file behind."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, **kw)
    os.replace(tmp, path)
