from __future__ import annotations

import dataclasses
import json
import queue
import re
import socket
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import requests

from . import progress
from .config import settings


class QueryError(Exception):
    """A query that failed. `kind` says why: timeout, memory, network, stalled, cancelled, or error."""

    def __init__(self, message: str, kind: str = "error", stats: dict | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.stats = stats or {}


_cache: OrderedDict = OrderedDict()
_cache_lock = threading.Lock()
_flights: dict = {}  # queries running right now, by cache key
_local = threading.local()


@dataclass
class QueryResult:
    columns: list[dict]
    rows: list[list]
    elapsed_s: float
    rows_read: int
    bytes_read: int
    truncated: bool = False
    stats: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "columns": self.columns,
            "rows": self.rows,
            "row_count": len(self.rows),
            "elapsed_s": round(self.elapsed_s, 3),
            "rows_read": self.rows_read,
            "bytes_read": self.bytes_read,
            "truncated": self.truncated,
        }


_ERR_RE = re.compile(r"Code:\s*(\d+)\.\s*DB::Exception:\s*(.*?)(?:\s*\(([A-Z_]+)\))?\s*\(version [^)]*\)", re.S)
_KINDS = {
    "TIMEOUT_EXCEEDED": "timeout",
    "MEMORY_LIMIT_EXCEEDED": "memory",
    "TOO_MANY_ROWS": "limit",
    "TOO_MANY_BYTES": "limit",
    "TOO_MANY_ROWS_OR_BYTES": "limit",
    "QUERY_WAS_CANCELLED": "cancelled",
}


def _error_name(text: str) -> str:
    m = _ERR_RE.search(text)
    if m and m.group(3):
        return m.group(3)
    m = re.search(r"\(([A-Z][A-Z_]{4,})\)", text)
    return m.group(1) if m else ""


def _clean_error(text: str) -> str:
    m = _ERR_RE.search(text)
    if not m:
        return text.strip().splitlines()[0][:600] if text.strip() else "Unknown database error"
    code, msg, name = m.group(1), m.group(2).strip(), m.group(3)
    msg = re.sub(r"\s+", " ", msg)
    msg = re.sub(r"^[\w.]+: ", "", msg)
    if len(msg) > 600:
        msg = msg[:600] + "..."
    return f"{msg} [{name or 'code ' + code}]"


def big(n: float) -> str:
    """1234567 -> '1.2M'. Used in progress and error texts."""
    n = float(n or 0)
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= size:
            v = n / size
            return f"{v:.1f}{unit}" if v < 100 else f"{v:.0f}{unit}"
    return f"{n:.0f}"


def duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    return f"{seconds / 3600:.1f} h"


def _error_for(text: str, stats: dict, limit_s: float | None = None) -> QueryError:
    name = _error_name(text)
    if name == "AUTHENTICATION_FAILED":  # "network": the agent stops instead of rewriting SQL that is not at fault
        return QueryError(f"The database refused the login {settings.ch_user!r}. Check CH_USER and CH_PASSWORD in "
                          ".env, save it and try again. [AUTHENTICATION_FAILED]", "network", stats)
    kind = _KINDS.get(name, "error")
    read, total = stats.get("read_rows", 0), stats.get("total_rows", 0)
    done = (f" after reading {round(100 * read / total)}% of the records ({big(read)} of {big(total)})"
            if total and read else "")
    if kind == "timeout":
        return QueryError(
            f"The query was stopped at the time limit ({duration(limit_s or settings.max_exec_seconds)}){done}. Ask for a shorter "
            "period, one place or a narrower question; the limit is IPDR_MAX_EXEC_SECONDS in .env. [TIMEOUT_EXCEEDED]",
            kind, stats)
    if kind == "memory":
        return QueryError(
            f"The query needs more memory than the database allows ({settings.max_memory_bytes / 1e9:.0f} GB){done}. "
            "Ask for fewer details per row (for example not every server or app of every subscriber), a shorter "
            "period, or a narrower filter. [MEMORY_LIMIT_EXCEEDED]", kind, stats)
    return QueryError(_clean_error(text), kind, stats)


def _unreachable(e: Exception) -> QueryError:
    return QueryError(f"Cannot reach the database at {settings.ch_url}: {e.__class__.__name__}. Check CH_URL in .env. If "
                      "it is reached through an SSH tunnel, the tunnel must be open on this computer.", "network")


def _require_setup() -> None:
    if settings.setup_problem:
        raise QueryError(settings.setup_problem, "network")


