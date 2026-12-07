"""Heavy-query handling: streamed progress, row cap, Stop, error kinds, result reuse and the exact memory split."""
import json
import threading
import time

import pytest

from ipdr import db as dbmod
from ipdr import progress, split
from ipdr.db import ClickHouse, QueryError, QueryResult

T = "wms_dist.ntc_ssl_log"
WHERE = ("WHERE start_time >= toUnixTimestamp('2026-11-01 00:00:00', 'Asia/Karachi') "
         "AND start_time < toUnixTimestamp('2026-11-08 00:00:00', 'Asia/Karachi')")


# ---- split planner ------------------------------------------------------------------------------------------

def test_plan_picks_subscriber_and_adds_hidden_sort_keys():
    sql = (f"SELECT subscriber_id, round(sum(c2s_byte_num + s2c_byte_num) / 1e6, 2) AS volume_mb, count() AS connections "
           f"FROM {T} {WHERE} GROUP BY subscriber_id ORDER BY sum(c2s_byte_num + s2c_byte_num) DESC LIMIT 10")
    p = split.plan(sql)
    assert p["column"] == "subscriber_id"
    assert p["query_limit"] == 10 and p["limit"] == 10
    assert p["sql"].startswith("SELECT sum(c2s_byte_num + s2c_byte_num) AS __ipdr_k0, subscriber_id")
    assert p["order"] == [{"sql": "sum(c2s_byte_num + s2c_byte_num)", "desc": True, "nulls_first": False}]


@pytest.mark.parametrize("expr", [
    "uniqExactIf(subscriber_id, position(subscriber_id, '_') = 0)", "countIf(block_type > 0)",
    "sumIf(s2c_byte_num, app_label = 'TikTok')", "max(toDateTime(start_time, 'Asia/Karachi'))",
    "groupUniqArrayIf(imei, imei != '')", "length(groupUniqArray(server_ip))", "avg(duration)", "any(loc)",
])
def test_hidden_sort_keys_keep_clickhouse_function_names(expr):
    p = split.plan(f"SELECT subscriber_id, count() AS c FROM {T} {WHERE} GROUP BY subscriber_id ORDER BY {expr} DESC LIMIT 5")
    assert p["order"][0]["sql"] == expr


def test_plan_resolves_aliases_and_positions():
    p = split.plan(f"SELECT server_ip AS ip, count() AS c FROM {T} {WHERE} GROUP BY ip ORDER BY c DESC LIMIT 5")
    assert p["column"] == "server_ip"
    p = split.plan(f"SELECT app_label, imei, count() AS c FROM {T} {WHERE} GROUP BY 1, 2 ORDER BY c DESC LIMIT 5")
    assert p["column"] == "imei"


@pytest.mark.parametrize("sql", [
    f"SELECT count() FROM {T} {WHERE}",
    f"SELECT subscriber_id, count() AS c FROM {T} {WHERE} AND imei IN (SELECT imei FROM {T} {WHERE}) GROUP BY subscriber_id",
    f"SELECT a.subscriber_id, count() FROM {T} a JOIN {T} b ON a.log_id = b.log_id {WHERE} GROUP BY a.subscriber_id",
    f"SELECT subscriber_id, count() AS c, c / sum(c) OVER () AS share FROM {T} {WHERE} GROUP BY subscriber_id",
    f"SELECT subscriber_id, count() AS c FROM {T} {WHERE} GROUP BY subscriber_id ORDER BY c DESC LIMIT 10 OFFSET 10",
    f"SELECT toDate(start_time) AS d, count() FROM {T} {WHERE} GROUP BY d",
    f"SELECT DISTINCT subscriber_id FROM {T} {WHERE}",
    f"WITH x AS (SELECT subscriber_id FROM {T} {WHERE}) SELECT subscriber_id, count() FROM x GROUP BY subscriber_id",
])
def test_plan_refuses_queries_that_cannot_be_split_exactly(sql):
    assert split.plan(sql) is None


