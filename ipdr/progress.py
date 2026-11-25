"""Live progress for one answer.

The chat request installs a sink with `reporting()`. Anything that runs for that answer (the AI adapter, the
database layer, the split runner) calls `emit()`; the events go to the browser as {"type": "progress", ...}
lines. Work handed to a thread pool keeps the sink by wrapping the function with `bind()`.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Callable

_local = threading.local()


def _ctx() -> dict:
    return getattr(_local, "ctx", None) or {}


@contextmanager
def reporting(sink: Callable[[dict], None] | None = None, cancel: threading.Event | None = None, **labels):
    prev = getattr(_local, "ctx", None)
    base = dict(prev or {})
    if sink is not None:
        base["sink"] = sink
    if cancel is not None:
        base["cancel"] = cancel
    base["labels"] = {**base.get("labels", {}), **labels}
    _local.ctx = base
    try:
        yield
    finally:
        _local.ctx = prev


def bind(fn: Callable) -> Callable:
    """Wrap fn so that, run on another thread, it reports to this thread's sink."""
    ctx = dict(_ctx())

    def run(*args, **kwargs):
        prev = getattr(_local, "ctx", None)
        _local.ctx = ctx
        try:
            return fn(*args, **kwargs)
        finally:
            _local.ctx = prev

    return run


def emit(**fields) -> None:
    ctx = _ctx()
    sink = ctx.get("sink")
    if sink is None:
        return
    try:
        sink({"type": "progress", **ctx.get("labels", {}), **fields})
    except Exception:
        pass


def active() -> bool:
    return _ctx().get("sink") is not None


def cancel_event() -> threading.Event | None:
    return _ctx().get("cancel")


def cancelled() -> bool:
    ev = cancel_event()
    return bool(ev is not None and ev.is_set())


class Throttle:
    """Lets an update through at most every `every` seconds (the first and forced ones always pass)."""

    def __init__(self, every: float = 0.4) -> None:
        self.every = every
        self.last = 0.0

    def ready(self, force: bool = False) -> bool:
        now = time.monotonic()
        if force or now - self.last >= self.every:
            self.last = now
            return True
        return False
