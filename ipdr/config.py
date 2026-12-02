"""All settings, read from the environment or a .env file. Nothing about a machine or a login is written here.

Order: a real environment variable, then the .env file (IPDR_ENV_FILE, or .env in the project folder), then the
default below. A blank value (`NAME=`) counts as not set. The database address and login have no default: each
machine gives its own. `python -m ipdr.check` shows what was read and tests the database connection.

A saved change to the .env file is picked up by the running app at the next request (refresh), without a restart.
"""
import logging
import os
import threading
import time
from dataclasses import dataclass, fields
from pathlib import Path

from dotenv import dotenv_values

log = logging.getLogger("ipdr")

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = Path(os.getenv("IPDR_ENV_FILE", "").strip() or ROOT / ".env")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    ch_url: str = ""
    ch_user: str = ""
    ch_password: str = ""
    ch_database: str = "wms_dist"
    table: str = "ntc_ssl_log"

    max_exec_seconds: int = 1800
    max_result_rows: int = 5000
    max_rows_to_read: int = 0
    max_memory_bytes: int = 8_000_000_000
    # Big GROUP BY / ORDER BY spill to disk past this many bytes instead of failing (0 = half the memory limit).
    spill_bytes: int = 0
    # Seconds of silence from the database before the connection is checked (a stalled SSH tunnel is detected
    # by a failed ping, so a long final merge is never cut off).
    stall_seconds: int = 30
    # Server-side result cache (seconds; 0 turns it off). The same SQL then answers in well under a second.
    query_cache_ttl: int = 1800
    # A GROUP BY that runs out of memory is re-run as this many exact hash buckets, this many at a time.
    split_parts: int = 4
    split_workers: int = 2

    default_provider: str = "anthropic"
    default_model: str = "claude-opus-5-5"
    default_base_url: str = ""
    server_api_key: str = ""
    max_agent_turns: int = 12
    review_pass: str = "auto"
    # Ask back (place, measure, period, topic) before answering an unclear question (on), or use defaults (off).
    ask_first: str = "on"
    # Second, independent AI query for risky question shapes (auto), every question (on), or never (off).
    second_opinion: str = "auto"
    # Independent AI queries per question, compared by vote. More than 1 only for a server that answers several
    # requests at the same time: one that queues them multiplies the waiting time.
    attempts: int = 1
    # Seconds in which a person should see an answer. Past it a working result is shown as a draft while the
    # remaining checks go on (it is never a time-out).
    time_budget: int = 30
    # Longest one query of a chat answer may run before the AI is asked for a lighter one (Explore uses max_exec_seconds).
    chat_query_seconds: int = 90
    # lean: the AI replies with question, SQL, title, note. tools: JSON tool calls. auto: lean for self-hosted models.
    reply_style: str = "auto"
    # The AI reads a follow-up together with the whole conversation (on), or word rules decide (off).
    conversation: str = "on"

    store_path: str = str(ROOT / "data" / "ipdr.sqlite3")

    # Not a setting: the data is Pakistan time, and the rules and examples in semantic.yaml are written for it.
    timezone: str = "Asia/Karachi"

    @property
    def full_table(self) -> str:
        return f"{self.ch_database}.{self.table}"

    @property
    def db_identity(self) -> str:
        """Which data the app is looking at. Anything remembered from the database is kept under this name, so
        nothing from one database is shown as another's after a change in .env."""
        return f"{self.ch_user}@{self.ch_url}/{self.full_table}"

    @property
    def setup_problem(self) -> str:
        """What is missing before the database can be used, in plain words ('' when nothing is)."""
        missing = [name for name, value in (("CH_URL (or CH_HOST)", self.ch_url), ("CH_USER", self.ch_user)) if not value]
        if not missing:
            return ""
        how = (f"Fill in the database login in {ENV_FILE}" if ENV_FILE.is_file() else
               f"There is no {ENV_FILE}: copy .env.example to .env and fill in the database login")
        return f"The database is not set up on this computer (not set: {', '.join(missing)}). {how}, then try again."