def test_order_texts_ignore_strings_comments_and_directions():
    sql = ("SELECT a FROM t WHERE x = 'ORDER BY, z' GROUP BY a ORDER BY position(a, ',') DESC -- ORDER BY q\n"
           ", a ASC NULLS LAST LIMIT 2")
    assert split._order_texts(sql) == ["position(a, ',')", "a"]
    assert split._order_texts("SELECT a FROM t GROUP BY a ORDER BY a WITH FILL") is None


def test_table_filter_text():
    assert split.table_filter("subscriber_id", 4, 3) == "{'wms_dist.ntc_ssl_log': 'cityHash64(subscriber_id) % 4 = 3'}"


# ---- merge ------------------------------------------------------------------------------------------------------

def _res(rows, cols=("__ipdr_k0", "subscriber_id", "mb"), truncated=False):
    return QueryResult(columns=[{"name": c, "type": "String"} for c in cols], rows=rows, elapsed_s=1.0,
                       rows_read=100, bytes_read=1000, truncated=truncated)


def test_merge_takes_global_top_k_and_drops_hidden_columns():
    p = {"order": [{"sql": "x", "desc": True, "nulls_first": False}], "query_limit": 3, "limit": 3}
    parts = [_res([[90, "a", 0.09], [10, "b", 0.01]]), _res([[95, "c", 0.1], [50, "d", 0.05], [5, "e", 0.0]])]
    out = split.merge(p, parts, 5000)
    assert [r[0] for r in out.rows] == ["c", "a", "d"]
    assert [c["name"] for c in out.columns] == ["subscriber_id", "mb"]
    assert out.rows_read == 200 and not out.truncated


def test_merge_mixed_directions_and_nulls_last():
    p = {"order": [{"sql": "a", "desc": False, "nulls_first": False}, {"sql": "b", "desc": True, "nulls_first": False}],
         "query_limit": None, "limit": 5000}
    parts = [_res([[None, 1, "n"], ["x", 1, "x1"]], cols=("k0", "k1", "v")), _res([["x", 9, "x9"], ["a", 0, "a0"]], cols=("k0", "k1", "v"))]
    out = split.merge(p, parts, 5000)
    assert [r[0] for r in out.rows] == ["a0", "x9", "x1", "n"]


def test_merge_marks_cut_off_only_when_the_cap_cut_it():
    p = {"order": [], "query_limit": None, "limit": 2}
    out = split.merge(p, [QueryResult([{"name": "s", "type": "String"}], [["a"], ["b"]], 1, 1, 1),
                          QueryResult([{"name": "s", "type": "String"}], [["c"]], 1, 1, 1)], 2)
    assert len(out.rows) == 2 and out.truncated


# ---- streaming client -------------------------------------------------------------------------------------------

class FakeResp:
    def __init__(self, lines, status=200, delay=0.0, headers=None):
        self._lines, self.status_code, self.delay = lines, status, delay
        self.headers = headers or {"X-ClickHouse-Exception-Tag": "tagx"}
        self.closed = False
        self.text = "\n".join(l if isinstance(l, str) else json.dumps(l) for l in lines)

    def iter_lines(self, chunk_size=None):
        for l in self._lines:
            if self.closed:
                raise ConnectionError("closed")
            if self.delay:
                time.sleep(self.delay)
            yield (l if isinstance(l, str) else json.dumps(l)).encode()

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, resp):
        self.resp, self.calls = resp, []

    def post(self, url, params=None, data=None, **kw):
        self.calls.append({"params": params, "data": data})
        return self.resp


def _client(resp):
    c = ClickHouse()
    c.session = FakeSession(resp)
    c._http = lambda: c.session
    return c


