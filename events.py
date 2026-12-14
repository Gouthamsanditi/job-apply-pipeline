"""Structured run events for the dashboard's Activity view .

One JSON object per line, appended to the file named by $JOB_PIPELINE_EVENTS (the dashboard sets it per run).
Without that variable every call is a no-op, so command-line runs behave exactly as before. A round runs the search
and an apply batch at the same time, both appending to one file: each line goes out in ONE O_APPEND write, so lines
from the two processes never interleave.
"""
import os
import json
import time

_PATH = os.environ.get("JOB_PIPELINE_EVENTS")


def on():
    return bool(_PATH)


def emit(kind, **data):
    if not _PATH:
        return
    rec = {"t": round(time.time(), 2), "kind": kind, "pid": os.getpid(), **data}
    line = (json.dumps(rec, ensure_ascii=False, default=str) + "\n").encode("utf-8")
    try:
        fd = os.open(_PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass                                   # the record is a convenience: never break a run over it


class Throttle:
    """emit at most every `every` seconds (progress ticks from fast loops)."""

    def __init__(self, every=2.0):
        self.every, self.last = every, 0.0

    def __call__(self, kind, force=False, **data):
        if force or time.time() - self.last >= self.every:
            self.last = time.time()
            emit(kind, **data)