_VARIABLES = {
    "ch_user": "CH_USER", "ch_database": "CH_DATABASE", "table": "IPDR_TABLE",
    "max_exec_seconds": "IPDR_MAX_EXEC_SECONDS", "max_result_rows": "IPDR_MAX_RESULT_ROWS",
    "max_rows_to_read": "IPDR_MAX_ROWS_TO_READ", "max_memory_bytes": "IPDR_MAX_MEMORY_BYTES",
    "spill_bytes": "IPDR_SPILL_BYTES", "stall_seconds": "IPDR_STALL_SECONDS",
    "query_cache_ttl": "IPDR_QUERY_CACHE_TTL", "split_parts": "IPDR_SPLIT_PARTS",
    "split_workers": "IPDR_SPLIT_WORKERS", "default_provider": "IPDR_PROVIDER", "default_model": "IPDR_MODEL",
    "default_base_url": "IPDR_BASE_URL", "max_agent_turns": "IPDR_MAX_AGENT_TURNS",
    "review_pass": "IPDR_REVIEW_PASS", "ask_first": "IPDR_ASK_FIRST", "second_opinion": "IPDR_SECOND_OPINION",
    "attempts": "IPDR_ATTEMPTS", "time_budget": "IPDR_TIME_BUDGET", "chat_query_seconds": "IPDR_CHAT_QUERY_SECONDS",
    "reply_style": "IPDR_REPLY_STYLE", "conversation": "IPDR_CONVERSATION",
    "store_path": "IPDR_STORE_PATH",
}
_RESTART_ONLY = {"store_path"}  # the chat history file is open for the whole run


def _str(name: str, default: str = "") -> str:
    return os.getenv(name, "").strip() or default


def _int(name: str, default: int) -> int:
    value = _str(name)
    try:
        return int(value) if value else default
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, not {value!r}. Fix it in {ENV_FILE}.") from None


def _ch_url() -> str:
    """CH_URL, or the address built from CH_HOST, CH_PORT and CH_SECURE. Empty when neither is given."""
    url, secure = _str("CH_URL"), _str("CH_SECURE").lower() in ("1", "true", "yes", "on")
    scheme = "https" if secure else "http"
    if url:
        return url if "://" in url else f"{scheme}://{url}"
    host = _str("CH_HOST")
    return f"{scheme}://{host}:{_int('CH_PORT', 8443 if secure else 8123)}" if host else ""


def _read() -> Settings:
    values = {}
    for f in fields(Settings):
        if f.name in _VARIABLES:
            get = _int if isinstance(f.default, int) else _str
            values[f.name] = get(_VARIABLES[f.name], f.default)
    return Settings(ch_url=_ch_url(), ch_password=os.getenv("CH_PASSWORD", ""),  # not stripped, and may be empty
                    server_api_key=_str("IPDR_API_KEY") or _str("ANTHROPIC_API_KEY"), **values)


# ---- the .env file -------------------------------------------------------------------------------------------------

_from_file: dict[str, str] = {}  # variables that came from the file; real environment variables are never touched
_seen: tuple | None = None
_lock = threading.Lock()


def _file_values() -> dict[str, str]:
    if not ENV_FILE.is_file():
        return {}
    try:
        # utf-8-sig: Notepad may save a byte-order mark, which would otherwise become part of the first name.
        found = dotenv_values(ENV_FILE, encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise ConfigError(f"{ENV_FILE} is not plain text. Save it again with the encoding UTF-8.") from None
    return {k: v for k, v in found.items() if v is not None}


def _export(values: dict[str, str]) -> None:
    for name in [n for n in _from_file if n not in values]:
        os.environ.pop(name, None)
        del _from_file[name]
    for name, value in values.items():
        if name in _from_file or name not in os.environ:
            os.environ[name] = _from_file[name] = value


def _signature() -> tuple | None:
    try:
        st = ENV_FILE.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def refresh() -> set[str]:
    """Read the .env file again if it was saved since the last look. Returns the names of the settings that changed.
    A file with a mistake in it changes nothing: the app keeps the settings it has and logs what is wrong."""
    global _seen
    now = _signature()
    # None: missing, perhaps only for the moment an editor takes to replace it. Keep what is known.
    if now is None or now == _seen:
        return set()
    if 0 <= time.time() - now[0] / 1e9 < 0.5:
        return set()  # perhaps still being written: the next request reads it
    with _lock:
        if now == _seen:
            return set()
        _seen = now
        before = dict(_from_file)
        try:
            _export(_file_values())
            fresh = _read()
        except (ConfigError, OSError) as e:
            _export(before)
            log.error("The change in %s is not used: %s", ENV_FILE, e)
            return set()
        changed = {f.name for f in fields(Settings) if getattr(fresh, f.name) != getattr(settings, f.name)}
        if skipped := changed & _RESTART_ONLY:
            log.warning("Restart the app to use the new %s.", ", ".join(_VARIABLES[n] for n in skipped))
            changed -= skipped
        # Every module holds this same object, so it is changed in place, all values in one step.
        settings.__dict__.update({n: getattr(fresh, n) for n in changed})
        if changed:
            log.warning("Settings changed in %s: %s", ENV_FILE.name, ", ".join(sorted(changed)))
        return changed


try:
    _seen = _signature()
    _export(_file_values())
    settings = _read()
except ConfigError as error:
    raise SystemExit(str(error)) from None