def _ok_lines(n_rows=3):
    return ([{"progress": {"read_rows": "50", "read_bytes": "500", "total_rows_to_read": "100", "elapsed_ns": "1000000"}},
             {"progress": {"read_rows": "100", "read_bytes": "1000", "total_rows_to_read": "100", "elapsed_ns": "2000000"}},
             {"meta": [{"name": "app", "type": "String"}, {"name": "users", "type": "UInt64"}]}]
            + [{"row": [f"app{i}", i]} for i in range(n_rows)] + [{"rows_before_limit_at_least": n_rows}])


def test_stream_parses_rows_stats_and_reports_progress():
    c = _client(FakeResp(_ok_lines()))
    events = []
    with progress.reporting(events.append, threading.Event()):
        res = c.query("SELECT 1")
    assert res.rows == [["app0", 0], ["app1", 1], ["app2", 2]]
    assert res.columns[1]["name"] == "users" and res.rows_read == 100 and not res.truncated
    assert events[0]["phase"] == "starting" and events[-1]["phase"] == "done"
    params = c.session.calls[0]["params"]
    assert params["cancel_http_readonly_queries_on_client_close"] == "1"
    assert "result_overflow_mode" not in params and params["use_query_cache"] == "1"
    assert c.session.calls[0]["data"].endswith(b"FORMAT JSONCompactEachRowWithProgress")


def test_stream_caps_rows_client_side():
    c = _client(FakeResp(_ok_lines(10)))
    res = c.query("SELECT 1", max_rows=4)
    assert len(res.rows) == 4 and res.truncated


@pytest.mark.parametrize("code,name,kind,phrase", [
    (159, "TIMEOUT_EXCEEDED", "timeout", "time limit"),
    (241, "MEMORY_LIMIT_EXCEEDED", "memory", "more memory"),
])
def test_exception_in_the_middle_of_the_stream(code, name, kind, phrase):
    lines = _ok_lines(0)[:1] + ["", "__exception__", "tagx",
                                f"Code: {code}. DB::Exception: boom: While executing X. ({name}) (version 26.10.3.7 (official build))",
                                "211 tagx", "__exception__"]
    c = _client(FakeResp(lines))
    with pytest.raises(QueryError) as e:
        c.query("SELECT 1", split=False)
    assert e.value.kind == kind and phrase in str(e.value)
    assert "50% of the records" in str(e.value)


def test_http_error_before_the_stream_keeps_the_short_message():
    text = "Code: 47. DB::Exception: Unknown expression identifier `x`. (UNKNOWN_IDENTIFIER) (version 26.10.3.7 (official build))"
    c = _client(FakeResp([text], status=404))
    with pytest.raises(QueryError) as e:
        c.query("SELECT x")
    assert str(e.value) == "Unknown expression identifier `x`. [UNKNOWN_IDENTIFIER]" and e.value.kind == "error"


def test_stop_closes_the_stream_quickly():
    slow = [{"progress": {"read_rows": str(i), "total_rows_to_read": "1000"}} for i in range(200)]
    resp = FakeResp(slow, delay=0.05)
    c = _client(resp)
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    t = time.monotonic()
    with progress.reporting(lambda e: None, cancel):
        with pytest.raises(QueryError) as e:
            c.query("SELECT 1")
    assert e.value.kind == "cancelled" and time.monotonic() - t < 2 and resp.closed


def test_dropped_connection_is_retried_once_when_the_database_answers(monkeypatch):
    class Dropping(FakeResp):
        def iter_lines(self, chunk_size=None):
            yield json.dumps({"progress": {"read_rows": "1"}}).encode()
            raise ConnectionError("reset")

    attempts = [Dropping([]), FakeResp(_ok_lines())]
    c = ClickHouse()
    c._http = lambda: type("S", (), {"post": lambda self, *a, **k: attempts.pop(0)})()
    monkeypatch.setattr(c, "ping", lambda timeout=8: True)
    res = c.query("SELECT 1")
    assert len(res.rows) == 3 and not attempts


