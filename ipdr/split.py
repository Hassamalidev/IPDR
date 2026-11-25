"""Exact split of a GROUP BY that does not fit in memory.

The rows are divided into N disjoint buckets by cityHash64(<a GROUP BY column>) % N, through ClickHouse's
additional_table_filters setting, so the SQL text itself is not edited. Every group lives in exactly one bucket,
so each bucket's groups are final and exact (uniqExact, groupUniqArray, any aggregate), each bucket needs about
1/N of the memory, and the top K of the whole is the top K of the buckets' top K rows put together.

Only plain queries are split: one SELECT over the one table, no subquery, join, CTE, UNION, window function,
DISTINCT, OFFSET, WITH FILL or ROLLUP/CUBE/TOTALS. Anything else keeps the original error.
"""
from __future__ import annotations

import functools
import re

import sqlglot
from sqlglot import exp

from .config import settings
from .db import QueryResult

# Preferred split columns: the high-cardinality ones that make a GROUP BY big.
_PREFERRED = ["subscriber_id", "log_id", "client_ip", "imei", "imsi", "server_ip", "requested_server", "loc", "geo",
              "usr_loc_info", "cid", "lac", "client_port", "server_port", "cap_ip", "client_location",
              "server_location", "server_asn", "client_asn", "app_label", "app_category", "mcc", "mnc"]
_HIDDEN = "__ipdr_k"


def plan(sql: str) -> dict | None:
    try:
        tree = sqlglot.parse_one(sql, read="clickhouse")
    except Exception:
        return None
    if not isinstance(tree, exp.Select) or tree.args.get("with") or tree.args.get("distinct"):
        return None
    if len(list(tree.find_all(exp.Table))) != 1:
        return None
    for kind in (exp.Subquery, exp.Join, exp.Window, exp.CTE, exp.Union):
        if tree.find(kind) is not None:
            return None
    group = tree.args.get("group")
    if group is None or not group.expressions:
        return None
    if any(group.args.get(k) for k in ("rollup", "cube", "grouping_sets", "totals", "all")):
        return None
    if tree.args.get("offset") is not None:
        return None

    aliases = {s.alias: s.this for s in tree.expressions if isinstance(s, exp.Alias)}
    columns = []
    for key in group.expressions:
        e = key
        if isinstance(e, exp.Literal) and e.is_int:
            i = int(e.this) - 1
            if not 0 <= i < len(tree.expressions):
                return None
            e = tree.expressions[i]
            e = e.this if isinstance(e, exp.Alias) else e
        if isinstance(e, exp.Column) and not e.table and e.name in aliases:
            e = aliases[e.name]
        while isinstance(e, exp.Paren):
            e = e.this
        if isinstance(e, exp.Column) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", e.name):
            columns.append(e.name)
    if not columns:
        return None
    column = min(columns, key=lambda c: _PREFERRED.index(c) if c in _PREFERRED else len(_PREFERRED))

    order = []
    o_node = tree.args.get("order")
    items = o_node.expressions if o_node is not None else []
    # The sort expressions are copied from the original text: regenerating them with sqlglot changes ClickHouse
    # function names and arguments (position(), length(), !=), which would sort by something else.
    texts = _order_texts(sql) if items else []
    if texts is None or len(texts) != len(items):
        return None
    for o, text in zip(items, texts):
        if not isinstance(o, exp.Ordered) or o.args.get("with_fill"):
            return None
        order.append({"sql": text, "desc": bool(o.args.get("desc")), "nulls_first": bool(o.args.get("nulls_first"))})

    limit = None
    l_node = tree.args.get("limit")
    if l_node is not None:
        value = l_node.args.get("expression")
        try:
            limit = int(value.name)
        except (AttributeError, TypeError, ValueError):
            return None

    run_sql = sql
    if order:
        hidden = ", ".join(f"{o['sql']} AS {_HIDDEN}{i}" for i, o in enumerate(order))
        run_sql, n = re.subn(r"^\s*SELECT\s", f"SELECT {hidden}, ", sql, count=1, flags=re.I)
        if not n:
            return None
    return {"sql": run_sql, "column": column, "order": order, "query_limit": limit,
            "limit": min(limit or settings.max_result_rows, settings.max_result_rows)}


def _mask(sql: str, code_only: bool = False) -> str:
    """Same length as sql, with strings, quoted names, comments and everything inside brackets replaced by spaces,
    so keywords and commas found in it are the top-level ones. code_only: blank only the comments."""
    out = list(sql)
    i, depth, n = 0, 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in "'\"`":
            j = i + 1
            while j < n:
                if sql[j] == "\\":
                    j += 2
                    continue
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            if not code_only:
                for k in range(i, min(j + 1, n)):
                    out[k] = " "
            i = j + 1
            continue
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth > 0 and not code_only:
            out[i] = " "
        i += 1
    return "".join(out)


_DIRECTION = re.compile(r"(?:\s+(?:ASC|DESC|ASCENDING|DESCENDING))?(?:\s+NULLS\s+(?:FIRST|LAST))?$", re.I)


def _order_texts(sql: str) -> list[str] | None:
    masked = _mask(sql)
    sql = _mask(sql, code_only=True)
    found = list(re.finditer(r"\bORDER\s+BY\b", masked, re.I))
    if len(found) != 1:
        return None
    start = found[0].end()
    end_m = re.compile(r"\b(?:LIMIT|OFFSET|SETTINGS|FORMAT|WITH\s+FILL|COLLATE)\b", re.I).search(masked, start)
    if end_m and re.match(r"WITH\s+FILL|COLLATE", end_m.group(0), re.I):
        return None
    end = end_m.start() if end_m else len(sql)
    texts, pos = [], start
    for m in re.finditer(",", masked[start:end]):
        texts.append(sql[pos:start + m.start()])
        pos = start + m.end()
    texts.append(sql[pos:end])
    out = []
    for t in texts:
        t = _DIRECTION.sub("", t.strip()).strip()
        if not t:
            return None
        out.append(t)
    return out


def table_filter(column: str, parts: int, i: int) -> str:
    return "{'%s': 'cityHash64(%s) %% %d = %d'}" % (settings.full_table, column, parts, i)


def _compare(order: list[dict]):
    def cmp(a, b):
        for i, o in enumerate(order):
            x, y = a[i], b[i]
            if x == y:
                continue
            if x is None or y is None:
                return (-1 if x is None else 1) * (1 if o["nulls_first"] else -1)
            try:
                c = (x > y) - (x < y)
            except TypeError:
                c = (str(x) > str(y)) - (str(x) < str(y))
            if c:
                return -c if o["desc"] else c
        return 0
    return cmp


def merge(p: dict, results: list[QueryResult], max_rows: int) -> QueryResult:
    k = len(p["order"])
    rows = [r for res in results for r in res.rows]
    if k:
        rows.sort(key=functools.cmp_to_key(_compare(p["order"])))
    q_limit = p["query_limit"]
    cap = min(q_limit, max_rows) if q_limit else max_rows
    truncated = (len(rows) > cap and (q_limit is None or q_limit > max_rows)) or (
        q_limit is None and any(r.truncated for r in results))
    columns = results[0].columns[k:] if results else []
    return QueryResult(
        columns=columns,
        rows=[r[k:] for r in rows[:cap]],
        elapsed_s=sum(r.elapsed_s for r in results),
        rows_read=sum(r.rows_read for r in results),
        bytes_read=sum(r.bytes_read for r in results),
        truncated=truncated,
    )
