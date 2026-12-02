"""Keep the data guide cached on the team's own AI server.

Every question sends the same ~17,500-token data guide (instructions, columns, rules, ISP and app lists) before the
question itself. A llama.cpp / Ollama server keeps the work it did on the last prompt and reuses it when the next
prompt starts the same way: measured 2026-11-26, reading took 28.9 s cold and 0.6 s with the guide cached. The cache
is lost when the server unloads the model (Ollama: after 5 idle minutes) or when a prompt with a different start
(the judging step, a written conclusion) takes its place. This module sends the guide again in those moments, asking
for one token, so the next question finds it ready.

Only for the server's default provider when it is a self-hosted OpenAI-compatible server (Ollama, custom): cloud
providers bill every call and keep their own caches.
"""
from __future__ import annotations

import logging
import threading
import time

from . import context, dictionary, llm, net
from .config import settings

log = logging.getLogger(__name__)

SELF_HOSTED = ("ollama", "custom", "lmstudio", "vllm", "llamacpp")
IDLE_EVERY = 240  # seconds; below Ollama's 5-minute unload
_lock = threading.Lock()
_state = {"last": 0.0, "ok": None, "seconds": None, "cached": None}


def enabled() -> bool:
    return bool(settings.default_base_url) and settings.default_provider in SELF_HOSTED


def _default_cfg() -> llm.LLMConfig:
    return llm.LLMConfig(provider=settings.default_provider, model=settings.default_model,
                         api_key=settings.server_api_key, base_url=settings.default_base_url)


def warm(reason: str = "") -> dict:
    """Send the data guide once (1 output token). Returns timing for the log; never raises."""
    if not enabled() or not _lock.acquire(blocking=False):
        return {}
    try:
        cfg = _default_cfg()
        # Start the message the way every question's message starts (the data range and ready-made periods), so
        # that part is cached too; only the question, its examples and its names are new for each question.
        head = "Reply with OK."
        try:
            from datetime import date
            from .db import db
            full = context.sql_user_message("", db.data_range(), date.today().isoformat(), [], [], [])
            head = full.split("</context>", 1)[0] + "</context>"
        except Exception:
            pass
        from . import lean
        short = lean.enabled(cfg)
        guide = dictionary.render_for_prompt(short=short)
        if short:
            from . import shorthand
            head = shorthand.compress(head)
        session = llm.open_session(cfg, lean.system_prompt(guide) if short else context.sql_system_prompt(guide),
                                   [] if short else context.sql_tools(dictionary.string_columns()), head)
        body = {"model": cfg.model, "messages": session.messages, "max_tokens": 1, "stream": False, "keep_alive": "30m"}
        if session.tools:
            body.update(tools=session.tools, tool_choice="auto")
        from .llm import openai_llm
        started = time.time()
        # One request per parallel attempt at the same time: a server with parallel slots keeps a cache per slot, so
        # each slot must have read the guide for every attempt to start warm.
        slots = max(1, int(getattr(settings, "attempts", 1) or 1))
        replies: list = [None] * slots

        def send(i: int) -> None:
            try:
                replies[i] = net.post(openai_llm._base(session.cfg) + "/chat/completions",
                                      headers=openai_llm._headers(session.cfg), json=body, timeout=(20, 240))
            except Exception as e:  # noqa: BLE001 - best effort
                replies[i] = e

        workers = [threading.Thread(target=send, args=(i,), daemon=True) for i in range(slots)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        took = time.time() - started
        resp = next((r for r in replies if not isinstance(r, Exception) and r is not None), None)
        if resp is None:
            raise RuntimeError(str(replies[0]))
        usage = (resp.json() or {}).get("usage") or {} if resp.status_code == 200 else {}
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        _state.update(last=time.time(), ok=resp.status_code == 200, seconds=round(took, 1), cached=cached)
        log.info("AI cache warm-up (%s): %s in %.1fs, %s of %s prompt tokens already cached", reason or "manual",
                 resp.status_code, took, cached, usage.get("prompt_tokens"))
        return dict(_state)
    except Exception as e:  # warming is best effort
        _state.update(last=time.time(), ok=False)
        log.info("AI cache warm-up failed (%s): %s", reason, e)
        return {}
    finally:
        _lock.release()


def warm_later(reason: str, delay: float = 0.5) -> None:
    """Warm in the background, e.g. right after a call that put a different prompt in the cache."""
    if enabled():
        threading.Timer(delay, warm, kwargs={"reason": reason}).start()


def keep_warm(is_busy) -> None:
    """Background loop: warm at start, then every IDLE_EVERY seconds while nobody is waiting for an answer."""
    def loop():  # runs even when not enabled(): the AI server may be set later in .env
        time.sleep(5)
        warm("startup")
        while True:
            time.sleep(30)
            if time.time() - _state["last"] >= IDLE_EVERY and not is_busy():
                warm("idle")

    threading.Thread(target=loop, daemon=True, name="ai-warmup").start()


def note_used() -> None:
    """A real question just used the guide: it is warm, so the idle timer restarts."""
    _state["last"] = time.time()


def status() -> dict:
    return dict(_state)