def test_dropped_connection_with_dead_database_says_so(monkeypatch):
    class Dropping(FakeResp):
        def iter_lines(self, chunk_size=None):
            raise ConnectionError("reset")
            yield b""

    c = _client(Dropping([]))
    monkeypatch.setattr(c, "ping", lambda timeout=8: False)
    with pytest.raises(QueryError) as e:
        c.query("SELECT 1")
    assert e.value.kind == "network" and "network connection" in str(e.value)


def test_memory_error_runs_the_exact_split(monkeypatch):
    sql = f"SELECT subscriber_id, count() AS c FROM {T} {WHERE} GROUP BY subscriber_id ORDER BY c DESC LIMIT 2"
    seen = []

    def fake_retry(self, q, max_rows, params, timeout, extra):
        if not extra:
            raise QueryError("too big", "memory")
        seen.append(extra["additional_table_filters"])
        part = int(extra["additional_table_filters"].split("= ")[1][0])
        rows = {0: [[9, "a", 9], [1, "b", 1]], 1: [[7, "c", 7]], 2: [[8, "d", 8]], 3: []}[part]
        return QueryResult([{"name": "__ipdr_k0"}, {"name": "subscriber_id"}, {"name": "c"}], rows, 1, 10, 10)

    monkeypatch.setattr(ClickHouse, "_with_retry", fake_retry)
    events = []
    with progress.reporting(events.append, threading.Event()):
        res = ClickHouse().query(sql)
    assert res.rows == [["a", 9], ["d", 8]] and [c["name"] for c in res.columns] == ["subscriber_id", "c"]
    assert len(seen) == 4 and res.stats == {"split_parts": 4}
    assert any(e.get("phase") == "split" for e in events)
    assert {e.get("part") for e in events if e.get("part")} <= {1, 2, 3, 4}


def test_memory_error_on_unsplittable_query_keeps_the_error(monkeypatch):
    def fake_retry(self, *a):
        raise QueryError("too big", "memory")

    monkeypatch.setattr(ClickHouse, "_with_retry", fake_retry)
    with pytest.raises(QueryError) as e:
        ClickHouse().query(f"SELECT count() FROM {T} {WHERE}")
    assert e.value.kind == "memory"


# ---- result reuse ---------------------------------------------------------------------------------------------

def test_complete_test_run_answers_the_final_run(monkeypatch):
    calls = []

    def fake_query(self, sql, max_rows=None, **kw):
        calls.append(max_rows)
        return QueryResult([{"name": "a"}], [[1], [2]], 1, 5, 5, truncated=False)

    monkeypatch.setattr(ClickHouse, "query", fake_query)
    dbmod._cache.clear()
    c = ClickHouse()
    c.cached_query("SELECT 'reuse-test'", max_rows=1000)
    res = c.cached_query("SELECT 'reuse-test'")
    assert calls == [1000] and res.rows == [[1], [2]]


def test_cut_off_test_run_does_not_answer_a_bigger_final_run(monkeypatch):
    calls = []

    def fake_query(self, sql, max_rows=None, **kw):
        calls.append(max_rows)
        return QueryResult([{"name": "a"}], [[1]] * (max_rows or 5000), 1, 5, 5, truncated=True)

    monkeypatch.setattr(ClickHouse, "query", fake_query)
    dbmod._cache.clear()
    c = ClickHouse()
    c.cached_query("SELECT 'cut-test'", max_rows=1000)
    c.cached_query("SELECT 'cut-test'")
    assert calls == [1000, None]


# ---- progress plumbing ----------------------------------------------------------------------------------------

def test_progress_follows_work_into_a_thread_pool():
    from concurrent.futures import ThreadPoolExecutor
    got = []
    with progress.reporting(got.append, threading.Event(), stage="x"):
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(progress.bind(lambda i: progress.emit(kind="db", n=i)), range(3)))
    assert sorted(e["n"] for e in got) == [0, 1, 2] and all(e["stage"] == "x" for e in got)
    progress.emit(kind="db", n=99)  # outside any request: ignored
    assert len(got) == 3