def _abort(resp) -> None:
    """Close a streamed response without waiting. resp.close() alone can block for as long as the TCP read timeout:
    the reader thread holds the socket's buffer lock while it waits in recv() on a frozen tunnel. Shutting the
    socket down wakes that recv() at once (and tells ClickHouse to cancel the query)."""
    sock = None
    raw = getattr(resp, "raw", None)
    for path in (("_connection", "sock"), ("connection", "sock"), ("_fp", "fp", "raw", "_sock")):
        obj = raw
        try:
            for attr in path:
                obj = getattr(obj, attr)
        except AttributeError:
            continue
        if obj is not None:
            sock = obj
            break
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    threading.Thread(target=resp.close, daemon=True, name="ch-close").start()


class ClickHouse:
    def __init__(self) -> None:
        self.session = self._new_session()

    @staticmethod
    def _new_session() -> requests.Session:
        s = requests.Session()
        s.auth = (settings.ch_user, settings.ch_password)
        return s

    @staticmethod
    def _logged_in(s: requests.Session) -> requests.Session:
        s.auth = (settings.ch_user, settings.ch_password)  # the login may have changed in .env
        return s

    def _http(self) -> requests.Session:
        # One session per thread: split parts and parallel tool calls run at the same time.
        if threading.current_thread() is threading.main_thread():
            return self._logged_in(self.session)
        s = getattr(_local, "session", None)
        if s is None:
            s = _local.session = self._new_session()
        return self._logged_in(s)

    def _drop_session(self) -> None:
        if threading.current_thread() is threading.main_thread():
            self.session = self._new_session()
        else:
            _local.session = None

    def _settings(self, max_rows: int | None) -> dict:
        spill = settings.spill_bytes or settings.max_memory_bytes // 2
        out = {
            "readonly": "2",
            "database": settings.ch_database,
            "max_execution_time": str(settings.max_exec_seconds),
            "max_rows_to_read": str(settings.max_rows_to_read),
            "max_memory_usage": str(settings.max_memory_bytes),
            "max_bytes_before_external_group_by": str(spill),
            "max_bytes_before_external_sort": str(spill),
            # No max_result_rows here: the server's result cache refuses result_overflow_mode=break. The app stops
            # reading after max_rows + 1 rows and closes the connection, which also stops the server query.
            "output_format_json_quote_64bit_integers": "0",
            "output_format_json_quote_denormals": "0",
            "session_timezone": settings.timezone,
            # Stop the server-side query when the app stops waiting (Stop button, closed tab, stall).
            "cancel_http_readonly_queries_on_client_close": "1",
        }
        if settings.query_cache_ttl > 0:
            out.update({
                "use_query_cache": "1",
                "query_cache_ttl": str(settings.query_cache_ttl),
                "query_cache_nondeterministic_function_handling": "ignore",
            })
        return out

    # ---- running queries -------------------------------------------------------------------------------------

    def query(self, sql: str, *, max_rows: int | None = None, params: dict | None = None,
              timeout: float | None = None, extra: dict | None = None, split: bool = True) -> QueryResult:
        try:
            return self._with_retry(sql, max_rows, params, timeout, extra)
        except QueryError as e:
            if e.kind != "memory" or not split or settings.split_parts < 2:
                raise
            from . import split as splitter
            plan = splitter.plan(sql)
            if plan is None:
                raise
            return self._run_split(sql, plan, max_rows, params, timeout, e)

    def _with_retry(self, sql, max_rows, params, timeout, extra) -> QueryResult:
        try:
            return self._stream(sql, max_rows, params, timeout, extra)
        except QueryError as e:
            # "stalled" already failed a ping; only a dropped connection with a live database is worth a retry.
            if e.kind != "network" or progress.cancelled():
                raise
            if not self.ping():
                raise
            progress.emit(kind="db", phase="retry", note="The database connection dropped. Reconnecting and running "
                                                         "the query again.")
            return self._stream(sql, max_rows, params, timeout, extra)

    def _stream(self, sql: str, max_rows: int | None, params: dict | None, timeout: float | None,
                extra: dict | None) -> QueryResult:
        _require_setup()
        limit = max_rows or settings.max_result_rows
        http_params = self._settings(max_rows)
        http_params["query_id"] = "ipdr-" + uuid.uuid4().hex
        if timeout:
            http_params["max_execution_time"] = str(int(max(1, min(timeout, settings.max_exec_seconds))))
        http_params.update(extra or {})
        for k, v in (params or {}).items():
            http_params[f"param_{k}"] = str(v)
        hard_limit = float(http_params["max_execution_time"]) + 30
        cancel = progress.cancel_event()
        started = time.monotonic()
        stats = {"read_rows": 0, "total_rows": 0, "read_bytes": 0, "elapsed": 0.0}
        throttle = progress.Throttle(0.4)
        progress.emit(kind="db", phase="starting", **stats)
        try:
            resp = self._begin(sql, http_params, hard_limit, cancel, stats)
        except requests.RequestException as e:
            raise _unreachable(e) from e
        limit_s = float(http_params["max_execution_time"])
        if resp.status_code != 200:
            text = resp.text
            resp.close()
            raise _error_for(text, stats, limit_s)

        lines: queue.Queue = queue.Queue()

        def reader():
            try:
                for line in resp.iter_lines(chunk_size=8192):
                    lines.put(("line", line))
                lines.put(("end", None))
            except Exception as exc:  # connection dropped or closed by us
                lines.put(("fail", exc))

        threading.Thread(target=reader, daemon=True, name="ch-reader").start()

        columns: list[dict] = []
        rows: list[list] = []
        exc_lines: list[str] | None = None
        exc_tag = resp.headers.get("X-ClickHouse-Exception-Tag", "")
        last_data = time.monotonic()
        checked_at = 0.0
        what = ""
        try:
            while True:
                # Checked on every line, not only when the stream is quiet: progress lines come every 0.1 s.
                if cancel is not None and cancel.is_set():
                    raise QueryError("Stopped.", "cancelled", stats)
                if time.monotonic() - started > hard_limit:
                    raise _error_for("(TIMEOUT_EXCEEDED)", stats, limit_s)
                try:
                    what, item = lines.get(timeout=0.5)
                except queue.Empty:
                    now = time.monotonic()
                    silent = now - last_data
                    if silent > settings.stall_seconds and now - checked_at > settings.stall_seconds:
                        checked_at = now
                        if not self.ping():
                            raise QueryError(
                                "The database stopped answering in the middle of the query and does not answer a "
                                "check either. The SSH tunnel or the network has probably dropped: reopen it and ask "
                                "again.", "stalled", stats)
                        progress.emit(kind="db", **{**self._view(stats, rows, started), "phase": "merging",
                                                    "note": "Still working: the database is combining the results "
                                                            "(it answered a check)."})
                    elif throttle.ready():
                        progress.emit(kind="db", **self._view(stats, rows, started))
                    continue
                last_data = time.monotonic()
                if what == "end":
                    break
                if what == "fail":
                    if cancel is not None and cancel.is_set():
                        raise QueryError("Stopped.", "cancelled", stats)
                    if exc_lines is not None:
                        break
                    raise QueryError("The connection to the database dropped while the query was running. If it is "
                                     "reached through an SSH tunnel, check that the tunnel is open.", "network", stats)
                line = item.decode("utf-8", "replace") if isinstance(item, bytes) else item
                if exc_lines is not None:
                    if line.strip() in ("__exception__",) or (exc_tag and line.strip().endswith(exc_tag)
                                                              and not line.startswith("Code:")):
                        continue
                    exc_lines.append(line)
                    continue
                if not line:
                    continue
                if line.strip() == "__exception__" or (exc_tag and line.strip() == exc_tag):
                    exc_lines = []
                    continue
                if not line.startswith("{"):
                    exc_lines = [line]
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    exc_lines = [line]
                    continue
                if "row" in obj:
                    rows.append(obj["row"])
                    if len(rows) > limit:
                        break  # enough to know it was cut off; closing the stream stops the server query
                elif "progress" in obj:
                    p = obj["progress"]
                    stats["read_rows"] = int(p.get("read_rows", stats["read_rows"]) or 0)
                    stats["read_bytes"] = int(p.get("read_bytes", stats["read_bytes"]) or 0)
                    stats["total_rows"] = max(stats["total_rows"], int(p.get("total_rows_to_read", 0) or 0))
                    stats["elapsed"] = int(p.get("elapsed_ns", 0) or 0) / 1e9 or stats["elapsed"]
                    if throttle.ready():
                        progress.emit(kind="db", **self._view(stats, rows, started))
                elif "meta" in obj:
                    columns = obj["meta"]
                elif "exception" in obj:
                    exc_lines = [str(obj["exception"])]
        finally:
            if what == "end":
                resp.close()
            else:
                _abort(resp)  # stopped early: Stop, row cap, error, stall or time limit
                self._drop_session()  # its pool may hand the shut-down connection to the next query

        if exc_lines is not None:
            raise _error_for("\n".join(exc_lines), stats, limit_s)
        elapsed = stats["elapsed"] or (time.monotonic() - started)
        progress.emit(kind="db", **{**self._view(stats, rows, started), "phase": "done"})
        return QueryResult(
            columns=columns,
            rows=rows[:limit],
            elapsed_s=elapsed,
            rows_read=stats["read_rows"],
            bytes_read=stats["read_bytes"],
            truncated=len(rows) > limit,
        )

    def _begin(self, sql: str, http_params: dict, hard_limit: float, cancel, stats: dict):
        """Send the query and wait for the first byte, in a way that can be stopped: a lookup inside a query runs before
        the database answers anything (2026-12-01: minutes, with Stop not working)."""
        session, box, done = self._http(), {}, threading.Event()

        def post():
            try:
                box["resp"] = session.post(
                    settings.ch_url,
                    params=http_params,
                    data=(sql.rstrip().rstrip(";") + "\nFORMAT JSONCompactEachRowWithProgress").encode("utf-8"),
                    timeout=(10, hard_limit + 30),
                    stream=True,
                )
            except BaseException as e:
                box["error"] = e
            finally:
                done.set()
                if box.get("left"):  # nobody is waiting any more
                    if box.get("resp") is not None:
                        _abort(box["resp"])

        threading.Thread(target=post, daemon=True, name="ch-post").start()
        began = time.monotonic()
        while not done.wait(0.25):
            stopped = cancel is not None and cancel.is_set()
            if stopped or time.monotonic() - began > hard_limit:
                box["left"] = True
                self._kill(http_params["query_id"])
                self._drop_session()
                if stopped:
                    raise QueryError("Stopped.", "cancelled", stats)
                raise _error_for("(TIMEOUT_EXCEEDED)", stats, float(http_params["max_execution_time"]))
        if "error" in box:
            raise box["error"]
        return box["resp"]

    def _kill(self, query_id: str) -> None:
        """End a query on the server. In the background: the person does not wait for it."""
        def run():
            try:
                self._new_session().post(settings.ch_url, timeout=10,
                                         data=f"KILL QUERY WHERE query_id = '{query_id}' ASYNC".encode())
            except requests.RequestException:
                pass
        threading.Thread(target=run, daemon=True, name="ch-kill").start()

    @staticmethod
    def _view(stats: dict, rows: list, started: float) -> dict:
        read, total = stats["read_rows"], stats["total_rows"]
        elapsed = max(stats["elapsed"], time.monotonic() - started, 0.001)
        rate = read / elapsed if read else 0
        phase = "reading"
        eta = None
        if rows:
            phase = "sending"
        elif total and read >= total:
            phase = "merging"
        elif total and rate:
            eta = (total - read) / rate
        elif not read:
            phase = "waiting"
        return {"phase": phase, "read_rows": read, "total_rows": total, "read_bytes": stats["read_bytes"],
                "elapsed": round(elapsed, 1), "rate": round(rate), "eta": round(eta, 1) if eta is not None else None}

    def ping(self, timeout: float = 8) -> bool:
        try:
            r = self._new_session().get(settings.ch_url.rstrip("/") + "/ping", timeout=timeout)
            return r.status_code == 200
        except requests.RequestException:
            return False

    # ---- exact split for GROUP BYs that do not fit in memory --------------------------------------------------

    def _run_split(self, sql: str, plan: dict, max_rows: int | None, params: dict | None, timeout: float | None,
                   first_error: QueryError) -> QueryResult:
        from . import split as splitter

        parts = settings.split_parts
        while True:
            progress.emit(kind="db", phase="split", parts=parts,
                          note=f"Too big for memory in one go: running it as {parts} exact parts "
                               f"({min(settings.split_workers, parts)} at a time), split by {plan['column']}.")
            started = time.monotonic()
            jobs = []
            for i in range(parts):
                # No server result cache for parts: its key may not include the bucket filter.
                extra = {"additional_table_filters": splitter.table_filter(plan["column"], parts, i),
                         "use_query_cache": "0"}

                def job(i=i, extra=extra):
                    with progress.reporting(part=i + 1, parts=parts):
                        return self._with_retry(plan["sql"], plan["limit"], params, timeout, extra)

                jobs.append(progress.bind(job))
            try:
                with ThreadPoolExecutor(max(1, min(settings.split_workers, parts))) as pool:
                    results = list(pool.map(lambda f: f(), jobs))
            except QueryError as e:
                if e.kind == "memory" and parts < 64:
                    parts *= 4
                    continue
                if e.kind == "memory":
                    raise first_error from e
                raise
            res = splitter.merge(plan, results, max_rows or settings.max_result_rows)
            res.elapsed_s = time.monotonic() - started
            res.stats = {"split_parts": parts}
            progress.emit(kind="db", phase="done", read_rows=res.rows_read, total_rows=res.rows_read,
                          elapsed=round(res.elapsed_s, 1), note=f"Combined {parts} exact parts.")
            return res

    # ---- cache ------------------------------------------------------------------------------------------------

    def cached_query(self, sql: str, *, max_rows: int | None = None, params: dict | None = None,
                     ttl: float = 600, timeout: float | None = None) -> QueryResult:
        limit = max_rows or settings.max_result_rows
        which = settings.db_identity
        key = (which, sql, tuple(sorted((params or {}).items())))
        now = time.time()
        with _cache_lock:
            hit = _cache.get(key)
            if hit and now - hit[0] < ttl:
                at, cached_limit, res = hit
                # A test run (1000 rows) answers the final run (5000) when it was complete, and vice versa.
                if cached_limit >= limit or not res.truncated:
                    _cache.move_to_end(key)
                    if len(res.rows) > limit:
                        res = dataclasses.replace(res, rows=res.rows[:limit], truncated=True)
                    progress.emit(kind="db", phase="done", cached=True, read_rows=res.rows_read,
                                  total_rows=res.rows_read, elapsed=0, note="Same query as a moment ago: reused its "
                                                                            "result.")
                    return res
        res = self._shared_query(key, limit, sql, max_rows, params, timeout)
        if settings.db_identity != which:
            return res  # the settings changed meanwhile: not clear which database answered
        with _cache_lock:
            _cache[key] = (now, limit, res)
            while len(_cache) > 200:
                _cache.popitem(last=False)
        return res

    def _shared_query(self, key, limit, sql, max_rows, params, timeout) -> QueryResult:
        """Run a query, or wait for the same one already running (the SQL is started while the AI still writes the
        title, and asked for again when the reply is complete). Its failure is not shared: the caller runs it itself."""
        with _cache_lock:
            flight = _flights.get(key)
            mine = flight is None or flight["limit"] < limit
            if mine:
                flight = _flights[key] = {"done": threading.Event(), "res": None, "limit": limit}
        if not mine:
            while not flight["done"].wait(0.2):
                if progress.cancelled():
                    raise QueryError("Stopped.", "cancelled")
            if flight["res"] is not None:
                return flight["res"]
            return self.query(sql, max_rows=max_rows, params=params, timeout=timeout)
        try:
            flight["res"] = self.query(sql, max_rows=max_rows, params=params, timeout=timeout)
            return flight["res"]
        finally:
            with _cache_lock:
                if _flights.get(key) is flight:
                    del _flights[key]
            flight["done"].set()

    # ---- other ------------------------------------------------------------------------------------------------

    def stream_csv(self, sql: str, *, params: dict | None = None, max_rows: int):
        _require_setup()
        http_params = self._settings(max_rows)
        for k, v in (params or {}).items():
            http_params[f"param_{k}"] = str(v)
        try:
            resp = self._http().post(
                settings.ch_url, params=http_params, stream=True,
                data=(sql.rstrip().rstrip(";") + "\nFORMAT CSVWithNames").encode("utf-8"),
                timeout=(10, settings.max_exec_seconds + 60),
            )
        except requests.RequestException as e:
            raise _unreachable(e) from e
        if resp.status_code != 200:
            raise _error_for(resp.text, {})

        def chunks():
            try:
                yield b"\xef\xbb\xbf"
                yield from resp.iter_content(chunk_size=65536)
            finally:
                resp.close()

        return chunks()

    def estimate_rows(self, sql: str) -> int | None:
        try:
            res = self.query("EXPLAIN ESTIMATE " + sql.rstrip().rstrip(";"), max_rows=100)
        except QueryError:
            return None
        names = [c["name"] for c in res.columns]
        if "rows" not in names:
            return None
        i = names.index("rows")
        return sum(int(r[i]) for r in res.rows)

    def data_range(self) -> dict:
        res = self.query(
            f"SELECT toString(toDateTime(min(start_time), '{settings.timezone}')),"
            f" toString(toDateTime(max(start_time), '{settings.timezone}'))"
            f" FROM {settings.full_table}",
            max_rows=1,
            timeout=20,
        )
        first, last = res.rows[0]
        last_day = last[:10]
        complete = last[11:13] >= "23"
        return {
            "first": first,
            "last": last,
            "last_full_day": last_day if complete else _prev_day(last_day),
        }


def _prev_day(day: str) -> str:
    from datetime import date, timedelta

    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


db = ClickHouse()
